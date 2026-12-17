# Hosted weather

[Irradiance units and missingness](../IRRADIANCE.md) apply to every run.

## Access and requests
- Production requires `PYRACAST_OPENMETEO_API_KEY`. Only debug without a key uses free hosts.
  Paid readers exclude free runs. Scrub keys from logs and reject echoes.
- Each exchange reserves weight from [pricing](https://open-meteo.com/en/pricing) and account terms.
  Paid operations (morning, satellite) keep a fifth; history and diagnostics share the rest.
  Free usage has rolling minute, hour and day limits.

## Which weather is held
- Derive the zone at six decimals and the request point at hundredths. Round ties away from zero
  and discard zero signs.
- Reuse requires the same point, mode and versioned contract pinning product, model, domains,
  endpoint, lead or cycle, interval, fields, units, timing, grid, height and processing.
  Multi-domain replies omit per-hour domains.
- Immutable runs keep numerical digests; separate immutable evidence binds cell, height, receipt
  and contract to that digest. Altitude comes from the first compatible run in the configured mode
  (by availability, then ID) with valid metadata and a daylight hour holding all required values
  (any such hour in polar night), protected while referenced.
- Request start, receipt and availability are distinct. After commit, readers observe evidence and
  record availability no earlier than receipt. Dispatch recovers missing publications. Unpublished
  or late answers prevent duplicate purchases without qualifying at cutoff. Platform administrators
  may withdraw an observation after reviewing affected forecasts and mail; issued forecasts, frozen
  mail and replay survive. Dependent automatic altitudes recheck before reuse. Named gaps allow one
  budgeted repair; other withdrawals preserve rechecks; repeated withdrawn values and fixed leads
  stay gaps.
- Per-variable bit masks record finite values. For each named run and local day, choose the newest
  available version covering every daylight hour with all three radiation components and temperature;
  never join two versions. Zero counts; wind is optional. Repairs use the request point and returned
  height; forecasts use the actual site and altitude, keeping extra gaps. Fixed leads keep partial
  hours in private history.
- Within a point, mode, contract, model, kind and UTC cycle, inserts compare adjacent initialisations
  and versions under a series lock. Only valid cells and heights with matching stored requests qualify.
  Each movement or height change commits with the run. Late arrivals add comparisons. Neither reviews
  nor changes affect pairing, publication or spending.

## Shared purchases
- Lock consumer and point spend, service, then shared item and attempt. One claim per item.
  Buyers joining it pay nothing. Recheck authority, time and need before sending, then release
  all locks for transport. Unsent expiry refunds every debit once. Armed expiry remains charged
  until a late answer resolves uncertainty. Higher reported weight increases the bill and blocks
  similar background purchases pending verified pricing. Lower reports remain visible.
- Account terms and opening balances set billing periods. Until verified, count the trailing
  31 days plus today's usage and a prior exposure buffer (initially 100,000 of 5,000,000).
  Clearing the buffer pauses discretionary spending. History also obeys a UTC monthly guard,
  lifetime point entry and monthly point repair limits. Settings preserves lower limits.
- Platform evidence survives consumer loss. Equal eligible answers confirm freshness without
  duplicating versions or changing availability. A late named reply competing with a newer
  acquisition must preserve known values and grid provenance and add usable daylight hours; other
  conflicts stay unselected. Fixed slots remain final, including incompatible ones.

## Point feeds
- For supported ordinary sites, approval or quiet discovery opens a paid feed at the rounded point.
  Entry covers 365 preceding local days and named runs published through opening. Later approvals
  share it and may add [earlier days](weather-extensions.md). Internal workspaces read only held
  runs, including mornings. Moves, reclassification, suspension, trash, purge, imports and readings
  leave feeds running without changing coverage or purchases.
- Entry and forward purchases leave morning runs to the live checks until 09:25 UTC. Recent entry
  and forward work precede older days and repairs. Fixed 24-hour leads cover the archive boundary
  in `src/pyracast/hosted_weather/plan.py`. A permanent sunrise gap cannot lower readiness.
- Only explicit emptiness or verified absence establishes a miss. Young misses wait 24 hours
  after expected publication. Mature misses and settled unusable runs wait 30 days. Old ambiguous
  negatives get one recheck. Invalid metadata alone cannot authorize spending.
- Twenty first misses trigger hourly trials. Account refusals require dated evidence in Settings.
  Buyers share the exact rate limit deadline. Reconciliation clears expired deadlines.
  Service delays follow the item.
  A refused diagnostic or scan blocks only that use of its endpoint.

## Release and recovery
- Drain workers and sweep claims. Run `rehearse_weather_feeds --username USER` on the migrated
  copy. Resolve spending shortfalls and incidents before release. Restore the backup before
  traffic or repair forward afterwards.
- Rotate outside morning checks. Run `attest_weather_credential --username USER` with `--pause`,
  then `--status` until drained. Deploy the changed credential to every worker. Use
  `--attest --deployment-ref ID` once, then verify status everywhere. Use `--resume` only
  to cancel with the original credential. Resolve authentication incidents separately.
