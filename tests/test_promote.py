"""Unit tests for assembling and promoting multi-platform images (in-memory registry)."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from oci_registry import RegistryError  # noqa: E402
from promote import (DOCKER_LIST, DOCKER_MANIFEST, OCI_MANIFEST, assemble, load_expectations,  # noqa: E402
                     promote, verify_index)


def digest_of(body: bytes) -> str:
    return "sha256:" + hashlib.sha256(body).hexdigest()


class FakeRegistry:
    repository = "owner/musescore-web"

    def __init__(self) -> None:
        self.blobs: dict[str, bytes] = {}
        self.manifests: dict[str, tuple[str, bytes]] = {}   # digest -> (media type, bytes)
        self.tags: dict[str, str] = {}                       # tag -> digest

    def add_image(self, tag: str, arch: str, diff_ids: list[str], media_type: str = DOCKER_MANIFEST,
                  os_name: str = "linux", variant: str | None = None) -> str:
        config = {"os": os_name, "architecture": arch, "rootfs": {"type": "layers", "diff_ids": diff_ids}}
        if variant:
            config["variant"] = variant
        config_bytes = json.dumps(config).encode()
        self.blobs[digest_of(config_bytes)] = config_bytes
        manifest = json.dumps({"schemaVersion": 2, "mediaType": media_type,
                               "config": {"digest": digest_of(config_bytes)}, "layers": []}).encode()
        return self.put_manifest(tag, media_type, manifest)

    def manifest(self, reference: str):
        digest = reference if reference.startswith("sha256:") else self.tags.get(reference)
        if digest is None or digest not in self.manifests:
            return None
        media_type, raw = self.manifests[digest]
        return digest, media_type, raw

    def blob(self, digest: str) -> bytes:
        return self.blobs[digest]

    def put_manifest(self, tag: str, media_type: str, body: bytes) -> str:
        digest = digest_of(body)
        self.manifests[digest] = (media_type, body)
        self.tags[tag] = digest
        return digest


AMD64 = ["sha256:" + "a" * 64, "sha256:" + "b" * 64]
ARM64 = ["sha256:" + "c" * 64, "sha256:" + "d" * 64]


class PromoteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.registry = FakeRegistry()
        self.registry.add_image("4.7.8-build.1.1-amd64", "amd64", AMD64)
        self.registry.add_image("4.7.8-build.1.1-arm64", "arm64", ARM64, variant="v8")

    def expect(self, **diff_ids: list[str]) -> list[str]:
        values = []
        for arch, ids in diff_ids.items():
            path = Path(self.tmp.name) / f"{arch}.json"
            path.write_text(json.dumps(ids), encoding="utf-8")
            values.append(f"linux/{arch}={path}")
        return values

    def assemble(self, expect: list[str], manifests: dict[str, str] | None = None):
        manifests = manifests or {"amd64": "4.7.8-build.1.1-amd64", "arm64": "4.7.8-build.1.1-arm64"}
        args = argparse.Namespace(expect=expect, tag="4.7.8-build.1.1",
                                  manifest=[f"linux/{arch}={ref}" for arch, ref in manifests.items()])
        return assemble(self.registry, args)

    def test_assemble_lists_exactly_the_tested_images(self) -> None:
        digest, children = self.assemble(self.expect(amd64=AMD64, arm64=ARM64))
        media_type, raw = self.registry.manifests[digest]
        self.assertEqual(media_type, DOCKER_LIST)
        index = json.loads(raw)
        self.assertEqual([m["platform"] for m in index["manifests"]],
                         [{"architecture": "amd64", "os": "linux"},
                          {"architecture": "arm64", "os": "linux", "variant": "v8"}])
        self.assertEqual(children, {"linux/amd64": self.registry.tags["4.7.8-build.1.1-amd64"],
                                    "linux/arm64": self.registry.tags["4.7.8-build.1.1-arm64"]})
        self.assertEqual(self.registry.tags["4.7.8-build.1.1"], digest)

    def test_assemble_is_idempotent(self) -> None:
        first, _ = self.assemble(self.expect(amd64=AMD64, arm64=ARM64))
        second, _ = self.assemble(self.expect(amd64=AMD64, arm64=ARM64))
        self.assertEqual(first, second)

    def test_untested_layers_refused(self) -> None:
        with self.assertRaisesRegex(RegistryError, "do not match the tested candidate"):
            self.assemble(self.expect(amd64=AMD64, arm64=AMD64))
        self.assertNotIn("4.7.8-build.1.1", self.registry.tags)

    def test_wrong_architecture_refused(self) -> None:
        with self.assertRaisesRegex(RegistryError, "built for linux/amd64, expected linux/arm64"):
            self.assemble(self.expect(amd64=AMD64, arm64=AMD64),
                          {"amd64": "4.7.8-build.1.1-amd64", "arm64": "4.7.8-build.1.1-amd64"})

    def test_platform_sets_must_agree(self) -> None:
        with self.assertRaisesRegex(RegistryError, "differ from --expect"):
            self.assemble(self.expect(amd64=AMD64), {"amd64": "4.7.8-build.1.1-amd64",
                                                    "arm64": "4.7.8-build.1.1-arm64"})

    def test_mixed_manifest_types_refused(self) -> None:
        self.registry.add_image("oci-arm64", "arm64", ARM64, media_type=OCI_MANIFEST)
        with self.assertRaisesRegex(RegistryError, "mix manifest types"):
            self.assemble(self.expect(amd64=AMD64, arm64=ARM64),
                          {"amd64": "4.7.8-build.1.1-amd64", "arm64": "oci-arm64"})

    def test_promote_points_tags_at_the_index(self) -> None:
        digest, _ = self.assemble(self.expect(amd64=AMD64, arm64=ARM64))
        args = argparse.Namespace(expect=self.expect(amd64=AMD64, arm64=ARM64), source=digest,
                                  tag=["4.7.8", "latest"])
        promoted, _ = promote(self.registry, args)
        self.assertEqual(promoted, digest)
        self.assertEqual(self.registry.tags["4.7.8"], digest)
        self.assertEqual(self.registry.tags["latest"], digest)

    def test_promote_refuses_a_single_platform_source(self) -> None:
        args = argparse.Namespace(expect=self.expect(amd64=AMD64), source="4.7.8-build.1.1-amd64", tag=["latest"])
        with self.assertRaisesRegex(RegistryError, "not a multi-platform index"):
            promote(self.registry, args)
        self.assertNotIn("latest", self.registry.tags)

    def test_index_missing_a_platform_refused(self) -> None:
        self.assemble(self.expect(amd64=AMD64, arm64=ARM64))
        expectations = self.expect(amd64=AMD64)  # index has arm64 too: exactly the expected set is required
        with self.assertRaisesRegex(RegistryError, "expected exactly"):
            verify_index(self.registry, "4.7.8-build.1.1", load_expectations(expectations))


if __name__ == "__main__":
    unittest.main()
