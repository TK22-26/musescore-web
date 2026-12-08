#!/usr/bin/env python3
"""Collect the Corresponding Source for one upstream MuseScore Studio release.

GitHub's automatic "Source code" archives are not enough: the official Linux
build downloads further sources at configure time (FetchContent, the
musescore/muse_deps archives, and the dependencies of those dependencies),
builds PipeWire from a separate tarball for its fallback library, and links
against prebuilt Qt binaries. This script assembles a complete, checksummed
bundle:

* the upstream tree at the exact tagged commit, with any git submodules,
* every source the CMake build fetches, followed recursively,
* the PipeWire release the Linux CI builds the bundled fallback library from,
* a reference (URL, SHA-256, MD5) to the Qt source release matching the Qt
  version the Linux CI installs; publish-source-release.py mirrors it once per
  Qt version because it is 1.3 GB,
* source-manifest.json and SHA256SUMS describing all of it.

It fails closed: a fetch statement it does not recognise (in CMake files or in
the Linux CI shell scripts), an unpinned dependency or a checksum mismatch stops
the run so that a human reviews the change instead of a bundle silently going
incomplete.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

UPSTREAM_URL = "https://github.com/musescore/MuseScore.git"

# Fetch statements that are deliberately not mirrored, keyed by
# (project, path relative to that project, dependency name). "MuseScore" is the
# upstream tree; other projects are dependencies the collector followed.
EXCLUDED = {
    ("MuseScore", "src/framework/cmake/MuseFetchDependencies.cmake", "musescore_prebuild_win_deps"):
        "Windows-only prebuilt libraries (guarded by if(OS_IS_WIN)); not used by the Linux AppImage",
    ("MuseScore", "src/framework/global/thirdparty/kors_async/tests/CMakeLists.txt", "googletest"):
        "unit-test framework for a test target; not built into the AppImage",
    ("MuseScore", "src/framework/global/thirdparty/kors_rpcqueue/tests/CMakeLists.txt", "googletest"):
        "unit-test framework for a test target; not built into the AppImage",
    ("MuseScore", "src/framework/audio/thirdparty/fluidsynth/fluidsynth-2.3.3/src/CMakeLists.txt", "gentables"):
        "ExternalProject that builds a helper from sources already in the tree; downloads nothing",
    ("MuseScore", "src/framework/audio/driver/platform/win/asio/asiosdk/CMakeLists.txt", "file(DOWNLOAD)"):
        "Windows-only ASIO SDK; not used by the Linux AppImage",
    ("MuseScore", "buildscripts/ci/checkcodestyle/download_tools.cmake", "file(DOWNLOAD)"):
        "code-style tooling for CI; not part of the application build",
    ("json_schema_validator", ".distro/tests/import/FetchContent/CMakeLists.txt", "nlohmann_json_schema_validator"):
        "packaging self-test of json-schema-validator that fetches itself; not part of any build",
    ("json_schema_validator", "CMakeLists.txt", "nlohmann_json"):
        "guarded by if(NOT TARGET nlohmann_json); mnxdom declares nlohmann_json first (collected above), "
        "so this fallback fetch is not taken",
}

# Data downloaded by the build that is recorded but not mirrored.
RECORDED_DATA = {
    ("MuseScore", "buildscripts/cmake/DownloadSoundFont.cmake", "file(DOWNLOAD)"):
        "MS Basic SoundFont (sample data under its own MIT license, shipped as-is in the AppImage); "
        "see share/sound in the upstream tree and the MS_Basic_License.md published alongside it",
}

# Every download statement in the upstream Linux CI shell scripts, keyed by
# (script path, statement text with surrounding whitespace removed). A changed
# or new statement fails the run until it is reviewed here.
LINUX_CI_DIR = "buildscripts/ci/linux"
SHELL_FETCHES = {
    ("buildscripts/ci/linux/setup.sh", 'wget -q --show-progress -O pw.tar.gz "${pw_url}"'):
        ("collected", "PipeWire source for the bundled fallback libpipewire-0.3.so.0; collected from its git tag"),
    ("buildscripts/ci/linux/setup.sh", "git clone https://github.com/emscripten-core/emsdk.git $BUILD_TOOLS/emsdk"):
        ("excluded", "Emscripten toolchain for the WebAssembly build only; not used by the Linux AppImage"),
    ("buildscripts/ci/linux/tools/make_appimage.sh", 'curl "${url}" -O -L'):
        ("excluded", "body of download_appimage_release(); each call is reviewed separately below"),
    ("buildscripts/ci/linux/tools/make_appimage.sh", "download_appimage_release AppImage/appimagetool appimagetool continuous"):
        ("excluded", "AppImage packaging tool; its runtime stub is part of the .AppImage file but the image "
                     "extracts the payload and does not ship it"),
    ("buildscripts/ci/linux/tools/make_appimage.sh", 'download_appimage_release "linuxdeploy/$1" "$1" continuous'):
        ("excluded", "linuxdeploy and linuxdeploy-plugin-qt packaging tools; not shipped"),
    ("buildscripts/ci/linux/tools/make_appimage.sh",
     "download_appimage_release AppImageCommunity/AppImageUpdate appimageupdatetool continuous"):
        ("excluded", "AppImage self-updater bundled as appimageupdatetool.AppDir; the Dockerfile deletes it "
                     "because containers are updated by image, so it is not distributed"),
}
SHELL_FETCH = re.compile(r"\b(?:wget|curl)\s+\S|\bgit\s+clone\s|^download_appimage_release\s")

# How the upstream Linux CI provides Qt and PipeWire. If these patterns stop
# matching, the build changed and the collector must be reviewed.
QT_INSTALL = re.compile(
    r"uses:\s*jurplel/install-qt-action@\S+\s+with:\s+version:\s*([0-9]+\.[0-9]+\.[0-9]+)\s", re.S)
QT_MODULES = re.compile(r"uses:\s*jurplel/install-qt-action@\S+\s+with:.*?modules:\s*'([^']*)'", re.S)
PW_VERSION = re.compile(r'^\s*pw_version="([0-9]+\.[0-9]+\.[0-9]+)"\s*$', re.M)
PW_URL = 'pw_url="https://gitlab.freedesktop.org/pipewire/pipewire/-/archive/${pw_version}/pipewire-${pw_version}.tar.gz"'
PIPEWIRE_GIT = "https://gitlab.freedesktop.org/pipewire/pipewire.git"
QT_SOURCE_ROOTS = ("https://download.qt.io/official_releases/qt", "https://download.qt.io/archive/qt")

# License, copyright and notice files to ship with the binaries. Over-inclusion
# is harmless; a missed notice is not, so the pattern is deliberately broad.
NOTICE_FILE = re.compile(
    r"^(?:licen[cs]e|copying|copyright|notice|authors|patents|ofl|unlicense)(?:[._-].*)?$"
    r"|.*[_-]licen[cs]e\.(?:md|txt)$"
    r"|^(?:ftl|l?gpl(?:v?[0-9.]+)?|bsd|mit|apache|mpl)(?:[._-][^/]*)?\.(?:txt|md)$",
    re.I)
NOTICE_DIR = re.compile(r"^licen[cs]es?$", re.I)  # REUSE-style LICENSES/ directories

FETCH_DECLARE = re.compile(r"FetchContent_Declare\s*\(\s*([A-Za-z0-9_.+-]+)(.*?)\)", re.S)
EXTERNAL_PROJECT = re.compile(r"ExternalProject_Add\s*\(\s*([A-Za-z0-9_.+-]+)", re.S)
FILE_DOWNLOAD = re.compile(r"file\s*\(\s*DOWNLOAD\b", re.S | re.I)
SET_VAR = re.compile(r"set\s*\(\s*([A-Za-z0-9_]+)\s+\"?([^\s\")]+)\"?\s*\)", re.I)
MUSE_DEPS_REMOTE = re.compile(r"set\s*\(\s*remote_url\s+\$\{REMOTE_ROOT_URL\}/([A-Za-z0-9_.+-]+)/([A-Za-z0-9_.+-]+)\s*\)")
MUSE_DEPS_ROOT = re.compile(r"set\s*\(\s*REMOTE_ROOT_URL\s+(https://raw\.githubusercontent\.com/musescore/muse_deps/[A-Za-z0-9_.-]+)\s*\)")
MUSE_DEPS_NAME = re.compile(r"set\s*\(\s*name\s+\"([A-Za-z0-9_.+-]+)\"\s*\)")
GIT_SHA = re.compile(r"^[0-9a-f]{40}$")


class CollectError(RuntimeError):
    pass


def log(message: str) -> None:
    print(f"[collect-source] {message}", file=sys.stderr, flush=True)


def run(*args: str, cwd: Path | None = None) -> str:
    result = subprocess.run(args, cwd=cwd, check=False, capture_output=True, text=True)
    if result.returncode != 0:
        raise CollectError(f"{' '.join(args)} failed ({result.returncode}): {result.stderr.strip()[:2000]}")
    return result.stdout


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download(url: str, target: Path) -> None:
    if urllib.parse.urlparse(url).scheme != "https":
        raise CollectError(f"refusing non-HTTPS download {url}")
    last = ""
    for attempt in range(1, 6):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "musescore-web-collect-source"})
            with urllib.request.urlopen(request, timeout=300) as response, target.open("wb") as handle:
                shutil.copyfileobj(response, handle)
            return
        except Exception as error:  # noqa: BLE001 - retried and re-raised below
            last = f"{type(error).__name__}: {error}"
            log(f"download {url} attempt {attempt} failed: {last}")
    raise CollectError(f"could not download {url}: {last}")


def fetch_text(url: str) -> str:
    """Small HTTPS text fetch without retries-on-404 (absence is an answer)."""
    if urllib.parse.urlparse(url).scheme != "https":
        raise CollectError(f"refusing non-HTTPS URL {url}")
    request = urllib.request.Request(url, headers={"User-Agent": "musescore-web-collect-source"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.read(1 << 20).decode("utf-8")
    except urllib.error.HTTPError as error:
        raise CollectError(f"{url}: HTTP {error.code}") from None
    except (urllib.error.URLError, TimeoutError) as error:
        raise CollectError(f"{url}: {error}") from None


def checkout(url: str, commit: str, target: Path) -> int:
    """Shallow checkout of an exact commit including submodules; returns the commit time."""
    if not GIT_SHA.match(commit):
        raise CollectError(f"{url}: '{commit}' is not a full commit hash")
    target.mkdir(parents=True)
    run("git", "init", "-q", str(target))
    run("git", "-C", str(target), "remote", "add", "origin", url)
    run("git", "-C", str(target), "fetch", "-q", "--depth", "1", "origin", commit)
    run("git", "-C", str(target), "-c", "advice.detachedHead=false", "checkout", "-q", "FETCH_HEAD")
    head = run("git", "-C", str(target), "rev-parse", "HEAD").strip()
    if head != commit:
        raise CollectError(f"{url}: checked out {head}, expected {commit}")
    if (target / ".gitmodules").exists():
        run("git", "-C", str(target), "submodule", "update", "--init", "--recursive", "--depth", "1")
    return int(run("git", "-C", str(target), "log", "-1", "--format=%ct").strip())


def deterministic_tar(source_dir: Path, prefix: str, mtime: int, target: Path) -> None:
    """Reproducible tar.xz of a checkout, without VCS metadata."""
    staging = source_dir.parent / prefix
    if staging != source_dir:
        source_dir.rename(staging)
    try:
        tar = subprocess.Popen(
            ["tar", "--sort=name", f"--mtime=@{mtime}", "--owner=0", "--group=0", "--numeric-owner",
             "--exclude-vcs", "--pax-option=exthdr.name=%d/PaxHeaders/%f,delete=atime,delete=ctime",
             "-C", str(staging.parent), "-cf", "-", prefix],
            stdout=subprocess.PIPE)
        with target.open("wb") as handle:
            xz = subprocess.run(["xz", "-T0", "-6", "-c"], stdin=tar.stdout, stdout=handle, check=False)
        tar.stdout.close()
        if tar.wait() != 0 or xz.returncode != 0:
            raise CollectError(f"creating {target.name} failed")
    finally:
        if staging != source_dir:
            staging.rename(source_dir)


def resolve_vars(text: str, values: dict[str, str], context: str) -> str:
    def substitute(match: re.Match) -> str:
        name = match.group(1)
        if name not in values:
            raise CollectError(f"{context}: cannot resolve ${{{name}}}")
        return values[name]
    return re.sub(r"\$\{([A-Za-z0-9_]+)\}", substitute, text)


def ls_remote_tag(url: str, tag: str) -> str:
    output = run("git", "ls-remote", url, f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}")
    refs = dict(reversed(line.split("\t")) for line in output.splitlines() if "\t" in line)
    commit = refs.get(f"refs/tags/{tag}^{{}}") or refs.get(f"refs/tags/{tag}")
    if not commit or not GIT_SHA.match(commit):
        raise CollectError(f"{url}: '{tag}' is neither a commit hash nor a tag; dependency is not pinned")
    return commit


class Collector:
    def __init__(self, out_dir: Path, work_dir: Path, notices_dir: Path) -> None:
        self.out_dir = out_dir
        self.deps_dir = out_dir / "deps"
        self.deps_dir.mkdir(parents=True, exist_ok=True)
        self.work_dir = work_dir
        self.notices_dir = notices_dir
        self.entries: list[dict] = []
        self.excluded: list[dict] = []
        self.recorded: list[dict] = []
        self.notices: list[dict] = []
        self.seen: set[str] = set()

    def add_file(self, path: Path, **metadata: object) -> None:
        entry = {"file": str(path.relative_to(self.out_dir)).replace("\\", "/"),
                 "sha256": sha256_file(path), "size": path.stat().st_size}
        entry.update(metadata)
        self.entries.append(entry)

    def collect_notices(self, root: Path, project: str, origin: str) -> None:
        """Copy every license/notice file of one source tree to NOTICES_DIR/<project>/."""
        found = 0
        for path in sorted(root.rglob("*")):
            relative = str(path.relative_to(root)).replace("\\", "/")
            # hidden paths hold VCS and CI metadata, not shipped code (and artifact uploads drop them)
            if any(part.startswith(".") for part in relative.split("/")):
                continue
            if not path.is_file() or path.is_symlink():
                continue
            if not (NOTICE_FILE.match(path.name) or NOTICE_DIR.match(path.parent.name)):
                continue
            target = self.notices_dir / project / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
            self.notices.append({"project": project, "origin": origin, "path": relative,
                                 "sha256": sha256_file(target)})
            found += 1
        if found == 0:
            raise CollectError(f"{project} ({origin}) contains no license or notice file; review it manually")
        log(f"{project}: {found} notice files")

    # -- dependency handlers --------------------------------------------

    def git_dependency(self, name: str, url: str, ref: str, declared_in: str, *,
                       scan: bool = True, note: str | None = None) -> None:
        commit = ref if GIT_SHA.match(ref) else ls_remote_tag(url, ref)
        identity = f"git:{url}@{commit}"
        if identity in self.seen:
            return
        self.seen.add(identity)
        log(f"{name}: {url} @ {commit}")
        checkout_dir = self.work_dir / f"dep-{len(self.seen)}"
        mtime = checkout(url, commit, checkout_dir)
        archive = self.deps_dir / f"{name}-{commit[:12]}.tar.xz"
        deterministic_tar(checkout_dir, f"{name}-{commit[:12]}", mtime, archive)
        metadata = {"kind": "git", "name": name, "repository": url, "ref": ref, "commit": commit,
                    "declared_in": declared_in}
        if note:
            metadata["note"] = note
        self.add_file(archive, **metadata)
        self.collect_notices(checkout_dir, f"{name}-{commit[:12]}", f"{url}@{commit}")
        if scan:
            self.scan_tree(checkout_dir, project=name, label=f"{name}@{commit[:12]}")

    def url_dependency(self, name: str, url: str, expected_sha256: str | None, declared_in: str) -> None:
        identity = f"url:{url}"
        if identity in self.seen:
            return
        self.seen.add(identity)
        filename = Path(urllib.parse.urlparse(url).path).name
        target = self.deps_dir / f"{name}-{filename}"
        log(f"{name}: {url}")
        download(url, target)
        actual = sha256_file(target)
        if expected_sha256 and actual != expected_sha256:
            raise CollectError(f"{name}: {url} sha256 {actual} != declared {expected_sha256}")
        self.add_file(target, kind="url", name=name, url=url, declared_sha256=expected_sha256,
                      declared_in=declared_in)
        if not target.name.endswith((".tar.xz", ".tar.gz", ".tgz", ".zip")):
            raise CollectError(f"{name}: {filename} is not a source archive the collector can inspect")
        extract_dir = self.work_dir / f"dep-{len(self.seen)}"
        extract_dir.mkdir()
        shutil.unpack_archive(str(target), str(extract_dir))
        self.collect_notices(extract_dir, f"{name}-{actual[:12]}", url)
        self.scan_tree(extract_dir, project=name, label=f"{name}:{filename}")

    def muse_deps_dependency(self, text: str, declared_in: str) -> None:
        root_match = MUSE_DEPS_ROOT.search(text)
        remote_match = MUSE_DEPS_REMOTE.search(text)
        if not root_match or not remote_match:
            raise CollectError(f"{declared_in}: unrecognised muse_deps download")
        name, version = remote_match.groups()
        remote_url = f"{root_match.group(1)}/{name}/{version}"
        identity = f"muse_deps:{remote_url}"
        if identity in self.seen:
            return
        self.seen.add(identity)
        recipe = self.deps_dir / f"{name}-{version}.cmake"
        download(f"{remote_url}/{name}.cmake", recipe)
        recipe_text = recipe.read_text(encoding="utf-8")
        source_branch = recipe_text.split('os STREQUAL "source"', 1)
        names = MUSE_DEPS_NAME.findall(source_branch[1]) if len(source_branch) == 2 else []
        if len(names) != 1:
            raise CollectError(f"{recipe.name}: cannot find the single source archive name")
        archive = self.deps_dir / f"{names[0]}.7z"
        log(f"{name}: {remote_url}/{archive.name}")
        download(f"{remote_url}/{archive.name}", archive)
        self.add_file(recipe, kind="muse_deps-recipe", name=name, url=f"{remote_url}/{name}.cmake",
                      declared_in=declared_in)
        self.add_file(archive, kind="muse_deps-source", name=name, version=version,
                      url=f"{remote_url}/{archive.name}", declared_in=declared_in)
        seven_zip = shutil.which("7z")
        if seven_zip is None:
            raise CollectError("7z is required to read the notices of muse_deps source archives")
        extract_dir = self.work_dir / f"dep-{len(self.seen)}"
        run(seven_zip, "x", "-y", "-bd", f"-o{extract_dir}", str(archive))
        self.collect_notices(extract_dir, f"{name}-{version}", f"{remote_url}/{archive.name}")

    # -- scanning ---------------------------------------------------------

    def scan_tree(self, root: Path, project: str, label: str) -> None:
        for path in sorted(root.rglob("*")):
            if ".git" in path.parts or not path.is_file():
                continue
            if path.name != "CMakeLists.txt" and path.suffix != ".cmake":
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            relative = str(path.relative_to(root)).replace("\\", "/")
            self.scan_file(text, relative, project, label)

    def scan_file(self, text: str, relative: str, project: str, label: str) -> None:
        location = f"{label}:{relative}"
        variables = {m.group(1): m.group(2) for m in SET_VAR.finditer(text)}

        for match in FETCH_DECLARE.finditer(text):
            name, body = match.group(1), match.group(2)
            if (project, relative, name) in EXCLUDED:
                self.note_excluded(location, name, EXCLUDED[(project, relative, name)])
                continue
            fields = dict(re.findall(r"\b(GIT_REPOSITORY|GIT_TAG|URL|URL_HASH)\s+(\S+)", body))
            if "GIT_REPOSITORY" in fields:
                url = resolve_vars(fields["GIT_REPOSITORY"], variables, location)
                ref = resolve_vars(fields.get("GIT_TAG", ""), variables, location)
                if not url.startswith("https://") or not ref or ref == "HEAD":
                    raise CollectError(f"{location}: {name} is not a pinned HTTPS git dependency ({url} {ref!r})")
                self.git_dependency(name, url, ref, location)
            elif "URL" in fields:
                url = resolve_vars(fields["URL"], variables, location)
                url_hash = fields.get("URL_HASH", "")
                expected = url_hash.split("=", 1)[1].lower() if url_hash.upper().startswith("SHA256=") else None
                self.url_dependency(name, url, expected, location)
            else:
                raise CollectError(f"{location}: FetchContent_Declare({name}) uses an unsupported source")

        for match in EXTERNAL_PROJECT.finditer(text):
            name = match.group(1)
            if (project, relative, name) in EXCLUDED:
                self.note_excluded(location, name, EXCLUDED[(project, relative, name)])
            else:
                raise CollectError(f"{location}: unreviewed ExternalProject_Add({name})")

        if FILE_DOWNLOAD.search(text):
            key = (project, relative, "file(DOWNLOAD)")
            if key in EXCLUDED:
                self.note_excluded(location, "file(DOWNLOAD)", EXCLUDED[key])
            elif key in RECORDED_DATA:
                self.recorded.append({"declared_in": location, "note": RECORDED_DATA[key]})
            elif MUSE_DEPS_REMOTE.search(text):
                self.muse_deps_dependency(text, location)
            else:
                raise CollectError(f"{location}: unreviewed file(DOWNLOAD) statement")

    def note_excluded(self, location: str, name: str, reason: str) -> None:
        self.excluded.append({"declared_in": location, "name": name, "reason": reason})

    # -- Linux CI build inputs outside CMake ------------------------------

    def scan_linux_ci(self, tree: Path, label: str) -> None:
        """Every download in the Linux CI shell scripts must be reviewed in SHELL_FETCHES."""
        seen = set()
        for path in sorted((tree / LINUX_CI_DIR).rglob("*.sh")):
            relative = str(path.relative_to(tree)).replace("\\", "/")
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                statement = line.strip()
                if not statement or statement.startswith("#") or not SHELL_FETCH.search(statement):
                    continue
                key = (relative, statement)
                if key not in SHELL_FETCHES:
                    raise CollectError(f"{label}:{relative}:{number}: unreviewed download in the Linux CI: {statement}")
                seen.add(key)
                action, reason = SHELL_FETCHES[key]
                if action == "excluded":
                    self.note_excluded(f"{label}:{relative}:{number}", statement, reason)
        stale = set(SHELL_FETCHES) - seen
        if stale:
            raise CollectError(f"reviewed Linux CI downloads no longer present upstream: {sorted(stale)}; "
                               "re-review SHELL_FETCHES")

    def pipewire(self, tree: Path, label: str) -> None:
        workflow = (tree / ".github/workflows/build_linux.yml").read_text(encoding="utf-8")
        setup = (tree / LINUX_CI_DIR / "setup.sh").read_text(encoding="utf-8")
        if "setup.sh --arch ${{ matrix.arch }} --build-pipewire" not in workflow:
            raise CollectError("build_linux.yml no longer builds PipeWire the reviewed way; re-review the collector")
        versions = PW_VERSION.findall(setup)
        if len(versions) != 1 or PW_URL not in setup:
            raise CollectError(f"{LINUX_CI_DIR}/setup.sh: PipeWire version/URL not in the reviewed form")
        # The CI builds the GitLab tag archive; the same tag from git is collected
        # because GitLab regenerates archive tarballs and their bytes are not stable.
        self.git_dependency("pipewire", PIPEWIRE_GIT, versions[0], f"{label}:{LINUX_CI_DIR}/setup.sh",
                            scan=False,
                            note="only libpipewire-0.3.so.0 is shipped (as an AppImage fallback library); its "
                                 "source is this tree. The meson subprojects (libcamera, media-session, "
                                 "webrtc-audio-processing, wireplumber) are not part of that library.")

    def qt_reference(self, tree: Path) -> dict:
        workflow = (tree / ".github/workflows/build_linux.yml").read_text(encoding="utf-8")
        versions = set(QT_INSTALL.findall(workflow))
        modules = set(QT_MODULES.findall(workflow))
        if len(versions) != 1 or len(modules) != 1:
            raise CollectError(f"build_linux.yml: expected one Qt version and module list, found {versions} {modules}")
        version, module_list = versions.pop(), modules.pop()
        major_minor = version.rsplit(".", 1)[0]
        filename = f"qt-everywhere-src-{version}.tar.xz"
        for root in QT_SOURCE_ROOTS:
            base = f"{root}/{major_minor}/{version}/single"
            try:
                md5sums = fetch_text(f"{base}/md5sums.txt")
                sha256 = fetch_text(f"{base}/{filename}.sha256")
            except CollectError as error:
                log(f"Qt {version} not at {base}: {error}")
                continue
            md5 = dict(reversed(line.split()) for line in md5sums.splitlines() if len(line.split()) == 2)
            sha_fields = sha256.split()
            if filename not in md5 or len(sha_fields) != 2 or sha_fields[1] != filename:
                raise CollectError(f"{base}: checksum files do not describe {filename}")
            log(f"Qt {version}: {base}/{filename} sha256 {sha_fields[0]}")
            return {
                "name": "Qt", "version": version, "modules": module_list.split(),
                "file": filename, "url": f"{base}/{filename}",
                "sha256": sha_fields[0], "md5": md5[filename],
                "release_tag": f"source-qt-{version}",
                "provenance": "The Qt libraries in the AppImage are The Qt Company's prebuilt binaries "
                              f"(installed by jurplel/install-qt-action, version {version}, modules: base + "
                              f"{module_list}); this is the complete source release for that version.",
            }
        raise CollectError(f"Qt {version} source checksums not found at {QT_SOURCE_ROOTS}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--record", type=Path, required=True, help="input record from discover-release.py")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--notices-out", type=Path, required=True,
                        help="directory for the license/notice files shipped in the image")
    args = parser.parse_args()

    record = json.loads(args.record.read_text(encoding="utf-8"))
    upstream = record["inputs"]["upstream"]
    tag, version, commit = upstream["tag"], upstream["version"], upstream["commit"]
    if ls_remote_tag(UPSTREAM_URL, tag) != commit:
        raise CollectError(f"upstream tag {tag} no longer points to {commit}")

    args.out.mkdir(parents=True, exist_ok=True)
    if args.notices_out.exists() and any(args.notices_out.iterdir()):
        raise CollectError(f"{args.notices_out} must be empty")
    args.notices_out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="collect-source-") as tmp:
        work = Path(tmp)
        collector = Collector(args.out, work, args.notices_out)
        tree = work / "upstream"
        log(f"MuseScore {tag} @ {commit}")
        mtime = checkout(UPSTREAM_URL, commit, tree)
        label = f"MuseScore@{commit[:12]}"
        collector.collect_notices(tree, "MuseScore", f"{UPSTREAM_URL}@{commit}")
        collector.scan_tree(tree, project="MuseScore", label=label)
        collector.scan_linux_ci(tree, label)
        collector.pipewire(tree, label)
        qt = collector.qt_reference(tree)
        archive = args.out / f"musescore-studio-{version}-source.tar.xz"
        deterministic_tar(tree, f"MuseScore-{version}", mtime, archive)
        collector.add_file(archive, kind="upstream", name="MuseScore Studio", repository=UPSTREAM_URL,
                           tag=tag, commit=commit)

        manifest = {
            "schema": 1,
            "upstream": {"repository": UPSTREAM_URL, "tag": tag, "version": version, "commit": commit},
            "files": sorted(collector.entries, key=lambda e: e["file"]),
            "shared": [qt],
            "excluded": collector.excluded,
            "recorded_data": collector.recorded,
        }
    notices_index = {
        "schema": 1,
        "upstream": manifest["upstream"],
        "source_release_tag": f"source-musescore-{version}",
        "files": sorted(collector.notices, key=lambda n: (n["project"], n["path"])),
    }
    (args.notices_out / "NOTICES-INDEX.json").write_text(
        json.dumps(notices_index, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    manifest_path = args.out / "source-manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    lines = [f"{e['sha256']}  {e['file']}" for e in manifest["files"]]
    lines.append(f"{sha256_file(manifest_path)}  source-manifest.json")
    (args.out / "SHA256SUMS").write_text("\n".join(lines) + "\n", encoding="utf-8")
    log(f"collected {len(manifest['files'])} files; excluded {len(manifest['excluded'])} reviewed fetches")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except CollectError as error:
        print(f"::error title=Source collection failed::{error}", file=sys.stderr)
        sys.exit(1)
