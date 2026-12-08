"""Unit tests for the session's link and sign-in handler (no display needed)."""

from __future__ import annotations

import http.server
import sys
import threading
import unittest
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "root/usr/local/lib/musescore-web"))

from open_url import LinkError, SignIn, callback_target, deliver, parse_request  # noqa: E402

STATE = "s7Zq-4kP"


def authorize_url(redirect: str, state: str | None = STATE, response_type: str = "code") -> str:
    url = (f"https://musescore.com/oauth/authorize?response_type={response_type}"
           f"&client_id=abc&redirect_uri={quote(redirect, safe='')}")
    return url + (f"&state={state}" if state is not None else "")


class ParseRequest(unittest.TestCase):
    def test_plain_link(self) -> None:
        request = parse_request("https://handbook.musescore.org/")
        self.assertIsNone(request.sign_in)
        self.assertEqual(request.url, "https://handbook.musescore.org/")

    def test_sign_in(self) -> None:
        request = parse_request(authorize_url("http://127.0.0.1:41234/"))
        self.assertEqual(request.sign_in, SignIn(port=41234, path="/", state=STATE))

    def test_unsupported_schemes_refused(self) -> None:
        for url in ("file:///etc/passwd", "javascript:alert(1)", "mailto:x@example.org", "musescore://x", "https://"):
            with self.subTest(url=url), self.assertRaises(LinkError):
                parse_request(url)

    def test_not_a_loopback_sign_in(self) -> None:
        for url in (authorize_url("https://example.org/cb"),
                    authorize_url("http://localhost:41234/"),
                    authorize_url("http://127.0.0.1/"),
                    authorize_url("http://127.0.0.1:41234/", state=None),
                    authorize_url("http://127.0.0.1:41234/", state=""),
                    authorize_url("http://127.0.0.1:41234/", response_type="token")):
            with self.subTest(url=url):
                self.assertIsNone(parse_request(url).sign_in)

    def test_repeated_parameter_refused(self) -> None:
        with self.assertRaises(LinkError):
            parse_request(authorize_url("http://127.0.0.1:41234/") + "&state=other")


class CallbackTarget(unittest.TestCase):
    sign_in = SignIn(port=41234, path="/", state=STATE)

    def test_code(self) -> None:
        pasted = f"  http://127.0.0.1:41234/?code=c0de&state={STATE}\n"
        self.assertEqual(callback_target(pasted, self.sign_in), f"/?code=c0de&state={STATE}")

    def test_provider_error_is_relayed(self) -> None:
        pasted = f"http://127.0.0.1:41234/?error=access_denied&state={STATE}"
        self.assertEqual(callback_target(pasted, self.sign_in), f"/?error=access_denied&state={STATE}")

    def test_refusals(self) -> None:
        for pasted in (f"http://127.0.0.1:41235/?code=c&state={STATE}",       # other port
                       f"http://127.0.0.1:41234/other?code=c&state={STATE}",  # other path
                       f"https://127.0.0.1:41234/?code=c&state={STATE}",      # other scheme
                       f"http://10.0.0.5:41234/?code=c&state={STATE}",        # not loopback
                       "http://127.0.0.1:41234/?code=c&state=wrong",          # other attempt
                       f"http://127.0.0.1:41234/?state={STATE}",              # no result
                       "https://musescore.com/desktop-signin-success",
                       ""):
            with self.subTest(pasted=pasted), self.assertRaises(LinkError):
                callback_target(pasted, self.sign_in)


class Deliver(unittest.TestCase):
    def test_delivers_to_listener(self) -> None:
        received: list[str] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - http.server API
                received.append(self.path)
                self.send_response(301)
                self.send_header("Location", "https://musescore.com/desktop-signin-success")
                self.end_headers()

            def log_message(self, *_args: object) -> None:
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.handle_request)
        thread.start()
        try:
            sign_in = SignIn(port=server.server_address[1], path="/", state=STATE)
            status = deliver(f"/?code=c0de&state={STATE}", sign_in)
        finally:
            thread.join(10)
            server.server_close()
        self.assertEqual(status, 301)
        self.assertEqual(received, [f"/?code=c0de&state={STATE}"])

    def test_no_listener(self) -> None:
        server = http.server.HTTPServer(("127.0.0.1", 0), http.server.BaseHTTPRequestHandler)
        port = server.server_address[1]
        server.server_close()
        with self.assertRaises(LinkError):
            deliver(f"/?code=c&state={STATE}", SignIn(port=port, path="/", state=STATE))


if __name__ == "__main__":
    unittest.main()
