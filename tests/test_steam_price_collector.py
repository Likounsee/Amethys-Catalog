import datetime as dt
import json
import re
import tempfile
import unittest
from pathlib import Path
from scripts.collect_steam_prices_experimental import CollectionError, LIVE_CURRENCIES, load_cache, parse_list, parse_steam_payload, write_observations

class SteamPriceCollectorTests(unittest.TestCase):
    def payload(self, price=None, *, success=True, is_free=False):
        data={"is_free":is_free}
        if price is not None: data["price_overview"]=price
        return {"570":{"success":success,"data":data}}

    def test_explicit_input_lists_are_bounded_and_unique(self):
        pattern=re.compile(r"^[a-z]{2}$")
        self.assertEqual(parse_list("US,fr",pattern,"countries",2),["us","fr"])
        with self.assertRaises(ValueError): parse_list("us,US",pattern,"countries",8)
        with self.assertRaises(ValueError): parse_list("us,fr,de",pattern,"countries",2)

    def test_price_preserves_raw_values_and_region(self):
        item=parse_steam_payload("570","us",self.payload({"currency":"USD","initial":1999,"final":999,"initial_formatted":"$19.99","final_formatted":"$9.99","discount_percent":50}),"2026-12-03T10:00:00Z")
        self.assertEqual(item["currency"],"USD"); self.assertEqual(item["steam_final_raw"],999)
        self.assertEqual(item["steam_initial_raw"],1999); self.assertEqual(item["region_country"],"US")
        self.assertEqual(item["status"],"priced"); self.assertIn(item["currency"],LIVE_CURRENCIES)

    def test_free_and_missing_prices_are_not_fabricated(self):
        free=parse_steam_payload("570","us",self.payload(is_free=True),"2026-12-03T10:00:00Z")
        missing=parse_steam_payload("570","us",self.payload(),"2026-12-03T10:00:00Z")
        self.assertEqual(free["status"],"free"); self.assertEqual(missing["status"],"no_price")
        self.assertNotIn("steam_final_raw",free); self.assertNotIn("steam_final_raw",missing)

    def test_unavailable_product_is_explicit(self):
        item=parse_steam_payload("570","us",self.payload(success=False),"2026-12-03T10:00:00Z")
        self.assertEqual(item["status"],"unavailable")

    def test_invalid_currency_and_amounts_are_rejected(self):
        with self.assertRaises(CollectionError):
            parse_steam_payload("570","us",self.payload({"currency":"XXX","initial":100,"final":50,"final_formatted":"50"}),"2026-12-03T10:00:00Z")
        with self.assertRaises(CollectionError):
            parse_steam_payload("570","us",self.payload({"currency":"USD","initial":10,"final":20,"final_formatted":"$0.20"}),"2026-12-03T10:00:00Z")

    def test_invalid_response_shape_is_rejected(self):
        with self.assertRaises(CollectionError): parse_steam_payload("570","us",[],"2026-12-03T10:00:00Z")
        with self.assertRaises(CollectionError): parse_steam_payload("570","us",{"570":{"success":"yes"}},"2026-12-03T10:00:00Z")

    def test_cache_rejects_future_stale_and_forged_observations(self):
        now=dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        def observation(checked_at):
            return {
                "store":"steam","external_id":"570","region_country":"US",
                "source":"steam-storefront-appdetails-experimental",
                "source_url":"https://store.steampowered.com/app/570/",
                "checked_at":checked_at,"status":"priced","currency":"USD",
                "steam_final_raw":999,"steam_initial_raw":1999,
                "final_formatted":"$9.99","initial_formatted":"$19.99",
                "discount_percent":50,
            }
        valid=observation(now.isoformat().replace("+00:00","Z"))
        future=observation((now+dt.timedelta(minutes=1)).isoformat().replace("+00:00","Z"))
        stale=observation((now-dt.timedelta(hours=7)).isoformat().replace("+00:00","Z"))
        naive=observation(now.replace(tzinfo=None).isoformat())
        forged=observation(valid["checked_at"])
        forged["source_url"]="https://attacker.example/app/570"
        invalid_price=observation(valid["checked_at"])
        invalid_price["steam_final_raw"]=True
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/"cache.json"
            path.write_text(json.dumps({"observations":[valid,future,stale,naive,forged,invalid_price]}),encoding="utf-8")
            cache=load_cache(path)
        self.assertEqual(list(cache),["570:us"])
        self.assertEqual(cache["570:us"]["steam_final_raw"],999)

    def test_output_is_marked_experimental_and_written_atomically(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/"prices.json"
            write_observations(path,[{"external_id":"570","region_country":"US","status":"no_price","checked_at":"2026-12-03T10:00:00Z"}])
            document=json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(document["dataset_type"],"experimental_observations_not_for_publication")
            self.assertIn("Raw integer amounts",document["notice"])
            self.assertFalse(path.with_suffix(".json.tmp").exists())

if __name__=="__main__": unittest.main()
