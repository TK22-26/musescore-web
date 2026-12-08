"""The container's memory limit and use, from its cgroup v2 files, for admission (design §6.6)."""

from __future__ import annotations

from pathlib import Path

MIB = 1024 * 1024


class MemoryProbeError(Exception):
    """The cgroup memory files are missing or hold something unexpected."""


class CgroupMemory:
    def __init__(self, root: Path) -> None:
        self._root = root

    def available_bytes(self) -> int | None:
        """memory.max - memory.current, or None when memory.max is "max" (no limit)."""
        limit = self._read("memory.max")
        if limit == "max":
            return None
        return self._bytes("memory.max", limit) - self._bytes("memory.current", self._read("memory.current"))

    def _read(self, name: str) -> str:
        path = self._root / name
        try:
            return path.read_text().strip()
        except OSError as error:
            raise MemoryProbeError(f"cannot read {path} (cgroup v2 is required): {error}") from error

    def _bytes(self, name: str, text: str) -> int:
        if not (text.isascii() and text.isdigit()):
            raise MemoryProbeError(f"{self._root / name} holds {text!r}, not a number of bytes")
        return int(text)
