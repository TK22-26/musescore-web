"""The manager's HTTP side: the instance API, the pages and their assets (design §6.3, §6.4).

nginx forwards / and everything under /msw/ here, over the Unix socket, after Basic authentication,
with Host, Origin and Sec-Fetch-Site unchanged:

    GET    /                          landing page: a new MuseScore for this tab
    GET    /msw/instances             the list of running MuseScores
    GET    /msw/ended/<id>            what became of an instance that has ended
    GET    /msw/static/<file>         the pages' scripts and style sheet
    GET    /msw/api/instances         {"limit": N, "instances": [...]}
    POST   /msw/api/instances         a new instance for this tab, once it is ready
    GET    /msw/api/instances/<id>    one instance, live or ended
    DELETE /msw/api/instances/<id>    stop it (user-closed)

Requests that change something must come from the site itself: a cross-site page could otherwise
use the visitor's Basic credentials to start or stop instances. Browsers send Origin on every POST
and DELETE, and Sec-Fetch-Site where they support it. A POST or DELETE is served only when
Sec-Fetch-Site is absent or same-origin, and Origin is https://<Host> or one of
SELKIES_ALLOWED_ORIGINS (for a reverse proxy that rewrites Host).

Api.handle is a plain function of a Request, so that the routing, checks and answers are tested
without sockets; http_server.py carries it over HTTP/1.1.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

from .instances import (Created, LimitReached, MemoryShort, Outcome, Reason, ShuttingDown, StartFailed,
                        StopAnswer)
from .layout import is_instance_id

PAGES = ("landing", "instances", "ended")
STATIC_NAME = re.compile(r"[a-z0-9-]+\.(css|js)")
CONTENT_TYPES = {
    "html": "text/html; charset=utf-8",
    "css": "text/css; charset=utf-8",
    "js": "text/javascript; charset=utf-8",
    "json": "application/json",
    "text": "text/plain; charset=utf-8",
}
PAGE_POLICY = "default-src 'self'; frame-ancestors 'none'"
SINGLE_HEADERS = ("host", "origin", "sec-fetch-site")  # sent twice, they could mean two things
UNSAFE_METHODS = frozenset({"POST", "DELETE"})


class Manager(Protocol):
    @property
    def limit(self) -> int: ...
    def request_instance(self) -> Outcome: ...
    def request_stop(self, instance_id: str) -> StopAnswer: ...
    def instances(self) -> list[dict[str, object]]: ...
    def describe(self, instance_id: str) -> dict[str, object] | None: ...


@dataclass(frozen=True)
class Request:
    method: str
    target: str                              # as in the request line: path and query
    headers: Mapping[str, tuple[str, ...]]   # lower-case names, every value sent
    has_body: bool


@dataclass(frozen=True)
class Response:
    status: int
    content_type: str
    body: bytes
    headers: tuple[tuple[str, str], ...] = ()


Handler = Callable[[str], Response]  # gets the route pattern's group, or "" when it has none


class AssetError(Exception):
    """A page or static file of the manager is missing or unreadable."""


@dataclass(frozen=True)
class Assets:
    pages: Mapping[str, bytes]
    static: Mapping[str, bytes]

    @classmethod
    def load(cls, root: Path) -> Assets:
        """The pages in root/pages and the files in root/static; every one is needed."""
        try:
            pages = {name: (root / "pages" / f"{name}.html").read_bytes() for name in PAGES}
            static = {}
            for entry in sorted(os.scandir(root / "static"), key=lambda item: item.name):
                if not STATIC_NAME.fullmatch(entry.name) or not entry.is_file(follow_symlinks=False):
                    raise AssetError(f"unexpected entry {entry.path}")
                static[entry.name] = Path(entry.path).read_bytes()
        except OSError as error:
            raise AssetError(str(error)) from error
        return cls(pages=pages, static=static)


def json_response(status: int, document: object) -> Response:
    body = json.dumps(document, ensure_ascii=False, separators=(",", ":")).encode()
    return Response(status, CONTENT_TYPES["json"], body)


def text_response(status: int, text: str) -> Response:
    return Response(status, CONTENT_TYPES["text"], text.encode())


class Api:
    def __init__(self, manager: Manager, assets: Assets, allowed_origins: tuple[str, ...]) -> None:
        self._manager = manager
        self._assets = assets
        self._allowed_origins = allowed_origins  # besides https://<Host>
        # path pattern, whether it is part of the JSON API, and the handler of each method
        self._routes: tuple[tuple[re.Pattern[str], bool, dict[str, Handler]], ...] = (
            (re.compile(r"/"), False, {"GET": lambda _: self._page("landing")}),
            (re.compile(r"/msw/instances"), False, {"GET": lambda _: self._page("instances")}),
            (re.compile(r"/msw/ended/([^/]*)"), False, {"GET": self._ended_page}),
            (re.compile(r"/msw/static/([^/]*)"), False, {"GET": self._static}),
            (re.compile(r"/msw/api/instances"), True, {"GET": self._list, "POST": self._create}),
            (re.compile(r"/msw/api/instances/([^/]*)"), True, {"GET": self._describe, "DELETE": self._stop}),
        )

    def handle(self, request: Request) -> Response:
        path = urlsplit(request.target).path
        for pattern, is_api, handlers in self._routes:
            match = pattern.fullmatch(path)
            if match is not None:
                break
        else:
            return json_response(404, {"reason": "not-found"}) if path.startswith("/msw/api/") else (
                text_response(404, "Not found."))
        handler = handlers.get(request.method)
        if handler is None:
            response = (json_response(405, {"reason": "method-not-allowed"}) if is_api
                        else text_response(405, "Method not allowed."))
            return dataclasses.replace(response, headers=(("Allow", ", ".join(sorted(handlers))),))
        problem = self._check(request)
        if problem is not None:
            return problem
        return handler(match.group(1) if pattern.groups else "")

    def _check(self, request: Request) -> Response | None:
        """A response refusing the request, or None if it may proceed."""
        if any(len(request.headers.get(name, ())) > 1 for name in SINGLE_HEADERS):
            return json_response(400, {"reason": "bad-request", "detail": "a header that must appear once "
                                                                          "appears more than once"})
        if request.has_body:
            return json_response(400, {"reason": "bad-request", "detail": "requests here carry no body"})
        if request.method in UNSAFE_METHODS and not self._same_origin(request):
            return json_response(403, {"reason": "forbidden-origin"})
        return None

    def _same_origin(self, request: Request) -> bool:
        def single(name: str) -> str | None:
            values = request.headers.get(name, ())
            return values[0] if values else None

        site = single("sec-fetch-site")
        if site is not None and site != "same-origin":
            return False
        origin = single("origin")
        host = single("host")
        if origin is None:
            return False
        return origin in self._allowed_origins or (bool(host) and origin == f"https://{host}")

    # pages

    def _page(self, name: str) -> Response:
        return Response(200, CONTENT_TYPES["html"], self._assets.pages[name],
                        (("Content-Security-Policy", PAGE_POLICY),))

    def _ended_page(self, instance_id: str) -> Response:
        # served for any well-formed id: the page asks the API, which may no longer know the instance
        # (after a manager restart), and the page says so
        if not is_instance_id(instance_id):
            return text_response(404, "Not found.")
        return self._page("ended")

    def _static(self, name: str) -> Response:
        data = self._assets.static.get(name)
        if data is None:
            return text_response(404, "Not found.")
        return Response(200, CONTENT_TYPES[name.rpartition(".")[2]], data)

    # the API

    def _list(self, _: str) -> Response:
        return json_response(200, {"limit": self._manager.limit, "instances": self._manager.instances()})

    def _create(self, _: str) -> Response:
        outcome = self._manager.request_instance()
        match outcome:
            case Created(id=instance_id):
                return json_response(201, {"id": instance_id})
            case LimitReached(limit=limit, instances=instances):
                return json_response(503, {"reason": "limit", "limit": limit, "instances": instances})
            case MemoryShort(available_mb=available, required_mb=required):
                return json_response(503, {"reason": "memory", "available_mb": available, "required_mb": required})
            case ShuttingDown() | StartFailed(reason=Reason.CONTAINER_STOPPING):
                return json_response(503, {"reason": "shutting-down"})
            case StartFailed(reason=reason, description=description, detail=detail):
                # a failed start is the server's failure; any other end before ready came from a stop
                # (Close in the list) that overtook the start
                return json_response(500 if reason is Reason.START_FAILED else 409,
                                     {"reason": reason.value, "description": description, "detail": detail})
        raise TypeError(f"unexpected outcome {outcome!r}")

    def _describe(self, instance_id: str) -> Response:
        view = self._manager.describe(instance_id) if is_instance_id(instance_id) else None
        if view is None:
            return json_response(404, {"reason": "unknown"})
        return json_response(200, view)

    def _stop(self, instance_id: str) -> Response:
        answer = self._manager.request_stop(instance_id) if is_instance_id(instance_id) else StopAnswer.UNKNOWN
        if answer is StopAnswer.STOPPING:
            return json_response(202, {"state": "STOPPING"})
        if answer is StopAnswer.ENDED:
            return json_response(409, {"reason": "ended"})
        return json_response(404, {"reason": "unknown"})
