"""Test doubles and builders shared by the session manager's tests (no tests of its own)."""

from __future__ import annotations

import json
import logging
import os
import socketserver
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "root/usr/local/lib/musescore-web"))

from sessiond.clock import iso_utc  # noqa: E402
from sessiond.config import Config, parse_duration  # noqa: E402
from sessiond.instances import Manager  # noqa: E402
from sessiond.layout import Layout  # noqa: E402
from sessiond.log import LOGGER  # noqa: E402
from sessiond.processes import CloseOutcome, CloseResult, SpawnError, Sweep  # noqa: E402
from sessiond.profile import Profile  # noqa: E402
from sessiond.selkies import SelkiesError  # noqa: E402

LINUX = sys.platform.startswith("linux")
UNIX_SOCKETS = hasattr(socketserver, "UnixStreamServer")
START = datetime(2026, 12, 8, 12, 0, 0, tzinfo=timezone.utc)

# the manager's log goes to the tests' handlers only
LOGGER.propagate = False
LOGGER.setLevel(logging.INFO)


class LogCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.lines: list[str] = []
        self._lock_lines = threading.Lock()

    def emit(self, record: logging.LogRecord) -> None:
        with self._lock_lines:
            self.lines.append(record.getMessage())

    def matching(self, text: str) -> list[str]:
        with self._lock_lines:
            return [line for line in self.lines if text in line]


def capture_log(test: unittest.TestCase) -> LogCapture:
    capture = LogCapture()
    LOGGER.addHandler(capture)
    test.addCleanup(LOGGER.removeHandler, capture)
    return capture


def temporary_directory(test: unittest.TestCase) -> Path:
    directory = tempfile.TemporaryDirectory(prefix="msw-test-")
    test.addCleanup(directory.cleanup)
    return Path(directory.name)


def wait_until(predicate: Callable[[], object], what: str, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out after {timeout:g}s waiting for {what}")
        time.sleep(0.005)


class FakeClock:
    """Wall-clock and monotonic time that move only when a test says so."""

    def __init__(self, start: datetime = START) -> None:
        self._lock = threading.Lock()
        self._wall = start
        self._monotonic = 10_000.0

    def now(self) -> datetime:
        with self._lock:
            return self._wall

    def monotonic(self) -> float:
        with self._lock:
            return self._monotonic

    def advance(self, seconds: float) -> None:
        with self._lock:
            self._wall += timedelta(seconds=seconds)
            self._monotonic += seconds


class FakeLauncher:
    """A launcher that ends when sent one of `ends_on`, recording what it was sent in `events`."""

    def __init__(self, instance_id: str, pid: int, start_time: int, events: list[tuple]) -> None:
        self.id = instance_id
        self.pid = pid
        self.start_time = start_time
        self.alive = True
        self.ends_on = {"TERM", "KILL"}
        self.events = events

    def exited(self) -> bool:
        return not self.alive

    def exit_description(self) -> str:
        return "is still running" if self.alive else "exited with status 1"

    def terminate_group(self) -> None:
        self._signal("TERM")

    def kill_group(self) -> None:
        self._signal("KILL")

    def _signal(self, name: str) -> None:
        self.events.append((name, self.id))
        if name in self.ends_on:
            self.alive = False

    def wait(self, timeout: float) -> bool:
        return not self.alive

    def release(self) -> None:
        self.events.append(("release", self.id))


class FakeProcesses:
    def __init__(self) -> None:
        self.events: list[tuple] = []
        self.launchers: dict[str, FakeLauncher] = {}
        self.adoptable: dict[tuple[int, int], FakeLauncher] = {}
        self.spawn_error: SpawnError | None = None
        self.close_outcome = CloseOutcome(CloseResult.CLOSED, "MuseScore closed")
        # when set, the step waits for the event
        self.spawn_gate: threading.Event | None = None
        self.close_gate: threading.Event | None = None
        self.sweep_gate: threading.Event | None = None
        self.stragglers: dict[str, Sweep] = {}
        self._next_pid = 4000

    def spawn(self, instance_id: str, instance_dir: Path) -> FakeLauncher:
        self.events.append(("spawn", instance_id, instance_dir))
        if self.spawn_gate is not None:
            self.spawn_gate.wait()
        if self.spawn_error is not None:
            raise self.spawn_error
        self._next_pid += 1
        launcher = FakeLauncher(instance_id, self._next_pid, 777, self.events)
        self.launchers[instance_id] = launcher
        return launcher

    def adopt(self, pid: int, start_time: int) -> FakeLauncher | None:
        return self.adoptable.get((pid, start_time))

    def close_gracefully(self, instance_id: str, timeout_seconds: int) -> CloseOutcome:
        self.events.append(("close", instance_id, timeout_seconds))
        if self.close_gate is not None:
            self.close_gate.wait()
        return self.close_outcome

    def kill_stragglers(self, instance_id: str) -> Sweep:
        self.events.append(("sweep", instance_id))
        if self.sweep_gate is not None:
            self.sweep_gate.wait()
        return self.stragglers.get(instance_id, Sweep([], []))

    def of(self, instance_id: str) -> list[tuple]:
        """The events of one instance, without the instance."""
        return [(event[0], *event[2:]) for event in self.events if event[1] == instance_id]


class FakeSelkies:
    """Every instance answers its health check unless it is `down`; pages default to 0."""

    def __init__(self) -> None:
        self.down: set[str] = set()
        self.pages: dict[str, int | SelkiesError] = {}

    def check_health(self, socket_path: Path, instance_id: str) -> None:
        if instance_id in self.down:
            raise SelkiesError("connection refused")

    def page_count(self, socket_path: Path, instance_id: str) -> int:
        value = self.pages.get(instance_id, 0)
        if isinstance(value, SelkiesError):
            raise value
        return value


class FakeMemory:
    def __init__(self, available: int | None = None) -> None:
        self.available = available
        self.error: Exception | None = None

    def available_bytes(self) -> int | None:
        if self.error is not None:
            raise self.error
        return self.available


def make_config(rescue_dir: Path, **overrides: object) -> Config:
    values: dict[str, object] = {
        "max_instances": 4,
        "instance_memory_mb": 1024,
        "detached_grace": parse_duration("30m"),
        "attach_timeout": parse_duration("2m"),
        "start_timeout": parse_duration("60s"),
        "stop_timeout": parse_duration("15s"),
        "spare_instances": 0,
        "rescue_dir": rescue_dir,
        "allowed_origins": (),
    }
    values.update(overrides)
    return Config(**values)


def make_layout(root: Path) -> Layout:
    """A layout under root with the directories the container's setup and main() provide."""
    layout = Layout(run_root=root / "run", home=root / "config")
    for directory in (layout.runtime_instances, layout.state_instances, layout.log_archives, layout.profile_dir):
        directory.mkdir(parents=True, exist_ok=True)
    return layout


class ManagerWorld:
    """A Manager on fakes and a temporary file system, with helpers to drive it."""

    def __init__(self, test: unittest.TestCase, **config: object) -> None:
        self.root = temporary_directory(test)
        self.layout = make_layout(self.root)
        self.rescue_dir = self.root / "scores" / "Recovered"
        self.config = make_config(self.rescue_dir, **config)
        self.clock = FakeClock()
        self.processes = FakeProcesses()
        self.selkies = FakeSelkies()
        self.memory = FakeMemory()
        self.log = capture_log(test)
        self.manager = self.build()
        test.addCleanup(self.release_gates)

    def build(self) -> Manager:
        """A manager on this world's file system, clock and fakes (a restarted manager, if called again)."""
        return Manager(config=self.config, layout=self.layout, clock=self.clock, processes=self.processes,
                       selkies=self.selkies, memory=self.memory,
                       profile=Profile(self.layout, self.clock, self.config.rescue_dir, "4.7.8"),
                       term_grace=20.0, kill_wait=5.0)

    def release_gates(self) -> None:
        """Let every held step go on, and wait for the stops it held: they write to the temporary
        directory, which is removed next."""
        for gate in (self.processes.spawn_gate, self.processes.close_gate, self.processes.sweep_gate):
            if gate is not None:
                gate.set()
        wait_until(lambda: all(view["state"] != "STOPPING" for view in self.manager.instances()),
                   "the stops under way to finish")

    def request(self) -> tuple[threading.Thread, dict[str, object]]:
        """POST /msw/api/instances in a thread of its own, as a request handler does."""
        result: dict[str, object] = {}
        thread = threading.Thread(target=lambda: result.setdefault("outcome", self.manager.request_instance()),
                                  daemon=True)
        thread.start()
        return thread, result

    def outcome(self, thread: threading.Thread, result: dict[str, object]) -> object:
        thread.join(10)
        if thread.is_alive():
            raise AssertionError("the request is still waiting")
        return result["outcome"]

    def state(self, instance_id: str) -> str | None:
        view = self.manager.describe(instance_id)
        return None if view is None else view["state"]

    def ids(self, state: str | None = None) -> list[str]:
        return [view["id"] for view in self.manager.instances() if state is None or view["state"] == state]

    def start(self) -> str:
        """A new instance for a tab, ticked until it is ready."""
        known = set(self.ids())
        thread, result = self.request()
        wait_until(lambda: "outcome" in result or set(self.ids()) - known, "the request to be accepted")
        for _ in range(4):
            if "outcome" in result:
                break
            self.manager.tick()
            time.sleep(0.01)
        outcome = self.outcome(thread, result)
        return outcome.id  # type: ignore[attr-defined]

    def ready_spare(self) -> str:
        """Tick until a spare instance is READY; its id."""
        for _ in range(6):
            spares = [view["id"] for view in self.manager.instances() if view["spare"] and view["state"] == "READY"]
            if spares:
                return spares[0]
            self.manager.tick()
        raise AssertionError(f"no spare became ready: {self.manager.instances()}")

    def poll(self, seconds: float = 5.0) -> None:
        """Let time pass and tick once."""
        self.clock.advance(seconds)
        self.manager.tick()

    def wait_ended(self, instance_id: str) -> dict[str, object]:
        wait_until(lambda: self.state(instance_id) == "ENDED", f"instance {instance_id[:8]} to end")
        return self.manager.describe(instance_id)  # type: ignore[return-value]

    def write_session(self, instance_id: str, paths: list[str]) -> None:
        session = self.layout.user_app_data(instance_id) / "session"
        session.mkdir(parents=True, exist_ok=True)
        (session / "session.json").write_text(json.dumps(paths))

    def write_instance_log(self, instance_id: str, lines: list[str]) -> None:
        prefix = f"[msw {instance_id[:8]}] "
        self.layout.instance_log(instance_id).write_text("".join(prefix + line + "\n" for line in lines))

    def write_state_record(self, instance_id: str, **fields: object) -> None:
        """A runtime directory with a state record, as a previous manager run would have left it."""
        record: dict[str, object] = {
            "version": 1, "id": instance_id, "pid": 4321, "start_time": 99, "state": "ATTACHED", "reason": None,
            "description": None, "spare": False, "created_at": iso_utc(self.clock.now()),
            "state_since": iso_utc(self.clock.now()), "last_attached_at": iso_utc(self.clock.now()), "pages": 1,
        }
        record.update(fields)
        directory = self.layout.runtime_dir(instance_id)
        for name in ("xdg", "tmp", "print"):
            (directory / name).mkdir(parents=True, exist_ok=True)
        self.layout.state_record(instance_id).write_text(json.dumps(record))
        self.layout.user_app_data(instance_id).mkdir(parents=True, exist_ok=True)
        (self.layout.state_dir(instance_id) / "seed.json").write_text(
            json.dumps({"version": 1, "files": {}, "written_back": []}))


def can_symlink() -> bool:
    """Whether this user may create symbolic links (on Windows that takes a privilege)."""
    with tempfile.TemporaryDirectory(prefix="msw-test-") as directory:
        try:
            os.symlink("target", Path(directory) / "link")
        except (OSError, NotImplementedError):
            return False
    return True
