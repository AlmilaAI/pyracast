# Hosted weather

Open-Meteo access, point-feed accounting, run storage and credential rotation.
[Irradiance units and missingness](../IRRADIANCE.md) apply to every run; lock order
lives in [ARCHITECTURE.md](../ARCHITECTURE.md#tenancy-and-authorization).

## Where

- `src/pyracast/openmeteo/access.py`, `public_store/` — `ROADS` order and store decoder process.
- `src/pyracast/hosted_weather/contracts.py`, `capacity.py`, `roads.py`, `plan.py`,
  `rechecks.py` — contracts, budgets, road routing, archive plan and miss rechecks.
- `src/pyracast/method_forecasts/weather_history_delivery.py`, `weather_lanes.py`,
  `weather_history_spending.py` — history delivery, its two lanes and spending guards.

## How it works

1. **Road selection (`openmeteo/access.py`):** `PYRACAST_OPENMETEO_API_KEY` is optional in
   production; Settings toggles the paid road (unused roads close without alarms).
   When paid is off, refused or rate-limited, `ROADS` falls back: morning tries stored
   [ICON](weather-centres.md) and the public store; history reads named runs of
   `STORE_HISTORY_DAYS` from the store before free hosts; others use free hosts.
   [Weather-centre collection](weather-centres.md) pre-stores live IFS/AIFS/GFS runs, and
   morning shares one store read across waiting points.
2. **Budgets (`capacity.py`):** every exchange reserves weight from Open-Meteo pricing and
   verified Settings terms (or trailing period + exposure buffer when unverified; clearing the
   buffer pauses discretionary buys). Operational work (morning, steady-state satellite) holds a
   reserve; history, diagnostics and backfill share the rest, and free roads stop history first.
3. **Point feeds:** supported external sites open a paid rounded-point feed (hundredths, ties
   away from zero; zone derived at six decimals) covering prior local days and published named
   runs; later plants share it and may add [earlier days](weather-extensions.md). Internal
   workspaces read only held runs.
4. **New history (`_SideBySideTurn`):** one point at a time on two lanes: one reader takes
   `RUNS_SIDE_BY_SIDE` store runs while `FREE_HISTORY_AT_ONCE` calls wait at the free host.
   Turns wait for a full minute; a full hour or day closes the lane. Live work keeps
   `LIVE_QUEUE_PLACES`.

## Must hold

- **Storage and selection:** immutable runs store digests and contracts; separate evidence
  binds cell, height, receipt and contract. Intake checks solar geometry and cloud ranges. Per
  named run and local day, pick the newest version covering all daylight hours with three
  radiation components and temperature — never join versions. A late named reply is accepted
  only if it keeps the grid cell and existing values while adding usable daylight hours.
- **Availability and withdrawals:** record availability after commit (never before receipt);
  unpublished or late runs prevent duplicate buys without qualifying at cutoff. Operators may
  withdraw a reviewed observation without breaking issued forecasts, mail or replays;
  dependent automatic altitudes recheck before reuse.
- **Spending safety:** recheck authority, time and need lock-free before sending; unsent expiry
  refunds once, armed expiry stays charged until resolved. Higher reported weight raises
  billing and pauses background buys until verified. Reference-open points get live gates
  regardless of history caps. Scrub API keys and reject echoes; debug free runs never enter
  production.
- **Misses and refusals (`rechecks.py`):** only explicit emptiness or verified absence records
  a miss (missing store runs are not ready, never absent). [Bad answers](weather-extensions.md)
  hold only their span. Key/quota/satellite refusals retry on their backoff; changed keys
  and incidents need dated Settings evidence.

## Check

- Rehearse on a migrated copy after draining workers and sweeping claims:
  `rehearse_weather_feeds --username USER`.
- Rotate key: `attest_weather_credential --username USER` with `--pause`, `--status`, deploy,
  `--attest --deployment-ref ID` (`--resume` cancels with original key).
