#!/usr/bin/env python3
"""Collect Steam's documented public game-store app list for identity auditing.

This is a manual, server-side collector. It never writes to the production
catalogue and never creates Amethys identities from title matches.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

API_URL = "https://partner.steam-api.com/IStoreService/GetAppList/v1/"
MAX_PAGE_SIZE = 50_000
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
MAX_PAGES = 1_000
USER_AGENT = "AmethysCatalogSteamIdentityAudit/1.0"


class SteamCatalogError(RuntimeError):
    """Steam API response or catalogue snapshot is invalid."""


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_app(item: Any) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise SteamCatalogError("Steam app list contains a non-object item")
    appid = item.get("appid")
    name = item.get("name")
    if not isinstance(appid, int) or isinstance(appid, bool) or not 1 <= appid <= 4_294_967_295:
        raise SteamCatalogError("Steam app list contains an invalid AppID")
    if not isinstance(name, str) or not name.strip() or len(name.encode("utf-8")) > 512 or "\x00" in name:
        raise SteamCatalogError(f"Steam AppID {appid} has an invalid name")
    result: dict[str, Any] = {"appid": appid, "name": name.strip()}
    for field in ("last_modified", "price_change_number"):
        value = item.get(field)
        if value is not None:
            if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 4_294_967_295:
                raise SteamCatalogError(f"Steam AppID {appid} has an invalid {field}")
            result[field] = value
    return result


def parse_page(payload: Any, page_size: int) -> tuple[list[dict[str, Any]], bool, int | None]:
    if not isinstance(payload, dict) or not isinstance(payload.get("response"), dict):
        raise SteamCatalogError("Steam GetAppList response is missing its response object")
    response = payload["response"]
    raw_apps = response.get("apps")
    if not isinstance(raw_apps, list) or len(raw_apps) > page_size:
        raise SteamCatalogError("Steam GetAppList response has an invalid apps page")
    apps = [parse_app(item) for item in raw_apps]
    appids = [item["appid"] for item in apps]
    if any(right <= left for left, right in zip(appids, appids[1:])):
        raise SteamCatalogError("Steam GetAppList page is not strictly ordered by AppID")
    more = response.get("have_more_results")
    if more is not None and not isinstance(more, bool):
        raise SteamCatalogError("Steam GetAppList have_more_results must be a boolean")
    if more is None:
        more = len(apps) == page_size
    last_appid = response.get("last_appid")
    if last_appid is not None and (
        not isinstance(last_appid, int)
        or isinstance(last_appid, bool)
        or not 0 <= last_appid <= 4_294_967_295
    ):
        raise SteamCatalogError("Steam GetAppList returned an invalid last_appid")
    if more and not apps:
        raise SteamCatalogError("Steam GetAppList claims more results but returned an empty page")
    if more and last_appid is not None and last_appid != appids[-1]:
        raise SteamCatalogError("Steam GetAppList pagination cursor does not match the final AppID in its page")
    return apps, more, last_appid


def fetch_page(
    api_key: str,
    last_appid: int,
    page_size: int,
    *,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> Any:
    input_json = {
        "include_games": True,
        "include_dlc": False,
        "include_software": False,
        "include_videos": False,
        "include_hardware": False,
        "last_appid": last_appid,
        "max_results": page_size,
    }
    query = urllib.parse.urlencode({
        "key": api_key,
        "input_json": json.dumps(input_json, separators=(",", ":")),
    })
    request = urllib.request.Request(
        f"{API_URL}?{query}",
        headers={"Accept": "application/json", "User-Agent": USER_AGENT},
    )
    for attempt in range(5):
        try:
            with opener(request, timeout=45) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise SteamCatalogError("Steam app-list page exceeded the 32 MiB safety limit")
            try:
                return json.loads(raw)
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise SteamCatalogError("Steam GetAppList returned invalid JSON") from None
        except urllib.error.HTTPError as error:
            if (error.code == 429 or 500 <= error.code <= 599) and attempt < 4:
                time.sleep(min(2 ** attempt, 30))
                continue
            raise SteamCatalogError(f"Steam GetAppList returned HTTP {error.code}") from None
        except (urllib.error.URLError, TimeoutError):
            if attempt < 4:
                time.sleep(min(2 ** attempt, 30))
                continue
            raise SteamCatalogError("Steam GetAppList request failed after five attempts") from None
    raise SteamCatalogError("Steam GetAppList retry limit reached")


def collect_app_list(
    api_key: str,
    page_size: int = MAX_PAGE_SIZE,
    *,
    page_fetcher: Callable[[str, int, int], Any] = fetch_page,
    delay_seconds: float = 0.5,
) -> list[dict[str, Any]]:
    if not api_key or not api_key.strip():
        raise ValueError("STEAM_WEB_API_KEY is required")
    if not 1 <= page_size <= MAX_PAGE_SIZE:
        raise ValueError(f"page size must be between 1 and {MAX_PAGE_SIZE}")
    if not 0 <= delay_seconds <= 10:
        raise ValueError("request delay must be between 0 and 10 seconds")

    apps: list[dict[str, Any]] = []
    seen: set[int] = set()
    cursor = 0
    for page_number in range(1, MAX_PAGES + 1):
        payload = page_fetcher(api_key, cursor, page_size)
        page, have_more, response_cursor = parse_page(payload, page_size)
        for app in page:
            appid = app["appid"]
            if appid in seen or appid <= cursor:
                raise SteamCatalogError(f"Steam pagination repeated or regressed at AppID {appid}")
            seen.add(appid)
            apps.append(app)
        if not have_more:
            return apps
        next_cursor = response_cursor if response_cursor is not None else (page[-1]["appid"] if page else 0)
        if next_cursor <= cursor or next_cursor < page[-1]["appid"]:
            raise SteamCatalogError("Steam pagination cursor did not advance beyond the returned page")
        cursor = next_cursor
        if page_number < MAX_PAGES:
            time.sleep(delay_seconds)
    raise SteamCatalogError(f"Steam app list exceeded the safety limit of {MAX_PAGES} pages")


def load_known_steam_identities(registry_path: Path) -> dict[str, int]:
    try:
        document = json.loads(registry_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise SteamCatalogError(f"cannot read Amethys ID registry: {error}") from None
    mapping = document.get("source_to_amethys_id") if isinstance(document, dict) else None
    if not isinstance(mapping, dict):
        raise SteamCatalogError("Amethys ID registry has no source_to_amethys_id mapping")
    identities: dict[str, int] = {}
    for key, amethys_id in mapping.items():
        if not isinstance(key, str) or not key.startswith("store:steam:"):
            continue
        appid = key.removeprefix("store:steam:")
        if not appid.isascii() or not appid.isdigit() or int(appid) <= 0:
            raise SteamCatalogError(f"registry contains an invalid Steam AppID: {appid!r}")
        if not isinstance(amethys_id, int) or isinstance(amethys_id, bool) or amethys_id <= 0:
            raise SteamCatalogError(f"registry contains an invalid Amethys ID for Steam AppID {appid}")
        identities[appid] = amethys_id
    return identities


def build_snapshot(
    apps: list[dict[str, Any]],
    known_identities: dict[str, int],
    *,
    generated_at: str | None = None,
) -> dict[str, Any]:
    appids = {str(app["appid"]) for app in apps}
    missing = [
        {"steam_appid": appid, "amethys_id": amethys_id}
        for appid, amethys_id in sorted(known_identities.items(), key=lambda item: int(item[0]))
        if appid not in appids
    ]
    return {
        "schema_version": 1,
        "dataset_type": "official_steam_store_game_list_identity_audit",
        "generated_at": generated_at or utc_now(),
        "source": "Steamworks IStoreService/GetAppList",
        "filters": {
            "include_games": True,
            "include_dlc": False,
            "include_software": False,
            "include_videos": False,
            "include_hardware": False,
        },
        "app_count": len(apps),
        "known_catalogue_steam_identity_count": len(known_identities),
        "known_catalogue_steam_identity_count_found": len(known_identities) - len(missing),
        "known_catalogue_steam_identity_count_missing": len(missing),
        "known_catalogue_steam_identities_missing_from_store": missing,
        "apps": apps,
        "matching_policy": "AppIDs are authoritative; title similarity never creates or merges Amethys identities.",
    }


def write_snapshot(path: Path, snapshot: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", type=Path, default=Path("catalogs/amethys-id-registry.json"))
    parser.add_argument("--output", type=Path, default=Path("artifacts/steam-store-app-list.json"))
    parser.add_argument("--page-size", type=int, default=MAX_PAGE_SIZE)
    parser.add_argument("--delay", type=float, default=0.5)
    args = parser.parse_args()
    api_key = os.environ.get("STEAM_WEB_API_KEY", "")
    try:
        apps = collect_app_list(api_key, args.page_size, delay_seconds=args.delay)
        known = load_known_steam_identities(args.registry)
        snapshot = build_snapshot(apps, known)
        write_snapshot(args.output, snapshot)
    except (ValueError, SteamCatalogError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    print(
        f"Steam games={snapshot['app_count']}; known Amethys Steam IDs="
        f"{snapshot['known_catalogue_steam_identity_count']}; found="
        f"{snapshot['known_catalogue_steam_identity_count_found']}; missing="
        f"{snapshot['known_catalogue_steam_identity_count_missing']}"
    )
    print(f"Audit snapshot: {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
