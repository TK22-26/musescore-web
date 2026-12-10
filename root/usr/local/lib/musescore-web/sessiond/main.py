"""musescore-web-sessiond: runs as user abc under s6, with the container's environment.

Exit status:
    0  stopped by SIGTERM or SIGINT, after stopping every instance (container stop)
    1  internal error: the instances keep running, and the next start re-adopts them
    2  the configuration or the container's setup does not allow it to start
"""

from __future__ import annotations

import os
import signal
import threading
import time
from pathlib import Path

from . import log
from .cgroup import CgroupMemory, MemoryProbeError
from .clock import SystemClock
from .config import RESCUE_DIR, Config, ConfigError, load_config
from .http_api import Api, AssetError, Assets
from .http_server import UnixHTTPServer
from .instances import Manager
from .layout import Layout
from .processes import ProcessControl
from .procfs import ProcFS
from .profile import Profile, ProfileError, read_musescore_version
from .selkies import SelkiesClient

RUN_ROOT = Path("/run/musescore-web")
HOME = Path("/config")
LAUNCHER = Path("/usr/local/bin/musescore-web-instance")
CLOSE_COMMAND = Path("/usr/local/bin/musescore-web-instance-close")
PROC_ROOT = Path("/proc")
CGROUP_ROOT = Path("/sys/fs/cgroup")
ASSETS_ROOT = Path(__file__).parent
# written by the image build: the version of the MuseScore it installs
MUSESCORE_VERSION_FILE = Path("/usr/share/musescore-web/musescore-version")

TICK_SECONDS = 0.5
SELKIES_TIMEOUT_SECONDS = 2.0
# after SIGTERM to an instance's group, before SIGKILL: covers the Selkies session's own bounded stop
# (10 s for the Selkies server, then 5 s for the session's processes; crates/selkies/src/commands/
# session.rs, Session::stop, tag 2.3.0). In a container stop it gets what the close leaves.
TERM_GRACE_SECONDS = 20.0
KILL_WAIT_SECONDS = 5.0    # after SIGKILL, for the group to vanish
# a container stop: every instance is stopped within this, inside s6's 40 s for the service
# (svc-musescore-sessions/timeout-down) and Compose's 45 s (stop_grace_period)
SHUTDOWN_BUDGET_SECONDS = 35.0
SERVE_POLL_SECONDS = 0.5

EXIT_STOPPED = 0
EXIT_INTERNAL_ERROR = 1
EXIT_STARTUP_ERROR = 2


class StartupError(Exception):
    """The container's setup does not let the manager start."""


def main() -> int:
    log.configure()
    stop = threading.Event()
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: stop.set())
    try:
        config = load_config(os.environ)
    except ConfigError as error:
        for problem in error.problems:
            log.error(None, f"configuration: {problem}")
        log.error(None, "not started: the configuration is not valid")
        return EXIT_STARTUP_ERROR
    layout = Layout(run_root=RUN_ROOT, home=HOME)
    memory = CgroupMemory(CGROUP_ROOT)
    try:
        prepare_directories(layout, config)
        report_memory_limit(memory)
        assets = Assets.load(ASSETS_ROOT)
        musescore_version = read_musescore_version(MUSESCORE_VERSION_FILE)
    except (StartupError, MemoryProbeError, AssetError, ProfileError) as error:
        log.error(None, f"not started: {error}")
        return EXIT_STARTUP_ERROR

    clock = SystemClock()
    procfs = ProcFS(PROC_ROOT)
    manager = Manager(config=config, layout=layout, clock=clock,
                      processes=ProcessControl(launcher=LAUNCHER, close_command=CLOSE_COMMAND,
                                               environment=os.environ, procfs=procfs),
                      selkies=SelkiesClient(SELKIES_TIMEOUT_SECONDS), memory=memory,
                      profile=Profile(layout, clock, config.rescue_dir, musescore_version),
                      term_grace=TERM_GRACE_SECONDS, kill_wait=KILL_WAIT_SECONDS)
    try:
        manager.recover()
        server = UnixHTTPServer(layout.manager_socket, Api(manager, assets, config.allowed_origins))
    except OSError as error:
        log.error(None, f"not started: {error}")
        return EXIT_STARTUP_ERROR

    ticker_stop = threading.Event()
    ticker = threading.Thread(target=manager.run_ticker, args=(ticker_stop, TICK_SECONDS), name="ticker",
                              daemon=True)
    ticker.start()
    threading.Thread(target=server.serve_forever, args=(SERVE_POLL_SECONDS,), name="http", daemon=True).start()
    log.info(None, f"listening on {layout.manager_socket}; at most {config.max_instances} instances, "
                   f"{config.spare_instances} spare")

    # signal handlers run in this thread, between waits
    while not stop.wait(SERVE_POLL_SECONDS):
        if manager.fatal.is_set():
            log.error(None, "exiting after an internal error; the instances keep running and are re-adopted "
                            "when the session manager starts again")
            return EXIT_INTERNAL_ERROR

    began = time.monotonic()
    log.info(None, "stopping: every instance is closed")
    ticker_stop.set()
    ticker.join()
    remaining = manager.shutdown(SHUTDOWN_BUDGET_SECONDS - (time.monotonic() - began))
    if remaining:
        log.error(None, f"stopped with instances still stopping after {SHUTDOWN_BUDGET_SECONDS:g}s: "
                        + ", ".join(remaining))
    server.shutdown()
    server.server_close()
    try:
        layout.manager_socket.unlink()
    except OSError as error:
        log.warning(None, f"cannot remove {layout.manager_socket}: {error}")
    log.info(None, "stopped")
    return EXIT_STOPPED


def prepare_directories(layout: Layout, config: Config) -> None:
    """Create the manager's directories where missing (the runtime root itself comes with the
    container's setup), and check that the rescue directory can be written to."""
    if not layout.run_root.is_dir():
        raise StartupError(f"{layout.run_root} does not exist; the container's setup creates it")
    try:
        for directory in (layout.runtime_instances, layout.state_instances, layout.log_archives):
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        layout.profile_dir.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise StartupError(f"cannot create the session manager's directories: {error}") from error
    try:
        config.rescue_dir.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise StartupError(f"{RESCUE_DIR} ({config.rescue_dir}) cannot be created: {error}") from error
    if not os.access(config.rescue_dir, os.W_OK | os.X_OK):
        raise StartupError(f"{RESCUE_DIR} ({config.rescue_dir}) is not writable by this user")


def report_memory_limit(memory: CgroupMemory) -> None:
    if memory.available_bytes() is None:
        log.info(None, "the container has no memory limit (memory.max is \"max\"): only the instance count "
                       "limits new instances")
