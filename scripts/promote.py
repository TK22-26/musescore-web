#!/usr/bin/env python3
"""Assemble and promote multi-platform images made only of tested single-platform images.

Every platform is built and tested on its own runner and pushed under its own
immutable tag. Two subcommands then work on the registry, never on a rebuild:

``assemble``
    Checks each pushed single-platform image against the layer diff IDs
    recorded when it was tested, and that its config names the expected OS and
    architecture. Then writes an image index that lists exactly those images
    under the build tag and reads it back.

``promote``
    Checks an existing index again (exactly the expected platforms, each one
    the tested image) and uploads the identical index bytes under each tag,
    so every tag resolves to the same digest.

Expectations are given as ``--expect PLATFORM=DIFF_IDS_JSON``, one per
platform. Every step is idempotent: re-running after a partial failure
converges on the same result. Credentials come from GITHUB_ACTOR and
GITHUB_TOKEN. The index digest, and the per-platform digests as JSON, go to
GITHUB_OUTPUT as ``digest`` and ``platform_digests``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from oci_registry import INDEX_MEDIA_TYPES, MANIFEST_MEDIA_TYPES, Registry, RegistryError  # noqa: E402

TAG = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
PLATFORM = re.compile(r"^linux/(amd64|arm64)$")
OCI_MANIFEST, DOCKER_MANIFEST = MANIFEST_MEDIA_TYPES
OCI_INDEX, DOCKER_LIST = INDEX_MEDIA_TYPES
# the index type that lists manifests of each type
INDEX_FOR = {OCI_MANIFEST: OCI_INDEX, DOCKER_MANIFEST: DOCKER_LIST}


def log(message: str) -> None:
    print(f"[promote] {message}", file=sys.stderr, flush=True)


def platform_pairs(values: list[str], what: str) -> dict[str, str]:
    pairs: dict[str, str] = {}
    for value in values:
        platform, sep, rest = value.partition("=")
        if not sep or not rest or not PLATFORM.match(platform):
            raise RegistryError(f"{what} '{value}' must be linux/<amd64|arm64>=<value>")
        if platform in pairs:
            raise RegistryError(f"{what} for {platform} given twice")
        pairs[platform] = rest
    if not pairs:
        raise RegistryError(f"at least one {what} is required")
    return pairs


def load_expectations(values: list[str]) -> dict[str, list[str]]:
    expected = {}
    for platform, path in platform_pairs(values, "--expect").items():
        diff_ids = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(diff_ids, list) or not diff_ids or not all(isinstance(d, str) for d in diff_ids):
            raise RegistryError(f"{path} is not a non-empty JSON list of diff IDs")
        expected[platform] = diff_ids
    return expected


def verify_image(registry: Registry, reference: str, platform: str,
                 diff_ids: list[str]) -> tuple[str, str, bytes, dict]:
    """Check one single-platform image; return its digest, media type, bytes and platform object."""
    found = registry.manifest(reference)
    if found is None:
        raise RegistryError(f"{registry.repository}:{reference} ({platform}) does not exist")
    digest, media_type, raw = found
    if media_type not in MANIFEST_MEDIA_TYPES:
        raise RegistryError(f"{reference} ({platform}) is a {media_type}, not a single-platform image")
    config = json.loads(registry.blob(json.loads(raw)["config"]["digest"]))
    os_arch = f"{config.get('os')}/{config.get('architecture')}"
    if os_arch != platform:
        raise RegistryError(f"{reference} is built for {os_arch}, expected {platform}")
    actual = config.get("rootfs", {}).get("diff_ids", [])
    if actual != diff_ids:
        raise RegistryError(
            f"{platform} image {digest} layers do not match the tested candidate "
            f"({len(actual)} registry layers vs {len(diff_ids)} tested)")
    platform_object = {"architecture": config["architecture"], "os": config["os"]}
    if config.get("variant"):
        platform_object["variant"] = config["variant"]
    log(f"{platform} {digest} matches the tested candidate ({len(actual)} layers)")
    return digest, media_type, raw, platform_object


def verify_index(registry: Registry, reference: str,
                 expected: dict[str, list[str]]) -> tuple[str, str, bytes, dict[str, str]]:
    """Check an index lists exactly the expected platforms, each the tested image."""
    found = registry.manifest(reference)
    if found is None:
        raise RegistryError(f"{registry.repository}:{reference} does not exist")
    digest, media_type, raw = found
    if media_type not in INDEX_MEDIA_TYPES:
        raise RegistryError(f"{reference} is a {media_type}, not a multi-platform index")
    children: dict[str, str] = {}
    for entry in json.loads(raw).get("manifests", []):
        p = entry.get("platform", {})
        platform = f"{p.get('os')}/{p.get('architecture')}"
        if platform in children:
            raise RegistryError(f"index {digest} lists {platform} twice")
        children[platform] = entry["digest"]
    if set(children) != set(expected):
        raise RegistryError(f"index {digest} lists {sorted(children)}, expected exactly {sorted(expected)}")
    for platform, child in children.items():
        verify_image(registry, child, platform, expected[platform])
    log(f"index {digest} lists exactly the tested images for {', '.join(sorted(children))}")
    return digest, media_type, raw, children


def point_tag(registry: Registry, tag: str, digest: str, media_type: str, raw: bytes) -> None:
    current = registry.manifest(tag)
    if current is None or current[0] != digest:
        registry.put_manifest(tag, media_type, raw)
    confirmed = registry.manifest(tag)
    if confirmed is None or confirmed[0] != digest:
        raise RegistryError(f"{registry.repository}:{tag} does not resolve to {digest} after writing it")
    log(f"{registry.repository}:{tag} -> {digest}")


def assemble(registry: Registry, args: argparse.Namespace) -> tuple[str, dict[str, str]]:
    expected = load_expectations(args.expect)
    references = platform_pairs(args.manifest, "--manifest")
    if set(references) != set(expected):
        raise RegistryError(f"--manifest platforms {sorted(references)} differ from --expect {sorted(expected)}")
    entries, child_types = [], set()
    for platform in sorted(references):
        digest, media_type, raw, platform_object = verify_image(
            registry, references[platform], platform, expected[platform])
        child_types.add(media_type)
        entries.append({"mediaType": media_type, "digest": digest, "size": len(raw), "platform": platform_object})
    if len(child_types) != 1:
        raise RegistryError(f"the platform images mix manifest types {sorted(child_types)}")
    index_type = INDEX_FOR[child_types.pop()]
    body = json.dumps({"schemaVersion": 2, "mediaType": index_type, "manifests": entries},
                      separators=(",", ":"), sort_keys=True).encode()
    registry.put_manifest(args.tag, index_type, body)
    digest, media_type, raw, children = verify_index(registry, args.tag, expected)
    if raw != body:
        raise RegistryError(f"{args.tag} resolves to {digest}, not the index just written")
    log(f"{registry.repository}:{args.tag} -> index {digest}")
    return digest, children


def promote(registry: Registry, args: argparse.Namespace) -> tuple[str, dict[str, str]]:
    if not args.tag:
        raise RegistryError("promote needs at least one --tag")
    digest, media_type, raw, children = verify_index(registry, args.source, load_expectations(args.expect))
    for tag in args.tag:
        point_tag(registry, tag, digest, media_type, raw)
    return digest, children


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for name, helptext in (("assemble", "write the index of tested images under the build tag"),
                           ("promote", "point tags at a verified index")):
        command = commands.add_parser(name, help=helptext)
        command.add_argument("--image", required=True, help="registry/owner/name, lowercase")
        command.add_argument("--expect", action="append", default=[], required=True,
                             help="PLATFORM=path to the tested image's diff IDs JSON")
    commands.choices["assemble"].add_argument("--manifest", action="append", default=[], required=True,
                                              help="PLATFORM=tag or digest of its pushed image")
    commands.choices["assemble"].add_argument("--tag", required=True, help="build tag for the index")
    commands.choices["promote"].add_argument("--source", required=True, help="index digest to promote")
    commands.choices["promote"].add_argument("--tag", action="append", default=[], help="tag to point at it")
    args = parser.parse_args()

    tags = [args.tag] if args.command == "assemble" else args.tag
    for tag in tags:
        if not TAG.match(tag):
            raise RegistryError(f"invalid tag '{tag}'")
    token, actor = os.environ.get("GITHUB_TOKEN", ""), os.environ.get("GITHUB_ACTOR", "")
    if not token or not actor:
        raise RegistryError("GITHUB_TOKEN and GITHUB_ACTOR must be set")
    registry = Registry(args.image, (actor, token), push=True)

    digest, children = assemble(registry, args) if args.command == "assemble" else promote(registry, args)

    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as handle:
            handle.write(f"digest={digest}\n")
            handle.write(f"platform_digests={json.dumps(children, sort_keys=True, separators=(',', ':'))}\n")
    print(digest)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except RegistryError as error:
        print(f"::error title=Promotion failed::{error}", file=sys.stderr)
        sys.exit(1)
