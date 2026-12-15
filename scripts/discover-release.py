#!/usr/bin/env python3
"""Resolve the exact inputs of a MuseScore Web build and decide whether one is needed.

The result is a normalized, immutable input record:

* the upstream MuseScore Studio stable release (tag, version, release id, commit),
* the official AppImage asset per target platform (id, URL, size, SHA-256 and
  where that digest came from),
* the Selkies base image pinned by registry digest,
* a hash of every packaging input in this repository.

The record is compared with the last *successfully published* record in
release-state.json, and the published image is checked in the registry, to
decide whether a build is required.

Every upstream value is untrusted. It is parsed as JSON, validated against
strict patterns and only ever emitted as data (a JSON file and simple
``key=value`` lines for GITHUB_OUTPUT). Nothing is evaluated by a shell.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from oci_registry import INDEX_MEDIA_TYPES, Registry, RegistryAccessDenied, RegistryError, http  # noqa: E402

UPSTREAM_REPO = "musescore/MuseScore"
GITHUB_API = "https://api.github.com"
BASE_REGISTRY = "ghcr.io"
BASE_REPOSITORY = "linuxserver/baseimage-selkies"
BASE_TAG = "debiantrixie"

# Platforms the image is built for. Each one is built and tested natively on its
# own runner, and a release is published only when every platform passes.
PLATFORMS = (
    {"platform": "linux/amd64", "appimage_arch": "x86_64", "oci_arch": "amd64"},
    {"platform": "linux/arm64", "appimage_arch": "aarch64", "oci_arch": "arm64"},
)

# Files whose content determines the image or its validation. A change to any
# of them is a packaging change and triggers a rebuild.
PACKAGING_INPUTS = (
    ".dockerignore",
    ".github/workflows/build-test.yml",
    ".github/workflows/release.yml",
    ".github/workflows/selkies.yml",
    ".github/workflows/source.yml",
    "Dockerfile",
    "LICENSE",
    "SOURCE_COMPLIANCE.md",
    "THIRD_PARTY_NOTICES.md",
    "compose.yaml",
    "patches",
    "root",
    "scripts",
    "tests",
)

STABLE_TAG = re.compile(r"^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")
GIT_SHA = re.compile(r"^[0-9a-f]{40}$")
OCI_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
IMAGE_NAME = re.compile(r"^[a-z0-9]+(?:[._-][a-z0-9]+)*(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)+$")

class DiscoveryError(RuntimeError):
    """A condition that must stop the run with an actionable message."""


def log(message: str) -> None:
    print(f"[discover] {message}", file=sys.stderr, flush=True)


def github_json(path: str) -> object:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = os.environ.get("GITHUB_TOKEN", "")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    response = http(f"{GITHUB_API}{path}", headers=headers)
    try:
        return json.loads(response.body)
    except json.JSONDecodeError as error:
        raise DiscoveryError(f"GitHub API {path} returned invalid JSON: {error}") from None


def require(mapping: object, key: str, kind: type, context: str) -> object:
    if not isinstance(mapping, dict) or key not in mapping:
        raise DiscoveryError(f"{context}: field '{key}' is missing")
    value = mapping[key]
    # bool is a subclass of int; never accept it where a number is expected
    if not isinstance(value, kind) or (kind is int and isinstance(value, bool)):
        raise DiscoveryError(f"{context}: field '{key}' has unexpected type {type(value).__name__}")
    return value


# --------------------------------------------------------------------------
# Upstream release
# --------------------------------------------------------------------------

def fetch_release(tag: str | None) -> dict:
    if tag is None:
        release = github_json(f"/repos/{UPSTREAM_REPO}/releases/latest")
    else:
        if not STABLE_TAG.match(tag):
            raise DiscoveryError(f"'{tag}' is not a stable release tag of the form vX.Y.Z")
        release = github_json(f"/repos/{UPSTREAM_REPO}/releases/tags/{urllib.parse.quote(tag)}")
    if not isinstance(release, dict):
        raise DiscoveryError("upstream release response is not an object")
    context = "upstream release"
    tag_name = require(release, "tag_name", str, context)
    if require(release, "draft", bool, context) or require(release, "prerelease", bool, context):
        raise DiscoveryError(f"{tag_name} is a draft or prerelease; only stable releases are packaged")
    if not STABLE_TAG.match(tag_name):
        raise DiscoveryError(f"upstream tag '{tag_name}' is not a stable vX.Y.Z tag")
    return release


def resolve_tag_commit(tag: str) -> str:
    ref = github_json(f"/repos/{UPSTREAM_REPO}/git/ref/tags/{urllib.parse.quote(tag)}")
    obj = require(ref, "object", dict, f"tag ref {tag}")
    kind = require(obj, "type", str, f"tag ref {tag}")
    sha = require(obj, "sha", str, f"tag ref {tag}")
    for _ in range(5):
        if kind == "commit":
            break
        if kind != "tag":
            raise DiscoveryError(f"tag {tag} points to unsupported object type {kind}")
        tag_object = github_json(f"/repos/{UPSTREAM_REPO}/git/tags/{sha}")
        obj = require(tag_object, "object", dict, f"tag object {sha}")
        kind = require(obj, "type", str, f"tag object {sha}")
        sha = require(obj, "sha", str, f"tag object {sha}")
    if kind != "commit" or not GIT_SHA.match(sha):
        raise DiscoveryError(f"could not resolve tag {tag} to a commit")
    return sha


def parse_checksums(text: str) -> dict[str, str]:
    """Parse a sha256sum-style file into {file name: digest}."""
    result: dict[str, str] = {}
    for number, line in enumerate(text.splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        match = re.fullmatch(r"([0-9a-fA-F]{64}) [ *]?(\S+)", line)
        if not match:
            raise DiscoveryError(f"checksums.sha256.txt line {number} is malformed")
        name = match.group(2)
        if name in result:
            raise DiscoveryError(f"checksums.sha256.txt lists {name} twice")
        result[name] = match.group(1).lower()
    return result


def select_asset(assets: list, version: str, appimage_arch: str) -> dict:
    pattern = re.compile(
        rf"^MuseScore-Studio-{re.escape(version)}\.[0-9]+-{re.escape(appimage_arch)}\.AppImage$")
    matches = [a for a in assets if isinstance(a, dict) and isinstance(a.get("name"), str)
               and pattern.match(a["name"])]
    if len(matches) != 1:
        names = sorted(a.get("name") for a in assets if isinstance(a, dict))
        raise DiscoveryError(
            f"expected exactly one {appimage_arch} AppImage for {version}, found {len(matches)}; "
            f"assets: {names}")
    return matches[0]


def resolve_platform_assets(release: dict, version: str) -> list[dict]:
    assets = require(release, "assets", list, "upstream release")
    checksum_assets = [a for a in assets if isinstance(a, dict) and a.get("name") == "checksums.sha256.txt"]
    checksums: dict[str, str] = {}
    if len(checksum_assets) == 1:
        url = require(checksum_assets[0], "browser_download_url", str, "checksums asset")
        if not url.startswith(f"https://github.com/{UPSTREAM_REPO}/releases/download/"):
            raise DiscoveryError(f"unexpected checksums URL {url}")
        checksums = parse_checksums(http(url).body.decode("utf-8"))
    elif len(checksum_assets) > 1:
        raise DiscoveryError("upstream release has more than one checksums.sha256.txt")

    resolved = []
    for platform in PLATFORMS:
        asset = select_asset(assets, version, platform["appimage_arch"])
        context = f"asset {asset['name']}"
        name = require(asset, "name", str, context)
        url = require(asset, "browser_download_url", str, context)
        expected_url = f"https://github.com/{UPSTREAM_REPO}/releases/download/v{version}/{name}"
        if url != expected_url:
            raise DiscoveryError(f"{context}: download URL {url} is not the official {expected_url}")
        size = require(asset, "size", int, context)
        if size <= 0:
            raise DiscoveryError(f"{context}: invalid size {size}")
        if require(asset, "state", str, context) != "uploaded":
            raise DiscoveryError(f"{context}: upload is not complete")

        github_digest = asset.get("digest")
        if github_digest is not None:
            if not isinstance(github_digest, str) or not github_digest.startswith("sha256:") \
                    or not SHA256_HEX.match(github_digest[7:]):
                raise DiscoveryError(f"{context}: malformed GitHub digest {github_digest!r}")
            github_digest = github_digest[7:]

        upstream_digest = checksums.get(name)
        if upstream_digest and github_digest and upstream_digest != github_digest:
            raise DiscoveryError(
                f"{context}: upstream checksums.sha256.txt ({upstream_digest}) disagrees with "
                f"the GitHub asset digest ({github_digest})")
        if upstream_digest:
            sha256 = upstream_digest
            source = "upstream checksums.sha256.txt"
            if github_digest:
                source += " (matches GitHub release asset digest)"
        elif github_digest:
            sha256 = github_digest
            source = ("GitHub release asset digest only; upstream published no checksum for this "
                      "asset, so this is not independent authenticity verification")
        else:
            raise DiscoveryError(
                f"{context}: neither upstream checksums nor a GitHub asset digest are available; "
                "refusing to package an unverifiable binary")
        resolved.append({
            "platform": platform["platform"],
            "oci_arch": platform["oci_arch"],
            "appimage_arch": platform["appimage_arch"],
            "asset": {
                "id": require(asset, "id", int, context),
                "name": name,
                "url": url,
                "size": size,
                "sha256": sha256,
                "sha256_source": source,
            },
        })
    return resolved


# --------------------------------------------------------------------------
# Registry access (GHCR)
# --------------------------------------------------------------------------

def resolve_base_image(credentials: tuple[str, str] | None = None) -> dict:
    image = f"{BASE_REGISTRY}/{BASE_REPOSITORY}"
    log(f"Resolving {image}:{BASE_TAG} ({'authenticated' if credentials else 'anonymous'})")
    try:
        found = Registry(image, credentials).manifest(BASE_TAG)
    except RegistryAccessDenied:
        if not credentials:
            raise
        # Only this public third-party image can fall back if the job token lacks access.
        log(f"Access denied with job credentials, retrying {image} anonymously")
        found = Registry(image).manifest(BASE_TAG)
    if found is None:
        raise DiscoveryError(f"base image {BASE_REGISTRY}/{BASE_REPOSITORY}:{BASE_TAG} not found")
    digest, media_type, raw = found
    manifest = json.loads(raw)
    if media_type not in INDEX_MEDIA_TYPES:
        raise DiscoveryError(f"base image tag {BASE_TAG} is not a multi-platform index")
    available = {
        f"{m.get('platform', {}).get('os')}/{m.get('platform', {}).get('architecture')}"
        for m in manifest.get("manifests", []) if isinstance(m, dict)
    }
    for platform in PLATFORMS:
        if platform["platform"] not in available:
            raise DiscoveryError(f"base image index lacks {platform['platform']} (has {sorted(available)})")
    return {
        "registry": BASE_REGISTRY,
        "repository": BASE_REPOSITORY,
        "tag": BASE_TAG,
        "digest": digest,
        "reference": f"{BASE_REGISTRY}/{BASE_REPOSITORY}:{BASE_TAG}@{digest}",
    }


# --------------------------------------------------------------------------
# Packaging inputs
# --------------------------------------------------------------------------

def packaging_hash(repo_root: Path) -> tuple[str, int]:
    listed = subprocess.run(
        ["git", "-C", str(repo_root), "ls-files", "-z", "--", *PACKAGING_INPUTS],
        check=True, capture_output=True,
    ).stdout.split(b"\0")
    files = sorted(p.decode("utf-8") for p in listed if p)
    if not files:
        raise DiscoveryError("no tracked packaging inputs found; is this the repository root?")
    digest = hashlib.sha256()
    for relative in files:
        content = (repo_root / relative).read_bytes()
        digest.update(relative.encode("utf-8") + b"\0" + hashlib.sha256(content).hexdigest().encode() + b"\n")
    return digest.hexdigest(), len(files)


# --------------------------------------------------------------------------
# Decision
# --------------------------------------------------------------------------

def version_tuple(version: str) -> tuple[int, int, int]:
    major, minor, patch = (int(p) for p in version.split("."))
    return major, minor, patch


def canonical_id(inputs: dict) -> str:
    return hashlib.sha256(json.dumps(inputs, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def load_state(path: Path) -> dict | None:
    if not path.exists():
        raise DiscoveryError(f"{path} is missing; it must exist (initially with \"latest\": null)")
    state = json.loads(path.read_text(encoding="utf-8"))
    if state.get("schema") != 1:
        raise DiscoveryError(f"{path} has unsupported schema {state.get('schema')!r}")
    latest = state.get("latest")
    if latest is not None and not isinstance(latest, dict):
        raise DiscoveryError(f"{path}: 'latest' must be an object or null")
    return latest


def changed_components(old: dict, new: dict) -> list[str]:
    changes = []
    if old.get("upstream") != new["upstream"]:
        changes.append(f"upstream release {old.get('upstream', {}).get('tag')} -> {new['upstream']['tag']}")
    if old.get("platforms") != new["platforms"]:
        changes.append("upstream assets")
    if old.get("base_image", {}).get("digest") != new["base_image"]["digest"]:
        changes.append(f"base image digest -> {new['base_image']['digest']}")
    if old.get("packaging_inputs_sha256") != new["packaging_inputs_sha256"]:
        changes.append("packaging inputs")
    return changes or ["input record format"]


def decide(latest: dict | None, record: dict, *, force: bool, historical: bool,
           image: str, credentials: tuple[str, str] | None) -> tuple[bool, str]:
    if historical:
        return True, f"manual rebuild of historical stable release {record['inputs']['upstream']['tag']}"
    if force:
        return True, "forced rebuild requested"
    if latest is None:
        return True, "no successfully published build is recorded yet"

    published_version = latest["inputs"]["upstream"]["version"]
    new_version = record["inputs"]["upstream"]["version"]
    if version_tuple(new_version) < version_tuple(published_version):
        raise DiscoveryError(
            f"upstream latest stable {new_version} is older than the published {published_version}; "
            "refusing to move 'latest' backwards automatically. Investigate the upstream release "
            "(was it withdrawn?) and use a manual run if a downgrade is intended.")

    if latest.get("input_id") != record["input_id"]:
        return True, "inputs changed: " + "; ".join(changed_components(latest["inputs"], record["inputs"]))

    digest = latest.get("image", {}).get("digest", "")
    if not OCI_DIGEST.match(digest):
        return True, "recorded state has no valid image digest; repairing by rebuilding"
    registry = Registry(image, credentials)
    if registry.manifest(digest) is None:
        return True, f"recorded digest {digest} is missing from the registry; repairing by rebuilding"
    tagged = registry.manifest("latest")
    if tagged is None or tagged[0] != digest:
        found = tagged[0] if tagged else "nothing"
        return True, f"registry tag 'latest' points to {found}, state records {digest}; repairing by rebuilding"
    return False, f"no changes: {image}:latest is {digest} for MuseScore {published_version}"


# --------------------------------------------------------------------------

def write_outputs(path: str | None, values: dict[str, str]) -> None:
    if not path:
        return
    with open(path, "a", encoding="utf-8") as handle:
        for key, value in values.items():
            if "\n" in value or "\r" in value:
                raise DiscoveryError(f"output {key} contains a newline")
            handle.write(f"{key}={value}\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo-root", type=Path, default=Path("."))
    parser.add_argument("--state", type=Path, default=Path("release-state.json"))
    parser.add_argument("--image", required=True, help="image name without tag, lowercase")
    parser.add_argument("--upstream-tag", default="", help="optional stable tag, e.g. v4.7.8")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--no-registry-check", action="store_true",
                        help="resolve inputs only (pull request validation)")
    parser.add_argument("--output", type=Path, required=True, help="where to write the record JSON")
    args = parser.parse_args()

    if not IMAGE_NAME.match(args.image):
        raise DiscoveryError(f"image name '{args.image}' must be lowercase registry/owner/name")

    latest_release = fetch_release(None)
    latest_tag = latest_release["tag_name"]
    requested = args.upstream_tag.strip() or None
    release = latest_release if requested in (None, latest_tag) else fetch_release(requested)
    historical = release["tag_name"] != latest_tag

    tag = release["tag_name"]
    version = tag[1:]
    commit = resolve_tag_commit(tag)
    platforms = resolve_platform_assets(release, version)
    actor = os.environ.get("GITHUB_ACTOR")
    token = os.environ.get("GITHUB_TOKEN")
    credentials = (actor, token) if actor and token else None
    base_image = resolve_base_image(credentials)
    packaging_sha256, packaging_files = packaging_hash(args.repo_root.resolve())

    inputs = {
        "upstream": {
            "repository": UPSTREAM_REPO,
            "tag": tag,
            "version": version,
            "release_id": require(release, "id", int, "upstream release"),
            "commit": commit,
            "published_at": require(release, "published_at", str, "upstream release"),
            "html_url": require(release, "html_url", str, "upstream release"),
        },
        "platforms": platforms,
        "base_image": base_image,
        "packaging_inputs_sha256": packaging_sha256,
    }
    record = {"schema": 1, "input_id": canonical_id(inputs), "inputs": inputs}

    if args.no_registry_check:
        build, reason = True, "validation build (registry state not consulted)"
    else:
        latest = load_state(args.repo_root / args.state)
        build, reason = decide(latest, record, force=args.force, historical=historical,
                               image=args.image, credentials=credentials)

    args.output.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    log(f"MuseScore {version} ({tag} @ {commit[:12]}), base {base_image['digest'][:19]}..., "
        f"packaging {packaging_sha256[:12]} over {packaging_files} files")
    log(f"build={'true' if build else 'false'}: {reason}")

    write_outputs(os.environ.get("GITHUB_OUTPUT"), {
        "build": "true" if build else "false",
        "reason": reason,
        "version": version,
        "tag": tag,
        "promote_latest": "false" if historical else "true",
        "input_id": record["input_id"],
        "record": json.dumps(record, sort_keys=True, separators=(",", ":")),
    })
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write("## Release discovery\n\n")
            handle.write(f"| Item | Value |\n| --- | --- |\n")
            handle.write(f"| Upstream | [{tag}]({inputs['upstream']['html_url']}) (`{commit}`) |\n")
            for p in platforms:
                handle.write(f"| {p['platform']} asset | `{p['asset']['name']}` sha256 `{p['asset']['sha256']}` "
                             f"({p['asset']['sha256_source']}) |\n")
            handle.write(f"| Base image | `{base_image['reference']}` |\n")
            handle.write(f"| Packaging inputs | `{packaging_sha256}` ({packaging_files} files) |\n")
            handle.write(f"| Build | **{'yes' if build else 'no'}** — {reason} |\n")
            handle.write(f"| Promote `latest` | {'no (historical release)' if historical else 'yes, if all gates pass'} |\n\n")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (DiscoveryError, RegistryError) as error:
        print(f"::error title=Release discovery failed::{error}", file=sys.stderr)
        sys.exit(1)
