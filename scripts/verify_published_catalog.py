#!/usr/bin/env python3
"""Verify the live GitHub Pages manifest and every asset it references."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
from pathlib import Path
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import zstandard

try:
    from .price_source_policy import load_approved_price_sources
except ImportError:  # Executed directly by the catalogue workflow.
    from price_source_policy import load_approved_price_sources

APPROVED_PRICE_SOURCES_PATH = (
    Path(__file__).resolve().parents[1] / "catalogs" / "approved-price-sources.json"
)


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


def verify_asset(base_url: str, descriptor: dict, *, size_key: str, hash_key: str) -> bytes:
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
    return data


def verify_uncompressed_asset(compressed: bytes, descriptor: dict) -> bytes:
    relative = descriptor.get("file")
    expected_size = descriptor.get("size")
    expected_hash = descriptor.get("sha256")
    if not isinstance(expected_size, int) or not 0 < expected_size <= 128 * 1024 * 1024:
        raise RuntimeError(
            f"published asset has missing or unsafe uncompressed size for {relative}: {expected_size}"
        )
    try:
        decoded = zstandard.ZstdDecompressor().decompress(
            compressed, max_output_size=expected_size
        )
    except zstandard.ZstdError as error:
        raise RuntimeError(f"published asset decompression failed for {relative}: {error}") from None
    actual_hash = hashlib.sha256(decoded).hexdigest()
    if len(decoded) != expected_size:
        raise RuntimeError(
            f"published uncompressed asset size mismatch for {relative}: "
            f"expected {expected_size}, received {len(decoded)}"
        )
    if not isinstance(expected_hash, str) or actual_hash != expected_hash:
        raise RuntimeError(
            f"published uncompressed asset SHA-256 mismatch for {relative}: "
            f"expected {expected_hash}, received {actual_hash}"
        )
    return decoded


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

    index_compressed = verify_asset(
        base_url,
        manifest["search_index"],
        size_key="compressed_size",
        hash_key="compressed_sha256",
    )
    verify_uncompressed_asset(index_compressed, manifest["search_index"])
    verify_asset(
        base_url,
        manifest["metadata"]["genres"],
        size_key="size",
        hash_key="sha256",
    )

    price_count = int(manifest.get("price_count", 0))
    fresh_price_count = int(manifest.get("fresh_price_count", 0))
    if price_count < 0 or fresh_price_count < 0 or fresh_price_count > price_count:
        raise RuntimeError("published manifest has invalid regional price counts")
    if manifest.get("price_freshness_window_seconds") != 48 * 60 * 60:
        raise RuntimeError("published manifest has an unsupported price freshness window")
    price_index = manifest.get("regional_prices_index")
    if fresh_price_count:
        if not isinstance(price_index, dict):
            raise RuntimeError("fresh regional prices exist but the sidecar index is missing")
        compressed_prices = verify_asset(
            base_url,
            price_index,
            size_key="compressed_size",
            hash_key="compressed_sha256",
        )
        decoded_prices = verify_uncompressed_asset(compressed_prices, price_index)
        rows = json.loads(decoded_prices)
        if len(rows) != price_index.get("records"):
            raise RuntimeError("regional price sidecar record count does not match its manifest")
        if price_index.get("record_fields") != ["amethys_id", "prices", "stores"]:
            raise RuntimeError("regional price sidecar record fields are invalid")
        if sum(len(row[1]) for row in rows if isinstance(row, list) and len(row) == 3) != fresh_price_count:
            raise RuntimeError("regional price sidecar snapshot count does not match the manifest")
        generated_at = dt.datetime.fromisoformat(
            manifest["generated_at"].replace("Z", "+00:00")
        )
        previous_id = 0
        for row in rows:
            if (
                not isinstance(row, list)
                or len(row) != 3
                or not isinstance(row[0], int)
                or row[0] <= previous_id
                or not isinstance(row[1], list)
                or not row[1]
                or not isinstance(row[2], list)
                or not row[2]
            ):
                raise RuntimeError("regional price sidecar contains an invalid row")
            previous_id = row[0]
            approved_sources = load_approved_price_sources(APPROVED_PRICE_SOURCES_PATH)
            for price in row[1]:
                source = price.get("source") if isinstance(price, dict) else None
                if not isinstance(source, str) or source not in approved_sources:
                    raise RuntimeError(
                        "regional price sidecar contains a source not approved for production"
                    )
                checked_at = price.get("checked_at") if isinstance(price, dict) else None
                if not isinstance(checked_at, str):
                    raise RuntimeError("regional price sidecar contains a price without checked_at")
                checked = dt.datetime.fromisoformat(checked_at.replace("Z", "+00:00"))
                if not generated_at - dt.timedelta(hours=48) <= checked <= generated_at:
                    raise RuntimeError("regional price sidecar contains a stale or future snapshot")
    elif price_index is not None:
        raise RuntimeError("regional price sidecar exists without fresh price records")

    shards = manifest["shards"]["files"]
    if not isinstance(shards, list) or not shards:
        raise RuntimeError("published manifest contains no detail shards")
    for descriptor in shards:
        compressed = verify_asset(
            base_url,
            descriptor,
            size_key="compressed_size",
            hash_key="compressed_sha256",
        )
        verify_uncompressed_asset(compressed, descriptor)

    print(
        f"Live catalogue verified: {manifest['game_count']} games, "
        f"{len(shards)} shards, index and genres; "
        f"fresh regional prices={fresh_price_count}, sidecar={bool(price_index)}; "
        "all published sizes and SHA-256 hashes match."
    )


if __name__ == "__main__":
    main()
