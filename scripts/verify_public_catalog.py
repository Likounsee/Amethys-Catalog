#!/usr/bin/env python3
"""Validate the public compact catalogue before publishing it."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
from pathlib import Path

import zstandard

try:
    # Works when invoked as a module from the repository root.
    from scripts.build_igdb_catalog_db import STORE_URL_HOSTS, iso_currency_minor_unit_exponent, is_valid_cover_url, is_valid_store_url, price_is_fresh
except ModuleNotFoundError:
    # Direct script execution puts scripts/, not the repository root, on sys.path.
    from build_igdb_catalog_db import STORE_URL_HOSTS, iso_currency_minor_unit_exponent, is_valid_cover_url, is_valid_store_url, price_is_fresh

ROOT = Path(__file__).resolve().parents[1]
PUBLIC = ROOT / "public"


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def decompress_and_verify(data: bytes, descriptor: dict, label: str) -> bytes:
    expected_size = descriptor.get("size")
    expected_hash = descriptor.get("sha256")
    if not isinstance(expected_size, int) or expected_size < 0:
        raise AssertionError(f"{label}: missing or invalid uncompressed size")
    if not isinstance(expected_hash, str) or len(expected_hash) != 64:
        raise AssertionError(f"{label}: missing or invalid uncompressed SHA-256")
    decoded = zstandard.ZstdDecompressor().decompress(
        data, max_output_size=expected_size
    )
    assert len(decoded) == expected_size, (
        f"{label}: uncompressed size mismatch: expected {expected_size}, received {len(decoded)}"
    )
    actual_hash = sha256(decoded)
    assert actual_hash == expected_hash, (
        f"{label}: uncompressed SHA-256 mismatch: expected {expected_hash}, received {actual_hash}"
    )
    return decoded


def main() -> None:
    manifest = json.loads((PUBLIC / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["manifest_schema_version"] == 3
    assert manifest["catalog_schema_version"] == 6
    assert manifest["generated_at"].endswith("Z"), "manifest generated_at must use canonical UTC Z format"
    assert manifest["catalog_version"] == manifest["generated_at"]
    version_path = manifest["generated_at"].replace("-", "").replace(":", "")
    version_prefix = f"versions/{version_path}"
    assert manifest["search_index"]["file"] == f"{version_prefix}/index/games-index.json.zst"
    assert manifest["metadata"]["genres"]["file"] == f"{version_prefix}/metadata/genres.json"
    assert manifest["shards"]["path_template"] == f"{version_prefix}/shards/{{bucket:06d}}.json.zst"
    assert manifest["game_count"] > 0
    assert 0 <= manifest["store_product_count"] <= manifest["game_count"]
    assert manifest["shards"]["game_count"] == manifest["game_count"]
    assert manifest.get("promotion_count", 0) >= 0
    assert manifest.get("price_count", 0) >= 0
    assert manifest.get("fresh_price_count", 0) >= 0
    assert manifest.get("price_freshness_window_seconds") == 48 * 60 * 60

    index_meta = manifest["search_index"]
    index_path = PUBLIC / index_meta["file"]
    index_bytes = index_path.read_bytes()
    assert len(index_bytes) == index_meta["compressed_size"]
    assert sha256(index_bytes) == index_meta["compressed_sha256"]
    index_raw = decompress_and_verify(index_bytes, index_meta, index_meta["file"])
    index = json.loads(index_raw)
    assert len(index) == manifest["store_product_count"]
    ids = [int(item[0]) for item in index]
    search_promotions: dict[int, list[dict]] = {}
    assert len(ids) == len(set(ids)), "duplicate Amethys IDs in search index"
    for row in index:
        assert isinstance(row, list) and 4 <= len(row) <= 6, (
            "search index rows must contain identity, title, slug, genres, optional cover and promotions"
        )
        assert isinstance(row[1], str) and row[1].strip(), (
            f"search index row {row[0]} has an empty title"
        )
        assert isinstance(row[3], list), (
            f"search index row {row[0]} has invalid genres"
        )
        if len(row) >= 5 and row[4] is not None:
            assert isinstance(row[4], str) and is_valid_cover_url(row[4]), (
                f"search index row {row[0]} has an invalid cover URL"
            )
        promotions = row[5] if len(row) == 6 else []
        assert isinstance(promotions, list), f"search index row {row[0]} has invalid promotions"
        search_promotions[int(row[0])] = promotions

    shard_total = 0
    shard_ids = set()
    verified_store_identities = 0
    storefront_game_ids = set()
    verified_source_identities = 0
    verified_promotions = 0
    verified_prices = 0
    fresh_price_count = 0
    latest_price_checked_at = None
    expected_price_rows: dict[int, list] = {}
    shard_promotions: dict[int, list[dict]] = {}
    store_games: dict[str, set[int]] = {}
    store_identity_counts: dict[str, int] = {}
    for item in manifest["shards"]["files"]:
        assert item["file"] == f"{version_prefix}/shards/{item['bucket']:06d}.json.zst"
        path = PUBLIC / item["file"]
        compressed = path.read_bytes()
        assert len(compressed) == item["compressed_size"], item["file"]
        assert sha256(compressed) == item["compressed_sha256"], item["file"]
        shard_raw = decompress_and_verify(compressed, item, item["file"])
        records = json.loads(shard_raw)
        assert len(records) == item["game_count"], item["file"]
        for record in records:
            game_id = int(record["amethys_id"])
            cover_url = record.get("cover_url")
            assert cover_url is None or (
                isinstance(cover_url, str) and is_valid_cover_url(cover_url)
            ), f"game {game_id} has an invalid cover URL"
            for credit_field in ("developer", "publisher"):
                credit = record.get(credit_field)
                assert credit is None or (
                    isinstance(credit, str)
                    and credit.strip()
                    and len(credit.encode("utf-8")) <= 512
                    and "\0" not in credit
                ), f"game {game_id} has invalid {credit_field} metadata"
            stores = record.get("stores", [])
            assert isinstance(stores, list), (
                f"game {game_id} has an invalid store identity list"
            )
            for store in stores:
                assert isinstance(store, dict), (
                    f"game {game_id} has an invalid store identity record"
                )
                store_name = store.get("store")
                assert isinstance(store_name, str) and store_name in STORE_URL_HOSTS, (
                    f"game {game_id} has an unsupported store identity"
                )
                external_id = store.get("external_id")
                assert isinstance(external_id, str) and external_id.strip(), (
                    f"game {game_id} has an empty store product ID"
                )
                store_url = store.get("url")
                assert store_url is None or (
                    isinstance(store_url, str)
                    and is_valid_store_url(store_url, store_name)
                ), f"game {game_id} has an invalid store URL for {store_name}"
                if store_url and is_valid_store_url(store_url, store_name):
                    storefront_game_ids.add(game_id)
                    store_games.setdefault(store_name, set()).add(game_id)
                    store_identity_counts[store_name] = store_identity_counts.get(store_name, 0) + 1
            verified_store_identities += len(stores)
            promotions = record.get("promotions", [])
            assert isinstance(promotions, list), f"game {game_id} has invalid promotions"
            known_store_products = {
                (store.get("store"), store.get("external_id")): store.get("url")
                for store in stores
            }
            for promotion in promotions:
                assert isinstance(promotion, dict), f"game {game_id} has an invalid promotion"
                assert promotion.get("store") in STORE_URL_HOSTS, f"game {game_id} has an unsupported promotion store"
                assert isinstance(promotion.get("external_id"), str) and promotion["external_id"], f"game {game_id} has an invalid promotion product ID"
                assert known_store_products.get((promotion["store"], promotion["external_id"])) == promotion.get("source_url"), f"game {game_id} promotion is not tied to its official store identity"
                current_price = promotion.get("current_price_minor")
                regular_price = promotion.get("regular_price_minor")
                assert isinstance(current_price, int) and not isinstance(current_price, bool) and current_price >= 0, f"game {game_id} has an invalid current price"
                assert isinstance(regular_price, int) and not isinstance(regular_price, bool) and regular_price > current_price, f"game {game_id} has an invalid regular price"
                currency = promotion.get("currency")
                assert isinstance(currency, str) and len(currency) == 3 and currency.isascii() and currency.isalpha() and currency == currency.upper(), f"game {game_id} has an invalid currency"
                assert is_valid_store_url(promotion.get("source_url", ""), promotion["store"]), f"game {game_id} has an invalid promotion source URL"
                for timestamp in ("valid_from", "valid_until", "checked_at"):
                    value = promotion.get(timestamp)
                    assert isinstance(value, str) and value.endswith("Z"), f"game {game_id} promotion has invalid {timestamp}"
                    parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
                    assert parsed.utcoffset() == dt.timedelta(0), f"game {game_id} promotion {timestamp} must be UTC"
                assert promotion["valid_until"] > promotion["valid_from"], f"game {game_id} has an invalid promotion window"
                verified_promotions += 1
            shard_promotions[game_id] = promotions
            prices = record.get("prices", [])
            assert isinstance(prices, list), f"game {game_id} has invalid prices"
            seen_prices = set()
            for price in prices:
                assert isinstance(price, dict), f"game {game_id} has an invalid price"
                store_name = price.get("store")
                external_id = price.get("external_id")
                region = price.get("region_country")
                currency = price.get("currency")
                assert store_name in STORE_URL_HOSTS, f"game {game_id} has an unsupported price store"
                assert isinstance(external_id, str) and external_id, f"game {game_id} has an invalid price product ID"
                assert known_store_products.get((store_name, external_id)) == price.get("source_url"), f"game {game_id} price is not tied to its official store identity"
                assert isinstance(region, str) and len(region) == 2 and region.isascii() and region.isalpha() and region == region.upper(), f"game {game_id} has an invalid price region"
                assert isinstance(currency, str) and len(currency) == 3 and currency.isascii() and currency.isalpha() and currency == currency.upper(), f"game {game_id} has an invalid price currency"
                current_price = price.get("current_price_minor")
                regular_price = price.get("regular_price_minor")
                exponent = price.get("minor_unit_exponent")
                assert isinstance(current_price, int) and not isinstance(current_price, bool) and current_price >= 0, f"game {game_id} has an invalid current price"
                assert regular_price is None or (isinstance(regular_price, int) and not isinstance(regular_price, bool) and regular_price >= current_price), f"game {game_id} has an invalid regular price"
                assert isinstance(exponent, int) and not isinstance(exponent, bool) and 0 <= exponent <= 4, f"game {game_id} has an invalid minor-unit exponent"
                assert exponent == iso_currency_minor_unit_exponent(currency), (
                    f"game {game_id} price currency {currency} requires minor-unit exponent "
                    f"{iso_currency_minor_unit_exponent(currency)}, got {exponent}"
                )
                assert isinstance(price.get("price_id"), str) and price["price_id"], f"game {game_id} has an invalid price ID"
                assert isinstance(price.get("source"), str) and price["source"], f"game {game_id} has an invalid price source"
                assert is_valid_store_url(price.get("source_url", ""), store_name), f"game {game_id} has an invalid price source URL"
                checked_at = price.get("checked_at")
                assert isinstance(checked_at, str) and checked_at.endswith("Z"), f"game {game_id} price has invalid checked_at"
                parsed_checked_at = dt.datetime.fromisoformat(checked_at.replace("Z", "+00:00"))
                assert parsed_checked_at.utcoffset() == dt.timedelta(0), f"game {game_id} price checked_at must be UTC"
                identity = (store_name, external_id, region, currency)
                assert identity not in seen_prices, f"game {game_id} repeats regional price {identity}"
                seen_prices.add(identity)
                verified_prices += 1
                checked_at = price["checked_at"]
                if latest_price_checked_at is None or checked_at > latest_price_checked_at:
                    latest_price_checked_at = checked_at
                if price_is_fresh(price, manifest["generated_at"]):
                    fresh_price_count += 1
            fresh_prices = [
                price for price in prices
                if price_is_fresh(price, manifest["generated_at"])
            ]
            if fresh_prices:
                matching_stores = [
                    {
                        "store": store.get("store"),
                        "external_id": store.get("external_id"),
                        "name": store.get("name"),
                        "url": store.get("url"),
                    }
                    for store in stores
                    if any(
                        price.get("store") == store.get("store")
                        and price.get("external_id") == store.get("external_id")
                        and price.get("source_url") == store.get("url")
                        for price in fresh_prices
                    )
                ]
                assert matching_stores, f"game {game_id} has fresh prices without a store identity"
                matching_stores.sort(
                    key=lambda store: (store["store"], store["external_id"])
                )
                expected_price_rows[game_id] = [game_id, fresh_prices, matching_stores]
            source_ids = record.get("source_ids", [])
            assert isinstance(source_ids, list), (
                f"game {game_id} has an invalid source identity list"
            )
            seen_source_ids = set()
            for source_id in source_ids:
                assert isinstance(source_id, dict), (
                    f"game {game_id} has an invalid source identity record"
                )
                source = source_id.get("source")
                external_id = source_id.get("external_id")
                assert isinstance(source, str) and source, (
                    f"game {game_id} has an empty source namespace"
                )
                assert isinstance(external_id, str) and external_id, (
                    f"game {game_id} has an empty external identity"
                )
                identity = (source, external_id)
                assert identity not in seen_source_ids, (
                    f"game {game_id} repeats source identity {identity}"
                )
                seen_source_ids.add(identity)
            verified_source_identities += len(source_ids)
            assert game_id // manifest["shards"]["bucket_size"] == item["bucket"]
            assert game_id not in shard_ids, f"duplicate game ID {game_id}"
            shard_ids.add(game_id)
        shard_total += len(records)

    assert shard_total == manifest["game_count"]
    assert set(ids).issubset(shard_ids), "search index references a missing detail shard entry"
    assert set(ids).issubset(storefront_game_ids), "search index contains a game without a verified commercial store identity"
    assert verified_store_identities == manifest["store_identity_count"], (
        "manifest store identity count does not match detail shards"
    )
    coverage = manifest.get("coverage")
    assert isinstance(coverage, dict), "manifest is missing catalogue coverage metrics"
    assert coverage.get("storefront_games") == len(storefront_game_ids), (
        "manifest storefront game coverage does not match detail shards"
    )
    assert coverage.get("games_without_valid_store_identity") == (
        manifest["game_count"] - len(storefront_game_ids)
    ), "manifest count of games without a valid store identity is incorrect"
    actual_store_coverage = [
        {
            "store": store_name,
            "game_count": len(game_ids),
            "identity_count": store_identity_counts[store_name],
        }
        for store_name, game_ids in sorted(store_games.items())
    ]
    assert coverage.get("by_store") == actual_store_coverage, (
        "manifest per-store coverage does not match detail shards"
    )
    assert verified_source_identities == manifest["source_identity_count"], (
        "manifest source identity count does not match detail shards"
    )
    assert verified_promotions == manifest.get("promotion_count", 0), (
        "manifest promotion count does not match detail shards"
    )
    assert verified_prices == manifest.get("price_count", 0), (
        "manifest price count does not match detail shards"
    )
    assert fresh_price_count == manifest.get("fresh_price_count", 0), (
        "manifest fresh price count does not match detail shards"
    )
    assert latest_price_checked_at == manifest.get("latest_price_checked_at"), (
        "manifest latest price timestamp does not match detail shards"
    )
    regional_price_index = manifest.get("regional_prices_index")
    if expected_price_rows:
        assert isinstance(regional_price_index, dict), (
            "fresh regional prices exist but the sidecar index is missing"
        )
        assert regional_price_index.get("records") == len(expected_price_rows)
        assert regional_price_index.get("record_fields") == ["amethys_id", "prices", "stores"]
        assert regional_price_index.get("file") == (
            f"{version_prefix}/index/regional-prices-index.json.zst"
        )
        price_index_path = PUBLIC / regional_price_index["file"]
        price_index_bytes = price_index_path.read_bytes()
        assert len(price_index_bytes) == regional_price_index["compressed_size"]
        assert sha256(price_index_bytes) == regional_price_index["compressed_sha256"]
        price_index_raw = decompress_and_verify(
            price_index_bytes, regional_price_index, regional_price_index["file"]
        )
        price_index_rows = json.loads(price_index_raw)
        expected_rows = [expected_price_rows[game_id] for game_id in sorted(expected_price_rows)]
        assert price_index_rows == expected_rows, (
            "regional price sidecar does not match fresh prices and store identities in detail shards"
        )
        assert sum(len(row[1]) for row in price_index_rows) == fresh_price_count
    else:
        assert regional_price_index is None, (
            "regional price sidecar must be omitted when no fresh prices exist"
        )
    assert all(
        search_promotions[game_id] == shard_promotions.get(game_id, [])
        for game_id in ids
    ), "search index and detail shards disagree on promotions for storefront games"
    genres_meta = manifest["metadata"]["genres"]
    genres_path = PUBLIC / genres_meta["file"]
    genres_bytes = genres_path.read_bytes()
    assert sha256(genres_bytes) == genres_meta["sha256"]
    print(
        f"Validated {len(ids)} purchasable games from {manifest['game_count']} master entries, {len(manifest['shards']['files'])} shards "
        f"and {manifest['store_identity_count']} store identities "
        f"plus {manifest['source_identity_count']} source identities and "
        f"{verified_promotions} verified promotions and {verified_prices} regional prices "
        f"({fresh_price_count} fresh); regional price sidecar={bool(regional_price_index)}."
    )


if __name__ == "__main__":
    main()
