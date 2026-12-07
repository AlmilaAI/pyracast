# Fetch hourly Open-Meteo inputs

`pyracast.openmeteo.fetch` accepts one of ICON Global, ECMWF IFS 0.25°, ECMWF AIFS Single 0.25°
or GFS Global, a geographic point and an increasing whole-hour UTC window. The caller supplies
the clock used to timestamp request records. The client has no schedule or storage.

## Entry points

- Command: `uv run --locked python scripts/openmeteo_fetch.py --model M --point LAT,LON --start ISO --end ISO [--lead N | --run ISO]` (`main`). It calls `fetch_newest` by default, `fetch_by_lead` for `--lead` 1–7, or `fetch_run` for `--run`.
- Library: `pyracast.openmeteo.fetch.fetch_newest`, `fetch_by_lead` and `fetch_run`. `pyracast.openmeteo.access` provides `configured_access` and `paid_mode_problem`. The operator script and [hosted weather history](hosted-weather.md) use the package.
- Actor: an operator at a shell. No screen, endpoint, worker, scheduler or job calls it.

## Sequence

```mermaid
flowchart TD
    Preflight["Prepare access and inputs before fetching"] --> Access["configured_access calls access_for"]
    Preflight --> Inputs["Validate Point and HourWindow"]
    Access -->|"trimmed key outside A-Z a-z 0-9 - . _ ~ in either mode"| InvalidKey["Raise invalid_api_key"]
    Access -->|"empty key in production"| PaidRequired["Raise paid_mode_required"]
    Inputs -->|"coordinates out of range, naive or off-hour time, non-UTC timezone, or end at or before start"| InvalidValue["Raise ValueError"]
    Inputs -->|"window over 336 hours"| TooHeavy["Raise request_too_heavy"]
    Access --> Fetch{"Fetch function once access and inputs are valid"}
    Inputs --> Fetch

    Fetch -->|"fetch_newest"| Before["Read metadata on the forecast host for each domain (two for GFS)"]
    Before --> Forecast["Fetch the window on the forecast host"]
    Forecast --> After["Read metadata again on the forecast host for each domain"]
    After --> Compare["Compare initialization per domain: equal is known, different is changed, either absent is unknown. Keep observed initialization and availability times."]
    Compare --> Series["Return ModelSeries with hourly values and a list of missing cells"]

    Fetch -->|"fetch_by_lead"| Lead["Validate integer lead"]
    Lead -->|"lead outside 1–7 or not an integer"| InvalidValue
    Lead --> Previous["Request the window on the previous-runs host with _previous_day#60;N#62; suffixes"]
    Previous --> Strip["Strip lead suffixes from variable names and set runs to None"]

    Fetch -->|"fetch_run"| Run["Validate UTC run and count stamps from run through window end"]
    Run -->|"run not a whole UTC hour or after window start"| InvalidValue
    Run -->|"run prefix plus window over 336 hours"| TooHeavy
    Run --> Single["Request the single-runs host with run and forecast_hours from run through window end"]
    Single --> Slice["Check the whole axis from run, then keep only the window"]

    Strip --> Series
    Slice --> Series

    Before -.-> RequestError["Any GET: one attempt, no redirects followed. Raise classified OpenMeteoError for transport, status, size, schema or echoed-key failure."]
    Forecast -.-> RequestError
    After -.-> RequestError
    Previous -.-> RequestError
    Single -.-> RequestError
```

`configured_access()` selects paid mode on the customer hosts with a valid
`PYRACAST_OPENMETEO_API_KEY`. With `DEBUG` enabled, an empty key selects the public hosts.
Production releases require the key at secret preparation and at the deploy check. Startup
makes no weather request.

The command prints JSON with mode, model, window, requests, grid cell, hour count, run
observations, selected lead or run, and missing cells. It reports each variable's minimum
and maximum over the values the provider gave, with null for both when all its values are
missing. The command reports missing cells alongside the series and exits 0.

## Data

The flow touches no database table and the operator command writes no files.

Each result and each request record carries the mode. A record identifies the endpoint, host,
path, query without credentials, request time and call weight. See [Open-Meteo inputs](../IRRADIANCE.md#open-meteo-inputs)
for the fields, units, and missingness.

## Authorization

The flow has no product role. The key is an operator-held platform secret. The operator
provisions the required runtime setting through [secret provisioning](secret-provisioning.md).

## Failure paths

- A malformed key raises `invalid_api_key` in either mode. An empty production key raises
  `paid_mode_required`. Both errors are non-retryable and occur before any request.
- A named run initialized after the first requested hour raises `ValueError` before any request.
- Transport and deadline failures are retryable. After the headers pass the key-echo check, a
  non-success status still applies if its body cannot be read within the time or size limit.
  HTTP retryability follows `provider_retry`, including `Retry-After` on 429 and 503. HTTP 401
  and 403 report access denied. Other permanent statuses report refusal. A readable HTTP 400
  body can supply up to 300 scrubbed printable characters of provider reason.
- Malformed successful answers, unexpected timestamps or units, invalid numbers and oversized
  successful bodies are refused. Echoed keys are refused in headers and readable bodies.
  Raised errors contain classified fields without the underlying transport exception or request URL.
- A response with valid time and grid metadata, all requested weather units set to `undefined`
  and only absent or full-length null columns raises non-retryable `provider_run_empty`.
  Other schema faults raise `invalid_provider_schema`. Null values under valid weather units
  stay in the series.
- The command exits 0 for a decoded series and 2 on a refusal or invalid arguments. On
  `OpenMeteoError`, stderr contains the code and, when present, the reason separated by one space.

## Rules and invariants

- After trimming surrounding whitespace, a non-empty key must use only RFC 3986 unreserved
  characters (`A-Z a-z 0-9 - . _ ~`). The client sends it only in the outgoing query, scrubs it
  from HTTPX and HTTPCore log records during the request and rejects echoes in response headers,
  redirect targets, the response body or decoded JSON.
- Each GET makes one attempt and refuses redirects. The client uses the shared transport
  timeouts and bounds each response to 2 MiB and a 30-second body deadline.
- Forecast and Previous Runs requests use inclusive provider stamps from the first requested
  hour's end to the window end. The result labels all rows by hour start. A named run must be
  initialized at or before the first requested hour.
- The request uses GMT, ISO 8601, wind in m/s and land-cell selection, with the provider's
  default terrain downscaling.
- For non-null hourly cells, the client returns finite numbers as provided, including values
  outside the field's physical range, and refuses non-numbers and non-finite numbers.
- A weather request uses ten variables and at most 336 provider hours, including the prefix
  of a named run. The client refuses a heavier request so callers can decide how to split work.
  Each metadata read is recorded as one call. A complete newest fetch for all four models
  records 14 calls.

## Tests

The `tests/test_openmeteo_*.py` tests replay recorded public responses on both host sets and
cover input validation, request bounds, schema and missingness, run observations, errors, key
handling, package purity and command output. The operator command can also make a public request
from a development checkout.
