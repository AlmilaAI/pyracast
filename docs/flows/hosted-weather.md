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
- History and morning buyers lock the consumer, then shared limits or feedback, then the item and attempt.
  Each item permits one active claim. A second morning buyer waits within its request budget.
  History skips busy items. The HTTP request hook rechecks authority, need, time and claim before
  sending. No database lock spans transport.
- History reserves one load call and one UTC-month call. Cancellation or expiry before arming refunds
  the original month once. After arming, a crash can leave a charged call whose transmission is unknown.
  Expiry permits replacement. The monthly cap reserves a fifth for live work.
- Platform evidence survives consumer loss. Equal answers confirm freshness without duplicating a version
  or changing past availability. A late named reply competing with a newer acquisition must preserve
  all known values and grid provenance and add usable daylight hours. Other conflicts stay outside
  selection. Fixed slots remain final, including incompatible ones.

## History loads
- Approval opens a [background load](background-processing.md) for supported zones and layouts admitted
  by `pyracast.plants.layout.layout_refusal`. Only production days in the past year from production start,
  first capacity and history start qualify. Complete meter readings count regardless of job outcome,
  as do open collection jobs of the current activation.
- Before the archive boundary in `src/pyracast/hosted_weather/plan.py`, use fixed 24-hour leads.
  A midnight run published after the morning decision serves later days. Its permanent sunrise
  gap cannot lower readiness. Fixed windows end before the next UTC day.
- Only explicit emptiness or a verified missing named run establishes absence. Young misses wait
  until 24 hours after expected publication. Mature misses and settled unusable named runs wait
  30 days. Uncorroborated old negatives become eligible once. Invalid metadata alone cannot
  authorize spending. A validated repair counts even when it adds no usable hours.
  A repair for another day never hides published coverage.
- Repeated first misses raise an alarm and slow the load to trials until usable daylight inputs arrive.
  Empty, all-null and wind-only answers cannot clear it. Access refusal stops history until a platform
  administrator retries. Unsupported requests stop their load. Rate limits hold history across loads,
  while service delays follow the item. Neither history hold blocks live forecasts.
  Trials and ordinary loads wait for pending publication or a busy item independently of recheck dates.
  Fulfilled loads can close during a hold. The administrator still sees partial coverage when gaps remain.
