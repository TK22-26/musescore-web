"""The manager's configuration: read from the environment once, at start, and validated strictly.

The image's ENV sets every value and .env.example documents them; this module holds no default. A
missing or invalid value stops the manager with a message that names the variable, so that the
service never runs with a value nobody chose.
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

MAX_INSTANCES = "MUSESCORE_MAX_INSTANCES"
INSTANCE_MEMORY_MB = "MUSESCORE_INSTANCE_MEMORY_MB"
DETACHED_GRACE = "MUSESCORE_DETACHED_GRACE"
ATTACH_TIMEOUT = "MUSESCORE_ATTACH_TIMEOUT"
START_TIMEOUT = "MUSESCORE_START_TIMEOUT"
STOP_TIMEOUT = "MUSESCORE_STOP_TIMEOUT"
SPARE_INSTANCES = "MUSESCORE_SPARE_INSTANCES"
RESCUE_DIR = "MUSESCORE_RESCUE_DIR"
ORIGIN = "MUSESCORE_ORIGIN"

MIN_INSTANCE_MEMORY_MB = 256

_DURATION = re.compile(r"([1-9][0-9]*)([smh])")
_SECONDS_PER_UNIT = {"s": 1, "m": 60, "h": 3600}
_WHOLE_NUMBER = re.compile(r"0|[1-9][0-9]*")
_HOST_LABEL = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
_ORIGIN = re.compile(rf"(https?)://(?:{_HOST_LABEL}(?:\.{_HOST_LABEL})*|\[[0-9a-f:.]+\])(?::([1-9][0-9]{{0,4}}))?")
_DEFAULT_PORTS = {"http": 80, "https": 443}


class ConfigError(Exception):
    """The environment does not configure the manager. `problems` holds one message per variable."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class Duration:
    seconds: int
    text: str  # as configured, for log lines such as "DETACHED -> STOPPING (idle 30m)"

    def __str__(self) -> str:
        return self.text


@dataclass(frozen=True)
class Config:
    max_instances: int
    instance_memory_mb: int
    detached_grace: Duration
    attach_timeout: Duration
    start_timeout: Duration
    stop_timeout: Duration
    spare_instances: int
    rescue_dir: Path
    extra_origin: str | None  # an origin allowed besides https://<Host> for state-changing requests


def parse_duration(text: str) -> Duration | None:
    """`<n>s`, `<n>m` or `<n>h` with n >= 1; None for anything else."""
    match = _DURATION.fullmatch(text)
    if match is None:
        return None
    return Duration(int(match[1]) * _SECONDS_PER_UNIT[match[2]], text)


def load_config(environ: Mapping[str, str]) -> Config:
    """The configuration in `environ`; ConfigError listing every problem when it is not usable."""
    reader = _Reader(environ)
    values = {
        "max_instances": reader.whole_number(MAX_INSTANCES, minimum=1),
        "instance_memory_mb": reader.whole_number(INSTANCE_MEMORY_MB, minimum=MIN_INSTANCE_MEMORY_MB),
        "detached_grace": reader.duration(DETACHED_GRACE),
        "attach_timeout": reader.duration(ATTACH_TIMEOUT),
        "start_timeout": reader.duration(START_TIMEOUT),
        "stop_timeout": reader.duration(STOP_TIMEOUT),
        "spare_instances": reader.whole_number(SPARE_INSTANCES, minimum=0),
        "rescue_dir": reader.absolute_path(RESCUE_DIR),
        "extra_origin": reader.origin(ORIGIN),
    }
    maximum, spares = values["max_instances"], values["spare_instances"]
    if maximum is not None and spares is not None and spares >= maximum:
        reader.problems.append(
            f"{SPARE_INSTANCES} ({spares}) must be less than {MAX_INSTANCES} ({maximum}): "
            "spare instances count toward the limit, and a tab must always be able to get one")
    if reader.problems:
        raise ConfigError(reader.problems)
    return Config(**values)


class _Reader:
    """Reads one variable at a time, collecting a problem (and answering None) for each bad one."""

    def __init__(self, environ: Mapping[str, str]) -> None:
        self._environ = environ
        self.problems: list[str] = []

    def _required(self, name: str) -> str | None:
        value = self._environ.get(name, "")
        if value == "":
            self.problems.append(f"{name} is not set")
            return None
        return value

    def whole_number(self, name: str, *, minimum: int) -> int | None:
        value = self._required(name)
        if value is None:
            return None
        if _WHOLE_NUMBER.fullmatch(value) is None or int(value) < minimum:
            self.problems.append(f"{name} must be a whole number of at least {minimum}, got {value!r}")
            return None
        return int(value)

    def duration(self, name: str) -> Duration | None:
        value = self._required(name)
        if value is None:
            return None
        duration = parse_duration(value)
        if duration is None:
            self.problems.append(f"{name} must be a duration such as 30s, 10m or 2h (a whole number of at "
                                 f"least 1 and the unit s, m or h, nothing else), got {value!r}")
        return duration

    def absolute_path(self, name: str) -> Path | None:
        value = self._required(name)
        if value is None:
            return None
        if not posixpath.isabs(value) or "\0" in value:
            self.problems.append(f"{name} must be an absolute path, got {value!r}")
            return None
        return Path(value)

    def origin(self, name: str) -> str | None:
        """Optional: empty or unset means no extra origin."""
        value = self._environ.get(name, "")
        if value == "":
            return None
        match = _ORIGIN.fullmatch(value)
        if match is None or (match[2] is not None and not 1 <= int(match[2]) <= 65535):
            self.problems.append(f"{name} must be empty or an exact origin: http:// or https://, the host in "
                                 f"lowercase, a port only if it is not the default, and nothing after it "
                                 f"(for example https://music.example.org), got {value!r}")
            return None
        if match[2] is not None and int(match[2]) == _DEFAULT_PORTS[match[1]]:
            self.problems.append(f"{name} must leave out the default port {match[2]}: browsers send the origin "
                                 f"without it, got {value!r}")
            return None
        return value
