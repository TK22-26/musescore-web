"""An instance's Selkies server, asked over its Unix socket: is it up, and how many pages use it.

Selkies 2.3.0 runs with --subfolder=/s/<id>/, so its routes are /s/<id>/api/...; /api/health is open
and /api/sessions answers {"sessions": [...]}, one entry per connected page.
"""

from __future__ import annotations

import http.client
import json
import socket
from pathlib import Path

MAX_BODY_BYTES = 1 << 20


class SelkiesError(Exception):
    """The server did not answer, or answered something else than expected."""


class UnixHTTPConnection(http.client.HTTPConnection):
    """HTTP/1.1 over a Unix socket. Requests carry Host: localhost."""

    def __init__(self, socket_path: Path, timeout: float) -> None:
        super().__init__("localhost", timeout=timeout)
        self._socket_path = socket_path

    def connect(self) -> None:
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            connection.settimeout(self.timeout)
            connection.connect(str(self._socket_path))
        except BaseException:
            connection.close()
            raise
        self.sock = connection


class SelkiesClient:
    def __init__(self, timeout_seconds: float) -> None:
        self._timeout = timeout_seconds

    def check_health(self, socket_path: Path, instance_id: str) -> None:
        """Return when GET /s/<id>/api/health answers 200; SelkiesError otherwise."""
        self._get(socket_path, f"/s/{instance_id}/api/health")

    def page_count(self, socket_path: Path, instance_id: str) -> int:
        """The number of pages connected to the instance."""
        return parse_sessions(self._get(socket_path, f"/s/{instance_id}/api/sessions"))

    def _get(self, socket_path: Path, path: str) -> bytes:
        connection = UnixHTTPConnection(socket_path, self._timeout)
        try:
            connection.request("GET", path)
            response = connection.getresponse()
            body = response.read(MAX_BODY_BYTES + 1)
        except (OSError, http.client.HTTPException) as error:
            raise SelkiesError(f"GET {path} failed: {str(error) or type(error).__name__}") from error
        finally:
            connection.close()
        if response.status != 200:
            raise SelkiesError(f"GET {path} answered HTTP {response.status}")
        if len(body) > MAX_BODY_BYTES:
            raise SelkiesError(f"GET {path} answered more than {MAX_BODY_BYTES} bytes")
        return body


def parse_sessions(body: bytes) -> int:
    """The page count from an /api/sessions answer; SelkiesError for any other shape than
    {"sessions": [{...}, ...]}, so that a changed Selkies API is noticed instead of misread."""
    try:
        document = json.loads(body)
    except ValueError as error:
        raise SelkiesError(f"/api/sessions answered something that is not JSON: {error}") from error
    if (not isinstance(document, dict) or set(document) != {"sessions"}
            or not isinstance(document["sessions"], list)
            or not all(isinstance(session, dict) for session in document["sessions"])):
        raise SelkiesError(f'/api/sessions answered {body[:200]!r}, expected {{"sessions": [{{...}}, ...]}}')
    return len(document["sessions"])
