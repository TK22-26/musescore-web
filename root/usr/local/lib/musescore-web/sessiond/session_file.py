"""Which scores an instance has open, from MuseScore's session file (design §6.8).

MuseScore 4.7.8 keeps <userAppData>/session/session.json as a JSON array of the paths of the projects
open in that instance (AppShellConfiguration::setSessionProjectsPaths, QJsonDocument(array).toJson()).
SessionsManager rewrites it whenever the current project or its path changes and resets it to [] on a
clean exit; until the first project is opened MuseScore has not written it at all. An unsaved new
score is listed by the path of its autosave, <userAppData>/new_project.mscz.

The file is written in place (QFile truncate and write), not renamed, so a read can rarely catch it
half-written. Such a read is reported as a problem like any other unreadable file, and the next read
a few seconds later succeeds.
"""

from __future__ import annotations

import json
import posixpath
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

NEW_SCORE_AUTOSAVE = "new_project.mscz"


class SessionFileError(Exception):
    """The session file exists but cannot be read, or is not a JSON array of paths."""


@dataclass(frozen=True)
class OpenScores:
    paths: tuple[str, ...]  # saved scores, as MuseScore lists them
    new_score: bool         # an unsaved new score is open too


def parse_session(data: bytes) -> list[str]:
    try:
        document = json.loads(data.decode("utf-8"))
    except ValueError as error:  # UnicodeDecodeError and JSONDecodeError are both ValueErrors
        raise SessionFileError(f"does not parse: {error}") from error
    if not isinstance(document, list) or not all(isinstance(path, str) and path for path in document):
        raise SessionFileError(f"is not a JSON array of paths: {data[:200]!r}")
    return document


def read_open_scores(user_app_data: Path) -> OpenScores:
    """The scores open in the instance whose MuseScore userAppData is `user_app_data`."""
    path = user_app_data / "session" / "session.json"
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return OpenScores(paths=(), new_score=False)
    except OSError as error:
        raise SessionFileError(f"cannot be read: {error}") from error
    new_score = posixpath.normpath((user_app_data / NEW_SCORE_AUTOSAVE).as_posix())
    listed = parse_session(data)
    paths = tuple(path for path in listed if posixpath.normpath(path) != new_score)
    return OpenScores(paths=paths, new_score=len(paths) != len(listed))


def shared_scores(open_scores: Mapping[str, Sequence[str]]) -> dict[str, list[str]]:
    """For every instance, those of its open scores that another instance has open as well."""
    holders: dict[str, set[str]] = {}
    for instance_id, paths in open_scores.items():
        for path in paths:
            holders.setdefault(posixpath.normpath(path), set()).add(instance_id)
    return {instance_id: [path for path in paths if len(holders[posixpath.normpath(path)]) > 1]
            for instance_id, paths in open_scores.items()}
