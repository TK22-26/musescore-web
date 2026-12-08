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
    parser.add_argument("--digest", required=True, help="the multi-platform index the tags point at")
    parser.add_argument("--platform-digests", required=True, help="JSON object: platform -> image digest")
    parser.add_argument("--tag", action="append", required=True, help="tags now pointing at the digest")
    parser.add_argument("--test-results", action="append", required=True,
                        help="PLATFORM=results.json of that platform's gates")
    parser.add_argument("--source-release", required=True)
    parser.add_argument("--run-url", required=True)
    args = parser.parse_args()

    if not OCI_DIGEST.match(args.digest):
        raise SystemExit(f"invalid digest {args.digest}")
    record = json.loads(args.record.read_text(encoding="utf-8"))
    platforms = [p["platform"] for p in record["inputs"]["platforms"]]
    platform_digests = json.loads(args.platform_digests)
    if sorted(platform_digests) != sorted(platforms) or \
            not all(OCI_DIGEST.match(d) for d in platform_digests.values()):
        raise SystemExit(f"platform digests {platform_digests} do not cover exactly {platforms}")
    gates = {}
    for value in args.test_results:
        platform, _, path = value.partition("=")
        results = json.loads(Path(path).read_text(encoding="utf-8"))
        if not results.get("passed"):
            raise SystemExit(f"refusing to record a build whose {platform} tests did not pass")
        gates[platform] = [{"check": c["check"], "status": c["status"]} for c in results["checks"]]
    if sorted(gates) != sorted(platforms):
        raise SystemExit(f"test results for {sorted(gates)} do not cover exactly {platforms}")

    state = {
        "schema": 1,
        "latest": {
            "input_id": record["input_id"],
            "inputs": record["inputs"],
            "image": {
                "name": args.image,
                "digest": args.digest,
                "platforms": platform_digests,
                "tags": sorted(args.tag),
            },
            "gates": gates,  # per platform; replaces the single-platform "tests" list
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
