#!/usr/bin/env python3
"""Small, explicitly requested Steam regional-price sample; never production data."""
from __future__ import annotations
import argparse, datetime as dt, email.utils, json, re, sys, time, urllib.error, urllib.parse, urllib.request
from pathlib import Path
from typing import Any

API_URL = "https://store.steampowered.com/api/appdetails"
STORE_URL = "https://store.steampowered.com/app/{appid}/"
SOURCE = "steam-storefront-appdetails-experimental"
LIVE_CURRENCIES = {"AED","AUD","BRL","CAD","CHF","CLP","CNY","COP","CRC","EUR","GBP","HKD","ILS","IDR","INR","JPY","KRW","KWD","KZT","MXN","MYR","NOK","NZD","PEN","PHP","PLN","QAR","RUB","SAR","SGD","THB","TWD","UAH","USD","UYU","VND","ZAR"}
APP_ID_RE = re.compile(r"^[1-9][0-9]{0,11}$")
COUNTRY_RE = re.compile(r"^[a-z]{2}$")
MAX_APP_IDS, MAX_COUNTRIES, CACHE_TTL_SECONDS = 50, 8, 6 * 60 * 60

class CollectionError(RuntimeError):
    pass

def parse_list(value: str, pattern: re.Pattern[str], label: str, maximum: int) -> list[str]:
    items = [item.strip().lower() for item in value.split(",") if item.strip()]
    if not items or len(items) > maximum:
        raise ValueError(f"{label} must contain between 1 and {maximum} comma-separated values")
    if len(items) != len(set(items)):
        raise ValueError(f"{label} contains duplicates")
    invalid = [item for item in items if not pattern.fullmatch(item)]
    if invalid:
        raise ValueError(f"invalid {label}: {', '.join(invalid)}")
    return items

def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")

def parse_steam_payload(appid: str, country: str, payload: Any, checked_at: str) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise CollectionError(f"Steam returned a non-object response for app {appid}/{country}")
    block = payload.get(appid)
    if not isinstance(block, dict) or not isinstance(block.get("success"), bool):
        raise CollectionError(f"Steam response is missing the success flag for app {appid}/{country}")
    base = {"store":"steam","external_id":appid,"region_country":country.upper(),"source":SOURCE,"source_url":STORE_URL.format(appid=appid),"checked_at":checked_at}
    if not block["success"]:
        return {**base,"status":"unavailable"}
    data = block.get("data")
    if not isinstance(data, dict):
        raise CollectionError(f"Steam response data is invalid for app {appid}/{country}")
    if data.get("is_free") is True:
        return {**base,"status":"free","currency":None}
    price = data.get("price_overview")
    if price is None:
        return {**base,"status":"no_price"}
    if not isinstance(price, dict):
        raise CollectionError(f"Steam price_overview is invalid for app {appid}/{country}")
    currency = price.get("currency")
    if not isinstance(currency, str) or currency not in LIVE_CURRENCIES:
        raise CollectionError(f"Steam returned an unsupported currency for app {appid}/{country}")
    final, initial = price.get("final"), price.get("initial")
    if not isinstance(final,int) or isinstance(final,bool) or final < 0 or not isinstance(initial,int) or isinstance(initial,bool) or initial < final:
        raise CollectionError(f"Steam returned invalid integer price values for app {appid}/{country}")
    final_formatted, initial_formatted = price.get("final_formatted"), price.get("initial_formatted")
    if not isinstance(final_formatted,str) or not final_formatted.strip():
        raise CollectionError(f"Steam returned no formatted final price for app {appid}/{country}")
    if initial_formatted is not None and not isinstance(initial_formatted,str):
        raise CollectionError(f"Steam returned an invalid formatted regular price for app {appid}/{country}")
    discount = price.get("discount_percent")
    if discount is not None and (not isinstance(discount,int) or isinstance(discount,bool) or not 0 <= discount <= 100):
        raise CollectionError(f"Steam returned an invalid discount percentage for app {appid}/{country}")
    return {**base,"status":"priced","currency":currency,"steam_final_raw":final,"steam_initial_raw":initial,"final_formatted":final_formatted,"initial_formatted":initial_formatted or final_formatted,"discount_percent":discount}

def retry_delay(error: urllib.error.HTTPError, attempt: int) -> float:
    retry_after = error.headers.get("Retry-After") if error.headers else None
    if retry_after:
        try: return min(max(float(retry_after),1.0),60.0)
        except ValueError:
            try: return min(max((email.utils.parsedate_to_datetime(retry_after)-dt.datetime.now(dt.timezone.utc)).total_seconds(),1.0),60.0)
            except (TypeError,ValueError,OverflowError): pass
    return min(2 ** attempt,30)

def fetch_app_price(appid: str, country: str, *, opener=urllib.request.urlopen) -> dict[str, Any]:
    query = urllib.parse.urlencode({"appids":appid,"cc":country,"filters":"price_overview"})
    request = urllib.request.Request(f"{API_URL}?{query}",headers={"Accept":"application/json","User-Agent":"AmethysCatalogExperimentalPriceCollector/1.0","Cache-Control":"no-cache"})
    for attempt in range(5):
        try:
            with opener(request,timeout=20) as response: raw=response.read(1024*1024+1)
            if len(raw)>1024*1024: raise CollectionError("Steam response exceeded the 1 MiB safety limit")
            try: payload=json.loads(raw)
            except (UnicodeDecodeError,json.JSONDecodeError): raise CollectionError("Steam returned invalid JSON") from None
            return parse_steam_payload(appid,country,payload,utc_now())
        except urllib.error.HTTPError as error:
            if (error.code==429 or 500<=error.code<=599) and attempt<4:
                time.sleep(retry_delay(error,attempt)); continue
            raise CollectionError(f"Steam HTTP {error.code} for app {appid}/{country}") from None
        except (urllib.error.URLError,TimeoutError):
            if attempt<4: time.sleep(min(2**attempt,30)); continue
            raise CollectionError(f"Steam request failed for app {appid}/{country}") from None
    raise CollectionError(f"Steam retry limit reached for app {appid}/{country}")

def _valid_cached_observation(entry: Any, now: dt.datetime) -> bool:
    if not isinstance(entry, dict):
        return False
    appid, country = entry.get("external_id"), entry.get("region_country")
    if not isinstance(appid, str) or not APP_ID_RE.fullmatch(appid):
        return False
    if not isinstance(country, str) or not re.fullmatch(r"[A-Z]{2}", country):
        return False
    if entry.get("store") != "steam" or entry.get("source") != SOURCE:
        return False
    if entry.get("source_url") != STORE_URL.format(appid=appid):
        return False
    try:
        timestamp = dt.datetime.fromisoformat(entry["checked_at"].replace("Z", "+00:00"))
    except (KeyError, AttributeError, TypeError, ValueError):
        return False
    if timestamp.tzinfo is None:
        return False
    age = (now - timestamp.astimezone(dt.timezone.utc)).total_seconds()
    if age < 0 or age > CACHE_TTL_SECONDS:
        return False
    status = entry.get("status")
    if status not in {"priced", "free", "no_price", "unavailable"}:
        return False
    if status == "priced":
        currency = entry.get("currency")
        final, initial = entry.get("steam_final_raw"), entry.get("steam_initial_raw")
        discount = entry.get("discount_percent")
        if currency not in LIVE_CURRENCIES:
            return False
        if not isinstance(final, int) or isinstance(final, bool) or final < 0:
            return False
        if not isinstance(initial, int) or isinstance(initial, bool) or initial < final:
            return False
        if not isinstance(entry.get("final_formatted"), str) or not entry["final_formatted"].strip():
            return False
        if not isinstance(entry.get("initial_formatted"), str) or not entry["initial_formatted"].strip():
            return False
        if discount is not None and (
            not isinstance(discount, int) or isinstance(discount, bool) or not 0 <= discount <= 100
        ):
            return False
    return True


def load_cache(path: Path) -> dict[str,dict[str,Any]]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    entries = data.get("observations") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return {}
    cache: dict[str,dict[str,Any]] = {}
    now = dt.datetime.now(dt.timezone.utc)
    for entry in entries:
        if not _valid_cached_observation(entry, now):
            continue
        key = f"{entry['external_id']}:{entry['region_country'].lower()}"
        previous = cache.get(key)
        if previous is None or entry["checked_at"] > previous["checked_at"]:
            cache[key] = entry
    return cache

def write_observations(path: Path, observations: list[dict[str,Any]]) -> None:
    document={"schema_version":1,"dataset_type":"experimental_observations_not_for_publication","generated_at":utc_now(),"source":SOURCE,"notice":"Undocumented Steam Storefront endpoint. Raw integer amounts are preserved; no ISO minor-unit or currency conversion is performed.","observations":observations}
    path.parent.mkdir(parents=True,exist_ok=True)
    temporary=path.with_suffix(path.suffix+".tmp")
    temporary.write_text(json.dumps(document,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    temporary.replace(path)

def collect(appids: list[str], countries: list[str], output: Path, cache_path: Path, delay: float=1.5) -> list[dict[str,Any]]:
    cache = load_cache(cache_path)
    observations = []
    for appid in appids:
        for country in countries:
            key = f"{appid}:{country}"
            cached = cache.get(key)
            if cached is not None:
                observations.append(cached)
                continue
            observation = fetch_app_price(appid, country)
            observations.append(observation)
            cache[key] = observation
            # Keep unrelated, still-fresh cache entries instead of replacing the
            # entire cache with only the current explicitly requested sample.
            write_observations(cache_path, list(cache.values()))
            time.sleep(delay)
    write_observations(output, observations)
    return observations

def main() -> int:
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--appids",required=True,help="Explicit comma-separated Steam App IDs (max 50)")
    parser.add_argument("--countries",required=True,help="Explicit two-letter country codes (max 8)")
    parser.add_argument("--output",type=Path,default=Path("artifacts/steam-price-observations.json"))
    parser.add_argument("--cache",type=Path,default=Path(".cache/steam-price-observations.json"))
    parser.add_argument("--delay",type=float,default=1.5,help="Delay between uncached requests (0.5–10 seconds)")
    args=parser.parse_args()
    try:
        if not 0.5<=args.delay<=10: raise ValueError("--delay must be between 0.5 and 10 seconds")
        appids=parse_list(args.appids,APP_ID_RE,"App IDs",MAX_APP_IDS)
        countries=parse_list(args.countries,COUNTRY_RE,"countries",MAX_COUNTRIES)
        observations=collect(appids,countries,args.output,args.cache,args.delay)
    except (ValueError,CollectionError,OSError) as error:
        print(f"error: {error}",file=sys.stderr); return 1
    counts={}
    for item in observations: counts[item["status"]]=counts.get(item["status"],0)+1
    print(f"Collected {len(observations)} observations: {json.dumps(counts,sort_keys=True)}")
    print(f"Experimental output: {args.output}")
    return 0

if __name__=="__main__": raise SystemExit(main())
