"""The MuseScore profile: what an instance starts with, and what becomes of its data when it ends.

Every instance has a MuseScore data directory of its own (XDG_DATA_HOME), so instances never share
MuseScore's session file, the autosave of an unsaved new score, or logs (design §4.3). The settings
file MuseScore4.ini is shared live by all instances and is not handled here. Every entry of an
instance's userAppData is in exactly one class (design §6.7):

carry    copied in from the persistent profile at the start; at the end each changed file is written
         back. When the profile's copy changed meanwhile too (another instance ended first), the
         instance ending last wins and a conflict is logged. A deletion is written back only if the
         profile's copy is still what the instance started with.
rescue   new_project.mscz, the autosave of an unsaved new score: moved to the rescue folder.
archive  logs/: moved to the log archive, where it is kept for 7 days.
discard  per-run state: deleted. This includes required_graphicsapi.dat, which the manager writes at
         every start (see graphics_api_record).
unknown  anything else: kept in place and reported, never deleted, so that a MuseScore upgrade that
         adds a file gets classified deliberately.

The end routine can be interrupted (container crash) and is then run again at the next manager start,
so each step leaves a state from which a repeat does the right thing. In particular seed.json, the
record of what the instance started with, says which files are written back already, so that a repeat
never takes a removed copy for a deletion.
"""

from __future__ import annotations

import enum
import fnmatch
import json
import os
import re
import shutil
import threading
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from . import log
from .clock import Clock
from .files import copy_atomically, copy_new_file, sha256_file, write_atomically, write_json_atomically
from .layout import Layout, is_instance_id

LOG_RETENTION_SECONDS = 7 * 24 * 3600  # MuseScore's own retention for its logs

# The graphics API MuseScore must render with, in the file MuseScore reads it from at its start
# (src/framework/ui/graphicsapiprovider.cpp, GraphicsApiProvider::readData and requiredGraphicsApi):
# "<app version>|<api name>|<status>". MuseScore takes the API when the version is its own and the
# status is Checked (3, GraphicsApiProvider::Status); with any other version it starts over from
# its default API. MuseScore writes the file itself only to step down from an API that failed, and
# its last fallback is software, the one used here. The container has no GPU, so OpenGL would run on
# a CPU rasteriser that repaints the whole window at every frame of the playback cursor: in the
# release tests MuseScore took 117 % of a CPU (amd64) and 193 % (arm64) while playing, and 22 % and
# 20 % with software rendering, which repaints only what changed.
GRAPHICS_API_FILE = "required_graphicsapi.dat"
GRAPHICS_API = "software"
GRAPHICS_API_CHECKED = 3
MUSESCORE_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")


class Kind(enum.Enum):
    CARRY = "carry"
    RESCUE = "rescue"
    ARCHIVE = "archive"
    DISCARD = "discard"
    UNKNOWN = "unknown"


_CLASSES: tuple[tuple[Kind, tuple[str, ...]], ...] = (
    (Kind.CARRY, ("shortcuts.xml", "workspaces", "recent_files.json", "extensions", "*_cred.dat", "keysigs",
                  "timesigs", "locale", "known_audio_plugins.json")),
    (Kind.RESCUE, ("new_project.mscz",)),
    (Kind.ARCHIVE, ("logs",)),
    (Kind.DISCARD, ("session", "update", "update_request_history.json", "cloud_scores", "audioFile_*",
                    GRAPHICS_API_FILE)),
)


def classify(name: str) -> Kind:
    """The class of an entry directly inside userAppData."""
    for kind, patterns in _CLASSES:
        if any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns):
            return kind
    return Kind.UNKNOWN


class Merge(enum.Enum):
    NOTHING = "nothing to do"        # unchanged in the instance, or the profile already has it
    WRITE = "written back"           # changed in the instance only
    OVERWRITE = "overwritten"        # changed in both; the instance ending last wins
    DELETE = "deleted"               # deleted in the instance, unchanged in the profile
    KEEP_PROFILE = "kept"            # deleted in the instance, but changed in the profile since


def merge_action(seeded: str | None, instance: str | None, profile: str | None) -> Merge:
    """What to do with one carried file, from its content hashes (None: no such file) at the
    instance's start, in the instance now, and in the profile now."""
    if instance == seeded:
        return Merge.NOTHING
    if instance is None:
        if profile == seeded:
            return Merge.DELETE
        return Merge.NOTHING if profile is None else Merge.KEEP_PROFILE
    if profile == instance:
        return Merge.NOTHING
    return Merge.WRITE if profile == seeded else Merge.OVERWRITE


class ProfileError(Exception):
    """The profile or an instance's data holds something that cannot be handled safely."""


def read_musescore_version(path: Path) -> str:
    """The version of the installed MuseScore, as the image build recorded it: major.minor.patch, the
    form in which MuseScore compares it (Version::toString for a release)."""
    try:
        text = path.read_text(encoding="ascii")
    except (OSError, UnicodeDecodeError) as error:
        raise ProfileError(f"cannot read the installed MuseScore's version from {path}: {error}") from error
    version = text.removesuffix("\n")
    if not MUSESCORE_VERSION.fullmatch(version):
        raise ProfileError(f"{path} holds {text!r}, not a MuseScore release version (major.minor.patch)")
    return version


def graphics_api_record(musescore_version: str) -> bytes:
    """The content of GRAPHICS_API_FILE that has MuseScore musescore_version render with GRAPHICS_API."""
    if not MUSESCORE_VERSION.fullmatch(musescore_version):
        raise ValueError(f"{musescore_version!r} is not a MuseScore release version (major.minor.patch)")
    return f"{musescore_version}|{GRAPHICS_API}|{GRAPHICS_API_CHECKED}".encode("ascii")


@dataclass
class EndReport:
    rescued: list[str] = field(default_factory=list)
    unknown_entries: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    kept_dir: str | None = None  # the instance's state directory, when it could not be removed


@dataclass(frozen=True)
class _Manifest:
    files: dict[str, str]     # relative path -> content hash at the instance's start, still to merge
    written_back: list[str]   # merged already; only the instance's copies are left to delete


class Profile:
    def __init__(self, layout: Layout, clock: Clock, rescue_dir: Path, musescore_version: str) -> None:
        self._layout = layout
        self._clock = clock
        self._rescue_dir = rescue_dir
        self._graphics_api_record = graphics_api_record(musescore_version)
        # seeding reads the profile and write-back reads and changes it: one instance at a time
        self._lock = threading.Lock()

    def seed(self, instance_id: str) -> None:
        """Create the instance's state and MuseScore data directories, holding the profile's carry
        entries and the graphics API MuseScore is to use, and record the carry entries. On failure
        nothing is left behind."""
        state_dir = self._layout.state_dir(instance_id)
        app_data = self._layout.user_app_data(instance_id)
        try:
            state_dir.mkdir(mode=0o700)
        except OSError as error:
            raise ProfileError(f"cannot create its state directory: {error}") from error
        try:
            app_data.mkdir(mode=0o700, parents=True)
            with self._lock:
                seeded = {}
                for top in self._carry_entries(self._layout.profile_dir):
                    for relative, source in _files_of(top):
                        target = app_data / relative
                        target.parent.mkdir(parents=True, exist_ok=True)
                        seeded[relative] = copy_new_file(source, target)
                write_atomically(app_data / GRAPHICS_API_FILE, self._graphics_api_record)
                # written last: an instance without a record never ran, see _write_back
                _write_manifest(self._layout.seed_manifest(instance_id), _Manifest(seeded, []))
        except (OSError, ProfileError) as error:
            # the instance has not run: its state directory holds nothing but partial copies
            try:
                shutil.rmtree(state_dir)
            except OSError as cleanup:
                raise ProfileError(f"cannot prepare its MuseScore data directory ({error}), "
                                   f"nor remove the partial one ({cleanup})") from error
            raise ProfileError(f"cannot prepare its MuseScore data directory: {error}") from error

    def end(self, instance_id: str) -> EndReport:
        """Write back, rescue, archive and discard the instance's data; remove its state directory
        unless something had to be kept."""
        report = EndReport()
        state_dir = self._layout.state_dir(instance_id)
        if not state_dir.exists():
            return report
        app_data = self._layout.user_app_data(instance_id)
        try:
            self._report_outside_app_data(instance_id, report)
            entries = sorted(os.scandir(app_data), key=lambda entry: entry.name) if app_data.is_dir() else []
        except OSError as error:
            self._problem(instance_id, report, f"its MuseScore data cannot be read: {error}")
            entries = []
        else:
            self._write_back(instance_id, app_data, report)
        for entry in entries:
            kind = classify(entry.name)
            if kind is Kind.RESCUE:
                self._rescue(instance_id, Path(entry.path), report)
            elif kind is Kind.ARCHIVE:
                self._archive(instance_id, Path(entry.path), report)
            elif kind is Kind.DISCARD:
                self._discard(instance_id, Path(entry.path), report)
            elif kind is Kind.UNKNOWN:
                report.unknown_entries.append(f"MuseScore/MuseScore4/{entry.name}")
        if report.unknown_entries:
            log.warning(instance_id, "unknown entries in its MuseScore data, kept and not processed: "
                                     + ", ".join(report.unknown_entries))
        if not report.problems and not report.unknown_entries:
            try:
                shutil.rmtree(state_dir)
                return report
            except OSError as error:
                self._problem(instance_id, report, f"its state directory cannot be removed: {error}")
        report.kept_dir = str(state_dir)
        log.warning(instance_id, f"its state directory is kept: {state_dir}")
        return report

    def leftover_ids(self) -> list[str]:
        """The instances that have a state directory."""
        found = []
        for name in sorted(os.listdir(self._layout.state_instances)):
            if is_instance_id(name):
                found.append(name)
            else:
                log.warning(None, f"unexpected entry {self._layout.state_instances / name} left in place")
        return found

    def prune_log_archives(self) -> None:
        """Delete archived logs older than the retention."""
        cutoff = self._clock.now().timestamp() - LOG_RETENTION_SECONDS
        for entry in sorted(os.scandir(self._layout.log_archives), key=lambda entry: entry.name):
            if not is_instance_id(entry.name) or not entry.is_dir(follow_symlinks=False):
                log.warning(None, f"unexpected entry {entry.path} in the log archive left in place")
                continue
            try:
                if entry.stat(follow_symlinks=False).st_mtime < cutoff:
                    shutil.rmtree(entry.path)
                    log.info(entry.name, f"archived logs older than 7 days deleted: {entry.path}")
            except OSError as error:
                log.error(entry.name, f"cannot prune archived logs {entry.path}: {error}")

    @staticmethod
    def _carry_entries(directory: Path) -> list[Path]:
        return sorted(directory / name for name in os.listdir(directory) if classify(name) is Kind.CARRY)

    def _report_outside_app_data(self, instance_id: str, report: EndReport) -> None:
        """Entries of the data directory outside MuseScore/MuseScore4 are unknown too, but for the
        link to the shared fonts that start-musescore makes (it goes with the state directory)."""
        data = self._layout.data_dir(instance_id)
        if not data.is_dir():
            return
        for name in sorted(os.listdir(data)):
            if name == "fonts" and (data / name).is_symlink() and (
                    os.readlink(data / name) == str(self._layout.shared_fonts)):
                continue
            if name != "MuseScore":
                report.unknown_entries.append(name)
            elif (data / name).is_dir():
                report.unknown_entries.extend(f"MuseScore/{inner}" for inner in sorted(os.listdir(data / name))
                                              if inner != "MuseScore4")

    def _write_back(self, instance_id: str, app_data: Path, report: EndReport) -> None:
        manifest_path = self._layout.seed_manifest(instance_id)
        try:
            manifest = _read_manifest(manifest_path)
            if manifest is not None and manifest.written_back:
                # an interrupted earlier attempt merged these already: never merge them again
                _delete_copies(app_data, manifest.written_back)
                manifest = _Manifest(manifest.files, [])
                _write_manifest(manifest_path, manifest)
            copies = {relative: path for top in self._carry_entries(app_data) for relative, path in _files_of(top)}
        except (OSError, ProfileError) as error:
            self._problem(instance_id, report, f"its profile files were not written back: {error}")
            return
        if manifest is None:
            # seed() writes the record after copying, before the instance runs: without it,
            # any copies here may be incomplete, and comparing them could lose profile files
            if copies:
                self._problem(instance_id, report, "its profile files were not written back: the record of "
                                                   f"what it started with is missing ({manifest_path})")
            return
        merged: list[str] = []
        unmerged: dict[str, str] = {}
        actions: Counter[Merge] = Counter()
        with self._lock:
            for relative in sorted(manifest.files.keys() | copies.keys()):
                try:
                    actions[self._merge(instance_id, relative, manifest.files.get(relative), copies.get(relative))] += 1
                    merged.append(relative)
                except (OSError, ProfileError) as error:
                    self._problem(instance_id, report, f"profile file {relative} was not written back: {error}")
                    if relative in manifest.files:
                        unmerged[relative] = manifest.files[relative]
            try:
                _write_manifest(manifest_path, _Manifest(unmerged, merged))
                _delete_copies(app_data, merged)
                if unmerged:
                    _write_manifest(manifest_path, _Manifest(unmerged, []))
                else:
                    manifest_path.unlink()
            except OSError as error:
                self._problem(instance_id, report, f"its record of profile files cannot be updated: {error}")
        changes = [f"{count} {action.value}" for action, count in sorted(actions.items(), key=lambda a: a[0].value)
                   if action is not Merge.NOTHING]
        if changes:
            log.info(instance_id, "profile files: " + ", ".join(changes))

    def _merge(self, instance_id: str, relative: str, seeded: str | None, copy: Path | None) -> Merge:
        target = self._layout.profile_dir / relative
        action = merge_action(seeded, None if copy is None else sha256_file(copy), _profile_hash(target))
        if action in (Merge.WRITE, Merge.OVERWRITE):
            assert copy is not None  # merge_action writes only what the instance has
            target.parent.mkdir(parents=True, exist_ok=True)
            copy_atomically(copy, target)
        if action is Merge.OVERWRITE:
            log.warning(instance_id, f"profile conflict: {relative} changed in the profile since this instance "
                                     "started; this instance ended last, so its version replaces it")
        elif action is Merge.DELETE:
            target.unlink()
        elif action is Merge.KEEP_PROFILE:
            log.warning(instance_id, f"profile conflict: {relative} was deleted in this instance but changed in "
                                     "the profile since it started; the profile keeps its version")
        return action

    def _rescue(self, instance_id: str, source: Path, report: EndReport) -> None:
        when = self._clock.now().astimezone()  # the container's local time (TZ), as users read it
        target = self._rescue_dir / f"{when:%Y-%m-%d %H%M} unsaved new score ({instance_id[:8]}).mscz"
        try:
            if source.is_symlink() or not source.is_file():
                raise ProfileError(f"{source} is not a regular file")
            self._rescue_dir.mkdir(parents=True, exist_ok=True)
            copy_new_file(source, target)
        except (OSError, ProfileError) as error:
            self._problem(instance_id, report, f"its unsaved new score was not rescued to {target}: {error}")
            return
        report.rescued.append(str(target))
        log.info(instance_id, f"unsaved new score rescued to {target}")
        try:
            source.unlink()
        except OSError as error:
            self._problem(instance_id, report, f"the rescued unsaved new score cannot be removed: {error}")

    def _archive(self, instance_id: str, source: Path, report: EndReport) -> None:
        target = self._layout.log_archives / instance_id
        try:
            if os.path.lexists(target):
                raise ProfileError(f"{target} exists already")
            os.rename(source, target)
            stamp = self._clock.now().timestamp()  # retention counts from the archiving
            os.utime(target, (stamp, stamp), follow_symlinks=False)
        except (OSError, ProfileError) as error:
            self._problem(instance_id, report, f"its MuseScore logs were not archived: {error}")

    def _discard(self, instance_id: str, path: Path, report: EndReport) -> None:
        try:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
        except OSError as error:
            self._problem(instance_id, report, f"{path.name} was not deleted: {error}")

    @staticmethod
    def _problem(instance_id: str, report: EndReport, message: str) -> None:
        log.error(instance_id, message)
        report.problems.append(message)


def _files_of(top: Path) -> Iterator[tuple[str, Path]]:
    """The regular files of a carry entry, as (path relative to its parent, absolute path).

    Symbolic links and special files are refused rather than followed or skipped.
    """
    if top.is_symlink():
        raise ProfileError(f"{top} is a symbolic link")
    if top.is_file():
        yield top.name, top
        return
    if not top.is_dir():
        raise ProfileError(f"{top} is neither a file nor a directory")

    def refuse(error: OSError) -> None:
        raise error

    for directory, subdirectories, names in os.walk(top, onerror=refuse):
        subdirectories.sort()
        for name in subdirectories:
            if os.path.islink(os.path.join(directory, name)):
                raise ProfileError(f"{os.path.join(directory, name)} is a symbolic link")
        for name in sorted(names):
            path = Path(directory, name)
            if path.is_symlink() or not path.is_file():
                raise ProfileError(f"{path} is not a regular file")
            yield path.relative_to(top.parent).as_posix(), path


def _profile_hash(path: Path) -> str | None:
    if not os.path.lexists(path):
        return None
    if path.is_symlink() or not path.is_file():
        raise ProfileError(f"{path} is not a regular file")
    return sha256_file(path)


def _delete_copies(app_data: Path, relatives: list[str]) -> None:
    for relative in relatives:
        (app_data / relative).unlink(missing_ok=True)


def _is_carried_path(relative: str) -> bool:
    path = PurePosixPath(relative)
    return (not path.is_absolute() and bool(path.parts) and all(part not in ("", ".", "..") for part in path.parts)
            and path.as_posix() == relative and classify(path.parts[0]) is Kind.CARRY)


def _read_manifest(path: Path) -> _Manifest | None:
    """The record seed() wrote, or None if there is none. Paths in it must be carried paths, so a
    damaged record can never make write-back touch anything outside the profile's carry entries."""
    try:
        document = json.loads(path.read_bytes())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        raise ProfileError(f"the record {path} cannot be read: {error}") from error
    files = document.get("files") if isinstance(document, dict) else None
    written_back = document.get("written_back") if isinstance(document, dict) else None
    if (not isinstance(document, dict) or document.get("version") != 1 or not isinstance(files, dict)
            or not isinstance(written_back, list)
            or not all(isinstance(value, str) for value in files.values())
            or not all(isinstance(entry, str) and _is_carried_path(entry) for entry in [*files, *written_back])):
        raise ProfileError(f"the record {path} is not one this manager writes")
    return _Manifest(files, written_back)


def _write_manifest(path: Path, manifest: _Manifest) -> None:
    write_json_atomically(path, {"version": 1, "files": manifest.files, "written_back": manifest.written_back})
