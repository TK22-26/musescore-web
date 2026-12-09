"""Instances: admission, start, monitoring, stop and re-adoption (design §6.1, §6.5, §6.6).

States:

    STARTING  accepted; waits for its turn, is launched, waits for Selkies to answer
    READY     Selkies answers; no page has connected yet
    ATTACHED  at least one page is connected
    DETACHED  no page is connected any more
    STOPPING  being stopped, for a reason
    ENDED     stopped and cleaned up; a tombstone remains for the API and the "ended" page

    STARTING -> READY -> ATTACHED <-> DETACHED
    STARTING, READY, ATTACHED, DETACHED -> STOPPING -> ENDED

READY without a page for MUSESCORE_ATTACH_TIMEOUT stops (never-attached; spares are exempt), DETACHED
for MUSESCORE_DETACHED_GRACE stops (idle), a launcher that exits stops (start-failed while STARTING,
crashed after).

Threads: a ticker calls tick() a few times a second. Only tick() launches instances, so starts are
serialised, and it makes every poll- and time-driven transition. HTTP request threads accept
instances, hand over spares and request stops. Every stop runs in a thread of its own, so stops run in
parallel and never hold up the ticker. All state is guarded by one condition variable, which is never
held across a Selkies request, a process wait or a profile write-back.
"""

from __future__ import annotations

import enum
import json
import os
import shutil
import threading
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Protocol

from . import log
from .cgroup import MIB, MemoryProbeError
from .clock import Clock, iso_utc, parse_iso_utc
from .config import Config, Duration
from .files import tail_lines, write_json_atomically
from .layout import RUNTIME_SUBDIRECTORIES, Layout, is_instance_id, new_instance_id
from .processes import CLOSE_GRACE_SECONDS, CloseOutcome, CloseResult, SpawnError, Sweep
from .profile import EndReport, Profile, ProfileError
from .selkies import SelkiesError
from .session_file import OpenScores, SessionFileError, read_open_scores, shared_scores

POLL_SECONDS = 5.0  # how often pages and open scores are read
END_RESERVE_SECONDS = 3.0  # of a container stop's budget, kept for the sweep and the end routine
TOMBSTONE_RETENTION_SECONDS = 7 * 24 * 3600  # how long an ended instance can still be described
LOG_TAIL_LINES = 50  # of an instance's log, kept with its tombstone
LOG_TAIL_BYTES = 1 << 16


class State(enum.StrEnum):
    STARTING = "STARTING"
    READY = "READY"
    ATTACHED = "ATTACHED"
    DETACHED = "DETACHED"
    STOPPING = "STOPPING"
    ENDED = "ENDED"


RUNNING = frozenset({State.READY, State.ATTACHED, State.DETACHED})


class Reason(enum.StrEnum):
    START_FAILED = "start-failed"
    CRASHED = "crashed"
    IDLE = "idle"
    USER_CLOSED = "user-closed"
    NEVER_ATTACHED = "never-attached"
    CONTAINER_STOPPING = "container-stopping"
    ADOPTION_FAILED = "adoption-failed"
    SERVER_RESTARTED = "server-restarted"


# what the "ended" page says, {detail} filled in where the reason has one
_DESCRIPTIONS = {
    Reason.START_FAILED: "MuseScore could not start: {detail}.",
    Reason.CRASHED: "This MuseScore stopped unexpectedly: {detail}.",
    Reason.IDLE: "It was closed because no browser tab had it open for {detail}.",
    Reason.USER_CLOSED: "It was closed from the list of running MuseScores.",
    Reason.NEVER_ATTACHED: "It was closed because no browser tab opened it within {detail} of its start.",
    Reason.CONTAINER_STOPPING: "It was closed because MuseScore Web was shutting down.",
    Reason.ADOPTION_FAILED: "It stopped working while MuseScore Web's session manager restarted: {detail}.",
    Reason.SERVER_RESTARTED: "MuseScore Web was restarted since this MuseScore was opened.",
}


class StopMode(enum.Enum):
    GRACEFUL = "graceful"  # close MuseScore, then SIGTERM the group, then SIGKILL it
    KILL = "kill"          # SIGKILL the group: nothing in it is worth a graceful stop
    EXITED = "exited"      # the launcher is gone: SIGKILL what is left of its group
    SWEEP = "sweep"        # no launcher to signal: only the leftover-process sweep


class Launcher(Protocol):
    pid: int
    start_time: int

    def exited(self) -> bool: ...
    def exit_description(self) -> str: ...
    def terminate_group(self) -> None: ...
    def kill_group(self) -> None: ...
    def wait(self, timeout: float) -> bool: ...
    def release(self) -> None: ...


class Processes(Protocol):
    def spawn(self, instance_id: str, instance_dir: Path) -> Launcher: ...
    def adopt(self, pid: int, start_time: int) -> Launcher | None: ...
    def close_gracefully(self, instance_id: str, timeout_seconds: int) -> CloseOutcome: ...
    def kill_stragglers(self, instance_id: str) -> Sweep: ...


class Selkies(Protocol):
    def check_health(self, socket_path: Path, instance_id: str) -> None: ...
    def page_count(self, socket_path: Path, instance_id: str) -> int: ...


class Memory(Protocol):
    def available_bytes(self) -> int | None: ...


# outcomes of a request for a new instance

@dataclass(frozen=True)
class Created:
    id: str


@dataclass(frozen=True)
class LimitReached:
    limit: int
    instances: list[dict[str, object]]


@dataclass(frozen=True)
class MemoryShort:
    available_mb: int
    required_mb: int


@dataclass(frozen=True)
class StartFailed:
    """The instance ended before it was ready: it failed, or was stopped meanwhile."""

    reason: Reason
    description: str
    detail: str  # the last lines of the instance's output


@dataclass(frozen=True)
class ShuttingDown:
    pass


Outcome = Created | LimitReached | MemoryShort | StartFailed | ShuttingDown


class StopAnswer(enum.Enum):
    STOPPING = "stopping"
    ENDED = "ended"
    UNKNOWN = "unknown"


@dataclass
class _Ticket:
    """A tab's request for an instance, answered once the instance is ready or has failed."""

    outcome: Outcome | None = None


@dataclass(eq=False)
class Instance:
    id: str
    spare: bool
    created_at: datetime
    state_since: float          # monotonic: when the state began, or a spare was handed over
    state_since_wall: datetime  # the same in wall-clock time, for the state record
    state: State = State.STARTING
    reason: Reason | None = None
    description: str | None = None
    launcher: Launcher | None = None
    start_deadline: float | None = None
    pending_stop: Reason | None = None  # a stop asked for while the launcher was being spawned
    ticket: _Ticket | None = None
    pages: int = 0
    last_attached_at: datetime | None = None
    open_scores: tuple[str, ...] = ()
    new_score_open: bool = False
    next_poll: float = 0.0
    problems: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Tombstone:
    id: str
    reason: Reason
    description: str
    ended_at: datetime
    log: tuple[str, ...]
    report: EndReport

    def view(self) -> dict[str, object]:
        return {
            "id": self.id,
            "state": State.ENDED.value,
            "reason": self.reason.value,
            "description": self.description,
            "ended_at": iso_utc(self.ended_at),
            "rescued": list(self.report.rescued),
            "unknown_entries": list(self.report.unknown_entries),
            "problems": list(self.report.problems),
            "kept_data_dir": self.report.kept_dir,
            "log": list(self.log),
        }


class StateRecordError(Exception):
    """An instance's state.json is missing or unusable."""


@dataclass(frozen=True)
class StateRecord:
    """What re-adoption needs to know about a running instance, in its runtime directory."""

    pid: int
    start_time: int
    state: State
    reason: Reason | None       # with description: set exactly when the state is STOPPING
    description: str | None
    spare: bool
    created_at: datetime
    state_since: datetime
    last_attached_at: datetime | None
    pages: int

    def document(self, instance_id: str) -> dict[str, object]:
        return {
            "version": 1, "id": instance_id, "pid": self.pid, "start_time": self.start_time,
            "state": self.state.value, "reason": None if self.reason is None else self.reason.value,
            "description": self.description, "spare": self.spare, "created_at": iso_utc(self.created_at),
            "state_since": iso_utc(self.state_since),
            "last_attached_at": None if self.last_attached_at is None else iso_utc(self.last_attached_at),
            "pages": self.pages,
        }

    @classmethod
    def load(cls, path: Path, instance_id: str) -> StateRecord:
        try:
            document = json.loads(path.read_bytes())
        except FileNotFoundError as error:
            raise StateRecordError("it has no state record") from error
        except (OSError, ValueError) as error:
            raise StateRecordError(f"its state record cannot be read ({error})") from error

        def value(name: str, kind: type) -> object:
            item = document[name]
            if type(item) is not kind:  # exact: a bool is no int here
                raise TypeError(f"{name} is {item!r}")
            return item

        def optional(name: str, kind: type) -> object | None:
            return None if document[name] is None else value(name, kind)

        try:
            if not isinstance(document, dict) or document.get("version") != 1 or document.get("id") != instance_id:
                raise ValueError("not a version 1 record of this instance")
            state = State(value("state", str))
            reason = optional("reason", str)
            description = optional("description", str)
            last_attached_at = optional("last_attached_at", str)
            if state is State.ENDED or (state is State.STOPPING) != (reason is not None) or (
                    (reason is None) != (description is None)):
                raise ValueError(f"state {state} with reason {reason!r} and description {description!r}")
            return cls(pid=value("pid", int), start_time=value("start_time", int), state=state,
                       reason=None if reason is None else Reason(reason), description=description,
                       spare=value("spare", bool), created_at=parse_iso_utc(value("created_at", str)),
                       state_since=parse_iso_utc(value("state_since", str)),
                       last_attached_at=None if last_attached_at is None else parse_iso_utc(last_attached_at),
                       pages=value("pages", int))
        except (KeyError, TypeError, ValueError) as error:
            raise StateRecordError(f"its state record is invalid ({error})") from error


class Manager:
    def __init__(self, *, config: Config, layout: Layout, clock: Clock, processes: Processes, selkies: Selkies,
                 memory: Memory, profile: Profile, term_grace: float, kill_wait: float) -> None:
        self._config = config
        self._layout = layout
        self._clock = clock
        self._processes = processes
        self._selkies = selkies
        self._memory = memory
        self._profile = profile
        self._term_grace = term_grace  # after SIGTERM, how long the launcher may take for its own stop
        self._kill_wait = kill_wait    # after SIGKILL, how long the group may take to vanish
        self._cond = threading.Condition()
        self._live: dict[str, Instance] = {}
        self._ended: dict[str, Tombstone] = {}
        self._queue: deque[Instance] = deque()
        self._launching: Instance | None = None  # the instance being started; at most one
        self._stoppers: dict[str, threading.Thread] = {}
        self._closing = False
        self._spares_held_back = False
        self.fatal = threading.Event()  # set when a thread failed unexpectedly; main then exits

    @property
    def limit(self) -> int:
        return self._config.max_instances

    # requests from the HTTP API

    def request_instance(self) -> Outcome:
        """An instance for a new tab: a ready spare at once, else one that is started for it."""
        with self._cond:
            if self._closing:
                return ShuttingDown()
            spare = self._find_spare(State.READY)
            if spare is not None:
                spare.spare = False
                self._restart_timer(spare)  # the attach timeout counts from the hand-over
                self._persist(spare)
                log.info(spare.id, "spare handed over to a new tab")
                self._ensure_spares()
                return Created(spare.id)
            instance = self._find_spare(State.STARTING)
            if instance is not None:
                instance.spare = False
                self._persist(instance)
                log.info(instance.id, "spare claimed by a new tab while it starts")
            elif len(self._live) >= self._config.max_instances:
                return LimitReached(self._config.max_instances, self._views())
            else:
                instance = self._accept(spare=False)
            ticket = instance.ticket = _Ticket()
            self._ensure_spares()
            self._cond.notify_all()
            while ticket.outcome is None:
                self._cond.wait()
            return ticket.outcome

    def request_stop(self, instance_id: str) -> StopAnswer:
        with self._cond:
            instance = self._live.get(instance_id)
            if instance is None:
                return StopAnswer.ENDED if instance_id in self._ended else StopAnswer.UNKNOWN
            if instance.state is State.STOPPING:
                return StopAnswer.STOPPING
            if instance.state is State.STARTING and self._launching is instance and instance.launcher is None:
                instance.pending_stop = Reason.USER_CLOSED  # its launcher is being spawned right now
                return StopAnswer.STOPPING
            self._begin_stop(instance, Reason.USER_CLOSED, self._stop_mode(instance))
            return StopAnswer.STOPPING

    def instances(self) -> list[dict[str, object]]:
        with self._cond:
            return self._views()

    def describe(self, instance_id: str) -> dict[str, object] | None:
        """The instance, live or ended; None if this manager has never known it."""
        with self._cond:
            instance = self._live.get(instance_id)
            if instance is not None:
                return self._view(instance, self._shared())
            tombstone = self._ended.get(instance_id)
            return None if tombstone is None else tombstone.view()

    def midi_feeder(self, instance_id: str) -> Path | None:
        """Where a page's MIDI goes while the instance runs; None when it does not run."""
        with self._cond:
            instance = self._live.get(instance_id)
            if instance is None or instance.state not in RUNNING:
                return None
            return self._layout.midi_feeder_socket(instance_id)

    # the ticker

    def run_ticker(self, stop: threading.Event, interval: float) -> None:
        def loop() -> None:
            while not stop.wait(interval):
                self.tick()

        self._guarded(loop)

    def tick(self) -> None:
        now = self._clock.monotonic()
        self._advance_start(now)
        with self._cond:
            running = [instance for instance in self._live.values() if instance.state in RUNNING]
        for instance in running:
            self._monitor(instance, now)
        with self._cond:
            self._ensure_spares()
            self._prune_tombstones()

    # start and shutdown of the manager

    def recover(self) -> None:
        """Re-adopt what a previous run of the manager left running, and end what it left behind.
        Runs before the manager serves anything."""
        self._profile.prune_log_archives()
        cleanups = []
        for name in sorted(os.listdir(self._layout.runtime_instances)):
            if is_instance_id(name):
                cleanup = self._adopt(name)
                if cleanup is not None:
                    cleanups.append(cleanup)
            else:
                log.warning(None, f"unexpected entry {self._layout.runtime_instances / name} left in place")
        for cleanup in cleanups:
            cleanup.join()
        for instance_id in self._profile.leftover_ids():
            if instance_id in self._live or instance_id in self._ended:
                continue
            log.info(instance_id, "its data was left by a previous container run; ending it")
            report = self._profile.end(instance_id)
            with self._cond:
                self._tombstone(instance_id, Reason.SERVER_RESTARTED, _DESCRIPTIONS[Reason.SERVER_RESTARTED], (),
                                report)
        with self._cond:
            self._ensure_spares()

    def shutdown(self, budget_seconds: float) -> list[str]:
        """Stop every instance in parallel within budget_seconds (container stop); return the ids still
        stopping then. The ticker must have been stopped first."""
        deadline = self._clock.monotonic() + budget_seconds
        with self._cond:
            self._closing = True
            for instance in list(self._live.values()):
                if instance.state is not State.STOPPING:
                    self._begin_stop(instance, Reason.CONTAINER_STOPPING, self._stop_mode(instance), deadline=deadline)
            stoppers = list(self._stoppers.values())
        for stopper in stoppers:
            stopper.join(max(0.0, deadline - self._clock.monotonic()))
        with self._cond:
            return sorted(self._live)

    # admission and start

    def _accept(self, *, spare: bool) -> Instance:
        now = self._clock.monotonic()
        instance = Instance(id=new_instance_id(), spare=spare, created_at=self._clock.now(), state_since=now,
                            state_since_wall=self._clock.now())
        self._live[instance.id] = instance
        self._queue.append(instance)
        log.info(instance.id, f"-> STARTING ({'spare' if spare else 'for a new tab'})")
        return instance

    def _find_spare(self, state: State) -> Instance | None:
        return next((instance for instance in self._live.values()
                     if instance.spare and instance.state is state and instance.pending_stop is None), None)

    def _ensure_spares(self) -> None:
        """Accept spares until there are enough, as far as the limits allow."""
        while not self._closing:
            spares = sum(1 for instance in self._live.values()
                         if instance.spare and instance.state in (State.STARTING, State.READY))
            if spares >= self._config.spare_instances or len(self._live) >= self._config.max_instances:
                return
            try:
                shortfall = self._memory_shortfall()
                hold = None if shortfall is None else (f"{shortfall.available_mb} MiB of memory available, "
                                                       f"{shortfall.required_mb} MiB required")
            except MemoryProbeError as error:
                hold = str(error)
            if hold is not None:
                if not self._spares_held_back:
                    log.info(None, f"spare instance not started: {hold}")
                    self._spares_held_back = True
                return
            self._spares_held_back = False
            self._accept(spare=True)
            self._cond.notify_all()

    def _memory_shortfall(self) -> MemoryShort | None:
        available = self._memory.available_bytes()
        required = self._config.instance_memory_mb * MIB
        if available is None or available >= required:
            return None
        return MemoryShort(available_mb=available // MIB, required_mb=self._config.instance_memory_mb)

    def _advance_start(self, now: float) -> None:
        with self._cond:
            if self._closing:
                return
            instance = self._launching
            if instance is None and self._queue:
                instance = self._launching = self._queue.popleft()
                launch = True
            else:
                launch = False
        if instance is None:
            return
        if launch:
            self._launch(instance, now)
        else:
            self._check_start(instance, now)

    def _launch(self, instance: Instance, now: float) -> None:
        # memory admission here rather than on acceptance: starts are serialised, so every earlier
        # instance has started by now and its memory is counted
        try:
            shortfall = self._memory_shortfall()
        except MemoryProbeError as error:
            self._fail_start(instance, f"the container's memory use cannot be read ({error})")
            return
        if shortfall is not None:
            with self._cond:
                self._launching = None
                del self._live[instance.id]
                log.info(instance.id, f"STARTING -> not started: {shortfall.available_mb} MiB of memory available, "
                                      f"{shortfall.required_mb} MiB required")
                if instance.ticket is not None:
                    instance.ticket.outcome = shortfall
                self._cond.notify_all()
            return
        try:
            directory = self._layout.runtime_dir(instance.id)
            directory.mkdir(mode=0o700)
            for name in RUNTIME_SUBDIRECTORIES:
                (directory / name).mkdir(mode=0o700)
            self._profile.seed(instance.id)
            launcher = self._processes.spawn(instance.id, directory)
        except (OSError, ProfileError, SpawnError) as error:
            self._fail_start(instance, f"it could not be launched ({error})")
            return
        with self._cond:
            instance.launcher = launcher
            instance.start_deadline = now + self._config.start_timeout.seconds
            self._persist(instance)
            log.info(instance.id, f"launcher started (pid {launcher.pid})")
            if instance.pending_stop is not None:
                self._launching = None
                self._begin_stop(instance, instance.pending_stop, StopMode.KILL)

    def _check_start(self, instance: Instance, now: float) -> None:
        launcher = instance.launcher
        assert launcher is not None and instance.start_deadline is not None  # set by _launch
        if launcher.exited():
            self._fail_start(instance, f"its launcher {launcher.exit_description()} before MuseScore was ready")
            return
        try:
            self._selkies.check_health(self._layout.selkies_socket(instance.id), instance.id)
        except SelkiesError as error:
            if now >= instance.start_deadline:
                self._fail_start(instance,
                                 f"it was not ready within {self._config.start_timeout} (last check: {error})")
            return
        with self._cond:
            if self._launching is not instance:
                return  # a stop took it over meanwhile
            self._launching = None
            self._transition(instance, State.READY, now)
            instance.next_poll = now
            self._persist(instance)
            if instance.ticket is not None:
                instance.ticket.outcome = Created(instance.id)
            self._cond.notify_all()

    def _fail_start(self, instance: Instance, detail: str) -> None:
        with self._cond:
            if self._launching is instance:
                self._launching = None
            if instance.state is State.STARTING:
                self._begin_stop(instance, Reason.START_FAILED, self._stop_mode(instance), detail)

    # monitoring

    def _monitor(self, instance: Instance, now: float) -> None:
        with self._cond:
            if instance.state not in RUNNING:
                return
            launcher = instance.launcher
            assert launcher is not None  # running instances have one
            due = now >= instance.next_poll or self._expiry(instance, now) is not None
        if launcher.exited():
            with self._cond:
                if instance.state in RUNNING:
                    self._begin_stop(instance, Reason.CRASHED, StopMode.EXITED,
                                     f"its launcher {launcher.exit_description()}")
            return
        if due:
            # fresh data before every decision: a page that came back just before a timeout counts
            pages = self._poll_pages(instance)
            scores = self._poll_scores(instance)
            with self._cond:
                if instance.state not in RUNNING:
                    return
                instance.next_poll = now + POLL_SECONDS
                self._apply_scores(instance, scores)
                self._apply_pages(instance, pages, now)
                self._persist(instance)
        with self._cond:
            expiry = self._expiry(instance, now) if instance.state in RUNNING else None
            if expiry is not None:
                reason, duration = expiry
                self._begin_stop(instance, reason, StopMode.GRACEFUL, duration)

    def _poll_pages(self, instance: Instance) -> int | SelkiesError:
        try:
            return self._selkies.page_count(self._layout.selkies_socket(instance.id), instance.id)
        except SelkiesError as error:
            return error

    def _poll_scores(self, instance: Instance) -> OpenScores | SessionFileError:
        try:
            return read_open_scores(self._layout.user_app_data(instance.id))
        except SessionFileError as error:
            return error

    def _apply_pages(self, instance: Instance, pages: int | SelkiesError, now: float) -> None:
        """Unreadable pages change nothing: the state stays what the last good reading made it."""
        if isinstance(pages, SelkiesError):
            self._problem(instance, "pages", f"its pages cannot be counted: {pages}")
            return
        self._clear_problem(instance, "pages", "its pages can be counted again")
        instance.pages = pages
        if pages > 0:
            instance.last_attached_at = self._clock.now()
            if instance.spare:
                instance.spare = False
                log.info(instance.id, "a page opened this spare directly; it is no longer a spare")
            if instance.state is not State.ATTACHED:
                self._transition(instance, State.ATTACHED, now, f"{pages} page{'s' if pages > 1 else ''}")
        elif instance.state is State.ATTACHED:
            self._transition(instance, State.DETACHED, now, "no page")

    def _apply_scores(self, instance: Instance, scores: OpenScores | SessionFileError) -> None:
        if isinstance(scores, SessionFileError):
            self._problem(instance, "scores", f"its session file {scores}")
            return
        self._clear_problem(instance, "scores", "its session file is readable again")
        instance.open_scores = scores.paths
        instance.new_score_open = scores.new_score

    def _expiry(self, instance: Instance, now: float) -> tuple[Reason, Duration] | None:
        elapsed = now - instance.state_since
        if instance.state is State.READY and not instance.spare and elapsed >= self._config.attach_timeout.seconds:
            return Reason.NEVER_ATTACHED, self._config.attach_timeout
        if instance.state is State.DETACHED and elapsed >= self._config.detached_grace.seconds:
            return Reason.IDLE, self._config.detached_grace
        return None

    # stopping

    def _stop_mode(self, instance: Instance) -> StopMode:
        if instance.state in RUNNING:
            return StopMode.GRACEFUL
        return StopMode.SWEEP if instance.launcher is None else StopMode.KILL

    def _begin_stop(self, instance: Instance, reason: Reason, mode: StopMode, detail: str | Duration = "", *,
                    deadline: float | None = None) -> None:
        """Move the instance to STOPPING and stop it in a thread of its own. Holds the lock."""
        if instance in self._queue:
            self._queue.remove(instance)
        if self._launching is instance:
            self._launching = None
        instance.reason = reason
        instance.description = _DESCRIPTIONS[reason].format(detail=detail)
        # "idle 30m" for a timeout, "start-failed: <why>" for a failure
        note = f"{reason} {detail}" if isinstance(detail, Duration) else f"{reason}: {detail}" if detail else reason
        self._transition(instance, State.STOPPING, self._clock.monotonic(), note)
        self._persist(instance)
        self._start_stopper(instance, mode, deadline)

    def _start_stopper(self, instance: Instance, mode: StopMode, deadline: float | None) -> None:
        def stop() -> None:
            self._halt(instance.id, instance.launcher, mode, deadline)
            lines, report = self._end(instance.id)
            with self._cond:
                self._live.pop(instance.id)
                self._stoppers.pop(instance.id)
                instance.state = State.ENDED
                assert instance.reason is not None and instance.description is not None  # set by _begin_stop
                log.info(instance.id, f"STOPPING -> ENDED ({instance.reason})")
                self._tombstone(instance.id, instance.reason, instance.description, lines, report)
                if instance.ticket is not None and instance.ticket.outcome is None:
                    instance.ticket.outcome = StartFailed(instance.reason, instance.description, "\n".join(lines))
                self._ensure_spares()
                self._cond.notify_all()

        thread = threading.Thread(target=self._guarded, args=(stop,), name=f"stop-{instance.id[:8]}", daemon=True)
        self._stoppers[instance.id] = thread
        thread.start()
        self._cond.notify_all()

    def _halt(self, instance_id: str, launcher: Launcher | None, mode: StopMode, deadline: float | None) -> None:
        """End every process of the instance."""
        if mode is StopMode.GRACEFUL:
            self._close_gracefully(instance_id, deadline)
        if launcher is not None and mode is not StopMode.SWEEP:
            if mode is StopMode.GRACEFUL:
                launcher.terminate_group()
                grace = self._within(self._term_grace, deadline, self._kill_wait + END_RESERVE_SECONDS)
                if not launcher.wait(grace):
                    log.warning(instance_id, f"its launcher was still running {grace:g}s after SIGTERM")
            launcher.kill_group()
            if not launcher.wait(self._kill_wait):
                log.error(instance_id,
                          f"its launcher (pid {launcher.pid}) is still there {self._kill_wait:g}s after SIGKILL")
        sweep = self._processes.kill_stragglers(instance_id)
        if sweep.killed:
            log.warning(instance_id, "killed leftover processes: " + ", ".join(map(str, sweep.killed)))
        if sweep.survivors:
            log.error(instance_id, "leftover processes survived SIGKILL: " + ", ".join(map(str, sweep.survivors)))
        if launcher is not None:
            launcher.release()

    def _close_gracefully(self, instance_id: str, deadline: float | None) -> None:
        timeout = self._config.stop_timeout.seconds
        if deadline is not None:
            # The close comes first: it is what saves the user's session and settings. The launcher's
            # SIGTERM grace takes what is left (_halt shortens it): once MuseScore has closed, the
            # session holds nothing of the user's, and SIGKILL ends whatever has not stopped by then.
            room = int(deadline - self._clock.monotonic() - self._kill_wait - END_RESERVE_SECONDS
                       - CLOSE_GRACE_SECONDS)
            if room < 1:
                log.warning(instance_id, "no time left in the container stop to close MuseScore gracefully")
                return
            if room < timeout:
                log.info(instance_id, f"closing MuseScore with {room}s instead of {timeout}s to fit the container stop")
                timeout = room
        outcome = self._processes.close_gracefully(instance_id, timeout)
        if outcome.result is CloseResult.CLOSED:
            log.info(instance_id, outcome.message)
        elif outcome.result is CloseResult.STILL_RUNNING:
            log.warning(instance_id, outcome.message)
        else:
            log.error(instance_id, f"closing MuseScore failed: {outcome.message}")

    def _within(self, seconds: float, deadline: float | None, reserve: float) -> float:
        """seconds, shortened to leave reserve seconds before deadline."""
        if deadline is None:
            return seconds
        return max(0.0, min(seconds, deadline - self._clock.monotonic() - reserve))

    def _end(self, instance_id: str) -> tuple[tuple[str, ...], EndReport]:
        """The end-of-instance routine, then removal of the runtime directory; return the last lines
        of the instance's log, read before, and the routine's report."""
        report = self._profile.end(instance_id)
        lines = self._log_tail(instance_id, report)
        try:
            shutil.rmtree(self._layout.runtime_dir(instance_id))
        except FileNotFoundError:
            pass
        except OSError as error:
            message = f"its runtime directory cannot be removed: {error}"
            log.error(instance_id, message)
            report.problems.append(message)
        return lines, report

    def _log_tail(self, instance_id: str, report: EndReport) -> tuple[str, ...]:
        """The last lines the instance's launcher printed, without the prefix it gives them."""
        prefix = f"{log.tag(instance_id)} "
        try:
            lines = tail_lines(self._layout.instance_log(instance_id), LOG_TAIL_LINES, LOG_TAIL_BYTES)
        except FileNotFoundError:
            return ()  # the launcher did not get as far as starting its log
        except OSError as error:
            message = f"its log cannot be read: {error}"
            log.error(instance_id, message)
            report.problems.append(message)
            return ()
        return tuple(line.removeprefix(prefix) for line in lines)

    # re-adoption

    def _adopt(self, instance_id: str) -> threading.Thread | None:
        """Re-adopt the instance whose runtime directory a previous manager run left; if it cannot
        be, end it in a thread that is returned."""
        try:
            record = StateRecord.load(self._layout.state_record(instance_id), instance_id)
        except StateRecordError as error:
            return self._abandon(instance_id, None, str(error))
        launcher = self._processes.adopt(record.pid, record.start_time)
        if launcher is None:
            return self._abandon(instance_id, None, f"its launcher (pid {record.pid}) is no longer running")
        try:
            self._selkies.check_health(self._layout.selkies_socket(instance_id), instance_id)
        except SelkiesError as error:
            return self._abandon(instance_id, launcher, f"it does not answer ({error})")
        now = self._clock.monotonic()
        # timers continue where they were: a manager restart neither extends nor cuts a grace period
        elapsed = max(0.0, (self._clock.now() - record.state_since).total_seconds())
        interrupted_start = record.state is State.STARTING  # its tab's request died with the manager
        instance = Instance(id=instance_id, spare=record.spare, created_at=record.created_at,
                            state_since=now if interrupted_start else now - elapsed,
                            state_since_wall=self._clock.now() if interrupted_start else record.state_since,
                            state=State.READY if interrupted_start else record.state, reason=record.reason,
                            launcher=launcher, pages=record.pages, last_attached_at=record.last_attached_at,
                            next_poll=now)
        with self._cond:
            self._live[instance_id] = instance
            log.info(instance_id, f"re-adopted ({instance.state}{', spare' if instance.spare else ''})")
            if instance.state is State.STOPPING:
                instance.description = record.description  # the stop the previous run began, done again
                self._start_stopper(instance, StopMode.GRACEFUL, None)
            else:
                self._persist(instance)
        return None

    def _abandon(self, instance_id: str, launcher: Launcher | None, detail: str) -> threading.Thread:
        log.warning(instance_id, f"not re-adopted: {detail}; ending it")

        def cleanup() -> None:
            self._halt(instance_id, launcher, StopMode.SWEEP if launcher is None else StopMode.KILL, None)
            lines, report = self._end(instance_id)
            with self._cond:
                self._tombstone(instance_id, Reason.ADOPTION_FAILED,
                                _DESCRIPTIONS[Reason.ADOPTION_FAILED].format(detail=detail), lines, report)

        thread = threading.Thread(target=self._guarded, args=(cleanup,), name=f"end-{instance_id[:8]}", daemon=True)
        thread.start()
        return thread

    # helpers; those that change state hold the lock

    def _transition(self, instance: Instance, state: State, now: float, note: str = "") -> None:
        previous = instance.state
        instance.state = state
        self._restart_timer(instance, now)
        log.info(instance.id, f"{previous} -> {state}" + (f" ({note})" if note else ""))

    def _restart_timer(self, instance: Instance, now: float | None = None) -> None:
        instance.state_since = self._clock.monotonic() if now is None else now
        instance.state_since_wall = self._clock.now()

    def _persist(self, instance: Instance) -> None:
        """Write the instance's state record, the input of re-adoption after a manager restart."""
        if instance.launcher is None:
            return  # nothing runs yet that could be re-adopted
        record = StateRecord(pid=instance.launcher.pid, start_time=instance.launcher.start_time,
                             state=instance.state, reason=instance.reason, description=instance.description,
                             spare=instance.spare, created_at=instance.created_at,
                             state_since=instance.state_since_wall, last_attached_at=instance.last_attached_at,
                             pages=instance.pages)
        try:
            write_json_atomically(self._layout.state_record(instance.id), record.document(instance.id))
        except OSError as error:
            self._problem(instance, "state-record", f"its state record cannot be written, so it would not survive "
                                                    f"a manager restart: {error}")
        else:
            self._clear_problem(instance, "state-record", "its state record can be written again")

    def _problem(self, instance: Instance, key: str, message: str) -> None:
        if instance.problems.get(key) != message:
            log.error(instance.id, message)
            instance.problems[key] = message

    def _clear_problem(self, instance: Instance, key: str, message: str) -> None:
        if instance.problems.pop(key, None) is not None:
            log.info(instance.id, message)

    def _prune_tombstones(self) -> None:
        """Forget instances that ended long ago; a tab still showing one is long gone by then."""
        cutoff = self._clock.now().timestamp() - TOMBSTONE_RETENTION_SECONDS
        for instance_id in [key for key, tombstone in self._ended.items() if tombstone.ended_at.timestamp() < cutoff]:
            del self._ended[instance_id]

    def _tombstone(self, instance_id: str, reason: Reason, description: str, lines: tuple[str, ...],
                   report: EndReport) -> None:
        self._ended[instance_id] = Tombstone(id=instance_id, reason=reason, description=description,
                                             ended_at=self._clock.now(), log=lines, report=report)

    def _shared(self) -> dict[str, list[str]]:
        return shared_scores({instance.id: instance.open_scores for instance in self._live.values()})

    def _views(self) -> list[dict[str, object]]:
        shared = self._shared()
        return [self._view(instance, shared) for instance in self._live.values()]

    @staticmethod
    def _view(instance: Instance, shared: Mapping[str, list[str]]) -> dict[str, object]:
        return {
            "id": instance.id,
            "state": instance.state.value,
            "reason": None if instance.reason is None else instance.reason.value,
            "created_at": iso_utc(instance.created_at),
            "last_attached_at": None if instance.last_attached_at is None else iso_utc(instance.last_attached_at),
            "pages": instance.pages,
            "spare": instance.spare,
            "open_scores": list(instance.open_scores),
            "shared_scores": shared.get(instance.id, []),
            "new_score_open": instance.new_score_open,
            "problems": [instance.problems[key] for key in sorted(instance.problems)],
        }

    def _guarded(self, work: Callable[[], None]) -> None:
        """Run a thread's work; an unexpected exception is a bug: log it and make main exit, so that
        s6 restarts the manager, which re-adopts the instances."""
        try:
            work()
        except BaseException:
            log.exception(None, "internal error; the session manager exits and is restarted")
            self.fatal.set()
