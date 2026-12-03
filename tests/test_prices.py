"""Regression tests for verified regional store price snapshots."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import build_igdb_catalog_db as builder


class StorePriceFeedTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.feed_path = Path(self.directory.name) / "prices.json"
        self.policy_path = Path(self.directory.name) / "approved-price-sources.json"
        self.policy_path.write_text(
            json.dumps({
                "schema_version": 1,
                "sources": [{
                    "source": "test-approved-price-source",
                    "approval_reference": "test-fixture-only",
                }],
            }),
            encoding="utf-8",
        )
        self.connection = sqlite3.connect(":memory:")
        self.connection.executescript(Path(builder.SCHEMA_PATH).read_text(encoding="utf-8"))
        self.connection.execute(
            "INSERT INTO games(amethys_id, igdb_id, name, updated_at) VALUES (1001, 1, 'Example', '2026-12-03T00:00:00Z')"
        )
        self.connection.execute(
            """INSERT INTO game_stores(amethys_id, store, external_id, store_name, store_url)
               VALUES (1001, 'steam', '570', 'Dota 2', 'https://store.steampowered.com/app/570/')"""
        )

    def tearDown(self) -> None:
        self.connection.close()
        self.directory.cleanup()

    def price(self, region="DE", currency="EUR", price_id="steam-570-de"):
        return {
            "price_id": price_id,
            "amethys_id": 1001,
            "store": "steam",
            "external_id": "570",
            "region_country": region,
            "currency": currency,
            "current_price_minor": 1299,
            "regular_price_minor": 1999,
            "minor_unit_exponent": 2,
            "checked_at": "2026-12-03T10:00:00Z",
            "source": "test-approved-price-source",
            "source_url": "https://store.steampowered.com/app/570/",
        }

    def write_feed(self, prices):
        self.feed_path.write_text(
            json.dumps({"schema_version": 1, "prices": prices}),
            encoding="utf-8",
        )

    def import_prices(self, generated_at="2026-12-03T12:00:00Z"):
        with (
            patch.object(builder, "PRICES_PATH", self.feed_path),
            patch.object(builder, "APPROVED_PRICE_SOURCES_PATH", self.policy_path),
        ):
            return builder.import_store_prices(self.connection, generated_at)

    def test_accepts_two_regions_sharing_the_same_currency(self):
        self.write_feed([
            self.price("DE", "EUR", "steam-570-de"),
            self.price("FR", "EUR", "steam-570-fr"),
        ])
        self.assertEqual(self.import_prices(), 2)
        rows = self.connection.execute(
            "SELECT region_country, currency FROM store_prices ORDER BY region_country"
        ).fetchall()
        self.assertEqual(rows, [("DE", "EUR"), ("FR", "EUR")])

    def test_accepts_different_currencies_for_same_product(self):
        self.write_feed([
            self.price("DE", "EUR", "steam-570-de"),
            self.price("US", "USD", "steam-570-us"),
        ])
        self.assertEqual(self.import_prices(), 2)

    def test_rejects_duplicate_regional_currency_pair(self):
        self.write_feed([
            self.price("DE", "EUR", "first"),
            self.price("DE", "EUR", "second"),
        ])
        with self.assertRaisesRegex(ValueError, "Duplicate regional price"):
            self.import_prices()

    def test_rejects_unlinked_product_and_non_official_url(self):
        invalid_product = self.price()
        invalid_product["external_id"] = "999"
        self.write_feed([invalid_product])
        with self.assertRaisesRegex(ValueError, "does not match a known"):
            self.import_prices()

        invalid_url = self.price()
        invalid_url["source_url"] = "https://example.com/fake"
        self.write_feed([invalid_url])
        with self.assertRaisesRegex(ValueError, "valid official"):
            self.import_prices()

    def test_rejects_invalid_amount_region_currency_and_exponent(self):
        for field, value, message in (
            ("current_price_minor", True, "invalid current price"),
            ("region_country", "de", "uppercase ISO 3166"),
            ("currency", "eur", "uppercase ISO currency"),
            ("minor_unit_exponent", 5, "minor-unit exponent"),
            ("regular_price_minor", 100, "invalid regular price"),
        ):
            with self.subTest(field=field):
                item = self.price()
                item[field] = value
                self.write_feed([item])
                with self.assertRaisesRegex(ValueError, message):
                    self.import_prices()

    def test_uses_current_iso_4217_minor_units(self):
        for currency, exponent in (
            ("EUR", 2),
            ("JPY", 0),
            ("KWD", 3),
            ("CLF", 4),
            ("UYW", 4),
            ("XCG", 2),
        ):
            with self.subTest(currency=currency):
                self.assertEqual(
                    builder.iso_currency_minor_unit_exponent(currency),
                    exponent,
                )

    def test_rejects_unknown_withdrawn_and_non_monetary_currency_codes(self):
        for currency in ("ZZZ", "BGN", "XAD", "XAU", "XTS"):
            with self.subTest(currency=currency):
                with self.assertRaises(ValueError):
                    builder.iso_currency_minor_unit_exponent(currency)

    def test_rejects_currency_minor_unit_exponent_mismatches(self):
        for currency, exponent, expected in (
            ("JPY", 2, 0),
            ("KWD", 2, 3),
            ("CLF", 2, 4),
        ):
            with self.subTest(currency=currency):
                item = self.price(currency=currency)
                item["minor_unit_exponent"] = exponent
                self.write_feed([item])
                with self.assertRaisesRegex(
                    ValueError,
                    f"currency {currency} requires minor-unit exponent {expected}",
                ):
                    self.import_prices()

    def test_rejects_non_utc_or_future_timestamp(self):
        item = self.price()
        item["checked_at"] = "2026-12-03T11:00:00+01:00"
        self.write_feed([item])
        with self.assertRaisesRegex(ValueError, "UTC timezone"):
            self.import_prices()

        item["checked_at"] = "2026-12-03T13:00:00Z"
        self.write_feed([item])
        with self.assertRaisesRegex(ValueError, "after this catalogue build"):
            self.import_prices()

    def test_rejects_unknown_feed_fields(self):
        item = self.price()
        item["exchange_rate_converted"] = True
        self.write_feed([item])
        with self.assertRaisesRegex(ValueError, "exactly the documented fields"):
            self.import_prices()

    def test_rejects_unapproved_price_sources(self):
        item = self.price()
        item["source"] = "unreviewed-provider"
        self.write_feed([item])
        with self.assertRaisesRegex(ValueError, "not approved for production"):
            self.import_prices()

    def test_empty_approval_registry_rejects_every_production_price_source(self):
        self.policy_path.write_text(
            json.dumps({"schema_version": 1, "sources": []}),
            encoding="utf-8",
        )
        self.write_feed([self.price()])
        with self.assertRaisesRegex(ValueError, "not approved for production"):
            self.import_prices()

    def test_rejects_malformed_price_source_approval_registry(self):
        self.policy_path.write_text(
            json.dumps({
                "schema_version": 1,
                "sources": [{"source": "test-approved-price-source"}],
            }),
            encoding="utf-8",
        )
        self.write_feed([self.price()])
        with self.assertRaisesRegex(ValueError, "exactly source and approval_reference"):
            self.import_prices()

    def test_rejects_experimental_steam_storefront_observations(self):
        item = self.price()
        item["source"] = "steam-storefront-appdetails-experimental"
        self.write_feed([item])
        with self.assertRaisesRegex(ValueError, "experimental Steam endpoint"):
            self.import_prices()

    def test_price_freshness_summary_counts_only_the_last_48_hours(self):
        fresh_count, latest = builder.summarize_price_freshness(
            {
                1001: [
                    {"checked_at": "2026-12-03T11:00:00Z"},
                    {"checked_at": "2026-12-01T11:59:59Z"},
                ],
                1002: [{"checked_at": "2026-12-03T10:30:00Z"}],
            },
            "2026-12-03T12:00:00Z",
        )
        self.assertEqual(fresh_count, 2)
        self.assertEqual(latest, "2026-12-03T11:00:00Z")

    def test_empty_price_freshness_summary_is_empty(self):
        self.assertEqual(
            builder.summarize_price_freshness({}, "2026-12-03T12:00:00Z"),
            (0, None),
        )

    def test_empty_feed_is_valid(self):
        self.write_feed([])
        self.assertEqual(self.import_prices(), 0)


if __name__ == "__main__":
    unittest.main()
