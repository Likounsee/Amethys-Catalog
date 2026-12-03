#!/usr/bin/env python3
"""Build the public, compressed Amethys PC master catalogue from IGDB.

Secrets are read only from the process environment and are never written to the
database, logs, generated files, or GitHub Release assets.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import zstandard

try:
    from .price_source_policy import load_approved_price_sources
except ImportError:  # Executed directly by the catalogue workflow.
    from price_source_policy import load_approved_price_sources

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = ROOT / "scripts" / "catalog_schema.sql"
MASTER_JSON = ROOT / "catalogs" / "master-games-v1.json"
REGISTRY_PATH = ROOT / "catalogs" / "amethys-id-registry.json"
PROMOTIONS_PATH = ROOT / "catalogs" / "store-promotions-v1.json"
PRICES_PATH = ROOT / "catalogs" / "store-prices-v1.json"
APPROVED_PRICE_SOURCES_PATH = ROOT / "catalogs" / "approved-price-sources.json"
DB_PATH = ROOT / "catalog.db"
COMPRESSED_PATH = ROOT / "catalog.db.zst"
TOKEN_URL = "https://id.twitch.tv/oauth2/token"
API_ROOT = "https://api.igdb.com/v4"
PAGE_SIZE = 500
MAX_RETRIES = 6
WINDOWS_PC_PLATFORM_ID = 6

# Only stores that Amethys currently exposes as supported platform identities.
# itch.io is intentionally excluded. Unrecognized IGDB sources are ignored.
STORE_NAMES = {
    "steam": "steam",
    "gog": "gog",
    "epic games store": "epic",
    "epic game store": "epic",
    "epic games": "epic",
    "ea app": "ea",
    "origin": "ea",
    "ubisoft connect": "ubisoft",
    "ubisoft store": "ubisoft",
    "battle.net": "battle-net",
    "blizzard shop": "battle-net",
    "amazon games": "amazon-games",
    "amazon adg": "amazon-games",
    "humble store": "humble",
}


def http_request(url: str, *, data: bytes | None = None,
                 headers: dict[str, str] | None = None) -> bytes:
    request = urllib.request.Request(url, data=data, headers=headers or {})
    for attempt in range(MAX_RETRIES):
        try:
            with urllib.request.urlopen(request, timeout=90) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            if error.code not in (429, 500, 502, 503, 504) or attempt == MAX_RETRIES - 1:
                raise RuntimeError(f"IGDB/Twitch HTTP {error.code}; response body suppressed to protect credentials") from None
            retry_after = error.headers.get("Retry-After")
            time.sleep(float(retry_after) if retry_after else min(2 ** attempt, 30))
        except (urllib.error.URLError, TimeoutError):
            if attempt == MAX_RETRIES - 1:
                raise
            time.sleep(min(2 ** attempt, 30))
    raise RuntimeError("IGDB request retry limit reached")


def get_token(client_id: str, client_secret: str) -> str:
    query = urllib.parse.urlencode({
        "client_id": client_id,
        "client_secret": client_secret,
        "grant_type": "client_credentials",
    })
    payload = json.loads(http_request(
        f"{TOKEN_URL}?{query}", data=b"",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    ))
    token = payload.get("access_token")
    if not token:
        raise RuntimeError("Twitch OAuth response has no access_token")
    return token


def igdb_query(body: str, client_id: str, token: str) -> list[dict]:
    payload = http_request(f"{API_ROOT}/games", data=body.encode("utf-8"), headers={
        "Client-ID": client_id,
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Content-Type": "text/plain",
    })
    decoded = json.loads(payload)
    if not isinstance(decoded, list):
        raise RuntimeError("Unexpected IGDB response (expected an array)")
    return decoded


def split_source_identity_key(value: str) -> tuple[str, str] | None:
    """Split a persisted source key at its final separator.

    Source namespaces may contain a colon (for example store:steam), so
    splitting at the first colon would silently lose the complete namespace.
    """
    source, separator, external_id = str(value).rpartition(":")
    if not separator or not source or not external_id:
        return None
    return source, external_id


def load_identity_state() -> tuple[
    dict[int, int], set[int], dict[tuple[str, str], int], dict[tuple[str, str], int]
]:
    registry = {
        "igdb_to_amethys_id": {},
        "source_to_amethys_id": {},
        "retired_or_known_ids": [],
    }
    if REGISTRY_PATH.exists():
        registry = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
    igdb_to_amethys = {
        int(key): int(value)
        for key, value in registry.get("igdb_to_amethys_id", {}).items()
    }
    source_ids: dict[tuple[str, str], int] = {}
    for key, value in registry.get("source_to_amethys_id", {}).items():
        identity = split_source_identity_key(str(key))
        if identity is not None:
            source_ids[identity] = int(value)
    for igdb_id, amethys_id in igdb_to_amethys.items():
        source_ids.setdefault(("igdb", str(igdb_id)), amethys_id)

    known_ids = {int(value) for value in registry.get("retired_or_known_ids", [])}
    previous_external: dict[tuple[str, str], int] = {}

    # Preserve the IDs already shipped in the small seed catalogue on first run.
    if MASTER_JSON.exists():
        previous = json.loads(MASTER_JSON.read_text(encoding="utf-8"))
        for game in previous.get("games", []):
            amethys_id = int(game["amethys_id"])
            known_ids.add(amethys_id)
            raw_igdb_id = game.get("igdb_id")
            if raw_igdb_id is None and str(game.get("id", "")).startswith("igdb-"):
                try:
                    raw_igdb_id = int(game["id"][5:])
                except ValueError:
                    raw_igdb_id = None
            if raw_igdb_id is not None:
                igdb_to_amethys.setdefault(int(raw_igdb_id), amethys_id)
                source_ids.setdefault(("igdb", str(raw_igdb_id)), amethys_id)
            for offer in game.get("offers", []):
                provider = str(offer.get("provider_id", "")).lower()
                external_id = str(offer.get("external_id", "")).strip()
                if provider in ("steam", "gog", "epic", "epic-games") and external_id:
                    store = "epic" if provider == "epic-games" else provider
                    previous_external[(store, external_id)] = amethys_id
                    source_ids.setdefault((f"store:{store}", external_id), amethys_id)

    known_ids.update(igdb_to_amethys.values())
    known_ids.update(source_ids.values())
    return igdb_to_amethys, known_ids, previous_external, source_ids


def iso_currency_minor_unit_exponent(currency: str) -> int:
    """Return the minor-unit exponent for a current ISO 4217 List One code."""
    if (
        not isinstance(currency, str)
        or len(currency) != 3
        or not currency.isascii()
        or not currency.isalpha()
        or currency != currency.upper()
    ):
        raise ValueError("currency must be an uppercase ISO currency code")

    # Use the same published ISO 4217 data source as the Rust client instead
    # of silently treating unknown, withdrawn or non-monetary codes as 2dp.
    # XAD is present in the Python package's source table but belongs to
    # ISO 4217 List Two, not the List One currencies/funds accepted by Amethys.
    if currency == "XAD":
        raise ValueError("ISO 4217 List Two code XAD is not a storefront currency")

    from iso4217 import Currency

    try:
        exponent = Currency(currency).exponent
    except ValueError:
        raise ValueError(f"unsupported or inactive ISO 4217 currency code: {currency}") from None
    if exponent is None or not 0 <= exponent <= 4:
        raise ValueError(f"ISO 4217 currency {currency} has no supported minor unit")
    return exponent


STORE_URL_HOSTS = {
    "steam": ("steampowered.com",),
    "gog": ("gog.com",),
    "epic": ("epicgames.com",),
    "ea": ("ea.com",),
    "ubisoft": ("ubisoft.com",),
    "battle-net": ("battle.net", "blizzard.com"),
    "amazon-games": ("amazon.com",),
    "humble": ("humblebundle.com",),
}


def is_valid_store_url(value: str, store: str | None = None) -> bool:
    if (
        len(value) > 2048
        or any(ord(character) <= 0x20 or ord(character) == 0x7F for character in value)
        or "\\" in value
    ):
        return False
    try:
        parsed = urllib.parse.urlsplit(value)
        hostname = (parsed.hostname or "").lower().rstrip(".")
        valid_origin = (
            parsed.scheme == "https"
            and bool(hostname)
            and parsed.username is None
            and parsed.password is None
            and parsed.port in (None, 443)
        )
        if not valid_origin:
            return False
        if store is None:
            return True
        allowed_hosts = STORE_URL_HOSTS.get(store)
        return (
            bool(allowed_hosts)
            and parsed.path != "/"
            and any(
                hostname == domain or hostname.endswith("." + domain)
                for domain in allowed_hosts
            )
        )
    except ValueError:
        return False


def is_valid_store_identity(store: object, external_id: object, url: object) -> bool:
    return (
        isinstance(store, str)
        and store in STORE_URL_HOSTS
        and isinstance(external_id, str)
        and bool(external_id.strip())
        and isinstance(url, str)
        and is_valid_store_url(url, store)
    )


def is_valid_cover_url(value: str) -> bool:
    if (
        len(value) > 2048
        or any(ord(character) <= 0x20 or ord(character) == 0x7F for character in value)
        or "\\" in value
    ):
        return False
    try:
        parsed = urllib.parse.urlsplit(value)
        return (
            parsed.scheme == "https"
            and parsed.hostname == "images.igdb.com"
            and parsed.username is None
            and parsed.password is None
            and parsed.port in (None, 443)
        )
    except ValueError:
        return False


def store_record(game: dict, external: dict) -> tuple[str, str, str, str] | None:
    source = external.get("external_game_source") or {}
    source_name = str(source.get("name", "")).strip().lower()
    store = STORE_NAMES.get(source_name)
    if not store:  # includes itch.io and sources we do not support
        return None
    external_id = str(external.get("uid") or "").strip()
    if not external_id:
        return None
    url = external.get("url")
    if not isinstance(url, str) or not is_valid_store_url(url, store):
        if store == "steam" and external_id.isdigit():
            url = f"https://store.steampowered.com/app/{external_id}/"
        else:
            return None
    name = str(external.get("name") or game.get("name") or "").strip()
    return store, external_id, name, url




def parse_utc_timestamp(value: object, label: str) -> str:
    if not isinstance(value, str) or len(value) > 40:
        raise ValueError(f"{label} must be an RFC 3339 UTC timestamp")
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"{label} must be an RFC 3339 UTC timestamp") from None
    if parsed.tzinfo is None or parsed.utcoffset() != dt.timedelta(0):
        raise ValueError(f"{label} must use the UTC timezone")
    return parsed.astimezone(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def import_store_promotions(connection: sqlite3.Connection, generated_at: str) -> int:
    """Import manually curated offers verified against official store pages."""
    if not PROMOTIONS_PATH.is_file():
        raise RuntimeError(f"Promotion feed is missing: {PROMOTIONS_PATH}")
    document = json.loads(PROMOTIONS_PATH.read_text(encoding="utf-8"))
    if not isinstance(document, dict) or document.get("schema_version") != 1:
        raise ValueError("Promotion feed schema_version must be 1")
    offers = document.get("offers")
    if not isinstance(offers, list) or len(offers) > 100_000:
        raise ValueError("Promotion feed offers must be an array with at most 100000 entries")

    generated = dt.datetime.fromisoformat(generated_at.replace("Z", "+00:00"))
    seen_ids: set[str] = set()
    # One current offer per store product *and currency*. A regional store
    # product may legitimately publish different prices in EUR, USD, GBP, etc.
    seen_products: set[tuple[str, str, str]] = set()
    imported = 0
    allowed = {
        "promotion_id", "amethys_id", "store", "external_id",
        "current_price_minor", "regular_price_minor", "currency",
        "valid_from", "valid_until", "checked_at", "source_url",
    }
    for offer in offers:
        if not isinstance(offer, dict) or set(offer) != allowed:
            raise ValueError("Every promotion must contain exactly the documented fields")
        promotion_id = offer["promotion_id"]
        store = offer["store"]
        external_id = offer["external_id"]
        currency = offer["currency"]
        source_url = offer["source_url"]
        amethys_id = offer["amethys_id"]
        current_price = offer["current_price_minor"]
        regular_price = offer["regular_price_minor"]
        if not isinstance(promotion_id, str) or not promotion_id.strip() or len(promotion_id) > 128:
            raise ValueError("Promotion ID must be a non-empty string of at most 128 characters")
        if promotion_id in seen_ids:
            raise ValueError(f"Duplicate promotion ID: {promotion_id}")
        if not isinstance(amethys_id, int) or isinstance(amethys_id, bool) or amethys_id <= 0:
            raise ValueError(f"Promotion {promotion_id} has an invalid Amethys ID")
        if not isinstance(store, str) or store not in STORE_URL_HOSTS:
            raise ValueError(f"Promotion {promotion_id} uses an unsupported store")
        if not isinstance(external_id, str) or not external_id.strip() or len(external_id) > 512:
            raise ValueError(f"Promotion {promotion_id} has an invalid store product ID")
        if not isinstance(current_price, int) or isinstance(current_price, bool) or current_price < 0 or current_price > 9_223_372_036_854_775_807:
            raise ValueError(f"Promotion {promotion_id} has an invalid current price")
        if not isinstance(regular_price, int) or isinstance(regular_price, bool) or regular_price <= current_price or regular_price > 9_223_372_036_854_775_807:
            raise ValueError(f"Promotion {promotion_id} regular price must exceed its current price")
        try:
            iso_currency_minor_unit_exponent(currency)
        except ValueError as error:
            raise ValueError(f"Promotion {promotion_id} has invalid currency: {error}") from None
        product_key = (store, external_id, currency)
        if product_key in seen_products:
            raise ValueError(
                f"Multiple current promotion records for {store}/{external_id} in {currency}"
            )
        if not isinstance(source_url, str) or not is_valid_store_url(source_url, store):
            raise ValueError(f"Promotion {promotion_id} must cite a valid official {store} HTTPS page")

        valid_from = parse_utc_timestamp(offer["valid_from"], "valid_from")
        valid_until = parse_utc_timestamp(offer["valid_until"], "valid_until")
        checked_at = parse_utc_timestamp(offer["checked_at"], "checked_at")
        if valid_until <= valid_from:
            raise ValueError(f"Promotion {promotion_id} has an invalid validity window")
        if dt.datetime.fromisoformat(checked_at.replace("Z", "+00:00")) > generated:
            raise ValueError(f"Promotion {promotion_id} was checked after this catalogue build")
        game_store = connection.execute(
            "SELECT store_url FROM game_stores WHERE amethys_id = ? AND store = ? AND external_id = ?",
            (amethys_id, store, external_id),
        ).fetchone()
        if game_store is None:
            raise ValueError(
                f"Promotion {promotion_id} does not match a known Amethys game/store identity"
            )
        if game_store[0] != source_url:
            raise ValueError(
                f"Promotion {promotion_id} source URL must exactly match the catalogue's official store URL"
            )

        connection.execute(
            """INSERT INTO store_promotions
               (promotion_id, amethys_id, store, external_id, current_price_minor,
                regular_price_minor, currency, valid_from, valid_until, checked_at, source_url)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (promotion_id, amethys_id, store, external_id, current_price, regular_price,
             currency, valid_from, valid_until, checked_at, source_url),
        )
        seen_ids.add(promotion_id)
        seen_products.add(product_key)
        imported += 1
    return imported



def import_store_prices(connection: sqlite3.Connection, generated_at: str) -> int:
    """Import verified regional price snapshots without inventing validity windows."""
    approved_sources = load_approved_price_sources(APPROVED_PRICE_SOURCES_PATH)
    if not PRICES_PATH.is_file():
        raise RuntimeError(f"Store price feed is missing: {PRICES_PATH}")
    document = json.loads(PRICES_PATH.read_text(encoding="utf-8"))
    if not isinstance(document, dict) or document.get("schema_version") != 1:
        raise ValueError("Store price feed schema_version must be 1")
    prices = document.get("prices")
    if not isinstance(prices, list) or len(prices) > 500_000:
        raise ValueError("Store price feed prices must be an array with at most 500000 entries")

    generated = dt.datetime.fromisoformat(generated_at.replace("Z", "+00:00"))
    allowed = {
        "price_id", "amethys_id", "store", "external_id", "region_country",
        "currency", "current_price_minor", "regular_price_minor",
        "minor_unit_exponent", "checked_at", "source", "source_url",
    }
    seen_ids: set[str] = set()
    seen_regions: set[tuple[str, str, str, str]] = set()
    imported = 0
    for price in prices:
        if not isinstance(price, dict) or set(price) != allowed:
            raise ValueError("Every store price must contain exactly the documented fields")
        price_id = price["price_id"]
        amethys_id = price["amethys_id"]
        store = price["store"]
        external_id = price["external_id"]
        region = price["region_country"]
        currency = price["currency"]
        current_price = price["current_price_minor"]
        regular_price = price["regular_price_minor"]
        exponent = price["minor_unit_exponent"]
        source = price["source"]
        source_url = price["source_url"]

        if not isinstance(price_id, str) or not price_id.strip() or len(price_id) > 160:
            raise ValueError("Price ID must be a non-empty string of at most 160 characters")
        if price_id in seen_ids:
            raise ValueError(f"Duplicate store price ID: {price_id}")
        if not isinstance(amethys_id, int) or isinstance(amethys_id, bool) or amethys_id <= 0:
            raise ValueError(f"Price {price_id} has an invalid Amethys ID")
        if not isinstance(store, str) or store not in STORE_URL_HOSTS:
            raise ValueError(f"Price {price_id} uses an unsupported store")
        if not isinstance(external_id, str) or not external_id.strip() or len(external_id) > 512:
            raise ValueError(f"Price {price_id} has an invalid store product ID")
        if not isinstance(region, str) or len(region) != 2 or not region.isascii() or not region.isalpha() or region != region.upper():
            raise ValueError(f"Price {price_id} must use an uppercase ISO 3166-1 alpha-2 region")
        try:
            expected_exponent = iso_currency_minor_unit_exponent(currency)
        except ValueError as error:
            raise ValueError(f"Price {price_id} has invalid currency: {error}") from None
        if not isinstance(current_price, int) or isinstance(current_price, bool) or not 0 <= current_price <= 9_223_372_036_854_775_807:
            raise ValueError(f"Price {price_id} has an invalid current price")
        if regular_price is not None and (
            not isinstance(regular_price, int) or isinstance(regular_price, bool)
            or regular_price < current_price or regular_price > 9_223_372_036_854_775_807
        ):
            raise ValueError(f"Price {price_id} has an invalid regular price")
        if not isinstance(exponent, int) or isinstance(exponent, bool) or not 0 <= exponent <= 4:
            raise ValueError(f"Price {price_id} has an invalid minor-unit exponent")
        if exponent != expected_exponent:
            raise ValueError(
                f"Price {price_id} currency {currency} requires minor-unit exponent "
                f"{expected_exponent}, got {exponent}"
            )
        if not isinstance(source, str) or not source.strip() or len(source) > 128:
            raise ValueError(f"Price {price_id} has an invalid source identifier")
        if source not in approved_sources:
            raise ValueError(
                f"Price {price_id} uses source {source!r}, which is not approved for production"
            )
        if source == "steam-storefront-appdetails-experimental":
            raise ValueError(
                f"Price {price_id} comes from an experimental Steam endpoint and cannot be published"
            )
        if not isinstance(source_url, str) or not is_valid_store_url(source_url, store):
            raise ValueError(f"Price {price_id} must cite a valid official {store} HTTPS page")

        checked_at = parse_utc_timestamp(price["checked_at"], "checked_at")
        if dt.datetime.fromisoformat(checked_at.replace("Z", "+00:00")) > generated:
            raise ValueError(f"Price {price_id} was checked after this catalogue build")
        region_key = (store, external_id, region, currency)
        if region_key in seen_regions:
            raise ValueError(f"Duplicate regional price for {store}/{external_id}/{region}/{currency}")
        game_store = connection.execute(
            "SELECT store_url FROM game_stores WHERE amethys_id = ? AND store = ? AND external_id = ?",
            (amethys_id, store, external_id),
        ).fetchone()
        if game_store is None:
            raise ValueError(f"Price {price_id} does not match a known Amethys game/store identity")
        if game_store[0] != source_url:
            raise ValueError(f"Price {price_id} source URL must exactly match the catalogue's official store URL")

        connection.execute(
            """INSERT INTO store_prices
               (price_id, amethys_id, store, external_id, region_country, currency,
                current_price_minor, regular_price_minor, minor_unit_exponent,
                checked_at, source, source_url)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (price_id, amethys_id, store, external_id, region, currency, current_price,
             regular_price, exponent, checked_at, source, source_url),
        )
        seen_ids.add(price_id)
        seen_regions.add(region_key)
        imported += 1
    return imported


def price_is_fresh(price: dict, generated_at: str) -> bool:
    """Return whether a snapshot was verified within the 48-hour build window."""
    generated = dt.datetime.strptime(generated_at, "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=dt.timezone.utc
    )
    checked = dt.datetime.strptime(price["checked_at"], "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=dt.timezone.utc
    )
    return generated - dt.timedelta(hours=48) <= checked <= generated


def summarize_price_freshness(
    prices_by_game: dict[int, list[dict]],
    generated_at: str,
) -> tuple[int, str | None]:
    """Count snapshots no older than 48 hours at catalogue generation time."""
    fresh_count = 0
    latest_checked_at: str | None = None
    latest_datetime: dt.datetime | None = None
    for prices in prices_by_game.values():
        for price in prices:
            checked_at = price["checked_at"]
            checked = dt.datetime.strptime(checked_at, "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=dt.timezone.utc
            )
            if latest_datetime is None or checked > latest_datetime:
                latest_datetime = checked
                latest_checked_at = checked_at
            if price_is_fresh(price, generated_at):
                fresh_count += 1
    return fresh_count, latest_checked_at


def company_credits(game: dict) -> tuple[str | None, str | None]:
    """Return bounded, deterministic developer and publisher display names."""
    developers: set[str] = set()
    publishers: set[str] = set()
    for credit in game.get("involved_companies") or []:
        if not isinstance(credit, dict):
            continue
        company = credit.get("company")
        if not isinstance(company, dict):
            continue
        raw_name = company.get("name")
        if not isinstance(raw_name, str):
            continue
        name = raw_name.strip()
        if not name or "\0" in name:
            continue
        if credit.get("developer") is True:
            developers.add(name)
        if credit.get("publisher") is True:
            publishers.add(name)

    def format_names(names: set[str]) -> str | None:
        accepted: list[str] = []
        for name in sorted(names, key=str.casefold):
            candidate = ", ".join((*accepted, name))
            if len(candidate.encode("utf-8")) <= 512:
                accepted.append(name)
        return ", ".join(accepted) or None

    return format_names(developers), format_names(publishers)


def main() -> None:
    client_id = os.environ.get("IGDB_CLIENT_ID", "").strip()
    client_secret = os.environ.get("IGDB_CLIENT_SECRET", "").strip()
    if not client_id or not client_secret:
        raise SystemExit("Missing IGDB_CLIENT_ID / IGDB_CLIENT_SECRET environment secrets")

    igdb_to_amethys, known_ids, previous_external, source_ids = load_identity_state()
    next_amethys_id = max(known_ids | {1_000_000}) + 1
    token = get_token(client_id, client_secret)
    generated_at = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")

    DB_PATH.unlink(missing_ok=True)
    connection = sqlite3.connect(DB_PATH)
    connection.execute("PRAGMA journal_mode = OFF")
    connection.execute("PRAGMA synchronous = OFF")
    connection.execute("PRAGMA temp_store = MEMORY")
    connection.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))

    inserted_games = 0
    inserted_stores = 0
    skipped_duplicate_store_ids = 0
    external_source_counts: dict[str, int] = {}
    external_source_platform_counts: dict[str, dict[str, int]] = {}
    inserted_promotions = 0
    inserted_prices = 0
    last_igdb_id = 0
    fields = (
        "id,name,category,version_parent,slug,summary,first_release_date,cover.image_id,genres.name,"
        "involved_companies.company.name,involved_companies.developer,involved_companies.publisher,"
        "external_games.uid,external_games.name,external_games.url,external_games.platform,"
        "external_games.external_game_source.name"
    )

    try:
        while True:
            # Keyset pagination avoids IGDB offset ceilings and remains stable
            # when the catalogue is larger than 10,000 records.
            query = (
                f"fields {fields}; "
                # Keep the array-valued platform predicate at the API boundary,
                # then filter the enum-valued category locally. This avoids an
                # empty catalogue if IGDB's combined predicate yields no rows.
                f"where platforms = ({WINDOWS_PC_PLATFORM_ID}) "
                f"& id > {last_igdb_id}; "
                f"sort id asc; limit {PAGE_SIZE};"
            )
            page = igdb_query(query, client_id, token)
            if not page:
                break

            fetched_count = len(page)
            with connection:
                for game in page:
                    igdb_id = int(game["id"])
                    last_igdb_id = max(last_igdb_id, igdb_id)
                    # IGDB category 0 is a main game. Null is accepted as the
                    # default category; DLC and other secondary entries are skipped.
                    category = game.get("category")
                    if category not in (None, 0) or game.get("version_parent") is not None:
                        continue
                    name = str(game.get("name") or "").strip()
                    if not name:
                        continue

                    # Store identities enrich a game record but are optional:
                    # the master catalogue also indexes games with no known offer.
                    store_rows = []
                    seen_store_keys: set[tuple[str, str]] = set()
                    for external in game.get("external_games") or []:
                        source = external.get("external_game_source") or {}
                        source_name = str(source.get("name") or "").strip().lower() or "<missing>"
                        external_source_counts[source_name] = external_source_counts.get(source_name, 0) + 1
                        platform_id = external.get("platform")
                        if isinstance(platform_id, dict):
                            platform_id = platform_id.get("id")
                        platform_key = str(platform_id) if platform_id is not None else "<missing>"
                        platform_counts = external_source_platform_counts.setdefault(source_name, {})
                        platform_counts[platform_key] = platform_counts.get(platform_key, 0) + 1
                        record = store_record(game, external)
                        if not record:
                            continue
                        store, external_id, _store_name, _url = record
                        store_key = (store, external_id)
                        if store_key in seen_store_keys or connection.execute(
                            "SELECT 1 FROM game_stores WHERE store = ? AND external_id = ?",
                            store_key,
                        ).fetchone():
                            skipped_duplicate_store_ids += 1
                            continue
                        seen_store_keys.add(store_key)
                        store_rows.append(record)

                    amethys_id = igdb_to_amethys.get(igdb_id)
                    if amethys_id is None:
                        amethys_id = source_ids.get(("igdb", str(igdb_id)))
                    if amethys_id is None:
                        for store, external_id, _store_name, _url in store_rows:
                            amethys_id = source_ids.get((f"store:{store}", external_id))
                            if amethys_id is None:
                                amethys_id = previous_external.get((store, external_id))
                            if amethys_id is not None:
                                break
                    if amethys_id is None:
                        while next_amethys_id in known_ids:
                            next_amethys_id += 1
                        amethys_id = next_amethys_id
                        next_amethys_id += 1
                    if amethys_id in known_ids and igdb_id not in igdb_to_amethys:
                        # A legacy ID can be reused only when matched by an
                        # existing store identity; otherwise allocate a fresh ID.
                        matched = any(
                            source_ids.get((f"store:{store}", external_id), previous_external.get((store, external_id))) == amethys_id
                            for store, external_id, _n, _u in store_rows
                        ) or source_ids.get(("igdb", str(igdb_id))) == amethys_id
                        if not matched:
                            while next_amethys_id in known_ids:
                                next_amethys_id += 1
                            amethys_id = next_amethys_id
                            next_amethys_id += 1

                    accepted_store_rows = []
                    for store_row in store_rows:
                        store, external_id, _store_name, _url = store_row
                        previous_id = source_ids.get(
                            (f"store:{store}", external_id),
                            previous_external.get((store, external_id)),
                        )
                        if previous_id is not None and previous_id != amethys_id:
                            skipped_duplicate_store_ids += 1
                            continue
                        accepted_store_rows.append(store_row)
                    store_rows = accepted_store_rows

                    igdb_to_amethys[igdb_id] = amethys_id
                    source_ids[("igdb", str(igdb_id))] = amethys_id
                    for store, external_id, _store_name, _url in store_rows:
                        source_ids[(f"store:{store}", external_id)] = amethys_id
                    known_ids.add(amethys_id)
                    release_timestamp = game.get("first_release_date")
                    release_date = (
                        dt.datetime.fromtimestamp(release_timestamp, tz=dt.timezone.utc)
                        .date().isoformat()
                        if isinstance(release_timestamp, (int, float)) else None
                    )
                    cover_id = (game.get("cover") or {}).get("image_id")
                    cover_url = (
                        f"https://images.igdb.com/igdb/image/upload/t_cover_big/{cover_id}.jpg"
                        if cover_id else None
                    )
                    genres = sorted({
                        str(item.get("name", "")).strip()
                        for item in game.get("genres", []) if item.get("name")
                    })
                    developer, publisher = company_credits(game)
                    connection.execute(
                        """INSERT INTO games
                           (amethys_id, igdb_id, name, developer, publisher, slug,
                            summary, release_date, cover_url, genres_json, updated_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (amethys_id, igdb_id, name, developer, publisher, game.get("slug"),
                         game.get("summary"), release_date, cover_url,
                         json.dumps(genres, ensure_ascii=False), generated_at),
                    )
                    connection.execute(
                        "INSERT INTO game_source_ids(source, external_id, amethys_id) VALUES (?, ?, ?)",
                        ("igdb", str(igdb_id), amethys_id),
                    )
                    inserted_games += 1

                    for store, external_id, store_name, store_url in store_rows:
                        try:
                            connection.execute(
                                "INSERT INTO game_source_ids(source, external_id, amethys_id) VALUES (?, ?, ?)",
                                (f"store:{store}", external_id, amethys_id),
                            )
                            connection.execute(
                                """INSERT INTO game_stores
                                   (amethys_id, store, external_id, store_name, store_url)
                                   VALUES (?, ?, ?, ?, ?)""",
                                (amethys_id, store, external_id, store_name, store_url),
                            )
                            inserted_stores += 1
                        except sqlite3.IntegrityError:
                            # IGDB can expose one external product against more
                            # than one record; never create an ambiguous mapping.
                            skipped_duplicate_store_ids += 1

            print(
                f"IGDB cursor={last_igdb_id}; games={inserted_games}; "
                f"store IDs={inserted_stores}",
                file=sys.stderr,
            )
            if fetched_count < PAGE_SIZE:
                break
            time.sleep(0.30)  # IGDB limit: 4 requests/second.

        if inserted_games == 0:
            raise RuntimeError(
                "IGDB returned no main games for Windows platform "
                f"{WINDOWS_PC_PLATFORM_ID}; the platform query completed but matched "
                "zero records. Refusing to publish an empty catalogue."
            )

        inserted_promotions = import_store_promotions(connection, generated_at)
        inserted_prices = import_store_prices(connection, generated_at)
        connection.executemany(
            "INSERT INTO catalog_meta(key, value) VALUES (?, ?)",
            [
                ("schema_version", "6"),
                ("source", "IGDB"),
                ("platform_filter", "Windows PC (IGDB platform 6)"),
                ("category_filter", "0"),
                ("generated_at", generated_at),
                ("game_count", str(inserted_games)),
                ("store_identity_count", str(inserted_stores)),
                ("promotion_count", str(inserted_promotions)),
                ("price_count", str(inserted_prices)),
            ],
        )
        connection.execute("ANALYZE")
        connection.execute("PRAGMA optimize")
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise RuntimeError(f"SQLite integrity_check failed: {integrity}")
    finally:
        connection.close()

    REGISTRY_PATH.parent.mkdir(parents=True, exist_ok=True)
    REGISTRY_PATH.write_text(json.dumps({
        "schema_version": 2,
        "igdb_to_amethys_id": {
            str(key): value for key, value in sorted(igdb_to_amethys.items())
        },
        "source_to_amethys_id": {
            f"{source}:{external_id}": amethys_id
            for (source, external_id), amethys_id in sorted(source_ids.items())
        },
        "retired_or_known_ids": sorted(known_ids),
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # Export a compact offline search index and lazily downloaded detail shards.
    public_dir = ROOT / "public"
    # The timestamp is already canonical UTC. Removing separators produces a
    # stable, URL-safe immutable generation segment (for example 20261202T161800Z).
    catalog_path_version = generated_at.replace("-", "").replace(":", "")
    version_dir = public_dir / "versions" / catalog_path_version
    index_dir = version_dir / "index"
    shards_dir = version_dir / "shards"
    metadata_dir = version_dir / "metadata"
    for directory in (index_dir, shards_dir, metadata_dir):
        directory.mkdir(parents=True, exist_ok=True)

    def write_zstd_json(path: Path, value: object) -> dict:
        raw = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        compressed = zstandard.ZstdCompressor(level=19, threads=0).compress(raw)
        path.write_bytes(compressed)
        return {
            "file": path.relative_to(public_dir).as_posix(),
            "records": len(value) if isinstance(value, list) else None,
            "compressed_size": len(compressed),
            "compressed_sha256": hashlib.sha256(compressed).hexdigest(),
            # Also describe the exact bytes produced after decompression.
            "size": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
        }

    def write_json(path: Path, value: object) -> dict:
        raw = (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        path.write_bytes(raw)
        return {
            "file": path.relative_to(public_dir).as_posix(),
            "size": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
        }

    connection = sqlite3.connect(DB_PATH)
    connection.row_factory = sqlite3.Row
    store_rows = connection.execute(
        "SELECT amethys_id, store, external_id, store_name, store_url FROM game_stores"
    ).fetchall()
    storefront_game_ids: set[int] = set()
    store_games: dict[str, set[int]] = {}
    store_identity_counts: dict[str, int] = {}
    for row in store_rows:
        if not is_valid_store_identity(row["store"], row["external_id"], row["store_url"]):
            continue
        game_id = int(row["amethys_id"])
        store_name = str(row["store"])
        storefront_game_ids.add(game_id)
        store_games.setdefault(store_name, set()).add(game_id)
        store_identity_counts[store_name] = store_identity_counts.get(store_name, 0) + 1
    index_rows = [
        row
        for row in connection.execute(
            "SELECT amethys_id, name, slug, genres_json, cover_url FROM games ORDER BY amethys_id"
        )
        if int(row["amethys_id"]) in storefront_game_ids
    ]
    store_product_count = len(index_rows)
    store_coverage = [
        {
            "store": store_name,
            "game_count": len(game_ids),
            "identity_count": store_identity_counts[store_name],
        }
        for store_name, game_ids in sorted(store_games.items())
    ]
    promotions_by_game: dict[int, list[dict]] = {}
    for promotion in connection.execute(
        """SELECT promotion_id, amethys_id, store, external_id, current_price_minor,
                  regular_price_minor, currency, valid_from, valid_until, checked_at, source_url
           FROM store_promotions ORDER BY valid_until, store"""
    ):
        promotions_by_game.setdefault(int(promotion["amethys_id"]), []).append({
            "promotion_id": promotion["promotion_id"],
            "store": promotion["store"],
            "external_id": promotion["external_id"],
            "current_price_minor": int(promotion["current_price_minor"]),
            "regular_price_minor": int(promotion["regular_price_minor"]),
            "currency": promotion["currency"],
            "valid_from": promotion["valid_from"],
            "valid_until": promotion["valid_until"],
            "checked_at": promotion["checked_at"],
            "source_url": promotion["source_url"],
        })
    prices_by_game: dict[int, list[dict]] = {}
    for price in connection.execute(
        """SELECT price_id, amethys_id, store, external_id, region_country, currency,
                  current_price_minor, regular_price_minor, minor_unit_exponent,
                  checked_at, source, source_url
           FROM store_prices ORDER BY store, region_country, currency"""
    ):
        prices_by_game.setdefault(int(price["amethys_id"]), []).append({
            "price_id": price["price_id"],
            "store": price["store"],
            "external_id": price["external_id"],
            "region_country": price["region_country"],
            "currency": price["currency"],
            "current_price_minor": int(price["current_price_minor"]),
            "regular_price_minor": int(price["regular_price_minor"]) if price["regular_price_minor"] is not None else None,
            "minor_unit_exponent": int(price["minor_unit_exponent"]),
            "checked_at": price["checked_at"],
            "source": price["source"],
            "source_url": price["source_url"],
        })
    fresh_price_count, latest_price_checked_at = summarize_price_freshness(
        prices_by_game, generated_at
    )
    fresh_prices_by_game = {
        amethys_id: [
            price for price in prices if price_is_fresh(price, generated_at)
        ]
        for amethys_id, prices in prices_by_game.items()
    }
    fresh_prices_by_game = {
        amethys_id: prices
        for amethys_id, prices in fresh_prices_by_game.items()
        if prices
    }

    price_stores_by_game: dict[int, list[dict]] = {}
    for store in store_rows:
        amethys_id = int(store["amethys_id"])
        if amethys_id not in fresh_prices_by_game or not is_valid_store_identity(
            store["store"], store["external_id"], store["store_url"]
        ):
            continue
        if not any(
            price["store"] == store["store"]
            and price["external_id"] == store["external_id"]
            and price["source_url"] == store["store_url"]
            for price in fresh_prices_by_game[amethys_id]
        ):
            continue
        price_stores_by_game.setdefault(amethys_id, []).append({
            "store": store["store"],
            "external_id": store["external_id"],
            "name": store["store_name"],
            "url": store["store_url"],
        })
    for identities in price_stores_by_game.values():
        identities.sort(key=lambda store: (store["store"], store["external_id"]))

    def search_index_row(row: sqlite3.Row) -> list:
        amethys_id = int(row["amethys_id"])
        record = [
            amethys_id,
            row["name"],
            row["slug"],
            json.loads(row["genres_json"] or "[]"),
            row["cover_url"],
            promotions_by_game.get(amethys_id, []),
        ]
        return record

    search_index = [search_index_row(row) for row in index_rows]
    index_info = write_zstd_json(index_dir / "games-index.json.zst", search_index)

    regional_price_index_rows = [
        [
            amethys_id,
            fresh_prices_by_game[amethys_id],
            price_stores_by_game.get(amethys_id, []),
        ]
        for amethys_id in sorted(fresh_prices_by_game)
    ]
    regional_price_index_info = (
        write_zstd_json(index_dir / "regional-prices-index.json.zst", regional_price_index_rows)
        if regional_price_index_rows
        else None
    )

    shard_size = 1000
    shard_manifest = []
    shard_records = []
    current_bucket = None
    current_count = 0
    genres_seen: set[str] = set()

    def flush_shard(bucket: int, records: list[dict]) -> None:
        if not records:
            return
        filename = f"{bucket:06d}.json.zst"
        info = write_zstd_json(shards_dir / filename, records)
        info["bucket"] = bucket
        info["game_count"] = len(records)
        shard_manifest.append(info)

    cursor = connection.execute(
        """SELECT g.igdb_id, g.amethys_id, g.name, g.developer, g.publisher,
                  g.slug, g.summary, g.release_date, g.cover_url, g.genres_json,
                  s.store, s.external_id, s.store_name, s.store_url
           FROM games AS g
           LEFT JOIN game_stores AS s ON s.amethys_id = g.amethys_id
           ORDER BY g.amethys_id, s.store, s.external_id"""
    )
    current_game = None
    current_record = None
    for row in cursor:
        game_id = int(row["igdb_id"])
        if game_id != current_game:
            if current_record is not None:
                bucket = int(current_record["amethys_id"]) // shard_size
                if current_bucket is not None and bucket != current_bucket:
                    flush_shard(current_bucket, shard_records)
                    shard_records = []
                current_bucket = bucket
                shard_records.append(current_record)
            current_game = game_id
            current_record = {
                "amethys_id": int(row["amethys_id"]),
                "igdb_id": game_id,
                "name": row["name"],
                "developer": row["developer"],
                "publisher": row["publisher"],
                "slug": row["slug"],
                "summary": row["summary"],
                "release_date": row["release_date"],
                "cover_url": row["cover_url"],
                "genres": json.loads(row["genres_json"] or "[]"),
                "source_ids": [
                    {"source": source, "external_id": external_id}
                    for source, external_id in connection.execute(
                        "SELECT source, external_id FROM game_source_ids "
                        "WHERE amethys_id = ? ORDER BY source, external_id",
                        (int(row["amethys_id"]),),
                    )
                ],
                "stores": [],
                "promotions": promotions_by_game.get(int(row["amethys_id"]), []),
                "prices": prices_by_game.get(int(row["amethys_id"]), []),
            }
            genres_seen.update(current_record["genres"])
        if row["store"] is not None:
            current_record["stores"].append({
                "store": row["store"],
                "external_id": row["external_id"],
                "name": row["store_name"],
                "url": row["store_url"],
            })
    if current_record is not None:
        bucket = int(current_record["amethys_id"]) // shard_size
        if current_bucket is not None and bucket != current_bucket:
            flush_shard(current_bucket, shard_records)
            shard_records = []
        current_bucket = bucket
        shard_records.append(current_record)
    if current_bucket is not None:
        flush_shard(current_bucket, shard_records)

    source_identity_count = connection.execute(
        "SELECT COUNT(*) FROM game_source_ids"
    ).fetchone()[0]
    connection.close()
    genres_info = write_json(
        metadata_dir / "genres.json",
        {"schema_version": 1, "genres": sorted(genres_seen, key=str.casefold)},
    )

    manifest = {
        "manifest_schema_version": 3,
        # Schema 7 adds regional snapshots to compact search rows. Keep schema
        # 6 while the production feed is empty so existing launchers remain
        # compatible until a real price generation is ready.
        "catalog_schema_version": 6,
        "catalog_version": generated_at,
        "generated_at": generated_at,
        "source": "IGDB",
        "platform": "windows-pc",
        "game_count": inserted_games,
        "store_product_count": store_product_count,
        "store_identity_count": inserted_stores,
        "coverage": {
            "storefront_games": store_product_count,
            "games_without_valid_store_identity": inserted_games - store_product_count,
            "by_store": store_coverage,
        },
        "source_identity_count": source_identity_count,
        "promotion_count": inserted_promotions,
        "price_count": inserted_prices,
        "fresh_price_count": fresh_price_count,
        "price_freshness_window_seconds": 48 * 60 * 60,
        "latest_price_checked_at": latest_price_checked_at,
        "search_index": {
            **index_info,
            "format": "json-array-zstd",
            "record_fields": ["amethys_id", "name", "slug", "genres", "cover_url", "promotions"],
        },
        "shards": {
            "scheme": "amethys-id-range-v1",
            "bucket_size": shard_size,
            "path_template": f"versions/{catalog_path_version}/shards/{{bucket:06d}}.json.zst",
            "game_count": inserted_games,
            "files": shard_manifest,
        },
        "metadata": {"genres": genres_info},
    }
    if regional_price_index_info is not None:
        manifest["regional_prices_index"] = {
            **regional_price_index_info,
            "format": "json-array-zstd",
            "records": len(regional_price_index_rows),
            "record_fields": ["amethys_id", "prices", "stores"],
        }
    write_json(public_dir / "manifest.json", manifest)

    source_platform_summary = {
        name: dict(sorted(platforms.items()))
        for name, platforms in sorted(external_source_platform_counts.items())
    }
    print(
        f"Built {inserted_games} Windows PC games with {inserted_stores} supported store identities; "
        f"and skipped {skipped_duplicate_store_ids} duplicate store identities; "
        f"storefront coverage={store_product_count}/{inserted_games}, "
        f"without verified store identity={inserted_games - store_product_count}; "
        f"by store={store_coverage}; "
        f"IGDB external sources={dict(sorted(external_source_counts.items()))}; "
        f"source platforms={source_platform_summary}; "
        f"published {inserted_promotions} verified promotions and {inserted_prices} regional prices "
        f"across {len(shard_manifest)} detail shards. "
        f"Search index={index_info['compressed_size']:,} bytes."
    )


if __name__ == "__main__":
    main()
