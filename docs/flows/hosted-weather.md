# Hosted weather

[Irradiance units and missingness](../IRRADIANCE.md) apply to every run.

## Access and requests
- Production requires `PYRACAST_OPENMETEO_API_KEY`. Only debug without a key uses free hosts.
  Paid readers exclude free runs. Scrub keys from logs and reject echoes.
- Each exchange reserves weight from [pricing](https://open-meteo.com/en/pricing) and account terms.
  Paid operations (morning, steady-state satellite) keep a fifth; history, diagnostics and outage reference
  satellite backfill share the rest (backfill bypasses the monthly history guard, yields to morning work and
  keeps site-scoped minimization). Free usage has rolling minute, hour and day limits.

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
- History locks feed and point spend; morning locks `MorningOpportunity`; then service, item,
  attempt. One claim per item; history skips busy items, morning joins unpaid within budget.
  Recheck authority, time and need lock-free before sending. Unsent expiry refunds once; armed
  expiry stays charged until a late answer resolves. Higher reported weight raises billing and
  blocks similar background buys until verified; lower reports stay visible.
- Reference-open points get live gates regardless of plants, history stops or caps.
  `MorningOpportunity` seals committed evidence before the next boundary; late answers wait.
  Terminal rows resist deletion for two days; reconciliation prunes batches after seven.
- Terms and opening balances set billing periods; until verified, count trailing 31 days plus
  today and a 100,000-of-5,000,000 exposure buffer (clearing pauses discretionary spending).
  History also obeys UTC monthly, lifetime entry and monthly repair guards; Settings keeps lower
  limits.
- Platform evidence survives consumer loss. Equal eligible answers confirm freshness without new
  versions or availability changes. Competing late named replies must keep known values and grid
  provenance while adding usable daylight hours; other conflicts stay unselected. Fixed slots stay
  final, including incompatible ones.

## Point feeds
- Supported ordinary sites open a paid rounded-point feed on approval or quiet discovery, covering
  365 prior local days and named runs published through opening. Later approvals share it and may
  add [earlier days](weather-extensions.md). Internal workspaces read only held runs, including
  mornings. Moves, reclassification, suspension, trash, purge, imports and readings never alter
  feeds, coverage or purchases.
- Entry and forward purchases leave morning runs to the live checks until 09:25 UTC. Recent entry
  and forward work precede older days and repairs. Fixed 24-hour leads cover the archive boundary
  in `src/pyracast/hosted_weather/plan.py`. A permanent sunrise gap cannot lower readiness.
- Only explicit emptiness or verified absence establishes a miss. Young misses wait 24 hours
  after expected publication. Mature misses and settled unusable runs wait 30 days. Old ambiguous
  negatives get one recheck. Invalid metadata alone cannot authorize spending.
- Twenty first misses trigger hourly trials. Account refusals need dated evidence in Settings.
  Buyers share the rate limit deadline; reconciliation clears expired ones; delays follow the item.
  A refused diagnostic, scan or backfill blocks only that endpoint use.

## Release and recovery
- Drain workers, sweep claims and run `rehearse_weather_feeds --username USER` on a migrated copy.
  Resolve shortfalls and incidents first; restore before traffic or repair forward after.
- Rotate outside morning checks: `attest_weather_credential --username USER` with `--pause`, wait via
  `--status`, deploy everywhere, run `--attest --deployment-ref ID`, verify status. `--resume` cancels with
  the original key; resolve authentication incidents separately.
