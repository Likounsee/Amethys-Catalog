# Experimental Steam regional price collector

## Scope and safety

\`scripts/collect_steam_prices_experimental.py\` samples only App IDs and country
codes explicitly supplied by an operator. It calls the undocumented
\`store.steampowered.com/api/appdetails\` Storefront endpoint with
\`filters=price_overview\`.

This endpoint is not part of the documented Steam Web API. Its response shape,
availability and throttling policy are not guaranteed by Valve. This collector
is experimental and must not be treated as a production integration or a
contractual data source. Review Valve's current terms and obtain approval
before routine or commercial collection.

The workflow is manual-only. It has no schedule, does not scan the full
catalogue, does not change the public catalogue, and uploads a short-lived
GitHub Actions artifact instead.

## Run locally

\`\`\`sh
python scripts/collect_steam_prices_experimental.py \
  --appids 570,730 \
  --countries us,fr,de \
  --output artifacts/steam-price-observations.json
\`\`\`

Limits: at most 50 App IDs and 8 countries per run. Requests are serialized,
delayed by 1.5 seconds by default, retried with bounded backoff, and cached
for six hours. The cache is local and should not be committed.

## Output semantics

Each observation preserves the requested country, currency actually returned
by Steam, official product URL, UTC verification timestamp, formatted prices,
and raw integer values returned by Steam.

Raw integers are named \`steam_final_raw\` and \`steam_initial_raw\`. They are
**not** copied into the production \`current_price_minor\` contract until their
minor-unit interpretation is verified for each currency. No exchange-rate
conversion, missing-price inference, or fabricated zero price is performed.
Free products and unavailable/no-price responses have distinct statuses.

## Gate before production

1. Confirm the endpoint and permitted collection method with Valve or another
   documented/contractually supported source.
2. Verify integer unit semantics and rounding for every supported currency.
3. Add a stable country-to-region mapping and preserve regions sharing a currency.
4. Only then map verified values into \`store-prices-v1.json\` and publish through
   the immutable catalogue generation pipeline.
5. Keep other store adapters independent until their source contracts are known.
