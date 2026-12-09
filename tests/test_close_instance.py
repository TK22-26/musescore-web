"""close_instance: finding an instance's MuseScore, and asking it to quit over MuseScore's IPC."""

from __future__ import annotations

import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "root/usr/local/lib/musescore-web"))
from close_instance import (MUSESCORE_EXECUTABLE, CloseError, ipc_server_name,  # noqa: E402
                            musescore_processes, request_quit)

ID = "0123456789abcdef0123456789abcdef"
OTHER = "fedcba9876543210fedcba9876543210"


class MuseScoreProcesses(unittest.TestCase):
    def setUp(self) -> None:
        self.proc = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.proc)
        try:
            os.symlink(MUSESCORE_EXECUTABLE, self.proc / "probe")
        except (OSError, NotImplementedError) as error:
            self.skipTest(f"symbolic links unavailable here: {error}")

    def process(self, pid: int, *, comm: str, exe: str | None, env: dict[str, str] | None) -> None:
        entry = self.proc / str(pid)
        entry.mkdir()
        (entry / "comm").write_text(f"{comm}\n")
        if exe is not None:
            os.symlink(exe, entry / "exe")
        if env is not None:
            (entry / "environ").write_bytes(b"".join(f"{k}={v}".encode() + b"\0" for k, v in env.items()))

    def session(self, instance_id: str) -> dict[str, str]:
        return {"MSW_INSTANCE_ID": instance_id, "TMPDIR": f"/run/musescore-web/instances/{instance_id}/tmp"}

    def test_found_by_executable_not_by_name(self) -> None:
        # MuseScore names its main thread, and with it the process, "main"
        self.process(438, comm="main", exe=MUSESCORE_EXECUTABLE, env=self.session(ID))
        [found] = musescore_processes(ID, self.proc)
        self.assertEqual((found.pid, found.tmpdir), (438, f"/run/musescore-web/instances/{ID}/tmp"))

    def test_other_programs_and_instances_left_out(self) -> None:
        self.process(10, comm="mscore4portable", exe="/usr/bin/bash", env=self.session(ID))
        self.process(11, comm="main", exe=MUSESCORE_EXECUTABLE, env=self.session(OTHER))
        self.process(12, comm="main", exe=MUSESCORE_EXECUTABLE, env={"TMPDIR": "/tmp"})
        self.process(13, comm="main", exe=None, env=self.session(ID))  # gone, a zombie, or not ours
        (self.proc / "self").mkdir()
        self.assertEqual(musescore_processes(ID, self.proc), [])

    def test_tmpdir_required(self) -> None:
        self.process(438, comm="main", exe=MUSESCORE_EXECUTABLE, env={"MSW_INSTANCE_ID": ID})
        with self.assertRaisesRegex(CloseError, "has no TMPDIR"):
            musescore_processes(ID, self.proc)


class IpcServerName(unittest.TestCase):
    def name_in(self, text: str) -> str:
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        (directory / "name").write_text(text)
        return ipc_server_name(directory / "name")

    def test_read(self) -> None:
        self.assertEqual(self.name_in("musescore-app-ipc-4\n"), "musescore-app-ipc-4")

    def test_refused(self) -> None:
        for text in ("", "musescore-app-ipc-", "musescore-app-ipc-4-development", "../x"):
            with self.subTest(text=text), self.assertRaisesRegex(CloseError, "not a MuseScore IPC server"):
                self.name_in(text)

    def test_missing(self) -> None:
        with self.assertRaisesRegex(CloseError, "cannot read MuseScore's IPC server name"):
            ipc_server_name(Path(tempfile.gettempdir()) / "no-such-musescore-ipc-server-name")


def package(document: dict[str, object]) -> bytes:
    data = json.dumps(document).encode()
    return len(data).to_bytes(4, "big") + data


@unittest.skipUnless(hasattr(socket, "AF_UNIX") and sys.platform != "win32", "needs Unix sockets")
class RequestQuit(unittest.TestCase):
    """request_quit against a stand-in for MuseScore's IpcServer, which reads a new client's id as
    everything it has received, answers with ipc_metainfo, then reads length-prefixed JSON."""

    def serve(self, answer: bytes | None) -> tuple[str, dict[str, object]]:
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory)
        path = os.path.join(directory, "musescore-app-ipc-4")
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(path)
        server.listen(1)
        self.addCleanup(server.close)
        seen: dict[str, object] = {}

        def run() -> None:
            connection, _ = server.accept()
            with connection:
                connection.settimeout(5)
                # what has arrived when the server reads the id; the client must wait for the answer
                # before it sends anything else
                threading.Event().wait(0.3)
                seen["id"] = connection.recv(4096).decode()
                if answer is None:
                    return
                connection.sendall(answer)
                size = int.from_bytes(connection.recv(4), "big")
                seen["message"] = json.loads(connection.recv(size))

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        return path, seen

    def test_broadcasts_quit_after_registration(self) -> None:
        path, seen = self.serve(package({"srcID": "server", "destID": "socket", "type": 0,
                                         "method": "ipc_metainfo", "args": ["1", "x"]}))
        with request_quit(path):
            threading.Event().wait(0.5)
        self.assertRegex(seen["id"], r"^[0-9a-f]{32}$")
        self.assertEqual(seen["message"], {"srcID": seen["id"], "destID": "broadcast", "type": 1,
                                           "method": "METHOD_QUIT", "args": []})

    def test_unexpected_answer_refused(self) -> None:
        path, _ = self.serve(package({"method": "something-else"}))
        with self.assertRaisesRegex(CloseError, "answered 'something-else', expected 'ipc_metainfo'"):
            request_quit(path)

    def test_closed_connection_reported(self) -> None:
        path, _ = self.serve(None)
        with self.assertRaisesRegex(CloseError, "closed the connection"):
            request_quit(path)

    def test_no_server(self) -> None:
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory)
        with self.assertRaisesRegex(CloseError, "cannot ask MuseScore to quit over"):
            request_quit(os.path.join(directory, "musescore-app-ipc-4"))


if __name__ == "__main__":
    unittest.main()
