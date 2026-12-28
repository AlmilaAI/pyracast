# Runs of the weather centres

[The forecast method](../FORECAST_METHOD.md#versions) uses ICON, ECMWF ensemble and cloud layers,
Met Office, WeatherNext, plus live open-store IFS/AIFS (18/00 UTC) and GFS (18 UTC) stored into
[hosted weather](hosted-weather.md#access-and-requests).

- Live public runs serve approved external plants with a computable target, even during a
  delivery pause or history stop. A shared point needs only one eligible plant.
  Only the governing paid feed at each point can authorize history. A stop overrides older feeds.
  Each hosted fallback checks authority before reservation and send. WeatherNext also requires
  live demand, including on the free route.
- ICON often reaches its public store before the hosted service.
- Clouds and WeatherNext add immutable parts for newly approved points. The forecast selects
  the newest eligible run covering its point and pins the lowest-numbered usable part for replay.
- A run belongs to the day after its last look (`LAST_LOOK_UTC` in `src/pyracast/weather_centres/runs.py`).
  Late runs can renew that day. Later forecasts learn from the run available that morning.
- Missing runs remain eligible after a lost message. `collect_centre_run` reads one at a time,
  sharing tries, backoffs, per-road 429/503 waits and renewal refusals in PostgreSQL
  (`src/pyracast/weather_centres/state.py`). Cadence learns from the last 14 arrivals per source
  and cycle (`src/pyracast/weather_centres/schedule.py`). From 08:30 to 09:20 Istanbul only runs
  the 09:00 mail lacks may start. Reserve the final four minutes for a missing midnight
  Met Office run. Live runs precede history.
- Each decoder runs separately at lowest priority with time and memory limits
  (`src/pyracast/weather_centres/reading`), since damaged bytes can crash a decoder.
- Compare hourly decision accuracy across model upgrades. [ECMWF cycle history](https://www.ecmwf.int/en/forecasts/documentation-and-support/changes-ecmwf-model), [Met Office notices](https://datahub.metoffice.gov.uk/support/changes-and-updates).
- Intake caps each interval at the beam above the atmosphere and compares the day's available energy
  with the horizontal reference. Ensemble darkness uses the member mean. Refused locations leave gaps.
- Met Office's stored layout (`light_is`) distinguishes means for the hour after the stamp from instants.
  Instantaneous light keeps its range check.
- A forecast reads the runs in hand and pins them for replay (`src/pyracast/method_forecasts/centre_weather.py`).
  An issue without pins uses its original cutoff. A slow reading leaves a live day to the base. Damaged rows
  affect only the versions that read their source.
- WeatherNext uses the open copy of Google's files first. The reader checks embedded `init_time` and units
  before bulk reads, and the sun afterwards: embedded `init_time` catches another run copied unchanged, not
  stale values under a rewritten start. Publication time is the value files' latest generation. Live runs without generation
  headers use reading time; archives need verifiable publication time, and runs written after their forecast
  day began leave gaps. Known backfilled archive days are skipped; public retention is unguaranteed. The
  Türkiye box supplies new points even after the last look. Unreachable points without reserve access leave
  public parts usable. An on-time evening run suffices for history. Live forecasts still seek dawn and use
  evening where dawn refuses a point. Tomorrow's run and today's renewal share a turn outside history batches.
- At 00 UTC WeatherNext reads tomorrow first, then today at points supplied by those files.
  Yesterday's 18 UTC also renews today. Read until the last daylight plan deadline. Three renewal refusals
  per point persist across restarts before recording a gap; target days track separately.
- The 06 and 12 UTC runs renew tomorrow, even across midnight. Only 12 UTC also supplies
  the following day for correction history.
- The hosted WeatherNext reserve carries no embedded start; instead, its separate metadata note must name
  the wanted run before and after the answer, and values at shared points must differ from other runs of
  that day. Receipts limit hosted readings and leave the public road open. The midnight run stays out of
  correction history.
- Every 12 UTC cloud layer needs hourly values through +57 h.
  The public cloud store has a rolling archive. Older named cloud runs are read in one request for
  missing active points (paid first, free host when paid is closed) under its history allowance. A
  receipt that may have been sent guards against duplicate charges after a restart. The archive
  supplies initialisation time; publication time is receipt time.
- A new location's past starts once the cloud and WeatherNext runs at that point have values or a recorded
  gap and its hosted weather history is ready. Two days after hosted history completes, the past proceeds
  with the values in hand. A later renewal can pick up more history. Tomorrow uses what is already held.
- To retire a source, keep its number, migration and rows. For ICON remove
  `Road.DWD` from `ROADS` (`src/pyracast/openmeteo/access.py`).
- After first arrival, `weather_centre_silent` warns once per source at the decision deadline
  or an hour beyond the second-longest of the last 14 delays per UTC cycle, whichever comes first.
  IFS/AIFS/GFS retries preserve `first_seen_at` for alarms. Polling samples also require `held_at`.
  Point availability alone cannot clear silence. Only DWD establishes ICON monitoring and timing.
  Hosted ICON can clear silence.
