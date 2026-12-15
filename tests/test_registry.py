"""Exercise release discovery and the HTTP retry policy without network calls or sleeps."""

from __future__ import annotations

import base64
import hashlib
import importlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import call, patch
from urllib.error import HTTPError
from urllib.response import addinfourl

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import oci_registry as oci  # noqa: E402

discover = importlib.import_module("discover-release")
URL = "https://ghcr.io/v2/linuxserver/baseimage-selkies/manifests/debiantrixie"
CREDS = ("runner", "job-token")
INDEX = json.dumps({
    "mediaType": oci.INDEX_MEDIA_TYPES[0],
    "manifests": [{"platform": {"os": "linux", "architecture": arch}} for arch in ("amd64", "arm64")],
}).encode()


def ok(body: bytes = b'{"token":"pull-token"}') -> addinfourl:
    return addinfourl(io.BytesIO(body), {}, URL, 200)


def error(status: int, **headers: str) -> HTTPError:
    return HTTPError(URL, status, "test", headers, io.BytesIO())


class RegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.open = self.enterContext(patch("urllib.request.urlopen"))
        self.sleep = self.enterContext(patch("time.sleep"))
        self.enterContext(patch("random.uniform", return_value=1.0))
        self.logs = self.enterContext(patch("sys.stderr", new_callable=io.StringIO))

    def test_ci_authenticates_base_lookup_even_when_skipping_published_image_check(self) -> None:
        self.open.side_effect = [ok(), ok(INDEX)]
        output = Path(self.enterContext(tempfile.TemporaryDirectory())) / "record.json"
        args = ["discover-release.py", "--no-registry-check", "--image", "ghcr.io/owner/musescore-web",
                "--output", str(output)]
        release = {"tag_name": "v1.2.3", "id": 1, "published_at": "today", "html_url": "https://github.com"}
        with (patch.dict(os.environ, {"GITHUB_ACTOR": CREDS[0], "GITHUB_TOKEN": CREDS[1]}, clear=True),
              patch.object(sys, "argv", args), patch.object(discover, "fetch_release", return_value=release),
              patch.object(discover, "resolve_tag_commit", return_value="a" * 40),
              patch.object(discover, "resolve_platform_assets", return_value=[]),
              patch.object(discover, "packaging_hash", return_value=("b" * 64, 1))):
            self.assertEqual(discover.main(), 0)
        token, manifest = [c.args[0] for c in self.open.call_args_list]
        basic = "Basic " + base64.b64encode(b"runner:job-token").decode()
        self.assertEqual(token.get_header("Authorization"), basic)
        self.assertEqual(manifest.full_url, URL)
        self.assertEqual(manifest.get_header("Authorization"), "Bearer pull-token")
        record = output.read_text(encoding="utf-8")
        self.assertEqual(json.loads(record)["inputs"]["base_image"]["digest"],
                         "sha256:" + hashlib.sha256(INDEX).hexdigest())
        for secret in (CREDS[1], basic, "pull-token"):
            self.assertNotIn(secret, record + self.logs.getvalue())

    def test_local_lookup_without_credentials(self) -> None:
        self.open.side_effect = [ok(), ok(INDEX)]
        discover.resolve_base_image()
        self.assertIsNone(self.open.call_args_list[0].args[0].get_header("Authorization"))

    def test_public_base_can_fall_back_on_denied_token_or_manifest(self) -> None:
        for denied in ([error(403)], [ok(), error(401)]):
            with self.subTest(requests=len(denied)):
                self.open.side_effect = [*denied, ok(), ok(INDEX)]
                discover.resolve_base_image(CREDS)
                self.assertIsNone(self.open.call_args_list[-2].args[0].get_header("Authorization"))
                self.sleep.assert_not_called()

    def test_access_denied_for_our_image_stops_immediately(self) -> None:
        self.open.side_effect = [error(403)]
        with self.assertRaises(oci.RegistryAccessDenied):
            oci.Registry("ghcr.io/owner/musescore-web", CREDS).manifest("latest")
        self.sleep.assert_not_called()

    def test_throttled_manifest_recovers_with_same_credentials(self) -> None:
        self.open.side_effect = [ok(), error(429), error(429), ok(INDEX)]
        base = discover.resolve_base_image(CREDS)
        self.assertEqual(base["digest"], "sha256:" + hashlib.sha256(INDEX).hexdigest())
        self.assertEqual(self.sleep.call_args_list, [call(16), call(31)])
        self.assertEqual(self.open.call_args_list[-1].args[0].get_header("Authorization"), "Bearer pull-token")

    def test_repeated_throttling_keeps_auth_and_does_not_fall_back(self) -> None:
        self.open.side_effect = [ok(), *(error(429) for _ in range(5))]
        with self.assertRaisesRegex(oci.RegistryError, "after 5 attempts: HTTP 429"):
            discover.resolve_base_image(CREDS)
        self.assertEqual(self.sleep.call_args_list, [call(16), call(31), call(61), call(121)])
        for request in self.open.call_args_list[1:]:
            self.assertEqual(request.args[0].get_header("Authorization"), "Bearer pull-token")

    def test_retry_after_seconds_and_date_override_shorter_backoff(self) -> None:
        self.open.side_effect = [error(429, **{"Retry-After": "150"}),
                                 error(403, **{"Retry-After": "Thu, 01 Jan 1970 00:06:00 GMT"}), ok()]
        with patch("time.time", return_value=260):
            self.assertEqual(oci.http(URL).status, 200)
        self.assertEqual(self.sleep.call_args_list, [call(151), call(101)])

    def test_excessive_retry_after_stops_instead_of_retrying_early(self) -> None:
        self.open.side_effect = [error(429, **{"Retry-After": "300"}), error(429, **{"Retry-After": "200"})]
        with self.assertRaisesRegex(oci.RegistryError, "exceeds remaining retry budget"):
            oci.http(URL)
        self.sleep.assert_called_once_with(301)

    def test_other_transient_failures_keep_short_retries(self) -> None:
        self.open.side_effect = [error(503, **{"Retry-After": "bad"}), TimeoutError(), ok()]
        self.assertEqual(oci.http(URL).status, 200)
        self.assertEqual(self.sleep.call_args_list, [call(2), call(4)])
