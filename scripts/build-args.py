#!/usr/bin/env python3
"""Turn a discovery record into the exact `docker build --build-arg` list for one platform.

Writes one ``--build-arg`` and one ``KEY=VALUE`` per line pair to stdout, NUL
separated, so the shell can read it into an array without word splitting or
quoting problems (BUILD_INFO_JSON contains quotes and spaces).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

SAFE_VALUE = re.compile(r"^[A-Za-z0-9._:/@+=-]+$")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--record", type=Path, required=True)
    parser.add_argument("--platform", required=True, help="e.g. linux/amd64")
    parser.add_argument("--image-version", required=True, help="e.g. 4.7.8-build.123.1")
    parser.add_argument("--source-bundle-url", required=True)
    parser.add_argument("--repository-url", required=True, help="https://github.com/<owner>/<repo>")
    parser.add_argument("--revision", required=True, help="packaging commit")
    args = parser.parse_args()

    record = json.loads(args.record.read_text(encoding="utf-8"))
    inputs = record["inputs"]
    platforms = [p for p in inputs["platforms"] if p["platform"] == args.platform]
    if len(platforms) != 1:
        raise SystemExit(f"record has no single entry for {args.platform}")
    platform = platforms[0]
    upstream = inputs["upstream"]

    build_info = {
        "schema": 1,
        "image_version": args.image_version,
        "input_id": record["input_id"],
        "upstream": upstream,
        "platform": platform,
        "base_image": inputs["base_image"],
        "packaging": {
            "repository": args.repository_url,
            "revision": args.revision,
            "inputs_sha256": inputs["packaging_inputs_sha256"],
        },
        "source_bundle": args.source_bundle_url,
    }
    values = {
        "BASE_IMAGE": inputs["base_image"]["reference"],
        "MUSESCORE_VERSION": upstream["version"],
        "MUSESCORE_TAG": upstream["tag"],
        "MUSESCORE_COMMIT": upstream["commit"],
        "MUSESCORE_ASSET_NAME": platform["asset"]["name"],
        "MUSESCORE_ASSET_URL": platform["asset"]["url"],
        "MUSESCORE_ASSET_SHA256": platform["asset"]["sha256"],
        "MUSESCORE_ASSET_SIZE": str(platform["asset"]["size"]),
        "MUSESCORE_ASSET_ARCH": platform["appimage_arch"],
        "PACKAGING_REPOSITORY": args.repository_url,
        "PACKAGING_REVISION": args.revision,
        "IMAGE_VERSION": args.image_version,
        "SOURCE_BUNDLE_URL": args.source_bundle_url,
    }
    for key, value in values.items():
        if not SAFE_VALUE.match(value):
            raise SystemExit(f"refusing unexpected characters in {key}={value!r}")
    values["BUILD_INFO_JSON"] = json.dumps(build_info, sort_keys=True, separators=(",", ":"))

    out = sys.stdout.buffer
    for key, value in values.items():
        out.write(b"--build-arg\0" + f"{key}={value}".encode("utf-8") + b"\0")
    return 0


if __name__ == "__main__":
    sys.exit(main())
