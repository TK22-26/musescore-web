"""Unit tests for tests/crashes.py: python3 -m unittest discover -s tests -p 'test_*.py'."""

from __future__ import annotations

import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import crashes  # noqa: E402

CONTAINER_ID = "0123456789ab" + "c" * 52


def write_info(directory: Path, pid: int, signal: int, time: int, executable: str, cgroup: str) -> None:
    (directory / f"core.{pid}.info").write_bytes(
        f"pid={pid}\nsignal={signal}\ntime={time}\nexecutable={executable}\ncgroup={cgroup}\n".encode())


def listing(directory: Path) -> tuple[int, list[list[str]]]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        status = crashes.main([str(directory)])
    return status, [line.split("\t") for line in out.getvalue().splitlines()]


class Listing(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def test_no_dumps(self) -> None:
        self.assertEqual(listing(self.directory), (0, []))

    def test_containers_and_host_in_the_order_taken(self) -> None:
        write_info(self.directory, 900, 11, 1700000002, "/opt/musescore/bin/mscore4portable",
                   f"0::/system.slice/docker-{CONTAINER_ID}.scope")
        write_info(self.directory, 1000, 6, 1700000001, "/opt/google/chrome/chrome", "0::/user.slice/user-1001.slice")
        write_info(self.directory, 95, 11, 1700000002, "/usr/bin/python3", f"0::/docker/{CONTAINER_ID}")
        self.assertEqual(listing(self.directory), (0, [
            ["host", "/opt/google/chrome/chrome", "1000", "6", "1700000001"],
            ["container 0123456789ab", "/usr/bin/python3", "95", "11", "1700000002"],
            ["container 0123456789ab", "/opt/musescore/bin/mscore4portable", "900", "11", "1700000002"],
        ]))

    def test_a_dump_still_being_written_is_not_listed(self) -> None:
        # the handler renames the .info.tmp to .info only when the dump is complete
        (self.directory / "core.7.info.tmp").write_bytes(b"pid=7\n")
        self.assertEqual(listing(self.directory), (0, []))

    def test_malformed_record_is_refused(self) -> None:
        (self.directory / "core.7.info").write_bytes(b"pid=7\nsignal=11\n")
        with self.assertRaisesRegex(ValueError, "no time, executable, cgroup"):
            listing(self.directory)
        (self.directory / "core.7.info").write_bytes(b"pid=7\nnot a field\n")
        with self.assertRaisesRegex(ValueError, "unexpected line"):
            listing(self.directory)


if __name__ == "__main__":
    unittest.main()
