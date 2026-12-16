# Hosted weather

Open-Meteo is the only weather source: `src/pyracast/openmeteo/` calls it and `src/pyracast/hosted_weather/`
stores runs. Units and missing values are in [IRRADIANCE.md](../IRRADIANCE.md).

## Access and requests
- Outside debug mode a valid `PYRACAST_OPENMETEO_API_KEY` is required; a system check refuses to start
  without it. Only debug without a key uses the free hosts, and paid readers never use runs stored that way.
- Requests follow [ARCHITECTURE.md](../ARCHITECTURE.md#external-providers). The key travels only in the query
  string and is scrubbed from client logs; an answer that echoes it is refused.
- Open-Meteo bills one call per 10 variables and two weeks of hours
  ([pricing](https://open-meteo.com/en/pricing)); the client refuses a heavier request, so callers split it.

## Which weather is held
- Validate the site and derive its zone at six decimal places. Round that location to hundredths for
  the request point. Both steps round ties away from zero and discard the sign of zero.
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

## Shared purchases
- Buyers lock feed or opportunity, shared limits or feedback, then item and attempt. One claim per
  item. History skips busy items. Morning joins last within budget. Transport rechecks authority,
  need, time and claim before sending without locks.
- Each point open by reference gets live gates independently of plants, history stops and caps.
  `MorningOpportunity` seals committed evidence before the next boundary. Later answers enter later
  views. Terminal rows resist deletion for two days. Quiet reconciliation prunes batches after seven.
- Every call debits the UTC month. Entry also debits lifetime point spend, repairs a point-month.
  Unarmed expiry refunds each debit once. Armed crashes retain the charge.
  Expiry permits replacement. The monthly cap reserves a fifth for live work.
- Platform evidence survives consumer loss. Equal answers confirm freshness without duplicating a version
  or changing past availability. A late named reply competing with a newer acquisition must preserve
  all known values and grid provenance and add usable daylight hours. Other conflicts stay outside
  selection. Fixed slots remain final, including incompatible ones.

## Point feeds
- An approved, supported layout opens a paid point feed immediately or on quiet discovery. Its entry covers the preceding 365 local days and
  named runs published through opening. Subsequent approvals share it. Suspension, trash, purge,
  imports and meter readings cannot change purchases. A move leaves the original feed running.
- Entry and forward purchases leave morning runs to the live checks until 09:25 UTC. Recent entry
  and forward work precede older days and repairs. Fixed 24-hour leads cover the archive boundary
  in `src/pyracast/hosted_weather/plan.py`. A permanent sunrise gap cannot lower readiness.
- Only explicit emptiness or verified absence establishes a miss. Young misses wait 24 hours
  after expected publication. Mature misses and settled unusable runs wait 30 days. Old ambiguous
  negatives get one recheck. Invalid metadata alone cannot authorize spending.
- Twenty first misses trigger hourly trials until usable daylight returns. Access refusal
  holds all feeds. Unsupported requests stop one point. Rate limits hold history globally,
  service delays follow the item. Live forecasts keep their own budget. A hold allows completion
  from stored data. Only a platform administrator can retry a displayed stop in Settings.
- Drain workers and sweep expired claims before cutover. After refunding unsent requests,
  cutover takes the larger of each point's load charges and unrefunded history attempts.
  The month stays unchanged. Run `rehearse_weather_feeds --username USER` on the migrated copy.
  Resolve any entry, repair or combined monthly shortfall before release. Recovery requires a
  forward fix or restoring the prerelease backup.
