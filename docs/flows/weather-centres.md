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
- Lost messages leave runs eligible. One reader persists retries, road waits and point refusals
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
- WeatherNext tries Google's public files first. Check units and embedded `init_time` before
  bulk reads, sunlight afterwards. The timestamp detects unchanged copies. Rewriting it can hide
  stale values. Publication follows the latest value file generation. Only live runs can substitute
  read time. Archives skip known backfills. Runs written after their forecast day began leave gaps.
  Public retention varies. The Türkiye box supplies late points even after the last look.
  Unreachable points leave public parts usable. An on-time evening run suffices for history.
  Live forecasts prefer dawn and use evening where dawn refuses a point.
- After Istanbul midnight, yesterday's 18 UTC run commits today's hours before tomorrow's.
  At 00 UTC, read tomorrow first and renew today only at points those public files supplied.
  Days retry independently. Throttles pause the same road for both.
- Until the last daylight plan deadline, cut new points from today's unrounded Türkiye slice.
  Recheck refusals, downloading only hours whose strong object tag changed. Three source refusals
  per point and day persist across restarts and settle a gap. Only committed parts supply forecasts.
  Renewals leave arrival history and silence unchanged.
- Both 06 and 12 UTC renew tomorrow across midnight. Only 12 UTC reads the following day
  first for correction history.
- The hosted reserve lacks an embedded start. Its metadata must name the wanted run before
  and after the answer. Shared points must differ from other runs that day. Receipts limit hosted
  reads and leave public access open. Midnight stays outside correction history.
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
- `weather_centre_silent` watches even the first scheduled run from `WATCH_FROM`.
  It warns once per source until arrival, at the earlier of the decision deadline and an hour
  beyond the second-longest of the last 14 delays per UTC cycle. Unseen cycles use startup delays.
  IFS/AIFS/GFS retries preserve `first_seen_at` for alarms. Polling samples also require `held_at`.
  Point availability alone cannot clear silence. Only DWD establishes ICON monitoring and timing.
  Hosted ICON can clear silence.
