# View a plant's generation forecast

A workspace administrator or viewer opens a plant's Forecast tab to see its issued generation forecast in hourly figures. Eligible past days can show a stored model forecast computed from the data known the day before. Each read uses one PostgreSQL read-only snapshot and makes no provider request.

## Entry points

- `ForecastSection` in `web/src/features/plant/workspace/forecast-section.tsx` owns the date and forecast time and always reads hourly figures; there is no interval control. On phones the date takes the full row. The date uses the `date` address parameter. The plant's zone bounds it from today − 366 through today + 2. An address outside that window shows the range message and makes no forecast request.
- The Forecast time select appears when two or more update times are offered. Automatic is the default. Best forecast is offered for past days, and readers can pick an individual update. The address stores the choice in `forecast`. A chosen ID is cleared on a date change, while Best forecast stays across past dates. If a refreshed answer drops a chosen update or gives it another time, the screen discards the cached Automatic answer and rereads in Automatic. A refusal of the selection also clears it once navigation settles and still names the refused choice.
- `PlantForecast` in `web/src/features/plant/workspace/forecast-reading.tsx` calls `useForecastRead`. It polls every 30 seconds from yesterday on while visible. A plant awaiting its first configuration shows the review notice. `ForecastPanel` renders a chart, hourly table and CSV action for either figure. Issued forecasts can also show outage figures.
- `GET /api/tenants/{t}/regions/{r}/plants/{p}/forecast/` accepts `date`, `resolution_minutes` (30 or 60, default 30; the Forecast tab sends 60), `forecast_id` and `selection_mode` (`auto` or `best`). `PlantForecastView` checks the route and arguments, then calls `plants.history.plant_outlook`.
- `GET /api/tenants/{t}/regions/{r}/plants/{p}/days/` reads Automatic at 60 minutes for each plant-local date from today − 7 through today + 2, with production days from today − 30 through yesterday. The reads share one application clock value. The response is the source of the installed app's saved figures.

## Sequence

```mermaid
sequenceDiagram
    participant UI as Forecast or saved figures refresh
    participant API as Plant forecast or days view
    participant Read as Forecast read
    participant DB as PostgreSQL
    UI->>API: Request a day or the saved window
    API->>Read: Validate access and query in one snapshot
    Read->>DB: Resolve offered issues and selected payloads
    alt Chosen issue
        Read->>DB: Read outage revisions for today and later
    else Eligible Automatic past-day forecast read
        Read->>DB: Read the newest stored estimate
    end
    Read-->>API: Issued forecast, estimate or missing answer
    API-->>UI: Project public fields or reduce to saved day figures
```

## Tables touched

| Tables | Use |
| --- | --- |
| `accounts_membership`, `regions_region`, `plants_plant`, `plants_plantconfiguration` | Authorize and identify the plant, its zone and its issued configuration. |
| `plants_methodissue` | Select eligible updates, chosen payloads and the latest eligible estimate. |
| `incidents_plantincident`, `incidents_incidentrevision` | Find applicable revisions for current forecasts and production. |
| `plants_productionobservation`, `metering_epiassnapshot` | Read measured figures for past-day selection and the saved production window. |

## Rules and invariants

- For every plant and requested date, `plants.issue_choice.chosen_days` reads eligible options from `plants_methodissue` through `issue_options` and loads the selected issues in one batch. Options are live paid issues of the active forecast method, issued by the read time.
- For today and later days, the issued configuration's latitude, longitude and time zone must match the plant's current location. Past-day figures retain the location recorded in their issued configuration.
- A past day's offered updates are live issues made strictly before the day's cutoff. Options with damaged or negative stored totals are left out. Automatic chooses the day-ahead issue closest to measured production, then falls back to the latest day-ahead issue or newest offered update. [Comparison](forecast-performance.md) uses the same Automatic pick for live issues. Best forecast compares every offered issue. Today and later use the newest slot. Issues are ordered by slot, issue time and ID, newest first. A manual read chooses an offered ID for the day. The options carry `forecast_id`, `fetched_at` and `slot_at`. The selection names the mode, rule and shown ID. An update-time label comes from the selected issue. The API returns `closest_to_production` when at least two eligible totals compete against measured production, including zero. A single usable total can decide the choice with rule `latest`. The screen presents the selected forecast's data time.
- A result and its issue are delivered together. `issue` gives `slot_at` and `issued_at`. The result gives the time bounds, resolution, operating limit, energy and coverage summaries, quality flags, daylight, intervals and the declared plant configuration. Each interval contains its time bounds, mean power, energy, coverage and flags. A daylight input coverage figure is null when the issued result has no separate input coverage figure.
- The past read uses the issue's frozen outage scenario. Today and later calculate any current outage scenario from the issue steps and reported limits available to the plant. The serializer projects the public result fields in both figures after the calculation. A scenario gives its evaluation time, status, incident revision IDs, incidents and result.
- The forecast answer has three states. An issued forecast has `result` and `issue`, with `retrospective: null`. A day with an estimate has `retrospective` with null `result`, `issue`, `selection` and `outage_scenario`. Its forecast envelope has `freshness: missing`, `unavailable_reason: forecast_unavailable`, a null `stale_reason` and the current `as_of`. A day with no figure has null `result`, `issue`, `retrospective`, `selection` and `outage_scenario`. The panel shows the selected date and “No forecast data for this day.”
- An Automatic read without `forecast_id` can show an estimate on a day before plant-local today and before the plant's first live paid `open-blend-v2` issue day with `issued_at < cutoff_at`. When no such live issue exists, any past day can qualify. The issued pick is resolved first. With no pick, `retrospective_days` finds the paid issued retrospective row with the newest slot, then issue time and ID. It reads only the date, slot, issue time and payloads in one additional `plants_methodissue` statement, including the first live day as a subquery.
- The estimate uses the requested 30- or 60-minute payload. Its public fields are `start`, `end`, `resolution_minutes`, `energy_mwh`, `partial_energy_mwh`, `coverage_fraction`, `complete`, `daylight` and `intervals`. Daylight carries its public times, windows and summary figures. Intervals carry times, power, energy, coverage and completeness.
- The estimate panel uses the heading “Model forecast” with the date and the line “Calculated from the data known the day before.” beneath it, Daily total, outlined positive bars and a “Model forecast (MWh)” table column. The full-day control changes the display range. The [CSV export](csv-export.md) is hourly and has its own filename. Forecast-time choices and outage details appear only for issued forecasts.
- A days entry carries `issue`, the Automatic `rule`, and hourly rows with `start`, `end`, `mwh` and `affected_mwh` when at least one row has a figure. It carries issued figures only. A day with an applicable outage has the affected daily total and hourly figures. Invalid stored forecast data isolates the affected day.

## Authorization

Both workspace roles read the same forecast. The route policy admits a signed-in member and the view joins the plant to an active location in the tenant. The application checks membership again inside its snapshot. Unauthenticated calls receive 401, nonmembers 403 and unknown or foreign locations or plants 404. The region-level forecast path returns 404.

## Failure paths

| Condition | Result |
| --- | --- |
| Unknown key, including `data_source`, missing or malformed date, bad resolution, blank or repeated `selection_mode` | 400 `invalid_request` |
| `forecast_id` is outside the day's offered options | 400 `invalid_request` in `forecast_id` |
| `selection_mode` accompanies `forecast_id`, or Best is requested for today or later | 400 `invalid_request` in `selection_mode` |
| Date outside today − 366 through today + 2 | 400 `date_out_of_range` |
| A candidate's summary cannot be decoded by `issued_forecasts.issue_options` | Log `forecast_read_fault` and omit the candidate from the offered options. |
| The chosen issue or applicable outage cannot be decoded | Forecast answers 400 `calculation_out_of_range` and logs one `forecast_read_fault`. Days marks the affected entry as missing with that reason and no rows, and returns the rest. Stored daylight windows, when present, must be an array of objects whose start and end carry UTC offsets, with each end after its start; an absent or empty array is not damage. |
| Newest eligible estimate cannot be decoded | Forecast answers 200 with the missing envelope and a null estimate. The shared decoder requires finite or null interval figures and Boolean completeness flags when present. One `forecast_read_fault` identifies the row at step `retrospective`. |
| Bad production record in the days range | Re-read production by day and omit the figures on the damaged days. |
| Read budget spent | 429 `throttled`. Forecast and Comparison share 60 requests per minute per user. Days allows 120 per hour and one read at a time per process. |

## Tests

- `tests/test_method_only_reads.py` and `test_method_only_schema.py` cover source isolation, exact public figures, both outage paths, date bounds and the retired request forms on PostgreSQL.
- `tests/test_issue_choice.py`, `test_issued_forecast_read.py` and `test_issued_days_read.py` preserve offered updates, Automatic and Best, issue cutoff, staleness and damaged data. The same choices apply with or without records in the former publication table.
- `tests/test_plant_days.py` and `test_forecast_read_cost.py` cover saved figures and the fixed query count as issue history grows.
- `tests/test_retrospective_reads.py` covers the three states, first live day, newest slot, field projection, damaged estimates and statements. `web/tests/calculated-afterwards.spec.ts` covers both languages and roles, layout, chart and date navigation.
- `web/tests/forecast-coverage.spec.ts`, `forecast-time.spec.ts` and `saved-pages.spec.ts` cover the data line, update controls and saved forecast figures.
- `web/tests/workspace.spec.ts` and `responsive.spec.ts` cover the dated empty panel and its accessibility in both languages.
