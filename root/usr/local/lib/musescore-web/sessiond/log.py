"""The manager's log: one line per event on stderr, which is the container log.

Lines about an instance start with [msw <first 8 characters of its id>], the same prefix the
instance's own output carries, so that one instance's story can be followed with grep.
"""

from __future__ import annotations

import logging
import sys

LOGGER = logging.getLogger("musescore-web-sessiond")


def tag(instance_id: str | None) -> str:
    """[msw] for the manager itself, [msw 1a2b3c4d] for an instance."""
    return "[msw]" if instance_id is None else f"[msw {instance_id[:8]}]"


def info(instance_id: str | None, message: str) -> None:
    LOGGER.info("%s %s", tag(instance_id), message)


def warning(instance_id: str | None, message: str) -> None:
    LOGGER.warning("%s warning: %s", tag(instance_id), message)


def error(instance_id: str | None, message: str) -> None:
    LOGGER.error("%s error: %s", tag(instance_id), message)


def exception(instance_id: str | None, message: str) -> None:
    """An error with the traceback of the exception being handled."""
    LOGGER.exception("%s error: %s", tag(instance_id), message)


def configure() -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(message)s"))
    LOGGER.addHandler(handler)
    LOGGER.setLevel(logging.INFO)
    LOGGER.propagate = False
