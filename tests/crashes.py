"""The core dumps tests/core-handler.sh kept, one tab-separated line each:
WHERE  EXECUTABLE  PID  SIGNAL  TIME
WHERE is "container" and the first 12 characters of the container's id when the process ran in a
Docker container, "host" when not. The dumps are in the order they were taken.

usage: crashes.py CORES-DIR
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

CONTAINER = re.compile(r"docker[-/]([0-9a-f]{64})")
FIELDS = ("pid", "signal", "time", "executable", "cgroup")


def read_info(path: Path) -> dict[str, str]:
    fields = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        name, separator, value = line.partition("=")
        if not separator or name not in FIELDS:
            raise ValueError(f"{path}: unexpected line {line!r}")
        fields[name] = value
    missing = [name for name in FIELDS if name not in fields]
    if missing:
        raise ValueError(f"{path}: no {', '.join(missing)}")
    return fields


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    dumps = [read_info(path) for path in Path(argv[0]).glob("core.*.info")]
    for dump in sorted(dumps, key=lambda fields: (int(fields["time"]), int(fields["pid"]))):
        match = CONTAINER.search(dump["cgroup"])
        where = f"container {match.group(1)[:12]}" if match else "host"
        print("\t".join((where, dump["executable"], dump["pid"], dump["signal"], dump["time"])))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
