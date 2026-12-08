#!/usr/bin/env python3
"""Verify a pushed image is the tested image, then point tags at its exact digest.

* Resolves ``--source`` (a tag or digest) to a manifest digest.
* Fetches the image config from the registry and checks that its layer
  diff IDs equal the ones recorded for the tested candidate, so what is
  promoted is exactly what passed the gates.
* For each ``--tag``, uploads the identical manifest bytes under that tag
  (no rebuild, no re-encoding, same digest) and reads it back to confirm.

Every step is idempotent: re-running after a partial failure converges on the
same result. Credentials come from GITHUB_ACTOR and GITHUB_TOKEN.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from oci_registry import MANIFEST_MEDIA_TYPES, Registry, RegistryError  # noqa: E402

TAG = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--image", required=True, help="registry/owner/name, lowercase")
    parser.add_argument("--source", required=True, help="tag or sha256 digest that was pushed")
    parser.add_argument("--expect-diff-ids", type=Path, required=True,
                        help="JSON list of layer diff IDs of the tested candidate")
    parser.add_argument("--tag", action="append", default=[], help="tag to point at the digest")
    args = parser.parse_args()

    for tag in args.tag:
        if not TAG.match(tag):
            raise RegistryError(f"invalid tag '{tag}'")
    token, actor = os.environ.get("GITHUB_TOKEN", ""), os.environ.get("GITHUB_ACTOR", "")
    if not token or not actor:
        raise RegistryError("GITHUB_TOKEN and GITHUB_ACTOR must be set")
    registry = Registry(args.image, (actor, token), push=bool(args.tag))

    found = registry.manifest(args.source)
    if found is None:
        raise RegistryError(f"{args.image}:{args.source} does not exist")
    digest, media_type, raw = found
    if media_type not in MANIFEST_MEDIA_TYPES:
        raise RegistryError(f"{args.image}@{digest} is a {media_type}; only single-platform manifests are promoted")

    manifest = json.loads(raw)
    config = json.loads(registry.blob(manifest["config"]["digest"]))
    actual = config.get("rootfs", {}).get("diff_ids", [])
    expected = json.loads(args.expect_diff_ids.read_text(encoding="utf-8"))
    if not expected or actual != expected:
        raise RegistryError(
            f"{args.image}@{digest} layers do not match the tested candidate "
            f"({len(actual)} registry layers vs {len(expected)} tested)")
    print(f"[promote] {args.image}@{digest} matches the tested candidate ({len(actual)} layers)", file=sys.stderr)

    for tag in args.tag:
        current = registry.manifest(tag)
        if current is None or current[0] != digest:
            registry.put_manifest(tag, media_type, raw)
        confirmed = registry.manifest(tag)
        if confirmed is None or confirmed[0] != digest:
            raise RegistryError(f"{args.image}:{tag} does not resolve to {digest} after promotion")
        print(f"[promote] {args.image}:{tag} -> {digest}", file=sys.stderr)

    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as handle:
            handle.write(f"digest={digest}\n")
    print(digest)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except RegistryError as error:
        print(f"::error title=Promotion failed::{error}", file=sys.stderr)
        sys.exit(1)
