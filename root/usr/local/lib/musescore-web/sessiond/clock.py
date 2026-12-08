"""Time: UTC wall-clock time for what is shown and persisted, monotonic time for timeouts."""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Protocol

ISO_UTC = "%Y-%m-%dT%H:%M:%SZ"


class Clock(Protocol):
    def now(self) -> datetime:
        """The current time, timezone-aware, in UTC."""

    def monotonic(self) -> float:
        """Seconds on a clock that never jumps; only differences are meaningful."""


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    def monotonic(self) -> float:
        return time.monotonic()


def iso_utc(moment: datetime) -> str:
    """ISO-8601 in UTC with second precision, e.g. 2026-12-08T14:02:00Z."""
    return moment.astimezone(timezone.utc).strftime(ISO_UTC)


def parse_iso_utc(text: str) -> datetime:
    """The inverse of iso_utc; ValueError for any other form."""
    return datetime.strptime(text, ISO_UTC).replace(tzinfo=timezone.utc)
