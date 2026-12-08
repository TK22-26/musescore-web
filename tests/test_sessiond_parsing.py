"""Unit tests for what the session manager reads: session files, Selkies answers, /proc, cgroup files,
instance ids, and its file helpers."""

from __future__ import annotations

import json
import os
import unittest
from pathlib import Path

import test_sessiond_support as support
from sessiond.cgroup import MIB, CgroupMemory, MemoryProbeError
from sessiond.clock import iso_utc, parse_iso_utc
from sessiond.files import copy_atomically, copy_new_file, sha256_file, tail_lines, write_json_atomically
from sessiond.layout import is_instance_id, new_instance_id
from sessiond.log import tag
from sessiond.procfs import ProcessStat, ProcFS, parse_stat
from sessiond.selkies import SelkiesError, parse_sessions
from sessiond.session_file import OpenScores, SessionFileError, parse_session, read_open_scores, shared_scores

ID = "0123456789abcdef0123456789abcdef"


def stat_line(command: str = "bash", state: str = "S", start_time: int = 123456) -> str:
    # pid (comm) state, then fields 4..21, then starttime (22) and a few more
    middle = " ".join(["0"] * 18)
    return f"4242 ({command}) {state} {middle} {start_time} 0 0 0\n"


class InstanceIds(unittest.TestCase):
    def test_new_ids_are_valid_and_distinct(self) -> None:
        ids = {new_instance_id() for _ in range(100)}
        self.assertEqual(len(ids), 100)
        self.assertTrue(all(is_instance_id(instance_id) for instance_id in ids))

    def test_validation(self) -> None:
        self.assertTrue(is_instance_id(ID))
        for text in ("", ID[:-1], ID + "0", ID.upper(), "g" * 32, ID[:31] + "\n", "../" + ID[3:], " " + ID[1:]):
            with self.subTest(text=text):
                self.assertFalse(is_instance_id(text))

    def test_log_tag(self) -> None:
        self.assertEqual(tag(None), "[msw]")
        self.assertEqual(tag(ID), "[msw 01234567]")


class Clock(unittest.TestCase):
    def test_iso_round_trip(self) -> None:
        self.assertEqual(iso_utc(support.START), "2026-12-08T12:00:00Z")
        self.assertEqual(parse_iso_utc("2026-12-08T12:00:00Z"), support.START)
        for text in ("2026-12-08T12:00:00", "2026-12-08 12:00:00Z", "2026-12-08T12:00:00+00:00"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_iso_utc(text)


class SessionFile(unittest.TestCase):
    def test_parse(self) -> None:
        self.assertEqual(parse_session(b"[]"), [])
        self.assertEqual(parse_session(b'[\n    "/scores/a.mscz",\n    "/scores/b c.mscz"\n]\n'),
                         ["/scores/a.mscz", "/scores/b c.mscz"])

    def test_parse_failures(self) -> None:
        for data in (b"", b"[", b'["/scores/a.mscz",', b"{}", b'"x"', b"[1]", b'[""]', b"[null]", b'["\xff"]',
                     b'[["/a"]]'):
            with self.subTest(data=data), self.assertRaises(SessionFileError):
                parse_session(data)

    def test_missing_file_means_no_score(self) -> None:
        self.assertEqual(read_open_scores(support.temporary_directory(self)), OpenScores((), False))

    def test_new_score_autosave_is_reported_apart(self) -> None:
        app_data = support.temporary_directory(self) / "MuseScore4"
        (app_data / "session").mkdir(parents=True)
        new_score = (app_data / "new_project.mscz").as_posix()
        (app_data / "session" / "session.json").write_text(json.dumps(["/scores/a.mscz", new_score]))
        self.assertEqual(read_open_scores(app_data), OpenScores(("/scores/a.mscz",), True))
        (app_data / "session" / "session.json").write_text(json.dumps([new_score.replace("/MuseScore4/", "/MuseScore4/./")]))
        self.assertEqual(read_open_scores(app_data), OpenScores((), True))

    def test_unparsable_file_is_an_error(self) -> None:
        app_data = support.temporary_directory(self)
        (app_data / "session").mkdir()
        (app_data / "session" / "session.json").write_text('["/scores/a.ms')  # caught mid-write
        with self.assertRaisesRegex(SessionFileError, "does not parse"):
            read_open_scores(app_data)

    def test_shared_scores(self) -> None:
        shared = shared_scores({
            "a": ["/scores/one.mscz", "/scores/two.mscz"],
            "b": ["/scores/./one.mscz"],
            "c": ["/scores/two.mscz", "/scores/three.mscz"],
            "d": [],
        })
        self.assertEqual(shared, {"a": ["/scores/one.mscz", "/scores/two.mscz"], "b": ["/scores/./one.mscz"],
                                  "c": ["/scores/two.mscz"], "d": []})

    def test_one_instance_shares_nothing(self) -> None:
        self.assertEqual(shared_scores({"a": ["/scores/one.mscz"]}), {"a": []})


class SelkiesSessions(unittest.TestCase):
    def test_page_count(self) -> None:
        self.assertEqual(parse_sessions(b'{"sessions": []}'), 0)
        self.assertEqual(parse_sessions(b'{"sessions": [{"role": "controller"}, {"role": "viewer"}]}'), 2)

    def test_other_shapes_are_errors(self) -> None:
        for body in (b"", b"not json", b"[]", b"{}", b'{"sessions": {}}', b'{"sessions": null}',
                     b'{"sessions": [1]}', b'{"sessions": [], "more": 1}', b'{"Sessions": []}'):
            with self.subTest(body=body), self.assertRaises(SelkiesError):
                parse_sessions(body)


class Procfs(unittest.TestCase):
    def test_parse_stat(self) -> None:
        self.assertEqual(parse_stat(stat_line()), ProcessStat("S", 123456))
        # the command name may hold spaces and parentheses
        self.assertEqual(parse_stat(stat_line(command="a) b (c) Z 1", state="Z", start_time=9)), ProcessStat("Z", 9))
        for text in ("", "4242 (bash) S 1 2 3", "no parenthesis " * 10):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_stat(text)

    def fake_proc(self) -> Path:
        root = support.temporary_directory(self)
        for pid, (state, start, environ) in {
            100: ("S", 50, b"HOME=/config\0MSW_INSTANCE_ID=" + ID.encode() + b"\0"),
            101: ("R", 60, b"MSW_INSTANCE_ID=" + ID.encode() + b"0\0"),  # another id that starts the same
            102: ("Z", 70, b""),
            103: ("S", 80, b"PATH=/bin\0"),
        }.items():
            (root / str(pid)).mkdir()
            (root / str(pid) / "stat").write_text(stat_line(state=state, start_time=start))
            (root / str(pid) / "environ").write_bytes(environ)
        (root / "self").mkdir()
        (root / "meminfo").write_text("")
        return root

    def test_identity(self) -> None:
        procfs = ProcFS(self.fake_proc())
        self.assertEqual(procfs.stat(100), ProcessStat("S", 50))
        self.assertIsNone(procfs.stat(999))
        self.assertTrue(procfs.is_running(100, 50))
        self.assertFalse(procfs.is_running(100, 51), "a reused pid is another process")
        self.assertFalse(procfs.is_running(102, 70), "a zombie has exited")
        self.assertFalse(procfs.is_running(999, 50))

    def test_environment_marker_matches_exactly(self) -> None:
        root = self.fake_proc()
        uid = os.stat(root / "100").st_uid
        procfs = ProcFS(root)
        self.assertEqual(procfs.pids_with_environ_entry(f"MSW_INSTANCE_ID={ID}".encode(), uid), [100])
        self.assertEqual(procfs.pids_with_environ_entry(f"MSW_INSTANCE_ID={ID}".encode(), uid + 1), [])


class Cgroup(unittest.TestCase):
    def cgroup(self, maximum: str | None, current: str | None) -> CgroupMemory:
        root = support.temporary_directory(self)
        for name, value in (("memory.max", maximum), ("memory.current", current)):
            if value is not None:
                (root / name).write_text(value + "\n")
        return CgroupMemory(root)

    def test_available(self) -> None:
        self.assertEqual(self.cgroup(str(8192 * MIB), str(3000 * MIB)).available_bytes(), 5192 * MIB)

    def test_no_limit(self) -> None:
        self.assertIsNone(self.cgroup("max", "12345").available_bytes())

    def test_failures(self) -> None:
        with self.assertRaisesRegex(MemoryProbeError, "cgroup v2 is required"):
            self.cgroup(None, None).available_bytes()
        with self.assertRaisesRegex(MemoryProbeError, "memory.current"):
            self.cgroup("1000", None).available_bytes()
        for maximum, current in (("lots", "1"), ("1000", "-1"), ("1000", "1.5")):
            with self.subTest(maximum=maximum, current=current), self.assertRaisesRegex(MemoryProbeError,
                                                                                         "not a number of bytes"):
                self.cgroup(maximum, current).available_bytes()


class Files(unittest.TestCase):
    def test_write_json_atomically(self) -> None:
        target = support.temporary_directory(self) / "state.json"
        write_json_atomically(target, {"b": 1, "a": [2]})
        write_json_atomically(target, {"c": 3})
        self.assertEqual(json.loads(target.read_text()), {"c": 3})
        self.assertEqual(sorted(path.name for path in target.parent.iterdir()), ["state.json"])

    def test_copy_new_file(self) -> None:
        directory = support.temporary_directory(self)
        (directory / "source").write_bytes(b"score")
        digest = copy_new_file(directory / "source", directory / "copy")
        self.assertEqual((directory / "copy").read_bytes(), b"score")
        self.assertEqual(digest, sha256_file(directory / "source"))
        (directory / "source").write_bytes(b"other")
        with self.assertRaises(FileExistsError):
            copy_new_file(directory / "source", directory / "copy")
        self.assertEqual((directory / "copy").read_bytes(), b"score", "an existing file is never overwritten")

    def test_copy_atomically_replaces(self) -> None:
        directory = support.temporary_directory(self)
        (directory / "source").write_bytes(b"new")
        (directory / "target").write_bytes(b"old")
        copy_atomically(directory / "source", directory / "target")
        self.assertEqual((directory / "target").read_bytes(), b"new")

    def test_tail_lines(self) -> None:
        path = support.temporary_directory(self) / "instance.log"
        path.write_text("".join(f"line {number}\n" for number in range(1, 101)))
        self.assertEqual(tail_lines(path, 3, 1 << 16), ["line 98", "line 99", "line 100"])
        self.assertEqual(tail_lines(path, 50, 1 << 16)[0], "line 51")
        # a read that starts inside a line drops that part
        self.assertEqual(tail_lines(path, 10, 20), ["line 99", "line 100"])
        path.write_bytes(b"caf\xe9\nend")
        self.assertEqual(tail_lines(path, 5, 100), ["caf�", "end"])


if __name__ == "__main__":
    unittest.main()
