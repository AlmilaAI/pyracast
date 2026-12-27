# Runs of the weather centres

[The forecast method](../FORECAST_METHOD.md#versions) uses ICON, the ECMWF ensemble and cloud layers,
the Met Office global model and WeatherNext.

- The German ICON run often reaches its public store before the hosted service. A forecast
  [asks for it](hosted-weather.md#access-and-requests) after the paid service.
- Each stored run can have several immutable parts. Clouds and WeatherNext add parts for newly approved
  points. The forecast reads the newest run that covers its point and keeps the part it used for replay.
- A run belongs to the day after its last look (`LAST_LOOK_UTC` in `src/pyracast/weather_centres/runs.py`). One
  that came later is kept with its time: its own day reads it from then on, while later days learn from the
  run that morning had, as the corrections did. An unreachable road is asked again after other old runs
  had their turn.
- The job has no row and no lease: the run that is not kept yet is the work, so a lost message is sent again.
  `collect_centre_run` reads one run at a time, the day ahead first, then the days a forecast looks back for
  similar hours. History continues while reads store runs, boxes or gaps. Live runs get the next turn. Reads yield
  to the update window except for the midnight Met Office run, which waits on one road until the
  last look. The evening run stands in until then.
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
- WeatherNext uses the open copy of Google's files first. The reader checks the sun and takes the latest
  generation of the value files as publication time. A live run without generation headers uses its reading
  time. The archive needs a verifiable publication time. A run written after its forecast day began leaves
  a gap. Earlier archive days known to have been backfilled are skipped. The public copy has no guaranteed
  retention. The collector keeps a packed Türkiye box and cuts new points from it. For
  past days it collects the dawn run, with the evening run as reserve.
- WeatherNext 06 and 12 UTC renew tomorrow, even across midnight. Only 12 UTC also
  supplies the following day, with separate coverage and eligibility for correction history.
- The hosted WeatherNext service is the live reserve (paid first, free host when paid is closed).
  It holds its newest run and its note must name the wanted run before and after the answer. Values
  at shared points must differ from other runs of that day. Receipts limit hosted readings and leave
  the public road open. Refreshes for tomorrow and next morning's forecast for today can read the
  midnight run, leaving refused locations as gaps and out of correction history.
- The public cloud store has a rolling archive. Older named cloud runs are read in one request for
  missing active points (paid first, free host when paid is closed) under its history allowance. A
  receipt that may have been sent guards against duplicate charges after a restart. The archive
  supplies initialisation time; publication time is receipt time.
- A new location's past starts once the cloud and WeatherNext runs at that point have values or a recorded
  gap and its hosted weather history is ready. Two days after hosted history completes, the past proceeds
  with the values in hand. A later renewal can pick up more history. Tomorrow uses what is already held.
- To stop a source, stop asking for it and take it out of the light sources in
  `src/pyracast/weather_centres/reads.py`. Its number, migration and rows stay: code that does not know the source
  of a stored row collects nothing. So never revert the code of the German ICON run: take
  `Road.DWD` out of `ROADS` (`src/pyracast/openmeteo/access.py`).
- A failure leaves a warning in the log. The ensemble, the Met Office or WeatherNext, once it brought a run,
  raises `weather_centre_silent` when none came in time for the last three days; for the ICON run the other
  roads stand in. Console Settings, under Weather history, names each source's last run and its days held,
  late and missing.
