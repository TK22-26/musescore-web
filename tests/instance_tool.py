"""Inspect one MuseScore Web instance, or run a command in its session, for the release tests.

scripts/smoke-test.sh copies this file into the container under test and runs it
as the application user (`docker exec -u abc ... python3 -I`). An instance's
processes carry MSW_INSTANCE_ID in their environment (musescore-web-instance
sets it, and the Selkies session passes it to everything it starts).

  exec ID CMD [ARG...]  run CMD with the environment of the instance's session:
                        its display, Xauthority, runtime directory, buses and
                        sound server, taken from a process of the session
  pids ID [COMM]        the instance's process ids, optionally only those whose
                        name (/proc/PID/comm) is COMM
  environ PID           a process's environment, one VAR=value per line
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Iterator

INSTANCE_ID = re.compile(r"^[0-9a-f]{32}$")


def environ(pid: int) -> dict[str, str] | None:
    try:
        raw = open(f"/proc/{pid}/environ", "rb").read()
    except OSError:
        return None
    env = {}
    for entry in raw.split(b"\0"):
        name, sep, value = entry.partition(b"=")
        if sep:
            env[name.decode(errors="replace")] = value.decode(errors="replace")
    return env


def instance_processes(instance_id: str) -> Iterator[tuple[int, str, dict[str, str]]]:
    uid = os.getuid()
    for name in sorted((n for n in os.listdir("/proc") if n.isdigit()), key=int):
        pid = int(name)
        try:
            if os.stat(f"/proc/{pid}").st_uid != uid:
                continue
            comm = open(f"/proc/{pid}/comm").read().strip()
        except OSError:
            continue
        env = environ(pid)
        if env is not None and env.get("MSW_INSTANCE_ID") == instance_id:
            yield pid, comm, env


def main(argv: list[str]) -> int:
    if len(argv) >= 3 and argv[0] == "exec" and INSTANCE_ID.match(argv[1]):
        for _pid, _comm, env in instance_processes(argv[1]):
            # a process started after the session's display came up
            if env.get("DISPLAY") and env.get("XDG_RUNTIME_DIR"):
                os.execvpe(argv[2], argv[2:], env)
        print(f"instance_tool: no process of instance {argv[1]} has the session's environment", file=sys.stderr)
        return 1
    if len(argv) in (2, 3) and argv[0] == "pids" and INSTANCE_ID.match(argv[1]):
        for pid, comm, _env in instance_processes(argv[1]):
            if len(argv) == 2 or comm == argv[2]:
                print(pid)
        return 0
    if len(argv) == 2 and argv[0] == "environ" and argv[1].isdigit():
        env = environ(int(argv[1]))
        if env is None:
            print(f"instance_tool: cannot read the environment of process {argv[1]}", file=sys.stderr)
            return 1
        for name, value in sorted(env.items()):
            print(f"{name}={value}")
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
