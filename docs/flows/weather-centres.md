# Runs of the weather centres

[The forecast method](../FORECAST_METHOD.md#versions) uses ICON, ECMWF ensemble and cloud layers,
Met Office, WeatherNext, plus live open-store IFS/AIFS (18/00 UTC) and GFS (18 UTC) stored into
[hosted weather](hosted-weather.md#access-and-requests).

- The German ICON run often reaches its public store before the hosted service. A forecast
  [asks for it](hosted-weather.md#access-and-requests) after the paid service.
- Clouds and WeatherNext add immutable parts for newly approved points. The forecast selects
  the newest eligible run covering its point and pins the lowest-numbered usable part for replay.
- A run belongs to the day after its last look (`LAST_LOOK_UTC` in `src/pyracast/weather_centres/runs.py`).
  Late runs can renew that day. Later forecasts learn from the run available that morning.
- Missing runs remain eligible after a lost message. `collect_centre_run` reads one at a time,
  sharing tries, backoffs, per-road 429/503 waits and renewal refusals in PostgreSQL
  (`src/pyracast/weather_centres/state.py`). Cadence learns from the last 14 arrivals per source
  and cycle (`src/pyracast/weather_centres/schedule.py`). From 08:30 to 09:20 Istanbul only runs
  the 09:00 mail lacks may start; midnight Met Office keeps the final four minutes before its last
  look unless held. Live runs precede history; stored rows decide what is held.
- Each reading of files is a process of its own at the lowest priority, with limits of time and memory
  (`src/pyracast/weather_centres/reading`), since damaged bytes can crash a decoder.
- Compare hourly decision accuracy across model upgrades. [ECMWF cycle history](https://www.ecmwf.int/en/forecasts/documentation-and-support/changes-ecmwf-model), [Met Office notices](https://datahub.metoffice.gov.uk/support/changes-and-updates).
- Intake caps each interval at the beam above the atmosphere and compares the day's available energy
  with the horizontal reference. Ensemble darkness uses the member mean. Refused locations leave gaps.
- Met Office's stored layout (`light_is`) distinguishes means for the hour after the stamp from instants.
  Instantaneous light keeps its range check.
- A forecast reads the runs in hand and pins them for replay (`src/pyracast/method_forecasts/centre_weather.py`).
  An issue without pins uses its original cutoff. A slow reading leaves a live day to the base. Damaged rows
  affect only the versions that read their source.
- WeatherNext uses the open copy of Google's files first. The reader checks embedded `init_time`,
  units and the sun, taking the latest generation of the value files as publication time. A live run without generation headers uses its reading
  time. The archive needs a verifiable publication time. A run written after its forecast day began leaves
  a gap. Earlier archive days known to have been backfilled are skipped. The public copy has no guaranteed
  retention. The collector keeps a packed Türkiye box and cuts new points from it. For
  past days it collects the dawn run, with the evening run as reserve.
- At 00 UTC WeatherNext reads tomorrow first, then today at points supplied by those files.
  Yesterday's 18 UTC also renews today. Read until the last daylight plan deadline. Three refusals
  for a renewal point are tracked across restarts before recording a gap. Track each target day
  separately.
- The 06 and 12 UTC runs renew tomorrow, even across midnight. Only 12 UTC also supplies
  the following day for correction history.
- The hosted WeatherNext service is the live reserve (paid first, free host when paid is closed).
  It holds its newest run and its note must name the wanted run before and after the answer. Values
  at shared points must differ from other runs of that day. Receipts limit hosted readings and leave
  the public road open. The midnight run stays out of correction history.
- Every 12 UTC cloud layer needs hourly values through +57 h.
  The public cloud store has a rolling archive. Older named cloud runs are read in one request for
  missing active points (paid first, free host when paid is closed) under its history allowance. A
  receipt that may have been sent guards against duplicate charges after a restart. The archive
  supplies initialisation time; publication time is receipt time.
- A new location's past starts once the cloud and WeatherNext runs at that point have values or a recorded
  gap and its hosted weather history is ready. Two days after hosted history completes, the past proceeds
  with the values in hand. A later renewal can pick up more history. Tomorrow uses what is already held.
- To stop a source, stop asking for it. Its number, migration and rows stay: code that does not know the source
  of a stored row collects nothing. So never revert the code of the German ICON run: take
  `Road.DWD` out of `ROADS` (`src/pyracast/openmeteo/access.py`).
- A failure warns in the log. Every watched source (ensemble, Met Office, cloud layers, ICON,
  WeatherNext, IFS, AIFS, GFS), once it brought a run, raises `weather_centre_silent` past the
  second latest of its last 14 arrivals by an hour or past the 08:40 or 12:10 deadline, one alarm
  per source, clearing on arrival. Console Settings lists each watched source's last usable run,
  arrival and active hold or refusal evidence, and flags silent sources by name.
