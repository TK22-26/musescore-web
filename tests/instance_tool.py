"""Inspect one MuseScore Web instance, or run a command in its session, for the release tests.

scripts/smoke-test.sh copies this file into the container under test and runs it
as the application user (`docker exec -u abc ... python3 -I`). An instance's
processes carry MSW_INSTANCE_ID in their environment (musescore-web-instance
sets it, and the Selkies session passes it to everything it starts).

  exec ID CMD [ARG...]  run CMD with the environment of the instance's session:
                        its display, Xauthority, runtime directory, buses and
                        sound server, taken from a process the session started
  pids ID [EXE]         the instance's process ids, optionally only those
                        running the executable EXE (/proc/PID/exe), which
                        tells MuseScore apart where its name cannot: it names
                        its main thread, and so its process, "main"
  environ PID           a process's environment, one VAR=value per line
  listeners             every listening TCP socket: port, address, and the pid,
                        executable and instance of the process holding it (or
                        "unknown" when no process of this user does)
  survey                every process: pid, name, owner of its /proc entry, its
                        user and capabilities (from /proc/PID/status, readable
                        for every process), and, where its environment can be
                        read, MSW_INSTANCE_ID, DISPLAY and XDG_RUNTIME_DIR
  held-keys             the keys the X server on DISPLAY holds down
                        (XQueryKeymap): keycode:keysym, one per line, or
                        nothing; run it in a session with exec
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Iterator

INSTANCE_ID = re.compile(r"^[0-9a-f]{32}$")
INSTANCES_DIR = "/run/musescore-web/instances"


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
    """pid, executable and environment of each process of the instance."""
    uid = os.getuid()
    for name in sorted((n for n in os.listdir("/proc") if n.isdigit()), key=int):
        pid = int(name)
        try:
            if os.stat(f"/proc/{pid}").st_uid != uid:
                continue
            executable = os.readlink(f"/proc/{pid}/exe")
        except OSError:
            continue
        env = environ(pid)
        if env is not None and env.get("MSW_INSTANCE_ID") == instance_id:
            yield pid, executable, env


def listening_sockets() -> list[tuple[int, str, str]]:
    """(port, address, socket inode) of each listening TCP socket in this network namespace."""
    found = []
    for table, width in (("/proc/net/tcp", 8), ("/proc/net/tcp6", 32)):
        try:
            lines = open(table).read().splitlines()[1:]
        except FileNotFoundError:
            continue
        for line in lines:
            fields = line.split()
            if fields[3] != "0A":  # LISTEN
                continue
            address, port = fields[1].rsplit(":", 1)
            raw = bytes.fromhex(address)
            if width == 8:
                shown = ".".join(str(b) for b in raw[::-1])
            else:  # four 32-bit words, each in host (little-endian) order
                words = b"".join(raw[i:i + 4][::-1] for i in range(0, 16, 4))
                shown = "[" + ":".join(words[i:i + 2].hex() for i in range(0, 16, 2)) + "]"
            found.append((int(port, 16), shown, fields[9]))
    return sorted(found)


def socket_owners() -> dict[str, int]:
    """socket inode -> pid, for the processes of this user whose descriptors can be read."""
    owners = {}
    for name in (n for n in os.listdir("/proc") if n.isdigit()):
        try:
            fds = os.listdir(f"/proc/{name}/fd")
        except OSError:
            continue
        for fd in fds:
            try:
                target = os.readlink(f"/proc/{name}/fd/{fd}")
            except OSError:
                continue
            if target.startswith("socket:["):
                owners.setdefault(target[8:-1], int(name))
    return owners


def listeners() -> None:
    owners = socket_owners()
    for port, address, inode in listening_sockets():
        pid = owners.get(inode)
        if pid is None:
            print(f"{port}	{address}	unknown")
            continue
        try:
            executable = os.readlink(f"/proc/{pid}/exe")
        except OSError:
            executable = "unreadable"
        env = environ(pid) or {}
        print(f"{port}	{address}	{pid}	{executable}	{env.get('MSW_INSTANCE_ID', '-')}")


def status_fields(pid: int, names: tuple[str, ...]) -> dict[str, str]:
    try:
        lines = open(f"/proc/{pid}/status").read().splitlines()
    except OSError:
        return {}
    fields = dict(line.split(":	", 1) for line in lines if ":	" in line)
    return {name: " ".join(fields.get(name, "?").split()) for name in names}


def survey() -> None:
    print("pid	comm	exe	proc-owner	Uid	CapPrm	CapEff	environ	MSW_INSTANCE_ID	DISPLAY	XDG_RUNTIME_DIR")
    for name in sorted((n for n in os.listdir("/proc") if n.isdigit()), key=int):
        pid = int(name)
        try:
            owner = os.stat(f"/proc/{pid}").st_uid
            comm = open(f"/proc/{pid}/comm").read().strip()
        except OSError:
            continue
        try:
            executable = os.readlink(f"/proc/{pid}/exe")
        except OSError:
            executable = "unreadable"
        status = status_fields(pid, ("Uid", "CapPrm", "CapEff"))
        env = environ(pid)
        if env is None:
            marks = ["unreadable", "", "", ""]
        else:
            marks = ["read"] + [env.get(var, "-") for var in ("MSW_INSTANCE_ID", "DISPLAY", "XDG_RUNTIME_DIR")]
        print("	".join([str(pid), comm, executable, str(owner), status.get("Uid", "?"), status.get("CapPrm", "?"),
                         status.get("CapEff", "?")] + marks))


def held_keys() -> int:
    """Print the keys the X server on DISPLAY holds down, as keycode:keysym."""
    import ctypes

    x11 = ctypes.CDLL("libX11.so.6")
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XQueryKeymap.argtypes = [ctypes.c_void_p, ctypes.c_char * 32]
    x11.XkbKeycodeToKeysym.restype = ctypes.c_ulong
    x11.XkbKeycodeToKeysym.argtypes = [ctypes.c_void_p, ctypes.c_ubyte, ctypes.c_int, ctypes.c_int]
    x11.XKeysymToString.restype = ctypes.c_char_p
    x11.XKeysymToString.argtypes = [ctypes.c_ulong]
    x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    display = x11.XOpenDisplay(None)
    if not display:
        print(f"instance_tool: cannot open the X display {os.environ.get('DISPLAY', '(DISPLAY unset)')}",
              file=sys.stderr)
        return 1
    keymap = (ctypes.c_char * 32)()
    x11.XQueryKeymap(display, keymap)
    for index, byte in enumerate(keymap.raw):
        for bit in range(8):
            if byte & (1 << bit):
                keycode = 8 * index + bit
                name = x11.XKeysymToString(x11.XkbKeycodeToKeysym(display, keycode, 0, 0))
                print(f"{keycode}:{name.decode() if name else '?'}")
    x11.XCloseDisplay(display)
    return 0


def main(argv: list[str]) -> int:
    if len(argv) >= 3 and argv[0] == "exec" and INSTANCE_ID.match(argv[1]):
        runtime_dir = f"{INSTANCES_DIR}/{argv[1]}/xdg"
        for _pid, _comm, env in instance_processes(argv[1]):
            # A process the session started once its display was up. The launcher's own processes
            # carry the instance id too, but /proc shows the environment they were started with,
            # the container's, whose DISPLAY and runtime directory are not the session's.
            if env.get("XDG_RUNTIME_DIR") == runtime_dir and env.get("DISPLAY"):
                os.execvpe(argv[2], argv[2:], env)
        print(f"instance_tool: no process of instance {argv[1]} has the session's environment", file=sys.stderr)
        return 1
    if len(argv) in (2, 3) and argv[0] == "pids" and INSTANCE_ID.match(argv[1]):
        for pid, executable, _env in instance_processes(argv[1]):
            if len(argv) == 2 or executable == argv[2]:
                print(pid)
        return 0
    if argv == ["listeners"]:
        listeners()
        return 0
    if argv == ["survey"]:
        survey()
        return 0
    if argv == ["held-keys"]:
        return held_keys()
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
