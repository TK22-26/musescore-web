"""Tests of the session manager with real processes, /proc and Unix sockets (Linux only).

A stub launcher and a stub close command, written by the tests, stand in for musescore-web-instance
and musescore-web-instance-close: the stub launcher keeps an instance log as the real one does, answers
Selkies' health and sessions routes on <instance dir>/selkies.sock, and leaves a process in a session
of its own that carries MSW_INSTANCE_ID, for the sweep after a stop to find.
"""

from __future__ import annotations

import http.server
import json
import os
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
import unittest
from collections.abc import Callable
from pathlib import Path

import test_sessiond_support as support
from sessiond.clock import SystemClock
from sessiond.config import parse_duration
from sessiond.http_api import PAGE_POLICY, Api, Assets
from sessiond.instances import Created, Manager, Reason, StartFailed
from sessiond.layout import Layout, is_instance_id, new_instance_id
from sessiond.procfs import ProcFS
from sessiond.processes import CloseResult, ProcessControl, SpawnError
from sessiond.profile import Profile
from sessiond.selkies import SelkiesClient, SelkiesError, UnixHTTPConnection
from test_sessiond_http import HOST, ORIGIN, StubManager
from test_sessiond_support import wait_until

if support.UNIX_SOCKETS:
    from sessiond.http_server import UnixHTTPServer
    from sessiond.main import StartupError, prepare_directories

TESTS = Path(__file__).resolve().parent
LIBRARY = TESTS.parent / "root/usr/local/lib/musescore-web"
PROC = Path("/proc")
TERM_GRACE_SECONDS = 3.0
KILL_WAIT_SECONDS = 3.0

STUB_LAUNCHER = r'''#!{python}
"""Stub instance launcher for the session manager's tests; <scratch>/mode chooses how it behaves."""
import http.server
import json
import os
import signal
import socketserver
import subprocess
import sys
from pathlib import Path

instance_id = sys.argv[1]
if os.environ.get("MSW_INSTANCE_ID") != instance_id:
    sys.exit("MSW_INSTANCE_ID does not name this instance")
directory = Path(os.environ["MSW_INSTANCE_DIR"])
scratch = Path(os.environ["STUB_SCRATCH"])
mode_file = scratch / "mode"
mode = mode_file.read_text().strip() if mode_file.exists() else "serve"
log = open(directory / "instance.log", "a", buffering=1)


def say(text):
    log.write(f"[msw {instance_id[:8]}] {text}\n")


say(f"stub: starting ({mode})")
if mode == "fail":
    say("stub: cannot start")
    sys.exit(3)
if mode == "ignore-term":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
else:
    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
straggler = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"], start_new_session=True)
(scratch / f"{instance_id}.straggler").write_text(str(straggler.pid))


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == f"/s/{instance_id}/api/health":
            payload = b"ok"
        elif self.path == f"/s/{instance_id}/api/sessions":
            pages_file = directory / "pages"
            pages = int(pages_file.read_text()) if pages_file.exists() else 0
            payload = json.dumps({"sessions": [{"role": "controller"}] * pages}).encode()
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


server = socketserver.UnixStreamServer(str(directory / "selkies.sock"), Handler)
say("stub: serving")
server.serve_forever()
'''

STUB_CLOSE = r'''#!{python}
"""Stub close command for the session manager's tests; <scratch>/close-exit chooses its exit."""
import os
import sys
import time
from pathlib import Path

scratch = Path(os.environ["STUB_SCRATCH"])
with open(scratch / "close-calls", "a") as calls:
    calls.write(" ".join(sys.argv[1:]) + "\n")
print(f"stub close: asked to close {sys.argv[1][:8]}")
behaviour_file = scratch / "close-exit"
behaviour = behaviour_file.read_text().strip() if behaviour_file.exists() else "0"
if behaviour == "hang":
    time.sleep(600)
sys.exit(int(behaviour))
'''

# A previous run of the session manager in a process of its own: it starts an instance for a tab,
# prints its id, and waits to be killed.
PREVIOUS_RUN = r'''
import sys
import threading
from pathlib import Path

sys.path.insert(0, sys.argv[1])
import test_sessiond_linux as linux

manager = linux.stub_manager(Path(sys.argv[2]))
manager.recover()
threading.Thread(target=manager.run_ticker, args=(threading.Event(), 0.05), daemon=True).start()
print(manager.request_instance().id, flush=True)
threading.Event().wait()
'''


def write_stubs(scratch: Path) -> None:
    for name, source in (("launcher", STUB_LAUNCHER), ("close", STUB_CLOSE)):
        path = scratch / name
        path.write_text(source.replace("{python}", sys.executable, 1))
        path.chmod(0o755)


def stub_processes(scratch: Path) -> ProcessControl:
    """Process control running the stubs in scratch."""
    return ProcessControl(launcher=scratch / "launcher", close_command=scratch / "close",
                          environment={**os.environ, "STUB_SCRATCH": str(scratch)}, procfs=ProcFS(PROC))


def stub_manager(root: Path) -> Manager:
    """A manager on real processes, Selkies client and profile, under root, running the stubs in
    root/scratch."""
    layout = support.make_layout(root)
    config = support.make_config(root / "scores" / "Recovered", start_timeout=parse_duration("10s"),
                                 stop_timeout=parse_duration("2s"))
    clock = SystemClock()
    return Manager(config=config, layout=layout, clock=clock, processes=stub_processes(root / "scratch"),
                   selkies=SelkiesClient(2.0), memory=support.FakeMemory(),
                   profile=Profile(layout, clock, config.rescue_dir, "4.7.8"),
                   term_grace=TERM_GRACE_SECONDS, kill_wait=KILL_WAIT_SECONDS)


def gone(procfs: ProcFS, pid: int) -> bool:
    stat = procfs.stat(pid)
    return stat is None or stat.state in "ZXx"


class StubWorld(unittest.TestCase):
    def setUp(self) -> None:
        self.root = support.temporary_directory(self)
        self.scratch = self.root / "scratch"
        self.scratch.mkdir()
        write_stubs(self.scratch)
        self.layout = support.make_layout(self.root)
        self.procfs = ProcFS(PROC)
        self.processes = stub_processes(self.scratch)
        self.log = support.capture_log(self)

    def set(self, name: str, value: str) -> None:
        (self.scratch / name).write_text(value)

    def manager(self) -> tuple[Manager, Callable[[], None]]:
        """A manager started as main() starts it, recovered and then ticking, and the function that
        stops its ticker. Whatever it still runs at the end of the test is stopped."""
        manager = stub_manager(self.root)
        manager.recover()
        stop = threading.Event()
        ticker = threading.Thread(target=manager.run_ticker, args=(stop, 0.05), daemon=True)
        ticker.start()

        def stop_ticker() -> None:
            stop.set()
            ticker.join(10)

        def finish() -> None:
            stop_ticker()
            manager.shutdown(20)

        self.addCleanup(finish)
        return manager, stop_ticker

    def wait_ended(self, manager: Manager, instance_id: str) -> dict[str, object]:
        wait_until(lambda: manager.describe(instance_id)["state"] == "ENDED", "the instance to end", timeout=20)
        return manager.describe(instance_id)  # type: ignore[return-value]

    def straggler(self, instance_id: str) -> int:
        return int((self.scratch / f"{instance_id}.straggler").read_text())


@unittest.skipUnless(support.LINUX, "real processes and /proc: Linux only")
class Lifecycle(StubWorld):
    def test_start_attach_close(self) -> None:
        manager, _ = self.manager()
        outcome = manager.request_instance()
        self.assertIsInstance(outcome, Created)
        instance_id = outcome.id
        self.assertEqual(manager.describe(instance_id)["state"], "READY")
        (self.layout.runtime_dir(instance_id) / "pages").write_text("1")
        wait_until(lambda: manager.describe(instance_id)["state"] == "ATTACHED", "the page to be counted")
        straggler = self.straggler(instance_id)
        self.assertFalse(gone(self.procfs, straggler))
        manager.request_stop(instance_id)
        self.assertEqual(self.wait_ended(manager, instance_id)["reason"], "user-closed")
        self.assertEqual((self.scratch / "close-calls").read_text(), f"{instance_id} 2\n")
        wait_until(lambda: gone(self.procfs, straggler), "the leftover process to be killed")
        self.assertTrue(self.log.matching(f"killed leftover processes: {straggler}"))
        self.assertTrue(self.log.matching(f"[msw {instance_id[:8]}] close: stub close: asked to close"))
        self.assertFalse(self.layout.runtime_dir(instance_id).exists())
        self.assertFalse(self.layout.state_dir(instance_id).exists())

    def test_start_failure_reports_the_log(self) -> None:
        self.set("mode", "fail")
        manager, _ = self.manager()
        outcome = manager.request_instance()
        self.assertIsInstance(outcome, StartFailed)
        self.assertEqual(outcome.reason, Reason.START_FAILED)
        self.assertIn("its launcher exited with status 3 before MuseScore was ready", outcome.description)
        self.assertEqual(outcome.detail, "stub: starting (fail)\nstub: cannot start")

    def test_launcher_ignoring_sigterm(self) -> None:
        self.set("mode", "ignore-term")
        manager, _ = self.manager()
        instance_id = manager.request_instance().id
        manager.request_stop(instance_id)
        self.wait_ended(manager, instance_id)
        self.assertTrue(self.log.matching(f"its launcher was still running {TERM_GRACE_SECONDS:g}s after SIGTERM"))

    def test_container_stop(self) -> None:
        manager, stop_ticker = self.manager()
        ids = [manager.request_instance().id for _ in range(2)]
        stop_ticker()
        began = time.monotonic()
        self.assertEqual(manager.shutdown(20), [])
        self.assertLess(time.monotonic() - began, 15)
        for instance_id in ids:
            self.assertEqual(manager.describe(instance_id)["reason"], "container-stopping")


@unittest.skipUnless(support.LINUX, "real processes and /proc: Linux only")
class Readoption(StubWorld):
    def previous_run(self) -> str:
        """Run a previous manager in a process of its own with an attached instance, and SIGKILL it as
        pkill -KILL would; the instance's id."""
        errors_path = self.scratch / "previous-run.log"
        with open(errors_path, "wb") as errors:
            previous = subprocess.Popen([sys.executable, "-I", "-B", "-c", PREVIOUS_RUN, str(TESTS), str(self.root)],
                                        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors)
        self.addCleanup(previous.wait)
        self.addCleanup(previous.kill)
        with previous.stdout:
            instance_id = previous.stdout.readline().decode().strip()
        if not is_instance_id(instance_id):
            previous.kill()
            previous.wait()
            self.fail(f"the previous run printed {instance_id!r}:\n{errors_path.read_text()}")
        self.addCleanup(self.processes.kill_stragglers, instance_id)  # whatever this test leaves running
        (self.layout.runtime_dir(instance_id) / "pages").write_text("1")
        record = self.layout.state_record(instance_id)
        wait_until(lambda: json.loads(record.read_text())["state"] == "ATTACHED", "the page to be counted")
        previous.kill()
        previous.wait()
        return instance_id

    def test_a_restarted_manager_adopts_and_never_signals_a_reused_pid(self) -> None:
        instance_id = self.previous_run()
        record = json.loads(self.layout.state_record(instance_id).read_text())
        self.assertFalse(gone(self.procfs, record["pid"]), "the instance outlives the manager")

        # a record whose pid now belongs to another process: this very test process, started at
        # another time
        reused = new_instance_id()
        own = self.procfs.stat(os.getpid())
        directory = self.layout.runtime_dir(reused)
        directory.mkdir()
        (directory / "state.json").write_text(json.dumps({**record, "id": reused, "pid": os.getpid(),
                                                          "start_time": own.start_time + 1}))

        manager, _ = self.manager()
        adopted = manager.describe(instance_id)
        self.assertEqual((adopted["state"], adopted["pages"]), ("ATTACHED", 1))
        self.assertTrue(self.log.matching(f"[msw {instance_id[:8]}] re-adopted (ATTACHED)"))
        ended = manager.describe(reused)
        self.assertEqual(ended["reason"], "adoption-failed")
        self.assertIn(f"its launcher (pid {os.getpid()}) is no longer running", ended["description"])

        manager.request_stop(instance_id)
        self.assertEqual(self.wait_ended(manager, instance_id)["reason"], "user-closed")
        wait_until(lambda: gone(self.procfs, record["pid"]), "the adopted launcher to end")
        # this process is still here, so nothing signalled the reused pid


@unittest.skipUnless(support.LINUX, "real processes and /proc: Linux only")
class Processes(StubWorld):
    def test_close_results(self) -> None:
        instance_id = new_instance_id()
        for behaviour, result, message in (("0", CloseResult.CLOSED, "MuseScore closed"),
                                           ("1", CloseResult.STILL_RUNNING, "MuseScore was still running after 1s"),
                                           ("2", CloseResult.FAILED, "exited with status 2"),
                                           ("hang", CloseResult.FAILED, "did not finish within 3s and was killed")):
            with self.subTest(behaviour=behaviour):
                self.set("close-exit", behaviour)
                outcome = self.processes.close_gracefully(instance_id, 1)
                self.assertIs(outcome.result, result)
                self.assertIn(message, outcome.message)

    def test_missing_close_command(self) -> None:
        (self.scratch / "close").unlink()
        outcome = self.processes.close_gracefully(new_instance_id(), 1)
        self.assertIs(outcome.result, CloseResult.FAILED)
        self.assertIn("cannot run", outcome.message)

    def test_missing_launcher(self) -> None:
        (self.scratch / "launcher").unlink()
        with self.assertRaisesRegex(SpawnError, "cannot run"):
            self.processes.spawn(new_instance_id(), self.root)

    def test_launcher_writes_where_the_manager_does(self) -> None:
        """Never through a pipe to the manager: the launcher inherits its stdout and stderr (s6's log
        pipe in the container), so a manager crash cannot break the instance's output."""
        instance_id = new_instance_id()
        directory = self.layout.runtime_dir(instance_id)
        directory.mkdir()
        launcher = self.processes.spawn(instance_id, directory)
        self.addCleanup(self.processes.kill_stragglers, instance_id)
        self.addCleanup(launcher.release)
        self.addCleanup(launcher.kill_group)
        descriptors = PROC / str(launcher.pid) / "fd"
        for fd in ("1", "2"):
            with self.subTest(fd=fd):
                self.assertEqual(os.readlink(descriptors / fd), os.readlink(PROC / "self" / "fd" / fd))
        self.assertEqual(os.readlink(descriptors / "0"), os.devnull)

    def test_exit_seen_without_reaping(self) -> None:
        self.set("mode", "fail")
        instance_id = new_instance_id()
        directory = self.layout.runtime_dir(instance_id)
        directory.mkdir()
        launcher = self.processes.spawn(instance_id, directory)
        self.assertTrue(launcher.wait(10))
        self.assertEqual(launcher.exit_description(), "exited with status 3")
        self.assertEqual(self.procfs.stat(launcher.pid).state, "Z", "the pid stays the launcher's until released")
        launcher.kill_group()  # still safe: the group id cannot have been reused
        launcher.release()
        self.assertIsNone(self.procfs.stat(launcher.pid))
        launcher.kill_group()  # after the reap, nothing is signalled

    def test_sweep(self) -> None:
        instance_id = new_instance_id()
        sleep = [sys.executable, "-c", "import time; time.sleep(600)"]
        marked = subprocess.Popen(sleep, start_new_session=True, env={**os.environ, "MSW_INSTANCE_ID": instance_id})
        other = subprocess.Popen(sleep, start_new_session=True,
                                 env={**os.environ, "MSW_INSTANCE_ID": instance_id + "0"})
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        self.addCleanup(marked.wait)
        self.addCleanup(marked.kill)
        entry = f"MSW_INSTANCE_ID={instance_id}".encode()
        wait_until(lambda: entry in (PROC / str(marked.pid) / "environ").read_bytes().split(b"\0"),
                   "the marked process to start")
        sweep = self.processes.kill_stragglers(instance_id)
        self.assertEqual((sweep.killed, sweep.survivors), ([marked.pid], []))
        self.assertEqual(marked.wait(10), -signal.SIGKILL)
        self.assertIsNone(other.poll(), "a process of another instance is left alone")

    def test_adoption_checks_the_start_time(self) -> None:
        own = self.procfs.stat(os.getpid())
        adopted = self.processes.adopt(os.getpid(), own.start_time)
        self.assertIsNotNone(adopted)
        self.assertFalse(adopted.exited())
        self.assertIsNone(self.processes.adopt(os.getpid(), own.start_time + 1))


@unittest.skipUnless(support.LINUX and support.UNIX_SOCKETS, "Unix sockets: Linux only")
class Server(unittest.TestCase):
    def setUp(self) -> None:
        self.socket_path = support.temporary_directory(self) / "manager.sock"
        self.server = UnixHTTPServer(self.socket_path, Api(StubManager(), Assets.load(LIBRARY / "sessiond"), ()))
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def connect(self) -> UnixHTTPConnection:
        connection = UnixHTTPConnection(self.socket_path, 5)
        self.addCleanup(connection.close)
        return connection

    def test_json_over_keep_alive(self) -> None:
        connection = self.connect()
        for _ in range(2):
            connection.request("GET", "/msw/api/instances")
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader("Cache-Control"), "no-store")
            self.assertEqual(response.getheader("X-Content-Type-Options"), "nosniff")
            self.assertEqual(json.loads(response.read())["limit"], StubManager.limit)

    def test_post_needs_the_site_origin(self) -> None:
        connection = self.connect()
        connection.request("POST", "/msw/api/instances", headers={"Origin": "https://attacker.example"})
        self.assertEqual(connection.getresponse().status, 403)
        connection = self.connect()
        connection.request("POST", "/msw/api/instances", headers={"Host": HOST, "Origin": ORIGIN,
                                                                   "Sec-Fetch-Site": "same-origin"})
        self.assertEqual(connection.getresponse().status, 201)

    def test_body_closes_the_connection(self) -> None:
        connection = self.connect()
        connection.request("POST", "/msw/api/instances", body=b"{}", headers={"Host": HOST, "Origin": ORIGIN})
        response = connection.getresponse()
        self.assertEqual((response.status, response.getheader("Connection")), (400, "close"))

    def test_answer_reaches_a_client_still_sending_its_body(self) -> None:
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(client.close)
        client.settimeout(5)
        client.connect(str(self.socket_path))
        body_size = 256 * 1024
        client.sendall(f"POST /msw/api/instances HTTP/1.1\r\nHost: {HOST}\r\nOrigin: {ORIGIN}\r\n"
                       f"Content-Length: {body_size}\r\n\r\n".encode())
        answer = b""
        while True:  # the whole answer, up to the end the server's shut write side marks
            chunk = client.recv(65536)
            if not chunk:
                break
            answer += chunk
        self.assertTrue(answer.startswith(b"HTTP/1.1 400 "), answer[:80])
        self.assertIn(b"\r\nConnection: close\r\n", answer)
        # only now the body: the server still reads, so sending it is neither refused nor reset
        client.sendall(b"x" * body_size)

    def test_head_is_not_served(self) -> None:
        connection = self.connect()
        connection.request("HEAD", "/")
        self.assertEqual(connection.getresponse().status, 501)

    def test_page_headers(self) -> None:
        connection = self.connect()
        connection.request("GET", "/")
        response = connection.getresponse()
        self.assertEqual(response.getheader("Content-Security-Policy"), PAGE_POLICY)
        self.assertTrue(response.read().startswith(b"<!DOCTYPE html>"))


@unittest.skipUnless(support.LINUX and support.UNIX_SOCKETS, "Unix sockets: Linux only")
class SocketFile(unittest.TestCase):
    def server(self, path: Path) -> UnixHTTPServer:
        return UnixHTTPServer(path, Api(StubManager(), Assets.load(LIBRARY / "sessiond"), ()))

    def test_stale_socket_replaced(self) -> None:
        path = support.temporary_directory(self) / "manager.sock"
        stale = socket.socket(socket.AF_UNIX)
        stale.bind(str(path))
        stale.close()
        server = self.server(path)
        self.addCleanup(server.server_close)
        connection = UnixHTTPConnection(path, 5)
        self.addCleanup(connection.close)
        connection.connect()  # the new socket accepts

    def test_other_file_refused(self) -> None:
        path = support.temporary_directory(self) / "manager.sock"
        path.write_text("not a socket")
        with self.assertRaisesRegex(OSError, "exists and is not a socket"):
            self.server(path)
        self.assertEqual(path.read_text(), "not a socket")


@unittest.skipUnless(support.LINUX and support.UNIX_SOCKETS, "the manager's main program: Linux only")
class Startup(unittest.TestCase):
    def test_invalid_configuration_stops_it(self) -> None:
        environment = {name: value for name, value in os.environ.items() if not name.startswith("MUSESCORE_")}
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-c",
             "import sys; sys.path.insert(0, sys.argv[1]); from sessiond.main import main; sys.exit(main())",
             str(LIBRARY)],
            env=environment, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("[msw] error: configuration: MUSESCORE_MAX_INSTANCES is not set", result.stderr)
        self.assertIn("[msw] error: not started: the configuration is not valid", result.stderr)

    def layout(self) -> Layout:
        """A layout whose runtime root exists, as the container's setup leaves it, and nothing else."""
        root = support.temporary_directory(self)
        layout = Layout(run_root=root / "run", home=root / "config")
        layout.run_root.mkdir()
        return layout

    def test_directories(self) -> None:
        layout = self.layout()
        config = support.make_config(layout.home / "scores" / "Recovered")
        prepare_directories(layout, config)
        for directory in (layout.runtime_instances, layout.state_instances, layout.log_archives):
            self.assertEqual(directory.stat().st_mode & 0o777, 0o700, directory)
        self.assertTrue(layout.profile_dir.is_dir())
        self.assertTrue(config.rescue_dir.is_dir())

    def test_rescue_dir_must_be_creatable(self) -> None:
        layout = self.layout()
        layout.home.mkdir()
        (layout.home / "file").write_text("")
        with self.assertRaisesRegex(StartupError, r"MUSESCORE_RESCUE_DIR \(.*\) cannot be created"):
            prepare_directories(layout, support.make_config(layout.home / "file" / "Recovered"))

    @unittest.skipIf(support.LINUX and os.geteuid() == 0, "root may write anywhere")
    def test_rescue_dir_must_be_writable(self) -> None:
        layout = self.layout()
        rescue_dir = layout.home / "Recovered"
        rescue_dir.mkdir(parents=True)
        rescue_dir.chmod(0o500)
        self.addCleanup(rescue_dir.chmod, 0o700)
        with self.assertRaisesRegex(StartupError, r"MUSESCORE_RESCUE_DIR \(.*\) is not writable by this user"):
            prepare_directories(layout, support.make_config(rescue_dir))

    def test_runtime_root_comes_from_the_container(self) -> None:
        root = support.temporary_directory(self)
        layout = Layout(run_root=root / "missing", home=root / "config")
        with self.assertRaisesRegex(StartupError, "the container's setup creates it"):
            prepare_directories(layout, support.make_config(root / "Recovered"))


@unittest.skipUnless(support.LINUX and support.UNIX_SOCKETS, "Unix sockets: Linux only")
class SelkiesProtocol(unittest.TestCase):
    """SelkiesClient against a small server answering as Selkies does."""

    def serve(self, status: int, payload: bytes) -> Path:
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 (the base class's name)
                self.send_response(status)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args: object) -> None:
                pass

        path = support.temporary_directory(self) / "selkies.sock"
        server = socketserver.UnixStreamServer(str(path), Handler)
        threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return path

    def test_answers(self) -> None:
        client = SelkiesClient(2.0)
        self.assertEqual(client.page_count(self.serve(200, b'{"sessions": [{}, {}]}'), "x"), 2)
        client.check_health(self.serve(200, b"ok"), "x")
        with self.assertRaisesRegex(SelkiesError, "answered HTTP 503"):
            client.check_health(self.serve(503, b""), "x")
        with self.assertRaisesRegex(SelkiesError, "failed"):
            client.check_health(support.temporary_directory(self) / "none.sock", "x")


if __name__ == "__main__":
    unittest.main()
