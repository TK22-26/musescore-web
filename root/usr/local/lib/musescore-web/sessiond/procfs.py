"""Reading /proc: a process's identity, and which processes carry an instance's marker.

A pid alone does not identify a process across a manager restart: the kernel reuses pids. A pid with
its start time (field 22 of /proc/<pid>/stat, clock ticks after boot) does.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

DEAD_STATES = frozenset("ZXx")  # zombie, dead: exited, waiting only to be reaped


@dataclass(frozen=True)
class ProcessStat:
    state: str
    start_time: int


def parse_stat(text: str) -> ProcessStat:
    """The state and start time from the text of /proc/<pid>/stat; ValueError if it is not one."""
    # field 2, the command name, is in parentheses and may itself contain spaces and ") ":
    # the fields that follow start after the last closing parenthesis
    _, separator, rest = text.rpartition(")")
    fields = rest.split()
    if not separator or len(fields) < 20:
        raise ValueError(f"not a /proc/<pid>/stat line: {text[:80]!r}")
    return ProcessStat(state=fields[0], start_time=int(fields[19]))


class ProcFS:
    def __init__(self, root: Path) -> None:
        self._root = root

    def stat(self, pid: int) -> ProcessStat | None:
        """None when there is no such process."""
        try:
            text = (self._root / str(pid) / "stat").read_text()
        except (FileNotFoundError, ProcessLookupError):
            return None
        return parse_stat(text)

    def is_running(self, pid: int, start_time: int) -> bool:
        """Whether the process that started at start_time still runs under pid (and is no zombie)."""
        current = self.stat(pid)
        return current is not None and current.start_time == start_time and current.state not in DEAD_STATES

    def pids_with_environ_entry(self, entry: bytes, uid: int) -> list[int]:
        """The processes of `uid` whose environment contains exactly `entry` (b"NAME=value").

        Processes that are gone, or whose environment cannot be read, are skipped: the caller can only
        act on processes it may read anyway, and a zombie's environment reads as empty.
        """
        found = []
        for name in os.listdir(self._root):
            if not (name.isascii() and name.isdigit()):
                continue
            directory = self._root / name
            try:
                if directory.stat().st_uid != uid:
                    continue
                environ = (directory / "environ").read_bytes()
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                continue
            if entry in environ.split(b"\0"):
                found.append(int(name))
        return found
