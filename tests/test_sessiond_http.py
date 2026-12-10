"""Unit tests for the manager's HTTP API and pages: routes, answers, the same-origin check, and the
pages' assets. Api.handle is tested without sockets; test_sessiond_linux.py covers the server."""

from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

import test_sessiond_support as support
from sessiond.http_api import PAGE_POLICY, Api, AssetError, Assets, Request, Response, Upgrade
from sessiond.instances import (Created, LimitReached, MemoryShort, Outcome, Reason, ShuttingDown, StartFailed,
                                StopAnswer)

ID = "0123456789abcdef0123456789abcdef"
HOST = "music.example.org:8443"
ORIGIN = f"https://{HOST}"
PACKAGE = Path(__file__).resolve().parents[1] / "root/usr/local/lib/musescore-web/sessiond"
GUARD = Path(__file__).resolve().parents[1] / "root/usr/share/musescore-web/client-overlay/msw-guard.js"


class StubManager:
    limit = 3

    def __init__(self) -> None:
        self.outcome: Outcome = Created(ID)
        self.stop_answer = StopAnswer.STOPPING
        self.views: dict[str, dict[str, object]] = {ID: {"id": ID, "state": "ATTACHED"}}
        self.calls: list[tuple[str, ...]] = []

    def request_instance(self) -> Outcome:
        self.calls.append(("request_instance",))
        return self.outcome

    def request_stop(self, instance_id: str) -> StopAnswer:
        self.calls.append(("request_stop", instance_id))
        return self.stop_answer

    def instances(self) -> list[dict[str, object]]:
        return list(self.views.values())

    def describe(self, instance_id: str) -> dict[str, object] | None:
        self.calls.append(("describe", instance_id))
        return self.views.get(instance_id)

    def midi_feeder(self, instance_id: str) -> Path | None:
        self.calls.append(("midi_feeder", instance_id))
        view = self.views.get(instance_id)
        if view is None or view["state"] not in ("READY", "ATTACHED", "DETACHED"):
            return None
        return Path(f"/run/musescore-web/instances/{instance_id}/seqemu/feeder.sock")


class StubSession:
    def __init__(self) -> None:
        self.closed = False

    def run(self, reader: object, writer: object) -> None:
        raise AssertionError("the API never runs a session itself")

    def close(self) -> None:
        self.closed = True


def request(method: str, target: str, *, origin: str | None = ORIGIN, site: str | None = "same-origin",
            host: str | None = HOST, has_body: bool = False, extra: dict[str, tuple[str, ...]] | None = None) -> Request:
    headers: dict[str, tuple[str, ...]] = {}
    for name, value in (("host", host), ("origin", origin), ("sec-fetch-site", site)):
        if value is not None:
            headers[name] = (value,)
    headers.update(extra or {})
    return Request(method=method, target=target, headers=headers, has_body=has_body)


def body(response: Response) -> object:
    return json.loads(response.body)


class ApiWorld(unittest.TestCase):
    def setUp(self) -> None:
        self.manager = StubManager()
        self.assets = Assets.load(PACKAGE)
        self.api = Api(self.manager, self.assets, allowed_origins=())

    def handle(self, method: str, target: str, **options: object) -> Response:
        return self.api.handle(request(method, target, **options))  # type: ignore[arg-type]


class Pages(ApiWorld):
    def test_pages(self) -> None:
        for target, page in (("/", "landing"), ("/?reason=duplicate", "landing"), ("/msw/instances", "instances"),
                             (f"/msw/ended/{ID}", "ended")):
            with self.subTest(target=target):
                response = self.handle("GET", target)
                self.assertEqual((response.status, response.content_type), (200, "text/html; charset=utf-8"))
                self.assertEqual(response.body, self.assets.pages[page])
                self.assertIn(("Content-Security-Policy", PAGE_POLICY), response.headers)

    def test_ended_page_needs_a_valid_id(self) -> None:
        for target in ("/msw/ended/", "/msw/ended/xyz", f"/msw/ended/{ID.upper()}", f"/msw/ended/{ID}/"):
            with self.subTest(target=target):
                self.assertEqual(self.handle("GET", target).status, 404)

    def test_static(self) -> None:
        response = self.handle("GET", "/msw/static/landing.js")
        self.assertEqual((response.status, response.content_type), (200, "text/javascript; charset=utf-8"))
        self.assertEqual(self.handle("GET", "/msw/static/msw.css").content_type, "text/css; charset=utf-8")
        for target in ("/msw/static/missing.js", "/msw/static/../main.py", "/msw/static/", "/msw/static/a/b.js"):
            with self.subTest(target=target):
                self.assertEqual(self.handle("GET", target).status, 404)

    def test_unknown_paths(self) -> None:
        for target in ("/index.html", "/msw", "/msw/", "/msw/instances/", "/s/" + ID + "/", "//"):
            with self.subTest(target=target):
                response = self.handle("GET", target)
                self.assertEqual((response.status, response.content_type), (404, "text/plain; charset=utf-8"))
        response = self.handle("GET", "/msw/api/other")
        self.assertEqual((response.status, body(response)), (404, {"reason": "not-found"}))

    def test_methods(self) -> None:
        response = self.handle("POST", "/")
        self.assertEqual((response.status, response.headers), (405, (("Allow", "GET"),)))
        response = self.handle("PUT", "/msw/api/instances")
        self.assertEqual((response.status, body(response), response.headers),
                         (405, {"reason": "method-not-allowed"}, (("Allow", "GET, POST"),)))
        self.assertEqual(self.handle("POST", f"/msw/api/instances/{ID}").headers, (("Allow", "DELETE, GET"),))


class InstanceApi(ApiWorld):
    def test_list(self) -> None:
        response = self.handle("GET", "/msw/api/instances")
        self.assertEqual((response.status, response.content_type), (200, "application/json"))
        self.assertEqual(body(response), {"limit": 3, "instances": [{"id": ID, "state": "ATTACHED"}]})

    def test_describe(self) -> None:
        self.assertEqual(body(self.handle("GET", f"/msw/api/instances/{ID}")), {"id": ID, "state": "ATTACHED"})
        response = self.handle("GET", f"/msw/api/instances/{'f' * 32}")
        self.assertEqual((response.status, body(response)), (404, {"reason": "unknown"}))

    def test_invalid_ids_never_reach_the_manager(self) -> None:
        for target in ("/msw/api/instances/abc", f"/msw/api/instances/{ID}0", "/msw/api/instances/%2e%2e"):
            for method in ("GET", "DELETE"):
                with self.subTest(target=target, method=method):
                    response = self.handle(method, target)
                    self.assertEqual((response.status, body(response)), (404, {"reason": "unknown"}))
        self.assertEqual(self.manager.calls, [])

    def test_create_outcomes(self) -> None:
        instances = [{"id": ID, "state": "DETACHED"}]
        cases = [
            (Created(ID), 201, {"id": ID}),
            (LimitReached(3, instances), 503, {"reason": "limit", "limit": 3, "instances": instances}),
            (MemoryShort(available_mb=700, required_mb=1536), 503,
             {"reason": "memory", "available_mb": 700, "required_mb": 1536}),
            (ShuttingDown(), 503, {"reason": "shutting-down"}),
            (StartFailed(Reason.CONTAINER_STOPPING, "closed", ""), 503, {"reason": "shutting-down"}),
            (StartFailed(Reason.START_FAILED, "MuseScore could not start: x.", "line 1\nline 2"), 500,
             {"reason": "start-failed", "description": "MuseScore could not start: x.", "detail": "line 1\nline 2"}),
            (StartFailed(Reason.USER_CLOSED, "It was closed.", ""), 409,
             {"reason": "user-closed", "description": "It was closed.", "detail": ""}),
        ]
        for outcome, status, expected in cases:
            with self.subTest(outcome=outcome):
                self.manager.outcome = outcome
                response = self.handle("POST", "/msw/api/instances")
                self.assertEqual((response.status, body(response)), (status, expected))

    def test_stop_answers(self) -> None:
        for answer, status, expected in ((StopAnswer.STOPPING, 202, {"state": "STOPPING"}),
                                         (StopAnswer.ENDED, 409, {"reason": "ended"}),
                                         (StopAnswer.UNKNOWN, 404, {"reason": "unknown"})):
            with self.subTest(answer=answer):
                self.manager.stop_answer = answer
                response = self.handle("DELETE", f"/msw/api/instances/{ID}")
                self.assertEqual((response.status, body(response)), (status, expected))
        self.assertEqual(self.manager.calls[-1], ("request_stop", ID))

    def test_body_refused(self) -> None:
        response = self.handle("POST", "/msw/api/instances", has_body=True)
        self.assertEqual((response.status, body(response)["reason"]), (400, "bad-request"))
        self.assertEqual(self.manager.calls, [])


class SameOrigin(ApiWorld):
    def assert_refused(self, method: str, target: str, **options: object) -> None:
        response = self.handle(method, target, **options)
        self.assertEqual((response.status, body(response)), (403, {"reason": "forbidden-origin"}))

    def test_accepted(self) -> None:
        self.assertEqual(self.handle("POST", "/msw/api/instances").status, 201)
        self.assertEqual(self.handle("POST", "/msw/api/instances", site=None).status, 201,
                         "browsers without Sec-Fetch-Site are judged by Origin")
        self.assertEqual(self.handle("DELETE", f"/msw/api/instances/{ID}").status, 202)

    def test_refused(self) -> None:
        for options in ({"origin": None}, {"origin": "https://attacker.example"}, {"origin": f"http://{HOST}"},
                        {"origin": "https://music.example.org"}, {"origin": "null"}, {"site": "cross-site"},
                        {"site": "same-site"}, {"site": "none"}, {"host": None}, {"origin": ORIGIN + "/"}):
            for method, target in (("POST", "/msw/api/instances"), ("DELETE", f"/msw/api/instances/{ID}")):
                with self.subTest(options=options, method=method):
                    self.assert_refused(method, target, **options)
        self.assertEqual(self.manager.calls, [])

    def test_allowed_origins(self) -> None:
        """SELKIES_ALLOWED_ORIGINS, for a reverse proxy that rewrites Host: each listed origin, and the
        page's own still."""
        listed = ("https://music.example.org", "http://192.168.1.20:8443")
        api = Api(self.manager, self.assets, allowed_origins=listed)
        for origin in (*listed, ORIGIN):
            with self.subTest(origin=origin):
                self.assertEqual(api.handle(request("POST", "/msw/api/instances", origin=origin)).status, 201)
        for options in ({"origin": "https://other.example.org"}, {"origin": listed[0], "site": "cross-site"},
                        {"origin": None}):
            with self.subTest(options=options):
                self.assertEqual(api.handle(request("POST", "/msw/api/instances", **options)).status, 403)
        self.assertEqual(api.handle(request("POST", "/msw/api/instances", origin=listed[0], host=None)).status, 201,
                         "a listed origin needs no Host")

    def test_reads_need_no_origin(self) -> None:
        self.assertEqual(self.handle("GET", "/msw/api/instances", origin=None, site="cross-site").status, 200)

    def test_repeated_security_headers(self) -> None:
        for name in ("origin", "host", "sec-fetch-site"):
            with self.subTest(name=name):
                response = self.handle("GET", "/msw/api/instances", extra={name: ("a", "b")})
                self.assertEqual(response.status, 400)


class MidiWebSocket(ApiWorld):
    """GET /msw/api/instances/<id>/midi: a page's MIDI input, as a WebSocket to the instance's seqd."""

    KEY = "dGhlIHNhbXBsZSBub25jZQ=="
    HANDSHAKE = {"upgrade": ("websocket",), "connection": ("Upgrade",), "sec-websocket-version": ("13",),
                 "sec-websocket-key": (KEY,)}

    def setUp(self) -> None:
        super().setUp()
        self.connects: list[tuple[str, Path]] = []
        self.refuse: OSError | None = None
        self.api = Api(self.manager, self.assets, allowed_origins=(), connect_midi=self.connect)

    def connect(self, instance_id: str, path: Path) -> StubSession:
        self.connects.append((instance_id, path))
        if self.refuse is not None:
            raise self.refuse
        return StubSession()

    def open(self, instance_id: str = ID, **options: object) -> Response | Upgrade:
        extra = dict(self.HANDSHAKE)
        extra.update(options.pop("extra", {}))  # type: ignore[call-overload]
        return self.api.handle(request("GET", f"/msw/api/instances/{instance_id}/midi", extra=extra, **options))  # type: ignore[arg-type]

    def test_upgrade(self) -> None:
        answer = self.open()
        assert isinstance(answer, Upgrade), answer
        self.assertEqual(answer.accept, "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=")
        self.assertEqual(self.connects, [(ID, Path(f"/run/musescore-web/instances/{ID}/seqemu/feeder.sock"))])

    def test_only_from_the_site_itself(self) -> None:
        for options in ({"origin": None}, {"origin": "https://attacker.example"}, {"site": "cross-site"}):
            with self.subTest(options=options):
                answer = self.open(**options)
                assert isinstance(answer, Response)
                self.assertEqual((answer.status, body(answer)), (403, {"reason": "forbidden-origin"}))
        self.assertEqual(self.connects, [])

    def test_a_websocket_anywhere_needs_the_site_itself(self) -> None:
        response = self.handle("GET", "/msw/api/instances", origin="https://attacker.example", extra=self.HANDSHAKE)
        self.assertEqual(response.status, 403)

    def test_not_a_websocket(self) -> None:
        response = self.api.handle(request("GET", f"/msw/api/instances/{ID}/midi"))
        assert isinstance(response, Response)
        self.assertEqual((response.status, body(response)["reason"]), (426, "not-websocket"))
        self.assertIn(("Upgrade", "websocket"), response.headers)
        answer = self.open(extra={"sec-websocket-version": ("8",)})
        assert isinstance(answer, Response)
        self.assertEqual(answer.status, 426)
        self.assertIn(("Sec-WebSocket-Version", "13"), answer.headers)
        self.assertEqual(self.connects, [])

    def test_only_a_running_instance(self) -> None:
        self.manager.views[ID]["state"] = "STOPPING"
        for instance_id in (ID, "f" * 32, "not-an-id"):
            with self.subTest(instance_id=instance_id):
                answer = self.open(instance_id)
                assert isinstance(answer, Response)
                self.assertEqual((answer.status, body(answer)), (404, {"reason": "not-running"}))
        self.assertEqual(self.connects, [])

    def test_seqd_refusing(self) -> None:
        self.refuse = ConnectionRefusedError(111, "Connection refused")
        with self.assertLogs("musescore-web-sessiond", "ERROR"):
            answer = self.open()
        assert isinstance(answer, Response)
        self.assertEqual((answer.status, body(answer)), (503, {"reason": "midi-unavailable"}))

    def test_other_methods(self) -> None:
        response = self.handle("POST", f"/msw/api/instances/{ID}/midi")
        self.assertEqual((response.status, dict(response.headers)), (405, {"Allow": "GET"}))


class AssetFiles(unittest.TestCase):
    def test_every_page_and_static_file_loads(self) -> None:
        assets = Assets.load(PACKAGE)
        self.assertEqual(set(assets.pages), {"landing", "instances", "ended"})
        self.assertEqual(set(assets.static), {"msw.css", "common.js", "instance-list.js", "landing.js",
                                              "instances.js", "ended.js"})

    def test_unexpected_static_entry_refused(self) -> None:
        root = support.temporary_directory(self)
        (root / "pages").mkdir()
        for name in ("landing", "instances", "ended"):
            (root / "pages" / f"{name}.html").write_text("<!DOCTYPE html>")
        (root / "static").mkdir()
        (root / "static" / "Notes.TXT").write_text("")
        with self.assertRaisesRegex(AssetError, "unexpected entry"):
            Assets.load(root)

    def test_missing_page_refused(self) -> None:
        with self.assertRaises(AssetError):
            Assets.load(support.temporary_directory(self))

    def test_pages_follow_the_content_security_policy(self) -> None:
        """default-src 'self': no inline script or style, and every asset is one the manager serves."""
        assets = Assets.load(PACKAGE)
        for name, page in assets.pages.items():
            html = page.decode("utf-8")
            with self.subTest(page=name):
                self.assertNotRegex(html, r"<script(?![^>]*\bsrc=)[^>]*>", "inline script")
                self.assertNotRegex(html, r"\sstyle=|<style", "inline style")
                self.assertNotRegex(html, r"\son[a-z]+=", "inline event handler")
                for reference in re.findall(r'(?:src|href)="([^"]+)"', html):
                    self.assertTrue(reference.startswith("/msw/static/"), reference)
                    self.assertIn(reference.removeprefix("/msw/static/"), assets.static)
        for name, script in assets.static.items():
            if name.endswith(".js"):
                with self.subTest(script=name):
                    self.assertNotIn("innerHTML", script.decode("utf-8"))
                    for imported in re.findall(r"from '\./([^']+)'", script.decode("utf-8")):
                        self.assertIn(imported, assets.static)

    def test_markers_the_browser_checks_use(self) -> None:
        """The release's browser checks find the views, rows and buttons by these markers."""
        assets = Assets.load(PACKAGE)
        self.assertIn(b'id="msw-ended"', assets.pages["ended"], "curl sees the ended page by this marker")
        expected = {
            "instance-list.js": ["list.id = 'msw-instance-list'", "item.dataset.instanceId = instance.id",
                                 "item.dataset.state = instance.state", "action: 'reconnect'", "action: 'close'"],
            "landing.js": ["show('msw-starting'", "show('msw-limit'", "show('msw-error'",
                           "view.dataset.reason = reason"],
            "common.js": ["node.dataset.action = action", "action: 'retry'"],
            "ended.js": ["page.dataset.instanceId = id", "page.dataset.reason = 'unknown'",
                         "page.dataset.reason = instance.reason"],
        }
        for name, markers in expected.items():
            for marker in markers:
                with self.subTest(script=name, marker=marker):
                    self.assertIn(marker.encode(), assets.static[name])

    def test_guard(self) -> None:
        guard = GUARD.read_text(encoding="utf-8")
        for marker in ("navigator.locks.request(`msw-instance-${id}`", "/msw/api/instances/${id}",
                       "'msw-shared-banner'", "'msw-taken-over'", "'selkiesCoreInitialize'", "'selkiesTransport'",
                       "allow-native-input", "/?reason=duplicate", "'selkies_tab_id'", "'msw_instance'"):
            with self.subTest(marker=marker):
                self.assertIn(marker, guard)
        self.assertNotIn("innerHTML", guard)
        self.assertNotRegex(guard, r"__SELKIES_DEFER_INITIALIZATION\s*=",
                            "the guard works whether or not the page defers the client's start")
        self.assertTrue(guard.rstrip().endswith("})();"), "the guard is one closure and defines no global")


if __name__ == "__main__":
    unittest.main()
