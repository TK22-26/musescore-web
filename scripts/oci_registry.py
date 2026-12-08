"""Minimal HTTPS and OCI registry client shared by the release scripts.

Only the standard library is used. All requests have timeouts and bounded
retries for transient failures (network errors, HTTP 429 and 5xx, GitHub
rate limits); other failures raise RegistryError with an actionable message.
"""

from __future__ import annotations

import base64
import hashlib
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

INDEX_MEDIA_TYPES = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
)
MANIFEST_MEDIA_TYPES = (
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
)

HTTP_TIMEOUT = 60
MAX_ATTEMPTS = 5


class RegistryError(RuntimeError):
    """A condition that must stop the run with an actionable message."""


@dataclass(frozen=True)
class HttpResponse:
    status: int
    headers: dict[str, str]
    body: bytes


def log(message: str) -> None:
    print(f"[registry] {message}", file=sys.stderr, flush=True)


def http(url: str, *, method: str = "GET", headers: dict[str, str] | None = None,
         data: bytes | None = None, allow_status: tuple[int, ...] = ()) -> HttpResponse:
    """HTTPS request with bounded retries for transient failures.

    A status listed in ``allow_status`` is returned to the caller instead of
    raising, so callers can treat e.g. 404 as an answer rather than an error.
    """
    if urllib.parse.urlparse(url).scheme != "https":
        raise RegistryError(f"refusing non-HTTPS URL {url}")
    request_headers = {"User-Agent": "musescore-web-release"}
    request_headers.update(headers or {})
    delay = 2.0
    last_problem = ""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        request = urllib.request.Request(url, method=method, headers=request_headers, data=data)
        try:
            with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
                return HttpResponse(response.status,
                                    {k.lower(): v for k, v in response.headers.items()},
                                    response.read())
        except urllib.error.HTTPError as error:
            body = error.read()
            response_headers = {k.lower(): v for k, v in error.headers.items()}
            if error.code in allow_status:
                return HttpResponse(error.code, response_headers, body)
            rate_limited = error.code == 429 or (
                error.code == 403 and (response_headers.get("x-ratelimit-remaining") == "0"
                                       or "rate limit" in body.decode("utf-8", "replace").lower()))
            if not (rate_limited or error.code >= 500):
                raise RegistryError(
                    f"{method} {url} failed with HTTP {error.code}: "
                    f"{body[:300].decode('utf-8', 'replace')}") from None
            last_problem = f"HTTP {error.code}"
            retry_after = response_headers.get("retry-after", "")
            if retry_after.isdigit():
                delay = max(delay, min(float(retry_after), 120.0))
        except (urllib.error.URLError, TimeoutError, ConnectionError) as error:
            last_problem = f"{type(error).__name__}: {error}"
        if attempt < MAX_ATTEMPTS:
            log(f"{method} {url}: {last_problem}; retry {attempt}/{MAX_ATTEMPTS - 1} in {delay:.0f}s")
            time.sleep(delay)
            delay = min(delay * 2, 120.0)
    raise RegistryError(f"{method} {url} failed after {MAX_ATTEMPTS} attempts: {last_problem}")


class Registry:
    """Token-authenticated access to one repository on an OCI registry such as ghcr.io."""

    def __init__(self, image: str, credentials: tuple[str, str] | None = None, push: bool = False) -> None:
        registry, _, repository = image.partition("/")
        if not registry or not repository:
            raise RegistryError(f"image '{image}' must be registry/namespace/name")
        self.registry = registry
        self.repository = repository
        self.credentials = credentials
        self.actions = "pull,push" if push else "pull"
        self._token: str | None = None

    def _bearer(self) -> str:
        if self._token is None:
            query = urllib.parse.urlencode(
                {"scope": f"repository:{self.repository}:{self.actions}", "service": self.registry})
            headers = {}
            if self.credentials:
                raw = f"{self.credentials[0]}:{self.credentials[1]}".encode()
                headers["Authorization"] = "Basic " + base64.b64encode(raw).decode()
            response = http(f"https://{self.registry}/token?{query}", headers=headers, allow_status=(401, 403))
            if response.status != 200:
                raise RegistryError(
                    f"registry token for {self.registry}/{self.repository} refused (HTTP {response.status})")
            token = json.loads(response.body).get("token")
            if not isinstance(token, str) or not token:
                raise RegistryError(f"registry token response for {self.repository} has no token")
            self._token = token
        return self._token

    def manifest(self, reference: str) -> tuple[str, str, bytes] | None:
        """Return (digest, media type, raw bytes) for a tag or digest, or None if absent."""
        response = http(
            f"https://{self.registry}/v2/{self.repository}/manifests/{reference}",
            headers={"Authorization": f"Bearer {self._bearer()}",
                     "Accept": ", ".join(INDEX_MEDIA_TYPES + MANIFEST_MEDIA_TYPES)},
            allow_status=(404,),
        )
        if response.status == 404:
            return None
        digest = "sha256:" + hashlib.sha256(response.body).hexdigest()
        header_digest = response.headers.get("docker-content-digest")
        if header_digest and header_digest != digest:
            raise RegistryError(f"{self.repository}:{reference} digest header {header_digest} != body {digest}")
        if reference.startswith("sha256:") and reference != digest:
            raise RegistryError(f"{self.repository}@{reference} returned content with digest {digest}")
        media_type = json.loads(response.body).get("mediaType") or response.headers.get("content-type", "")
        return digest, media_type, response.body

    def blob(self, digest: str) -> bytes:
        response = http(f"https://{self.registry}/v2/{self.repository}/blobs/{digest}",
                        headers={"Authorization": f"Bearer {self._bearer()}"})
        if "sha256:" + hashlib.sha256(response.body).hexdigest() != digest:
            raise RegistryError(f"blob {digest} content does not match its digest")
        return response.body

    def put_manifest(self, tag: str, media_type: str, body: bytes) -> str:
        response = http(
            f"https://{self.registry}/v2/{self.repository}/manifests/{tag}",
            method="PUT", data=body,
            headers={"Authorization": f"Bearer {self._bearer()}", "Content-Type": media_type},
        )
        if response.status not in (200, 201):
            raise RegistryError(f"PUT {self.repository}:{tag} returned HTTP {response.status}")
        return response.headers.get("docker-content-digest", "")
