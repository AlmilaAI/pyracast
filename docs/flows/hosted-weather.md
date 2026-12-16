# Hosted weather

[Irradiance units and missingness](../IRRADIANCE.md) apply to every run.

## Access and requests
- Production requires `PYRACAST_OPENMETEO_API_KEY`. Only debug without a key uses free hosts.
  Paid readers exclude free runs. Scrub keys from logs and reject echoes.
- Each exchange reserves weight using [pricing](https://open-meteo.com/en/pricing) and account terms.
  Paid operations (morning and satellite) retain a fifth. History and diagnostics share the rest.
  Free usage has rolling minute, hour and day limits.

## Which weather is held
- Derive the zone at six decimals and the request point at hundredths. Round ties away from zero
  and discard zero signs.
- Reuse requires the same request point, access mode and versioned contract. Contracts pin product,
  model, domains, endpoint, lead or cycle, interval, fields, units, timing, grid, height and processing.
  Multi-domain responses cannot identify individual hours’ domains.
- Immutable runs keep their numerical digests. Separate immutable evidence binds the returned cell,
  height, receipt and contract to that digest. Altitude comes from the first compatible run in the
  configured mode, by availability then ID, with valid metadata and a daylight hour holding all
  required values (any such hour in polar night); it stays protected while referenced.
- Request start, receipt and availability are distinct. After commit, a reader observes the evidence,
  then records availability no earlier than receipt. Dispatch recovers missing publications.
  An unpublished or later answer prevents a duplicate purchase but cannot qualify at the cutoff.
  Platform administrators can withdraw an observation after reviewing affected forecasts and mail.
  Issued forecasts, frozen mail and replay survive. Recheck dependent automatic altitudes before reuse.
  A named gap allows one budgeted repair. Other withdrawals preserve existing rechecks.
  Repeated withdrawn values and fixed leads stay gaps.
- Per-variable bit masks record finite values. For each named run and required local day, choose
  the newest available version covering every daylight hour with all three radiation components
  and temperature. Never join parts of two versions to complete a day. Zero counts and wind is optional.
  Repairs use the request point and returned height. Forecasts use the actual site and altitude,
  keeping any additional gaps. Fixed leads retain their partial hours in private history.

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

- Platform evidence survives consumer loss. Equal eligible answers confirm freshness without duplicating a version
  or changing past availability. A late named reply competing with a newer acquisition must preserve
  all known values and grid provenance and add usable daylight hours. Other conflicts stay outside
  selection. Fixed slots remain final, including incompatible ones.

## Point feeds
- The first approved, supported layout opens a paid feed at the rounded location, immediately or
  on quiet discovery after later qualification. Its entry covers the preceding 365 local days and
  named runs published through opening. Subsequent approvals share it. Suspension, trash, purge,
  imports and meter readings cannot change purchases. A move leaves the original feed running.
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
