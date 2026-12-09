"""Unit tests for tests/cpu_usage.py: python3 -m unittest discover -s tests -p 'test_*.py'."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import cpu_usage  # noqa: E402


def stat_line(pid: int, name: str, utime: int, stime: int, start: int) -> str:
    # proc_pid_stat(5): pid (comm) state ppid ... utime is field 14, stime 15, starttime 22
    fields = ["S"] + ["0"] * 10 + [str(utime), str(stime)] + ["0"] * 6 + [str(start)] + ["0"] * 30
    return f"{pid} ({name}) " + " ".join(fields) + "\n"


def process(name: str, ticks: int, start: int, exe: str | None = None, instance: str | None = None,
            threads: dict[str, tuple[str, int]] | None = None) -> dict:
    return {"name": name, "ticks": ticks, "start": start, "exe": exe, "instance": instance,
            "threads": {tid: {"name": n, "ticks": t} for tid, (n, t) in (threads or {}).items()}}


def snap(at: float, total: int, idle: int, processes: dict) -> dict:
    return {"at": at, "clk_tck": 100, "machine": {"total": total, "idle": idle, "cpus": 4}, "processes": processes}


class ReadStatTest(unittest.TestCase):
    def test_reads_a_name_with_spaces_and_parentheses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "stat"
            path.write_text(stat_line(42, "a) (b c", 120, 30, 9000))
            self.assertEqual(cpu_usage.read_stat(path), ("a) (b c", 150, 9000))

    def test_a_process_that_has_gone_is_none(self) -> None:
        self.assertIsNone(cpu_usage.read_stat(Path("/nonexistent/stat")))


class ReportTest(unittest.TestCase):
    ID = "3acaf2d0ea6b0c1989eb4f393afbbca3"

    def test_shares_of_one_cpu_largest_first(self) -> None:
        before = snap(100.0, 10_000, 6_000, {
            "10": process("main", 1_000, 50, exe="mscore4portable", instance=self.ID,
                          threads={"10": ("main", 600), "11": ("QSGRenderThread", 400)}),
            "20": process("Xvfb", 500, 60, instance=self.ID, threads={"20": ("Xvfb", 500)}),
        })
        # 10 s later: MuseScore used 6 s of CPU (60 %), Xvfb 1 s (10 %); 4 CPUs, 4000 ticks, 1000 idle
        after = snap(110.0, 14_000, 7_000, {
            "10": process("main", 1_600, 50, exe="mscore4portable", instance=self.ID,
                          threads={"10": ("main", 800), "11": ("QSGRenderThread", 800)}),
            "20": process("Xvfb", 600, 60, instance=self.ID, threads={"20": ("Xvfb", 600)}),
        })
        lines = cpu_usage.report(before, after)
        self.assertEqual(lines[0], "over 10.0 s the machine's 4 CPUs were 75 % busy (3.00 CPUs' worth)")
        rows = [line for line in lines if line.strip().startswith(("60.0", "10.0"))]
        self.assertIn("60.0  10       3acaf2d0  mscore4portable (main)", rows[0])
        self.assertIn("10.0  20       3acaf2d0  Xvfb", rows[1])
        threads = lines[lines.index("threads of 10 mscore4portable (main):") + 1:]
        self.assertEqual([t.split()[-1] for t in threads[:2]], ["QSGRenderThread", "main"])
        self.assertNotIn("threads of 20 Xvfb:", lines)  # a single thread says nothing more

    def test_a_reused_pid_and_a_new_process_count_from_their_start(self) -> None:
        before = snap(0.0, 0, 0, {"30": process("old", 5_000, 10)})
        after = snap(10.0, 4_000, 4_000, {
            "30": process("chrome", 200, 900),  # another process under the same pid
            "40": process("node", 100, 950),
        })
        rows = [line.split() for line in cpu_usage.report(before, after)[3:] if line.strip()]
        self.assertEqual([(r[0], r[-1]) for r in rows], [("20.0", "chrome"), ("10.0", "node")])

    def test_a_second_snapshot_not_later_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            cpu_usage.report(snap(5.0, 0, 0, {}), snap(5.0, 0, 0, {}))


if __name__ == "__main__":
    unittest.main()
