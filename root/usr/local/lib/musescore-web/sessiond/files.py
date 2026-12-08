"""File helpers: content hashes, atomic replacement, and copies that never overwrite."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import stat
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO

_CHUNK = 1 << 20


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        while chunk := stream.read(_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _replace(target: Path, fill: Callable[[BinaryIO], None], mode: int) -> None:
    """Write a temporary file next to target, flush it to disk, then rename it over target."""
    descriptor, temporary = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "wb") as stream:
            fill(stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, target)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)
        raise


def write_atomically(target: Path, data: bytes, mode: int = 0o600) -> None:
    """Replace target with data; a reader sees the old or the new content, never a mix."""
    _replace(target, lambda stream: stream.write(data), mode)


def write_json_atomically(target: Path, document: object) -> None:
    write_atomically(target, (json.dumps(document, indent=2, sort_keys=True) + "\n").encode("utf-8"))


def copy_atomically(source: Path, target: Path) -> None:
    """Replace target with a copy of source, keeping source's permission bits."""
    mode = stat.S_IMODE(os.stat(source).st_mode)

    def fill(stream: BinaryIO) -> None:
        with open(source, "rb") as origin:
            shutil.copyfileobj(origin, stream, _CHUNK)

    _replace(target, fill, mode)


def tail_lines(path: Path, count: int, max_bytes: int) -> list[str]:
    """The last `count` lines of a text file, read from no more than its last `max_bytes` bytes."""
    with open(path, "rb") as stream:
        size = stream.seek(0, os.SEEK_END)
        stream.seek(max(0, size - max_bytes))
        data = stream.read(max_bytes)
    lines = data.decode("utf-8", "replace").splitlines()
    if size > max_bytes:
        lines = lines[1:]  # most likely the end of a line that began before the bytes read
    return lines[-count:]


def copy_new_file(source: Path, target: Path) -> str:
    """Copy source to target, which must not exist yet; return the content's SHA-256.

    FileExistsError leaves an existing target untouched; any other failure removes the partial copy.
    """
    digest = hashlib.sha256()
    created = False
    try:
        with open(source, "rb") as origin, open(target, "xb") as copy:
            created = True
            while chunk := origin.read(_CHUNK):
                digest.update(chunk)
                copy.write(chunk)
            copy.flush()
            os.fsync(copy.fileno())
    except BaseException:
        if created:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(target)
        raise
    return digest.hexdigest()
