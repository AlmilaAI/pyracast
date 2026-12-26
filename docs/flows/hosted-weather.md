# Hosted weather

[Irradiance units and missingness](../IRRADIANCE.md) apply to every run.

## Access and requests
- Production requires `PYRACAST_OPENMETEO_API_KEY`. While the paid service does not serve, the
  next road in `ROADS` (`src/pyracast/openmeteo/access.py`) is asked: for a morning's runs the stored
  [ICON run](weather-centres.md) and the provider's public store, then, as for all else, the free hosts
  without the key. Any road can be first, so each look asks all of them for a missing run. Mode and
  contract stay paid; the run keeps the host and the receipt the road. Paid readers exclude debug's free
  runs. Scrub keys from logs and reject echoes.
- A process with its own time and memory limits reads the store (`src/pyracast/openmeteo/public_store`),
  since damaged bytes can crash the decoder. A live check shares one reading of a model run across
  waiting points, including a new group if more points become due. Each point claims and settles its
  own zero-weight receipt and publishes its own run. A run the store lacks is not ready, never absent.
  A failed reading leaves the other models and the next road available.
- Each exchange reserves weight from [pricing](https://open-meteo.com/en/pricing) and account terms.
  Paid operations (morning, steady-state satellite) keep a fifth; history, diagnostics and
  satellite backfill share the rest (backfill bypasses the monthly history guard and yields to morning work). The free road uses four fifths of its rolling
  limits and stops history first.

## Which weather is held
- Derive the zone at six decimals, the request point at hundredths, ties away from zero.
- Reuse requires the same point, mode and versioned contract
  (`src/pyracast/hosted_weather/contracts.py`).
- Immutable runs keep numerical digests; separate evidence binds cell, height, receipt and
  contract. Altitude comes from the first compatible run in the configured mode with valid metadata and
  a daylight hour holding all required values (any such hour in polar night).
- Before storage, check hourly light against the sun at the returned cell and check the cloud
  percentages. A refused answer follows the bad-answer retry and spending rules.
- Readers record availability after commit, no earlier than receipt. Dispatch recovers missing publications.
  Unpublished or late answers prevent duplicate purchases without qualifying at cutoff. Administrators may
  withdraw a reviewed observation; issued forecasts, frozen mail and replay survive. Dependent automatic
  altitudes recheck before reuse. Named gaps allow one budgeted repair; repeated withdrawn values and fixed
  leads stay gaps.
- For each named run and local day, choose the newest version covering every daylight hour with
  three radiation components and temperature; never join versions. Zero counts; the rest is optional. Repairs
  use the request point and returned height; forecasts use the actual site and altitude, keeping extra gaps.
  Fixed leads keep partial hours in private history.
- Within a point, mode, contract, model, kind and UTC cycle, inserts compare adjacent initialisations
  and versions under a series lock. Only valid cells and heights with matching stored requests qualify.

## Shared purchases
- [Lock order](../ARCHITECTURE.md#tenancy-and-authorization). One claim per item; history skips busy items,
  morning joins unpaid within budget. Recheck authority, time and need lock-free before sending. Unsent expiry
  refunds once; armed expiry stays charged until a late answer resolves. Higher reported weight raises billing
  and blocks background buys until verified.
- Reference-open points get live gates regardless of plants, history stops or caps.
  `MorningOpportunity` seals committed evidence before the next boundary; late answers wait.
- Terms and opening balances set billing periods; until verified, count trailing 31 days plus
  today and the exposure buffer in Settings (clearing it pauses discretionary spending).
  History also obeys lifetime entry and monthly repair guards, on the paid road the UTC monthly one.
- Equal eligible answers confirm freshness without new versions or availability changes. Competing late named replies must
  keep known values and grid provenance while adding usable daylight hours; other conflicts stay unselected.

## Point feeds
- Supported sites open a paid rounded-point feed on approval or discovery, covering 365 prior
  local days and named runs published through opening. Later approvals share it and may add
  [earlier days](weather-extensions.md). Internal workspaces read only held runs. Plant changes, imports
  and readings never alter feeds or purchases.
- Entry and forward purchases leave morning runs to the live checks until 09:25 UTC. Recent work
  precedes older days and repairs. Fixed 24-hour leads cover the archive boundary
  in `src/pyracast/hosted_weather/plan.py`.
- Only explicit emptiness or verified absence establishes a miss. Young misses wait 24 hours
  after expected publication. Mature misses and settled unusable runs wait 30 days. Old ambiguous
  negatives get one recheck. Invalid metadata cannot authorize spending.
- [Bad answers](weather-extensions.md#bad-answers) hold up only their own span.
- Twenty first misses trigger hourly trials. A refused key, quota or satellite request is retried hourly,
  the first two also twice before the window's last look and the first catch-up one; changed keys and
  other incidents need dated evidence in Settings. Buyers share each service's rate limit, at most a day.
  A refused diagnostic or satellite read blocks only that endpoint use.

## Release and recovery
- Drain workers, sweep claims and run `rehearse_weather_feeds --username USER` on a migrated copy.
  Resolve shortfalls and incidents first.
- Rotate: `attest_weather_credential --username USER` with `--pause`, wait via
  `--status`, deploy, run `--attest --deployment-ref ID`. `--resume` cancels with
  the original key.
