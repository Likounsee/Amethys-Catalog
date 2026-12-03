# Official Steam Store identity audit

## Purpose

`scripts/collect_steam_store_catalog.py` downloads the public Steam game list through Valve's documented Steamworks Web API:

`IStoreService/GetAppList/v1/`

It is an identity-audit input, not a second master catalogue. It checks which Steam AppIDs already mapped in `catalogs/amethys-id-registry.json` are present in Steam's current public game list. It does not create, merge, or delete Amethys identities.

## API contract

- Official endpoint: `https://partner.steam-api.com/IStoreService/GetAppList/v1/`
- Requires a Steam Web API key. The key is read only from `STEAM_WEB_API_KEY`; never pass it as a command-line argument, commit it, or ship it in the launcher.
- Service parameters are sent in `input_json`.
- The request includes games and explicitly excludes DLC, software, videos, and hardware.
- Pages are ordered by AppID. The collector uses `last_appid` and requests at most 50,000 records per page.
- Each result preserves AppID, name, `last_modified`, and `price_change_number` when present.
- The older `ISteamApps/GetAppList` endpoint is deprecated at Steam's current catalogue scale and is not used.

## Run locally (PowerShell)

```powershell
$env:STEAM_WEB_API_KEY = "your-web-api-key"
python scripts/collect_steam_store_catalog.py --registry catalogs/amethys-id-registry.json --output artifacts/steam-store-app-list.json
Remove-Item Env:STEAM_WEB_API_KEY
```

The script uses bounded retries, a 32 MiB response limit per page, strict AppID ordering and pagination checks, and atomic output writes. The API key is never printed or included in the output.

## Output and interpretation

The generated JSON is a timestamped audit snapshot containing the official Steam game list and a cross-check of existing `store:steam:{appid}` registry identities. It reports known Steam IDs not found in the current public game list. Such records are flagged for review only; they are not automatically deleted because delisted or regionally unavailable products may still have valid historical identities.

Steam AppID is the authoritative join key. Matching a Steam name to an IGDB or other catalogue title is only a review hint and never sufficient to merge records. New IDs require an exact source identity or an explicitly reviewed mapping.

The snapshot is an audit artifact. It is not automatically published to GitHub Pages and does not modify the master registry or production price feeds.
