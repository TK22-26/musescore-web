"""Ask the MuseScore of one instance to quit, the way its own File > Quit does.

The session manager stops an instance whose tab has gone (after the grace
period), one the user closes from the instance list, and every instance when the
container stops. MuseScore has no handler for SIGTERM: a signal ends it without
saving its workspaces or session. Its Quit action does both
(ApplicationActionController::quit): it closes the score, asking whether to save
one with unsaved changes (its autosave then stays in place for recovery), and
exits, whatever window or dialog is in front. Closing its windows instead does
not work while a dialog is open, such as the first-launch setup or the
Preferences: Qt does not deliver a close to a window that a modal dialog blocks.

MuseScore's instances talk over an IPC server on a Unix socket in their TMPDIR,
a QLocalServer named musescore-app-ipc-<major version>
(src/framework/multiwindows/internal/multiprocess/ipc, MuseScore 4.7.8). Every
MuseScore on it runs its Quit action when another client broadcasts
METHOD_QUIT (MultiProcessProvider::onMsg), the message MuseScore itself sends to
quit all its instances. Every instance of MuseScore Web has its own TMPDIR, so
the server this program reaches is that of the instance's MuseScore alone. The
protocol (ipc.cpp, ipcsocket.cpp, ipcserver.cpp):

  - connect, then send this client's id, raw UTF-8;
  - the server answers every client with an ipc_metainfo message, which tells
    this client it has registered the id;
  - from then on, every message is a 32-bit big-endian length followed by that
    many bytes (at most 4096) of compact JSON: srcID, destID, type (1 is a
    notification), method and args. The server passes a message whose destID
    is "broadcast" to every other client, MuseScore's own among them.

The image build records the server name in IPC_SERVER_NAME_FILE, from the
version of MuseScore it installs.

Exit status: 0 when no MuseScore of the instance is running (any more), 1 when
one is still running at the deadline, 2 on an error (reported on stderr).
"""

from __future__ import annotations

import json
import os
import re
import socket
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

# What a MuseScore process runs (the image build checks it is there). Its name in /proc/PID/comm is
# no use: MuseScore names its main thread "main", and that is the process's name.
MUSESCORE_EXECUTABLE = "/opt/musescore/bin/mscore4portable"
IPC_SERVER_NAME_FILE = Path("/usr/share/musescore-web/musescore-ipc-server")
IPC_SERVER_NAME = re.compile(r"musescore-app-ipc-[0-9]+")
IPC_MAX_PACKAGE = 4096       # ipc.h MAX_PACKAGE_SIZE
IPC_NOTIFY = 1               # ipc.h MsgType::Notify
IPC_IO_TIMEOUT_SECONDS = 5.0
INSTANCE_ID = re.compile(r"^[0-9a-f]{32}$")
POLL_SECONDS = 0.2


class CloseError(RuntimeError):
    """The instance cannot be asked to quit, with a message for the log."""


@dataclass(frozen=True)
class MuseScoreProcess:
    pid: int
    tmpdir: str


def read_environ(entry: Path) -> dict[str, str] | None:
    """The environment of the process whose /proc entry this is, or None if it has gone or is not
    ours."""
    try:
        raw = (entry / "environ").read_bytes()
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return None
    env: dict[str, str] = {}
    for item in raw.split(b"\0"):
        name, sep, value = item.partition(b"=")
        if sep:
            env[name.decode(errors="replace")] = value.decode(errors="replace")
    return env


def musescore_processes(instance_id: str, proc: Path = Path("/proc")) -> list[MuseScoreProcess]:
    """MuseScore processes running in the instance's session."""
    found = []
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            executable = os.readlink(entry / "exe")
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue  # gone, a zombie, or not ours
        if executable != MUSESCORE_EXECUTABLE:
            continue
        env = read_environ(entry)
        if env is None or env.get("MSW_INSTANCE_ID") != instance_id:
            continue
        tmpdir = env.get("TMPDIR", "")
        if not tmpdir:
            raise CloseError(f"MuseScore process {entry.name} has no TMPDIR in its environment")
        found.append(MuseScoreProcess(int(entry.name), tmpdir))
    return found


def ipc_server_name(path: Path = IPC_SERVER_NAME_FILE) -> str:
    try:
        name = path.read_text().strip()
    except OSError as error:
        raise CloseError(f"cannot read MuseScore's IPC server name from {path}: {error}") from error
    if not IPC_SERVER_NAME.fullmatch(name):
        raise CloseError(f"{path} names {name!r}, not a MuseScore IPC server")
    return name


def _receive_exactly(connection: socket.socket, size: int) -> bytes:
    data = b""
    while len(data) < size:
        chunk = connection.recv(size - len(data))
        if not chunk:
            raise CloseError("MuseScore's IPC server closed the connection")
        data += chunk
    return data


def _receive_message(connection: socket.socket) -> dict[str, object]:
    size = int.from_bytes(_receive_exactly(connection, 4), "big")
    if size > IPC_MAX_PACKAGE:
        raise CloseError(f"MuseScore's IPC server sent a message of {size} bytes, more than {IPC_MAX_PACKAGE}")
    try:
        message = json.loads(_receive_exactly(connection, size))
    except ValueError as error:
        raise CloseError(f"MuseScore's IPC server sent a message that is not JSON: {error}") from error
    if not isinstance(message, dict):
        raise CloseError("MuseScore's IPC server sent a message that is not a JSON object")
    return message


def _send_message(connection: socket.socket, message: dict[str, object]) -> None:
    data = json.dumps(message, separators=(",", ":")).encode()
    if len(data) > IPC_MAX_PACKAGE:
        raise CloseError(f"an IPC message of {len(data)} bytes is more than MuseScore accepts")
    connection.sendall(len(data).to_bytes(4, "big") + data)


def request_quit(socket_path: str) -> socket.socket:
    """Broadcast METHOD_QUIT on the MuseScore IPC server at socket_path. Returns the connection, open:
    closing it at once could end it before the server has passed the message on."""
    client_id = uuid.uuid4().hex
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    connection.settimeout(IPC_IO_TIMEOUT_SECONDS)
    try:
        connection.connect(socket_path)
        connection.sendall(client_id.encode())
        # the server takes everything it has received as the id, so nothing more may be sent before
        # it has answered
        answer = _receive_message(connection)
        if answer.get("method") != "ipc_metainfo":
            raise CloseError(f"MuseScore's IPC server answered {answer.get('method')!r}, expected 'ipc_metainfo'")
        _send_message(connection, {"srcID": client_id, "destID": "broadcast", "type": IPC_NOTIFY,
                                   "method": "METHOD_QUIT", "args": []})
    except OSError as error:
        connection.close()
        raise CloseError(f"cannot ask MuseScore to quit over {socket_path}: {error}") from error
    except CloseError:
        connection.close()
        raise
    return connection


def wait_until_gone(pids: set[int], deadline: float) -> bool:
    while time.monotonic() < deadline:
        if not any(Path(f"/proc/{pid}").exists() for pid in pids):
            return True
        time.sleep(POLL_SECONDS)
    return not any(Path(f"/proc/{pid}").exists() for pid in pids)


def main(argv: list[str]) -> int:
    if len(argv) != 2 or not INSTANCE_ID.match(argv[0]) or not argv[1].isdigit() or int(argv[1]) < 1:
        print("usage: musescore-web-instance-close <instance id> <timeout seconds>", file=sys.stderr)
        return 2
    instance_id, timeout = argv[0], int(argv[1])
    deadline = time.monotonic() + timeout
    try:
        processes = musescore_processes(instance_id)
        if not processes:
            return 0
        tmpdirs = {p.tmpdir for p in processes}
        if len(tmpdirs) != 1:
            raise CloseError(f"MuseScore processes of instance {instance_id} have several TMPDIRs: {sorted(tmpdirs)}")
        connection = request_quit(os.path.join(tmpdirs.pop(), ipc_server_name()))
    except CloseError as error:
        print(f"musescore-web-instance-close: {error}", file=sys.stderr)
        return 2
    with connection:
        print(f"musescore-web-instance-close: asked the MuseScore of {instance_id[:8]} to quit")
        return 0 if wait_until_gone({p.pid for p in processes}, deadline) else 1
