"""CPU time every process on the test machine used between two moments, for the release tests.

scripts/smoke-test.sh runs it on the test machine, as root so that it can read
every process's executable and environment, around the A/V sync measurement.
The container's processes are processes of the test machine too, so the
snapshot holds MuseScore, the X server and the streaming server of every
instance next to the browser that measures them.

  snapshot FILE        write the CPU time so far of every process and thread,
                       and of the machine's CPUs, to FILE (JSON)
  report BEFORE AFTER  print the share of one CPU every process used between
                       the two snapshots, largest first, with the MuseScore Web
                       instance it belongs to; the threads of the busiest
                       processes; and how busy the machine's CPUs were

A process that ended between the snapshots is missing from the report; one that
started between them counts from its start.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

PROC = Path("/proc")
# processes and threads below these shares of one CPU, in %, are left out of the report
PROCESS_FLOOR = 0.5
THREADS_OF = 5.0
THREAD_FLOOR = 1.0


def read_stat(path: Path) -> tuple[str, int, int] | None:
    """A process's or thread's name, CPU time in clock ticks (user and system) and start time
    in clock ticks since boot, from its stat file, or None if it has gone."""
    try:
        raw = path.read_text()
    except OSError:
        return None
    # the name is in parentheses and may hold spaces and parentheses itself
    name = raw[raw.index("(") + 1:raw.rindex(")")]
    fields = raw[raw.rindex(")") + 2:].split()
    # fields[0] is field 3 of proc_pid_stat(5): utime is 14, stime 15, starttime 22
    return name, int(fields[11]) + int(fields[12]), int(fields[19])


def instance_of(pid: str) -> str | None:
    try:
        raw = (PROC / pid / "environ").read_bytes()
    except OSError:
        return None
    for entry in raw.split(b"\0"):
        if entry.startswith(b"MSW_INSTANCE_ID="):
            return entry.partition(b"=")[2].decode(errors="replace")
    return None


def executable_of(pid: str) -> str | None:
    try:
        return os.path.basename(os.readlink(PROC / pid / "exe"))
    except OSError:
        return None


def machine_cpu() -> dict[str, int]:
    """Clock ticks the machine's CPUs spent in all and idle (idle and iowait), and their number."""
    lines = (PROC / "stat").read_text().splitlines()
    # cpu user nice system idle iowait irq softirq steal guest guest_nice; guest time is
    # counted in user time already
    values = [int(v) for v in lines[0].split()[1:9]]
    return {"total": sum(values), "idle": values[3] + values[4],
            "cpus": sum(1 for line in lines if line.startswith("cpu") and line[3].isdigit())}


def snapshot() -> dict[str, object]:
    processes: dict[str, object] = {}
    for entry in PROC.iterdir():
        if not entry.name.isdigit():
            continue
        stat = read_stat(entry / "stat")
        if stat is None:
            continue
        name, ticks, start = stat
        threads = {}
        try:
            tasks = list((entry / "task").iterdir())
        except OSError:
            tasks = []
        for task in tasks:
            thread = read_stat(task / "stat")
            if thread is not None:
                threads[task.name] = {"name": thread[0], "ticks": thread[1]}
        processes[entry.name] = {"name": name, "ticks": ticks, "start": start, "exe": executable_of(entry.name),
                                 "instance": instance_of(entry.name), "threads": threads}
    return {"at": time.monotonic(), "clk_tck": os.sysconf("SC_CLK_TCK"), "machine": machine_cpu(),
            "processes": processes}


def label(process: dict[str, object]) -> str:
    name, exe = process["name"], process["exe"]
    if exe and exe != name and not exe.startswith(str(name)):
        return f"{exe} ({name})"
    return str(name)


def report(before: dict, after: dict) -> list[str]:
    wall = after["at"] - before["at"]
    if wall <= 0:
        raise ValueError("the second snapshot is not later than the first")
    tick = after["clk_tck"]

    def share(ticks: int) -> float:
        return 100.0 * ticks / tick / wall

    used = []
    for pid, process in after["processes"].items():
        earlier = before["processes"].get(pid)
        same = earlier is not None and earlier["start"] == process["start"]
        ticks = process["ticks"] - (earlier["ticks"] if same else 0)
        threads = []
        for tid, thread in process["threads"].items():
            old = earlier["threads"].get(tid) if same else None
            threads.append((share(thread["ticks"] - (old["ticks"] if old else 0)), tid, thread["name"]))
        used.append((share(ticks), pid, process, sorted(threads, reverse=True)))
    used.sort(key=lambda u: u[0], reverse=True)

    machine_before, machine_after = before["machine"], after["machine"]
    total = machine_after["total"] - machine_before["total"]
    busy = 100.0 * (total - (machine_after["idle"] - machine_before["idle"])) / total if total else 0.0
    cpus = machine_after["cpus"]
    lines = [f"over {wall:.1f} s the machine's {cpus} CPUs were {busy:.0f} % busy"
             f" ({busy * cpus / 100:.2f} CPUs' worth)",
             "", "% of one CPU  pid      instance  process"]
    for pct, pid, process, _threads in used:
        if pct < PROCESS_FLOOR:
            break
        instance = (process["instance"] or "-")[:8]
        lines.append(f"{pct:11.1f}  {pid:<7}  {instance:<8}  {label(process)}")
    for pct, pid, process, threads in used:
        if pct < THREADS_OF:
            break
        busy_threads = [t for t in threads if t[0] >= THREAD_FLOOR]
        if len(busy_threads) < 2:
            continue
        lines += ["", f"threads of {pid} {label(process)}:"]
        lines += [f"{t_pct:11.1f}  {tid:<7}  {name}" for t_pct, tid, name in busy_threads]
    return lines


def main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[0] == "snapshot":
        Path(argv[1]).write_text(json.dumps(snapshot()))
        return 0
    if len(argv) == 3 and argv[0] == "report":
        before, after = (json.loads(Path(p).read_text()) for p in argv[1:])
        print("\n".join(report(before, after)))
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
