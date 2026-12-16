# Hosted weather

Open-Meteo is the only source. See [IRRADIANCE.md](../IRRADIANCE.md) for units and missing values.

## Access and requests
- Outside debug mode startup requires `PYRACAST_OPENMETEO_API_KEY`. Only keyless debug uses free hosts.
  Paid readers never use free runs.
- Requests follow [ARCHITECTURE.md](../ARCHITECTURE.md#external-providers). The key travels only in the query
  string and is scrubbed from client logs; an answer that echoes it is refused.
- Split requests above [one call](https://open-meteo.com/en/pricing) (10 variables, two weeks).
  The client refuses heavier requests.

## Which weather is held
- Validate the site. Derive zones at six decimals and request points at hundredths. Round ties
  away from zero and discard negative zero.
- Reuse requires the same request point, access mode and versioned contract. The contract covers the
  product, model and applicable domains, endpoint, initialisation or lead, UTC interval, variables,
  units and time conventions, cell selection, elevation treatment and processing generation. Nearby
  sites and matching returned cells alone confer no access. A multi-domain response carries no claim
  about the domain of individual hours.
- Immutable runs keep their numerical digests. Separate immutable evidence binds the returned cell,
  height, receipt and contract to that digest. Altitude comes from the first compatible run in the
  configured mode, by availability then ID, with valid metadata and a daylight hour holding all
  required values (any such hour in polar night); it stays protected while referenced.
- Request start, receipt and availability are distinct. After commit, a reader observes the evidence,
  then records availability no earlier than receipt. Dispatch recovers missing publications.
  An unpublished or later answer prevents a duplicate purchase but cannot qualify at the cutoff.
  Existing runs retain their recorded requests, original compatibility and historical request times.
- Per-variable bit masks record finite values. For each named run and required local day, choose
  the newest available version covering every daylight hour with all three radiation components
  and temperature. Never join parts of two versions to complete a day. Zero counts and wind is optional.
  Repairs use the request point and returned height. Forecasts use the actual site and altitude,
  keeping any additional gaps. Fixed leads retain their partial hours in private history.
- Within a point, mode, contract, model, kind and UTC cycle, inserts compare adjacent initialisations
  and versions under a series lock. Only valid cells and heights with matching stored requests qualify.
  Each movement or height change commits with the run. Late arrivals add comparisons. Neither reviews
  nor changes affect pairing, publication or spending.

## Shared purchases
- History and morning buyers lock the consumer, then shared limits or feedback, then the item and attempt.
  One active claim per item. Morning buyers wait within budget. History skips busy items.
  The HTTP hook rechecks authority, need, time and claim before sending. No database lock spans transport.
- Every call debits the UTC month. Entry also debits lifetime point spend, repairs a point-month.
  Cancellation or expiry before arming refunds each debit once. After arming, a crash can leave
  a charged call whose transmission is unknown.
  Expiry permits replacement. The monthly cap reserves a fifth for live work.
- Platform evidence survives consumer loss. Equal answers confirm freshness without duplicating a version
  or changing past availability. A late named reply competing with a newer acquisition must preserve
  all known values and grid provenance and add usable daylight hours. Other conflicts stay outside
  selection. Fixed slots remain final, including incompatible ones.

## Point feeds
- For supported ordinary sites, approval or later quiet discovery opens a paid feed
  at the rounded location. Entry covers the preceding 365 local days and named runs published
  through opening. Later approvals share it and may add [earlier days](weather-extensions.md).
  Internal workspaces may read only held runs, including mornings. Moves and reclassification
  leave feeds running. Suspension, trash, purge, imports and readings cannot change coverage or purchases.
- Entry and forward purchases leave morning runs to the live checks until 09:25 UTC. Recent entry
  and forward work precede older days and repairs. Fixed 24-hour leads cover the archive boundary
  in `src/pyracast/hosted_weather/plan.py`. A permanent sunrise gap cannot lower readiness.
- Only explicit emptiness or verified absence establishes a miss. Young misses wait 24 hours
  after expected publication. Mature misses and settled unusable runs wait 30 days. Old ambiguous
  negatives get one recheck. Invalid metadata alone cannot authorize spending.
- Twenty first misses trigger hourly trials until usable daylight inputs arrive. Access refusal
  holds all feeds. Unsupported requests stop one point. Rate limits hold history globally,
  service delays follow the item. Live forecasts keep their own budget. A hold allows completion
  from stored data. Only a platform administrator can retry a displayed stop in Settings.
- Drain workers and sweep expired claims before cutover. After refunding unsent requests,
  cutover takes the larger of each point's load charges and unrefunded history attempts.
  The month stays unchanged. Run `rehearse_weather_feeds --username USER` on the migrated copy.
  Resolve any entry, repair or combined monthly shortfall before release. Recovery requires a
  forward fix or restoring the prerelease backup.
