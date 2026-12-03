import json
import tempfile
import unittest
from pathlib import Path

from scripts.collect_steam_store_catalog import (
    SteamCatalogError,
    build_snapshot,
    collect_app_list,
    load_known_steam_identities,
    parse_app,
    parse_page,
    write_snapshot,
)


class SteamStoreCatalogTests(unittest.TestCase):
    def test_parse_app_validates_ids_names_and_optional_metadata(self):
        self.assertEqual(
            parse_app({
                "appid": 570,
                "name": " Dota 2 ",
                "last_modified": 1_700_000_000,
                "price_change_number": 42,
            }),
            {
                "appid": 570,
                "name": "Dota 2",
                "last_modified": 1_700_000_000,
                "price_change_number": 42,
            },
        )
        for item in (
            {"appid": True, "name": "Bad"},
            {"appid": 0, "name": "Bad"},
            {"appid": 2**32, "name": "Bad"},
            {"appid": 570, "name": ""},
            {"appid": 570, "name": "Bad\\x00Name"},
            {"appid": 570, "name": "Dota 2", "last_modified": -1},
        ):
            with self.subTest(item=item), self.assertRaises(SteamCatalogError):
                parse_app(item)

    def test_parse_page_checks_order_and_pagination_metadata(self):
        page, more, cursor = parse_page(
            {
                "response": {
                    "apps": [{"appid": 10, "name": "A"}, {"appid": 20, "name": "B"}],
                    "have_more_results": True,
                    "last_appid": 20,
                }
            },
            2,
        )
        self.assertEqual([app["appid"] for app in page], [10, 20])
        self.assertTrue(more)
        self.assertEqual(cursor, 20)
        with self.assertRaises(SteamCatalogError):
            parse_page({"response": {"apps": [{"appid": 20, "name": "B"}, {"appid": 10, "name": "A"}]}}, 2)
        with self.assertRaises(SteamCatalogError):
            parse_page({"response": {"apps": [], "have_more_results": True}}, 2)

    def test_collect_app_list_follows_cursor_without_duplicates(self):
        calls = []

        def fetcher(api_key, cursor, page_size):
            calls.append((api_key, cursor, page_size))
            if cursor == 0:
                return {
                    "response": {
                        "apps": [{"appid": 10, "name": "A"}, {"appid": 20, "name": "B"}],
                        "have_more_results": True,
                        "last_appid": 20,
                    }
                }
            return {
                "response": {
                    "apps": [{"appid": 30, "name": "C"}],
                    "have_more_results": False,
                    "last_appid": 30,
                }
            }

        apps = collect_app_list("test-key", 2, page_fetcher=fetcher, delay_seconds=0)
        self.assertEqual([app["appid"] for app in apps], [10, 20, 30])
        self.assertEqual(calls, [("test-key", 0, 2), ("test-key", 20, 2)])

    def test_collect_rejects_non_advancing_cursor_and_missing_key(self):
        def stuck_fetcher(_key, _cursor, _size):
            return {
                "response": {
                    "apps": [{"appid": 10, "name": "A"}],
                    "have_more_results": True,
                    "last_appid": 0,
                }
            }

        with self.assertRaises(SteamCatalogError):
            collect_app_list("test-key", 2, page_fetcher=stuck_fetcher, delay_seconds=0)
        with self.assertRaises(ValueError):
            collect_app_list("", 2, page_fetcher=stuck_fetcher, delay_seconds=0)

    def test_registry_load_and_snapshot_report_only_exact_appid_matches(self):
        with tempfile.TemporaryDirectory() as directory:
            registry_path = Path(directory) / "registry.json"
            registry_path.write_text(
                json.dumps({
                    "schema_version": 2,
                    "source_to_amethys_id": {
                        "store:steam:10": 1001,
                        "store:steam:99": 1002,
                        "igdb:42": 1003,
                    },
                }),
                encoding="utf-8",
            )
            known = load_known_steam_identities(registry_path)
            snapshot = build_snapshot(
                [{"appid": 10, "name": "A"}, {"appid": 20, "name": "B"}],
                known,
                generated_at="2026-12-03T00:00:00Z",
            )
        self.assertEqual(snapshot["known_catalogue_steam_identity_count"], 2)
        self.assertEqual(snapshot["known_catalogue_steam_identity_count_found"], 1)
        self.assertEqual(snapshot["known_catalogue_steam_identity_count_missing"], 1)
        self.assertEqual(
            snapshot["known_catalogue_steam_identities_missing_from_store"],
            [{"steam_appid": "99", "amethys_id": 1002}],
        )
        self.assertIn("title similarity never creates", snapshot["matching_policy"])

    def test_snapshot_is_written_atomically_as_valid_json(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "nested" / "snapshot.json"
            write_snapshot(path, {"schema_version": 1, "apps": []})
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"schema_version": 1, "apps": []})
            self.assertTrue(path.read_bytes().endswith(b"\\n"))
            self.assertFalse(path.with_suffix(".json.tmp").exists())


if __name__ == "__main__":
    unittest.main()
