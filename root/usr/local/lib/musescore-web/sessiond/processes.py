"""Instance processes: the launcher, the graceful close, signals and leftovers.

Every instance is started as /usr/local/bin/musescore-web-instance <id> in a new session, so its
process group is the launcher's pid. Its environment is the manager's plus MSW_INSTANCE_ID and
MSW_INSTANCE_DIR; every process of the instance inherits MSW_INSTANCE_ID, which is how leftover
processes outside the group are found after a stop.

The launcher's output goes straight to the manager's own stderr, the container log, which s6 holds
open across manager restarts; a pipe to the manager would break, and take the instance's logging
with it, when the manager restarts. The launcher prefixes every line with "[msw <id8>] " and keeps a
copy in <instance dir>/instance.log, where the manager reads why a start failed.

Signals go to the launcher's group only while the pid is known to still be the launcher's: a spawned
launcher is not reaped until the manager is done signalling it, and an adopted launcher (one a previous
manager run started) is checked against its start time right before. Once an adopted launcher is gone,
whatever is left of its group is found through MSW_INSTANCE_ID instead.
"""

from __future__ import annotations

import enum
import os
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from . import log
from .procfs import ProcFS

INSTANCE_ID_VARIABLE = "MSW_INSTANCE_ID"
INSTANCE_DIR_VARIABLE = "MSW_INSTANCE_DIR"
CLOSE_GRACE_SECONDS = 2.0  # the close command is given its timeout plus this before it counts as hung
CONTAINER_LOG_FD = 2  # the manager's stderr, which s6 connects to the container log

_WAIT_STEP_SECONDS = 0.05
_REAP_SECONDS = 5.0
_SWEEP_ROUNDS = 20
_SWEEP_PAUSE_SECONDS = 0.1
_CLOSE_OUTPUT_BYTES = 1 << 16


class SpawnError(Exception):
    """The launcher could not be started."""


class CloseResult(enum.Enum):
    CLOSED = "closed"                # MuseScore exited
    STILL_RUNNING = "still running"  # MuseScore was still running at the timeout
    FAILED = "failed"                # the close command failed


@dataclass(frozen=True)
class CloseOutcome:
    result: CloseResult
    message: str


@dataclass(frozen=True)
class Sweep:
    killed: list[int]
    survivors: list[int]


def _signal_name(number: int) -> str:
    try:
        return signal.Signals(number).name
    except ValueError:
        return f"signal {number}"


def describe_exit(returncode: int) -> str:
    """A Popen returncode in words: "exited with status 1", "was killed by SIGKILL"."""
    if returncode < 0:
        return f"was killed by {_signal_name(-returncode)}"
    return f"exited with status {returncode}"


def _reap(process: subprocess.Popen[bytes], what: str) -> None:
    try:
        process.wait(_REAP_SECONDS)
    except subprocess.TimeoutExpired:
        log.error(None, f"{what} (pid {process.pid}) is still running {_REAP_SECONDS:g}s after SIGKILL; "
                        "it is left behind")


class _Launcher:
    """An instance's launcher process and its process group."""

    pid: int
    start_time: int  # field 22 of /proc/<pid>/stat: with the pid, the process's identity

    def exited(self) -> bool:
        raise NotImplementedError

    def exit_description(self) -> str:
        raise NotImplementedError

    def _signal_group(self, number: int) -> None:
        raise NotImplementedError

    def terminate_group(self) -> None:
        self._signal_group(signal.SIGTERM)

    def kill_group(self) -> None:
        self._signal_group(signal.SIGKILL)

    def wait(self, timeout: float) -> bool:
        """Whether the launcher has exited within timeout seconds."""
        deadline = time.monotonic() + timeout
        while not self.exited():
            if time.monotonic() >= deadline:
                return False
            time.sleep(_WAIT_STEP_SECONDS)
        return True

    def release(self) -> None:
        """Done with the launcher: reap it if it is this manager's child."""


class SpawnedLauncher(_Launcher):
    """A launcher this manager started: its child, so its exit is seen without reaping it."""

    def __init__(self, process: subprocess.Popen[bytes], start_time: int) -> None:
        self.pid = process.pid
        self.start_time = start_time
        self._process = process
        self._lock = threading.Lock()
        self._exit: str | None = None

    def _exit_locked(self) -> str | None:
        if self._exit is None:
            if self._process.returncode is not None:
                self._exit = describe_exit(self._process.returncode)
            else:
                # WNOWAIT: look without reaping, so that the pid (and with it the group id) stays this
                # launcher's until the stop is done signalling it
                status = os.waitid(os.P_PID, self.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                if status is not None:
                    self._exit = (f"exited with status {status.si_status}" if status.si_code == os.CLD_EXITED
                                  else f"was killed by {_signal_name(status.si_status)}")
        return self._exit

    def exited(self) -> bool:
        with self._lock:
            return self._exit_locked() is not None

    def exit_description(self) -> str:
        with self._lock:
            return self._exit_locked() or "is still running"

    def _signal_group(self, number: int) -> None:
        with self._lock:
            if self._process.returncode is not None:
                return  # reaped: the pid may be someone else's now
            try:
                os.killpg(self.pid, number)
            except ProcessLookupError:
                pass

    def release(self) -> None:
        with self._lock:
            _reap(self._process, "the launcher")


class AdoptedLauncher(_Launcher):
    """A launcher a previous run of the manager started, re-adopted by pid and start time. It is not
    this manager's child: init reaps it."""

    def __init__(self, pid: int, start_time: int, procfs: ProcFS) -> None:
        self.pid = pid
        self.start_time = start_time
        self._procfs = procfs

    def exited(self) -> bool:
        return not self._procfs.is_running(self.pid, self.start_time)

    def exit_description(self) -> str:
        return "is gone" if self.exited() else "is still running"

    def _signal_group(self, number: int) -> None:
        if self._procfs.is_running(self.pid, self.start_time):
            try:
                os.killpg(self.pid, number)
            except ProcessLookupError:
                pass


class ProcessControl:
    def __init__(self, *, launcher: Path, close_command: Path, environment: Mapping[str, str],
                 procfs: ProcFS) -> None:
        self._launcher = launcher
        self._close_command = close_command
        self._environment = dict(environment)
        self._procfs = procfs

    def spawn(self, instance_id: str, instance_dir: Path) -> SpawnedLauncher:
        """Start the instance's launcher, its output going to the container log."""
        environment = {**self._environment, INSTANCE_ID_VARIABLE: instance_id, INSTANCE_DIR_VARIABLE: str(instance_dir)}
        try:
            process = subprocess.Popen([str(self._launcher), instance_id], stdin=subprocess.DEVNULL,
                                       stdout=CONTAINER_LOG_FD, stderr=CONTAINER_LOG_FD, env=environment,
                                       start_new_session=True)
        except OSError as error:
            raise SpawnError(f"cannot run {self._launcher}: {error}") from error
        try:
            stat = self._procfs.stat(process.pid)  # an unreaped child always has one
            if stat is None:
                raise ValueError("there is none")
        except (OSError, ValueError) as error:
            try:
                os.killpg(process.pid, signal.SIGKILL)  # unreaped, so the pid is still the launcher's
            except ProcessLookupError:
                pass
            _reap(process, "the launcher")
            raise SpawnError(f"cannot read the /proc entry of launcher pid {process.pid}: {error}") from error
        return SpawnedLauncher(process, stat.start_time)

    def adopt(self, pid: int, start_time: int) -> AdoptedLauncher | None:
        """The launcher recorded as pid and start time, if that very process still runs."""
        if not self._procfs.is_running(pid, start_time):
            return None
        return AdoptedLauncher(pid, start_time, self._procfs)

    def close_gracefully(self, instance_id: str, timeout_seconds: int) -> CloseOutcome:
        """Ask MuseScore on the instance's display to close, and wait for it (the close command's job)."""
        command = [str(self._close_command), instance_id, str(timeout_seconds)]
        bound = timeout_seconds + CLOSE_GRACE_SECONDS
        # output into a file, not a pipe: waiting for a pipe's end could hang on a stray grandchild
        with tempfile.TemporaryFile() as output:
            try:
                process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                                           env=self._environment, start_new_session=True)
            except OSError as error:
                return CloseOutcome(CloseResult.FAILED, f"cannot run {command[0]}: {error}")
            try:
                process.wait(bound)
                hung = False
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
                hung = True
            output.seek(0)
            for line in output.read(_CLOSE_OUTPUT_BYTES).decode("utf-8", "replace").splitlines():
                log.info(instance_id, f"close: {line}")
        if hung:
            return CloseOutcome(CloseResult.FAILED, f"{command[0]} did not finish within {bound:g}s and was killed")
        if process.returncode == 0:
            return CloseOutcome(CloseResult.CLOSED, "MuseScore closed")
        if process.returncode == 1:
            return CloseOutcome(CloseResult.STILL_RUNNING, f"MuseScore was still running after {timeout_seconds}s")
        return CloseOutcome(CloseResult.FAILED, f"{command[0]} {describe_exit(process.returncode)}")

    def kill_stragglers(self, instance_id: str) -> Sweep:
        """SIGKILL every process of this user that still carries the instance's MSW_INSTANCE_ID."""
        entry = f"{INSTANCE_ID_VARIABLE}={instance_id}".encode()
        uid = os.getuid()
        killed: list[int] = []
        for _ in range(_SWEEP_ROUNDS):
            found = self._procfs.pids_with_environ_entry(entry, uid)
            if not found:
                return Sweep(killed, [])
            for pid in found:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    continue
                if pid not in killed:
                    killed.append(pid)
            time.sleep(_SWEEP_PAUSE_SECONDS)  # a killed process's environment reads empty once it is a zombie
        return Sweep(killed, self._procfs.pids_with_environ_entry(entry, uid))
