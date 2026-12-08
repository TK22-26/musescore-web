#!/usr/bin/env python3
"""Run inside a candidate image: verify license, notice and build metadata files.

usage: docker run --rm -i --entrypoint python3 IMAGE - EXPECTED_VERSION EXPECTED_COMMIT < tests/check_image_notices.py

Prints the number of upstream notice files on success; exits non-zero with a
reason otherwise.
"""

import hashlib
import json
import sys
from pathlib import Path

DOC = Path("/usr/share/doc/musescore-web")
REQUIRED = ("LICENSE", "THIRD_PARTY_NOTICES.md", "SOURCE_COMPLIANCE.md", "build-info.json",
            "upstream/NOTICES-INDEX.json", "upstream/MuseScore/LICENSE.txt")


def main() -> int:
    if len(sys.argv) != 3:
        return "usage: check_image_notices.py EXPECTED_VERSION EXPECTED_COMMIT"
    version, commit = sys.argv[1], sys.argv[2]

    missing = [name for name in REQUIRED if not (DOC / name).is_file() or (DOC / name).stat().st_size == 0]
    if missing:
        return f"missing or empty: {missing}"

    build_info = json.loads((DOC / "build-info.json").read_text(encoding="utf-8"))
    if build_info["upstream"]["version"] != version or build_info["upstream"]["commit"] != commit:
        return f"build-info.json describes {build_info['upstream']['version']} @ {build_info['upstream']['commit']}"

    index = json.loads((DOC / "upstream/NOTICES-INDEX.json").read_text(encoding="utf-8"))
    if index["upstream"]["commit"] != commit:
        return f"notices were collected for commit {index['upstream']['commit']}"
    if not index["files"]:
        return "notice index is empty"
    bad = []
    for entry in index["files"]:
        path = DOC / "upstream" / entry["project"] / entry["path"]
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != entry["sha256"]:
            bad.append(f"{entry['project']}/{entry['path']}")
    if bad:
        return f"{len(bad)} notice files missing or modified, e.g. {bad[:5]}"
    print(len(index["files"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
