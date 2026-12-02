#!/usr/bin/env python3
"""Verify the live GitHub Pages manifest and every asset it references."""
from __future__ import annotations

import hashlib
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request


def fetch(url: str) -> bytes:
    last_error: Exception | None = None
    for attempt in range(5):
        try:
            request = urllib.request.Request(
                url,
                headers={"Cache-Control": "no-cache", "Pragma": "no-cache"},
            )
            with urllib.request.urlopen(request, timeout=60) as response:
                final = urllib.parse.urlsplit(response.geturl())
                expected = urllib.parse.urlsplit(url)
                if (final.scheme, final.netloc) != (expected.scheme, expected.netloc):
                    raise RuntimeError(f"unexpected cross-origin redirect for {url}")
                return response.read()
        except (urllib.error.URLError, TimeoutError, RuntimeError) as error:
            last_error = error
            if attempt < 4:
                time.sleep(2 ** attempt)
    raise RuntimeError(f"could not fetch {url}: {last_error}") from None


def safe_asset_url(base_url: str, relative: str) -> str:
    if (
        not isinstance(relative, str)
        or not relative
        or relative.startswith("/")
        or any(
            not segment
            or segment in (".", "..")
            or any(not (char.isascii() and (char.isalnum() or char in "-_.")) for char in segment)
            for segment in relative.split("/")
        )
    ):
        raise RuntimeError(f"unsafe catalogue asset path: {relative!r}")
    base = base_url.rstrip("/") + "/"
    url = urllib.parse.urljoin(base, relative)
    if urllib.parse.urlsplit(url).netloc != urllib.parse.urlsplit(base).netloc:
        raise RuntimeError(f"catalogue asset escaped the Pages origin: {relative}")
    return url


def verify_asset(base_url: str, descriptor: dict, *, size_key: str, hash_key: str) -> None:
    relative = descriptor.get("file")
    url = safe_asset_url(base_url, relative)
    data = fetch(url)
    expected_size = descriptor.get(size_key)
    expected_hash = descriptor.get(hash_key)
    actual_hash = hashlib.sha256(data).hexdigest()
    if not isinstance(expected_size, int) or len(data) != expected_size:
        raise RuntimeError(
            f"published asset size mismatch for {relative}: "
            f"expected {expected_size}, received {len(data)}"
        )
    if not isinstance(expected_hash, str) or actual_hash != expected_hash:
        raise RuntimeError(
            f"published asset SHA-256 mismatch for {relative}: "
            f"expected {expected_hash}, received {actual_hash}"
        )


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("usage: verify_published_catalog.py <pages-base-url>")
    base_url = sys.argv[1].strip()
    parsed = urllib.parse.urlsplit(base_url)
    if parsed.scheme != "https" or not parsed.netloc or parsed.query or parsed.fragment:
        raise SystemExit("Pages base URL must be an HTTPS origin/path without query or fragment")

    manifest_url = urllib.parse.urljoin(base_url.rstrip("/") + "/", "manifest.json")
    manifest = json.loads(fetch(manifest_url))
    if manifest.get("manifest_schema_version") != 3:
        raise RuntimeError("published manifest does not use immutable catalogue schema 3")

    verify_asset(
        base_url,
        manifest["search_index"],
        size_key="compressed_size",
        hash_key="compressed_sha256",
    )
    verify_asset(
        base_url,
        manifest["metadata"]["genres"],
        size_key="size",
        hash_key="sha256",
    )
    shards = manifest["shards"]["files"]
    if not isinstance(shards, list) or not shards:
        raise RuntimeError("published manifest contains no detail shards")
    for descriptor in shards:
        verify_asset(
            base_url,
            descriptor,
            size_key="compressed_size",
            hash_key="compressed_sha256",
        )

    print(
        f"Live catalogue verified: {manifest['game_count']} games, "
        f"{len(shards)} shards, index and genres; all published sizes and SHA-256 hashes match."
    )


if __name__ == "__main__":
    main()
