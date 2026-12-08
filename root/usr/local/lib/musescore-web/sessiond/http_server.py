"""HTTP/1.1 on the manager's Unix socket, one thread per connection, answered by http_api.Api."""

from __future__ import annotations

import http.server
import socketserver
import stat
from pathlib import Path
from urllib.parse import urlsplit

from . import log
from .http_api import Api, Request, json_response

COMMON_HEADERS = (("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff"))
REQUEST_TIMEOUT_SECONDS = 120  # an idle keep-alive connection is closed after this


class RequestHandler(http.server.BaseHTTPRequestHandler):
    """Carries requests to the server's Api. Request lines are not logged: the manager logs what
    the requests change."""

    protocol_version = "HTTP/1.1"
    timeout = REQUEST_TIMEOUT_SECONDS
    server: UnixHTTPServer

    def _serve(self) -> None:
        headers: dict[str, tuple[str, ...]] = {}
        for name in self.headers.keys():
            headers.setdefault(name.lower(), tuple(self.headers.get_all(name, ())))
        has_body = "Transfer-Encoding" in self.headers or self.headers.get("Content-Length", "0").strip() != "0"
        request = Request(method=self.command, target=self.path, headers=headers, has_body=has_body)
        try:
            response = self.server.api.handle(request)
        except Exception:
            log.exception(None, f"internal error answering {self.command} {urlsplit(self.path).path}")
            response = json_response(500, {"reason": "internal-error"})
        if has_body:
            self.close_connection = True  # the body is not read, so the connection is out of step
        self.send_response(response.status)
        for name, value in COMMON_HEADERS + response.headers:
            self.send_header(name, value)
        self.send_header("Content-Type", response.content_type)
        self.send_header("Content-Length", str(len(response.body)))
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(response.body)

    # HEAD is left to the base class (501): its answer must not carry the body _serve writes
    do_GET = do_POST = do_DELETE = do_PUT = do_PATCH = do_OPTIONS = _serve

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        pass

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 (the base class's name)
        log.warning(None, "http: " + format % args)


class UnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True    # a request waiting for a start must not hold up the manager's exit
    block_on_close = False

    def __init__(self, socket_path: Path, api: Api) -> None:
        self.api = api
        _remove_stale_socket(socket_path)
        super().__init__(str(socket_path), RequestHandler)


def _remove_stale_socket(path: Path) -> None:
    """A socket file a previous run left would make bind fail; anything else there is not ours."""
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(mode):
        raise OSError(f"{path} exists and is not a socket")
    path.unlink()
    log.info(None, f"removed the stale socket {path}")
