"""Regression tests for live catalogue asset integrity verification."""
from __future__ import annotations

import hashlib
import unittest

import zstandard

from scripts.verify_published_catalog import verify_uncompressed_asset


class PublishedAssetIntegrityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.raw = b'{"games":[{"amethys_id":1001}]}'
        self.compressed = zstandard.ZstdCompressor().compress(self.raw)
        self.descriptor = {
            "file": "versions/test/index/games-index.json.zst",
            "size": len(self.raw),
            "sha256": hashlib.sha256(self.raw).hexdigest(),
        }

    def test_accepts_matching_uncompressed_size_and_sha256(self) -> None:
        self.assertEqual(
            verify_uncompressed_asset(self.compressed, self.descriptor),
            self.raw,
        )

    def test_rejects_uncompressed_size_mismatch(self) -> None:
        descriptor = {**self.descriptor, "size": len(self.raw) + 1}
        with self.assertRaisesRegex(RuntimeError, "uncompressed asset size mismatch"):
            verify_uncompressed_asset(self.compressed, descriptor)

    def test_rejects_uncompressed_sha256_mismatch(self) -> None:
        descriptor = {**self.descriptor, "sha256": "0" * 64}
        with self.assertRaisesRegex(RuntimeError, "uncompressed asset SHA-256 mismatch"):
            verify_uncompressed_asset(self.compressed, descriptor)

    def test_rejects_missing_uncompressed_metadata(self) -> None:
        descriptor = {"file": self.descriptor["file"]}
        with self.assertRaisesRegex(RuntimeError, "missing or unsafe uncompressed size"):
            verify_uncompressed_asset(self.compressed, descriptor)

    def test_rejects_corrupted_compressed_bytes(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "decompression failed"):
            verify_uncompressed_asset(b"not-zstandard", self.descriptor)


if __name__ == "__main__":
    unittest.main()
