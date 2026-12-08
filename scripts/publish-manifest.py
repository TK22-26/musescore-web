#!/usr/bin/env python3
"""Record a fully published and promoted build in release-state.json.

Called only after the image, its source bundle and its tags have been
published and verified. The file is the "last successfully published" state
that scripts/discover-release.py compares against, so it must never describe
a build that did not complete.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

OCI_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--record", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--image", required=True)
    parser.add_argument("--digest", required=True)
    parser.add_argument("--tag", action="append", required=True, help="tags now pointing at the digest")
    parser.add_argument("--test-results", type=Path, required=True)
    parser.add_argument("--source-release", required=True)
    parser.add_argument("--run-url", required=True)
    args = parser.parse_args()

    if not OCI_DIGEST.match(args.digest):
        raise SystemExit(f"invalid digest {args.digest}")
    record = json.loads(args.record.read_text(encoding="utf-8"))
    tests = json.loads(args.test_results.read_text(encoding="utf-8"))
    if not tests.get("passed"):
        raise SystemExit("refusing to record a build whose tests did not pass")

    state = {
        "schema": 1,
        "latest": {
            "input_id": record["input_id"],
            "inputs": record["inputs"],
            "image": {
                "name": args.image,
                "digest": args.digest,
                "tags": sorted(args.tag),
            },
            "tests": [{"check": c["check"], "status": c["status"]} for c in tests["checks"]],
            "source_release": args.source_release,
            "workflow_run": args.run_url,
            "published_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        },
    }
    args.state.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"recorded {args.image}@{args.digest} for MuseScore {record['inputs']['upstream']['version']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
