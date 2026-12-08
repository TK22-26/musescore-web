#!/usr/bin/env python3
"""Publish the Corresponding Source for an image build as GitHub releases.

* ``source-musescore-X.Y.Z`` (one per upstream MuseScore version) holds the
  bundle produced by collect-source.py. Each image build attaches its own small
  files (packaging source archive, SBOM, component inventory).
* Shared components listed in the bundle manifest (Qt, 1.3 GB) are mirrored
  once per component version in their own release, e.g. ``source-qt-6.10.2``,
  after verifying the download against the upstream SHA-256 and MD5.

Idempotent and fail-closed:

* missing release: created with every file;
* existing release: its source-manifest.json must describe the same sources,
  every asset GitHub holds must match the recorded SHA-256, and missing assets
  are uploaded only if the freshly collected file matches the recorded checksum;
* ``--expect-qt-version`` (read from the tested image) must equal the Qt version
  whose source is referenced, so the published source matches the binaries.

Requires the GitHub CLI with GH_TOKEN and GITHUB_REPOSITORY in the environment.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

IDENTITY_FIELDS = ("file", "kind", "name", "repository", "commit", "url", "tag", "version", "declared_sha256")
SHARED_FIELDS = ("name", "version", "file", "url", "sha256", "md5", "release_tag")


class PublishError(RuntimeError):
    pass


def log(message: str) -> None:
    print(f"[source-release] {message}", file=sys.stderr, flush=True)


def gh(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(["gh", *args], capture_output=True, text=True, check=False)
    if check and result.returncode != 0:
        raise PublishError(f"gh {' '.join(args[:3])} failed: {result.stderr.strip()[:1000]}")
    return result


def get_release(repo: str, tag: str) -> dict | None:
    result = gh("api", f"repos/{repo}/releases/tags/{tag}", check=False)
    if result.returncode == 0:
        return json.loads(result.stdout)
    if "Not Found" in result.stderr or "HTTP 404" in result.stderr:
        return None
    raise PublishError(f"could not query release {tag}: {result.stderr.strip()}")


def create_release(repo: str, tag: str, target: str, title: str, notes: str, files: list[Path]) -> dict:
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as handle:
        handle.write(notes)
    gh("release", "create", tag, "--repo", repo, "--target", target, "--latest=false",
       "--title", title, "--notes-file", handle.name, *(str(f) for f in files))
    log(f"created {tag} with {len(files)} files")
    release = get_release(repo, tag)
    if release is None:
        raise PublishError(f"{tag} not visible after creation")
    return release


def require_digest(release: dict, name: str, sha256: str) -> bool:
    """True if the asset exists with the expected digest; False if absent; error if different."""
    for asset in release.get("assets", []):
        if asset["name"] == name:
            if asset.get("digest") != f"sha256:{sha256}":
                raise PublishError(f"{release['tag_name']}/{name} has digest {asset.get('digest') or 'unknown'}, "
                                   f"expected sha256:{sha256}")
            return True
    return False


def sha256_md5(path: Path) -> tuple[str, str]:
    sha, md5 = hashlib.sha256(), hashlib.md5()  # noqa: S324 - MD5 only to match Qt's published list
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            sha.update(chunk)
            md5.update(chunk)
    return sha.hexdigest(), md5.hexdigest()


def download_verified(url: str, target: Path, sha256: str, md5: str) -> None:
    subprocess.run(["curl", "--fail", "--silent", "--show-error", "--location", "--proto", "=https",
                    "--proto-redir", "=https", "--tlsv1.2", "--retry", "5", "--retry-all-errors",
                    "-o", str(target), url], check=True)
    actual_sha, actual_md5 = sha256_md5(target)
    if actual_sha != sha256 or actual_md5 != md5:
        raise PublishError(f"{url}: sha256 {actual_sha} / md5 {actual_md5} do not match the published "
                           f"{sha256} / {md5}")


def ensure_shared(repo: str, target: str, component: dict) -> str:
    tag, name = component["release_tag"], component["file"]
    release = get_release(repo, tag)
    if release is not None and require_digest(release, name, component["sha256"]):
        log(f"{tag}/{name} already published with the expected digest")
        return release["html_url"]
    with tempfile.TemporaryDirectory(dir=os.environ.get("RUNNER_TEMP")) as tmp:
        path = Path(tmp) / name
        log(f"mirroring {component['url']}")
        download_verified(component["url"], path, component["sha256"], component["md5"])
        if release is None:
            notes = (f"Complete source release of {component['name']} {component['version']}, mirrored from "
                     f"{component['url']} and verified against the upstream SHA-256 `{component['sha256']}` and "
                     f"MD5 `{component['md5']}`.\n\n{component['provenance']}\n\n"
                     "Referenced by the `source-musescore-*` releases whose images contain these binaries.\n")
            release = create_release(repo, tag, target, f"Source for {component['name']} {component['version']}",
                                     notes, [path])
        else:
            gh("release", "upload", tag, "--repo", repo, str(path))
            release = get_release(repo, tag)
    if not require_digest(release, name, component["sha256"]):
        raise PublishError(f"{tag}/{name} missing after upload")
    return release["html_url"]


def identity(manifest: dict) -> dict:
    return {
        "upstream": manifest["upstream"],
        "files": sorted(({k: e.get(k) for k in IDENTITY_FIELDS} for e in manifest["files"]), key=lambda e: e["file"]),
        "shared": sorted(({k: s.get(k) for k in SHARED_FIELDS} for s in manifest["shared"]), key=lambda s: s["name"]),
    }


def asset_name(relative: str) -> str:
    # release assets are flat; keep the deps/ prefix readable
    return relative.replace("/", "--")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--tag", required=True)
    parser.add_argument("--bundle", type=Path, required=True, help="output directory of collect-source.py")
    parser.add_argument("--target", required=True, help="packaging commit the release tags point at")
    parser.add_argument("--expect-qt-version", required=True, help="Qt version found in the tested image")
    parser.add_argument("--extra", type=Path, action="append", default=[], help="per-build file to attach")
    args = parser.parse_args()

    repo = os.environ["GITHUB_REPOSITORY"]
    manifest = json.loads((args.bundle / "source-manifest.json").read_text(encoding="utf-8"))
    version = manifest["upstream"]["version"]

    qt = [s for s in manifest["shared"] if s["name"] == "Qt"]
    if len(qt) != 1 or qt[0]["version"] != args.expect_qt_version:
        raise PublishError(f"image contains Qt {args.expect_qt_version} but the source bundle references "
                           f"{[s['version'] for s in qt]}; the published source would not match the binaries")

    shared_urls = {s["release_tag"]: ensure_shared(repo, args.target, s) for s in manifest["shared"]}

    local = {asset_name(e["file"]): (args.bundle / e["file"], e["sha256"]) for e in manifest["files"]}
    local["source-manifest.json"] = (args.bundle / "source-manifest.json", None)
    local["SHA256SUMS"] = (args.bundle / "SHA256SUMS", None)

    release = get_release(repo, args.tag)
    if release is None:
        shared_lines = "".join(f"* {s['name']} {s['version']}: {shared_urls[s['release_tag']]} "
                               f"(`{s['file']}`, SHA-256 `{s['sha256']}`)\n" for s in manifest["shared"])
        notes = (
            f"Complete corresponding source for the MuseScore Studio {version} binaries redistributed in the "
            f"unofficial MuseScore Web container images.\n\n"
            f"* Upstream: {manifest['upstream']['repository']} tag `{manifest['upstream']['tag']}` "
            f"(commit `{manifest['upstream']['commit']}`)\n"
            f"* Every source the upstream build downloads, collected recursively, and PipeWire for the bundled "
            f"fallback library (see `source-manifest.json`)\n"
            f"{shared_lines}"
            f"* `SHA256SUMS` covers every file; per-build packaging sources, SBOMs and component inventories "
            f"are attached as `musescore-web-*` files.\n\n"
            f"See SOURCE_COMPLIANCE.md in the repository for what is and is not included and why.\n")
        staged = Path(tempfile.mkdtemp())
        files = []
        for name, (path, _) in sorted(local.items()):
            link = staged / name
            link.symlink_to(path.resolve())
            files.append(link)
        release = create_release(repo, args.tag, args.target, f"Source for MuseScore Studio {version}", notes, files)
    else:
        log(f"{args.tag} exists; verifying")

    assets = {a["name"]: a for a in release.get("assets", [])}
    if "source-manifest.json" not in assets:
        raise PublishError(f"{args.tag} exists without source-manifest.json; repair it manually")
    with tempfile.TemporaryDirectory() as tmp:
        gh("release", "download", args.tag, "--repo", repo, "--pattern", "source-manifest.json", "--dir", tmp)
        published = json.loads((Path(tmp) / "source-manifest.json").read_text(encoding="utf-8"))
    if identity(published) != identity(manifest):
        raise PublishError(f"{args.tag} already describes different sources than this run collected; "
                           "investigate before publishing (did the upstream tag or a dependency move?)")

    for entry in published["files"]:
        name = asset_name(entry["file"])
        if not require_digest(release, name, entry["sha256"]):
            path, collected = local[name]
            if collected != entry["sha256"]:
                raise PublishError(f"{name} is missing from {args.tag} and the re-collected file differs")
            gh("release", "upload", args.tag, "--repo", repo, str(path))
            log(f"restored missing asset {name}")

    for extra in args.extra:
        gh("release", "upload", args.tag, "--repo", repo, "--clobber", str(extra))
        log(f"attached {extra.name}")

    url = release["html_url"]
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as handle:
            handle.write(f"url={url}\n")
    print(url)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (PublishError, subprocess.CalledProcessError) as error:
        print(f"::error title=Source release failed::{error}", file=sys.stderr)
        sys.exit(1)
