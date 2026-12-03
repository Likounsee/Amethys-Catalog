# Amethys Catalog

Public, read-only master catalogue for Amethys Launcher.

This repository is deliberately separate from the launcher source code. Its GitHub Pages site distributes static catalogue files; it is not a dynamic API and requires no VPS.

## Published format

- `manifest.json`: version, counts, checksums and shard layout.
- The optional immutable regional-price sidecar carries verified snapshots and the exact store identities needed to validate them. The main six-field search index remains unchanged for compatibility with existing launcher releases.
- `versions/{generation}/index/games-index.json.zst`: immutable compact offline search index.
- `versions/{generation}/index/regional-prices-index.json.zst`: optional immutable regional-price sidecar, present only when fresh approved observations exist.
- `versions/{generation}/shards/{bucket}.json.zst`: immutable detail shards grouped by Amethys ID range.
- `versions/{generation}/metadata/genres.json`: immutable shared genre list.
- `manifest.json`: latest generation pointer, published only after all referenced files have been verified.

Every generation is retained in the `catalogue-archive` branch and included in the Pages deployment. A manifest can therefore continue referencing its original bytes after a later catalogue refresh; paths are never reused for different content.

The launcher should fetch the manifest, download the search index once, and fetch a detail shard only when a game fiche is opened. Shards and the index are cacheable and independently verifiable with SHA-256. Compressed descriptors publish both the compressed size/hash and the decoded size/hash; the local pre-publication verifier and live post-deployment verifier check both representations for the index and every shard. The full transient SQLite build database is not published or downloaded by users.

The manifest reports `price_count`, `fresh_price_count`, the 48-hour freshness window and the latest verified price timestamp. A generation with fresh regional prices adds `regional_prices_index` to the schema-6 manifest. Its versioned `regional-prices-index.json.zst` file contains `[amethys_id, prices, stores]` rows and is independently checksummed. When no fresh prices exist, the sidecar is omitted. Older launchers ignore the additive manifest field and continue reading the unchanged main search index.

The global Store catalogue is separate from each PC's local installed-game library. Presence in this catalogue does not imply ownership or installation.

## Publishing

1. Enable **Settings → Pages → Build and deployment → GitHub Actions**.
2. Add repository Actions secrets:
   - `IGDB_CLIENT_ID`
   - `IGDB_CLIENT_SECRET`
3. Run **Actions → Build and publish Amethys game catalogue → Run workflow**.

The stable Amethys ID registry lives in this repository and is required for every build. The workflow refuses to generate a fresh registry if this file is missing: published Amethys IDs must remain stable and must never be reused.

The workflow also runs every Monday at 04:17 UTC. Changes to the price feed or its approval registry trigger an immediate rebuild. The 48-hour price freshness policy still requires the source to provide new verified observations at least every 48 hours; the weekly IGDB schedule alone does not keep prices fresh. The current ingestion adapter imports Windows PC metadata from IGDB, validates the SQLite source, compact index, detail shards and checksums, archives the immutable generation, then publishes the static site. The launcher reads the root manifest and downloads only the versioned files named by it. IGDB is an ingestion source, not the owner of Amethys game identities or the permanent catalogue format. Future official publisher/store feeds can be added as separate ingestion adapters without changing Amethys IDs or the public distribution contract.

## Data scope

The current data import covers Windows PC main games from IGDB, including optional developer and publisher credits from IGDB company relationships. Amethys IDs are the canonical primary keys in the catalogue database; IGDB and store identifiers are recorded separately in the generic source-identity table and registry. The current importer writes IGDB and supported store identities into that mapping. Supported store identities (Steam, GOG, Epic, EA, Ubisoft, Battle.net, Amazon Games and Humble) are optional metadata: a game remains in the master catalogue even when no supported offer is currently known. Unknown store identities are omitted, not used to discard the game. The catalogue does not contain user accounts, entitlements, local paths, installations, download state, or commercial game files.

Respect IGDB's applicable attribution and partnership requirements before commercial distribution.


## Official store promotions

The public feed accepts manually curated promotion records in
`catalogs/store-promotions-v1.json`. A record is published only when it matches
an existing Amethys game and its exact supported store product identity, uses
the store's HTTPS product URL, provides integer prices in minor currency units,
and includes a UTC validity window and verification timestamp. The launcher
can derive the displayed discount from the two prices; no percentage is
accepted as an independent source of truth.

The promotion feed is intentionally empty until verified source data is
available. IGDB supplies game metadata and store identities, not live prices or
discounts. No price is inferred from metadata, scraped from an unapproved
source, or fabricated by the catalogue builder.


### Multi-currency offers

A single official store product may have one current promotion record per ISO-4217
currency. The uniqueness key is therefore `(store, external_id, currency)`, not
just the product identity. Each currency amount must be observed from the store's
official regional pricing data and verified independently; exchange-rate
conversions must never be inserted as official offers. If a region/currency has
no verified source value, omit that offer. The launcher can then select an exact
currency match and fall back to a clearly labelled original-currency price.


## Experimental Steam regional price sampling

A separate, manual-only workflow can collect a small, explicitly requested set of
Steam App IDs and country codes:
**Actions → Experimental Steam regional price sample**. It is intentionally
separate from the catalogue publisher.

The collector uses an undocumented Steam Storefront endpoint, so it is an
experimental research tool, not a production source. It is bounded to 50 App
IDs and 8 countries per run, serializes and caches requests, respects HTTP 429
backoff, and uploads an artifact retained for 14 days. It never writes to the
public Pages site or the promotion feed.

Its output preserves Steam's raw integer fields and formatted display values.
Raw integers are not treated as ISO minor units until their semantics have been
verified for every currency. See
[the technical note](doc/technical/STEAM-REGIONAL-PRICE-COLLECTOR.md).

Production price observations require explicit source approval. The production
allowlist is `catalogs/approved-price-sources.json`; it is intentionally empty
until display and redistribution rights have been reviewed. The generator and
post-deployment verifier both enforce it. See
[the source authorization policy](doc/technical/PRICE-SOURCE-AUTHORIZATION.md).


## Regional store price snapshots

Verified regular and currently displayed store prices are stored separately from
promotion campaigns in \`catalogs/store-prices-v1.json\`. A snapshot is keyed by
store product, country/region and currency, so two countries sharing a currency
remain distinct. Each record includes the source, official product URL and UTC
verification timestamp. Amounts are integer units with an explicit
\`minor_unit_exponent\`; consumers must not assume every currency uses two
decimal places.

A snapshot is not a guaranteed future price and has no fabricated expiry date.
The launcher should apply a freshness policy and display the source/region when
the preferred currency is unavailable. No exchange-rate conversion is stored.
The feed remains empty until observations have been checked and normalized
against the source's documented amount semantics. The experimental Steam
collector does not publish directly into this feed.
