# Download displayed data as CSV

A workspace administrator or viewer presses a download button on a plant screen. The browser builds a UTF-8 CSV from records the screen already loaded and saves it as a file. No request is made and the server never learns that an export happened.

## Entry points

- `CsvDownload` in `web/src/ui/csv-download.tsx` calls the screen's builder in `web/src/lib/exports.ts`, localizes the headers and values with `readable` in `web/src/lib/csv.ts` and encodes the file with `csvDocument`. `PlantWorkspace` supplies the plant through `ExportPlant`.
- Forecast tab: `ForecastSummary` calls `forecastExport` for issued figures and their outage scenario, when available. `RetrospectiveSummary` calls `retrospectiveExport` for a stored estimate. Both use “Download CSV.”
- Production tab, Actuals view: `features/production/production-history.tsx` `ProductionHistory` -> `productionExport`, shown once the day has loaded.
- Outages tab: `features/plant/outages.tsx` `Outages` -> `outagesExport`. Settings tab, Technical details view: `features/plant/workspace/settings-section.tsx` -> `plantExport`, always rendered below the configuration.
- Actors: workspace administrator and viewer alike. No button is gated by `useCanManageWorkspace`.

## Sequence

```mermaid
sequenceDiagram
    actor U as User
    participant S as Screen
    participant B as CsvDownload
    participant X as Export builder
    participant C as csvDocument
    participant W as Browser
    S->>S: "load records through the API (other flows)"
    alt "still loading, or first load failed"
        S-->>U: "status or error notice, no button"
    else "records ready, or a refresh failed with data kept"
        S-->>U: "render button, disabled while records reload"
    end
    U->>B: click
    B->>X: "build()"
    X-->>B: "file name, header, rows"
    B->>C: "header, rows"
    C->>C: "quote text, neutralise formula-like text, add BOM and CRLF"
    C-->>B: CSV string
    B->>W: "Blob, createObjectURL, hidden anchor click"
    W-->>U: file saved
    B->>W: "revokeObjectURL after 1 s"
    opt exception while building
        X--xB: "uncaught error, no message, no download"
    end
```

## Data

| Table | R/W | What |
| --- | --- | --- |
| None | - | The export reads only in-memory React state loaded by other flows. No table, queue or external service is touched. |

## Authorization

- Each screen exports data fetched through the tenant-scoped, authenticated reads in `forecast-view`, `production-history`, `outage-management` and `plant-portfolio`.
- No server-side check or audit entry exists for the export itself.
- Every export is an explicit column list in `lib/exports.ts`: response metadata, provenance, snapshot ids and provider data are not exported.

## Failure paths

| Condition | Result |
| --- | --- |
| Forecast, production or outages loading, or first load failed | The screen shows the loading status or error until figures are available |
| A later refresh of the same query fails | Previous data kept with a "Could not refresh" alert; the button stays and exports that data |
| No issued forecast or stored estimate for the day | Forecast panel shows the empty state with no button |
| A list reloads after a save or a stale edit (outages), a save (production) | Button disabled and labelled "Working…" until the reload ends |
| No rows | Header line only, no fabricated row |
| Exception in a builder, `csvDocument` or Blob creation | Uncaught error in the synchronous click handler: no message, no file |
| The dates and kind leave no room for the plant in the 150 characters | `plantFilename` throws (uncaught, no file) instead of cutting the kind |

## Rules and invariants

- Forecast exports the figure shown on the day view. Missing values occupy empty cells.

- Each builder defines its columns once and emits one row per record. Headers use the screen's language and name the unit. States and kinds use their screen labels. Numbers use a decimal point. Timestamps use the plant's local time in ISO 8601 with a UTC offset. Forecast, outage and technical details files identify the plant in the first column. The technical details file also names its time zone.
- `plantFilename` creates `pyracast-{plant-slug}-{dates}-{kind}.csv`. It shortens the ASCII plant slug to fit 150 characters before `.csv` and uses `plant` when the name has no ASCII letter or digit. `Forecast.generation_file` supplies the issued forecast kind and `Forecast.model_forecast_file` supplies the estimate kind. Issued forecast filenames include the shown update time in plant-local ISO basic form (`{date}-20261110T1700-{kind}`). `ProductionHistory.file` supplies the production kind. `CsvFile.files` supplies the outage and technical details kinds.
- Numbers are written bare (`fileNumber` in `lib/format`, `String(value)`), so precision and negative values survive; a non-finite number is empty. `null` becomes an empty unquoted cell. Strings are always double-quoted with doubled inner quotes.
- Formula neutralisation applies only to text. Leading apostrophes are set aside first; if the first character of the rest after any white space, control or format characters is `=`, `+`, `-` or `@` and the rest is not a plain signed number such as `-1.5`, the cell gets a leading apostrophe (`'+meter` is written `''+meter`). So the import removes exactly the one the download added (`unguarded`).
- The file starts with a UTF-8 BOM, uses CRLF line ends and ends with CRLF. The object URL is revoked after one second.
- Forecast CSV uses the full list of loaded intervals and omits synthetic `missing_source_interval` gap rows. The columns are Plant, Start, End, Forecast (MWh), and Average power (MW). For a forecast with an outage scenario, its value columns are Without outage (MWh), With outage (MWh), Average power without outage (MW), and Average power with outage (MW).
- A CSV for a past day's model forecast contains Plant, Start, End, Model forecast (MWh), and Average power (MW). The Turkish energy header is “Model tahmini (MWh).” The file contains every loaded hourly interval, including rows with missing values. The name is `pyracast-{plant}-{date}-model-forecast.csv` in English and `pyracast-{plant}-{date}-model-tahmini.csv` in Turkish.
- Production CSV has one row per interval with an effective value (`history.intervals`, not the cropped table): Start, End, "Actual (MWh)", Status, Source; it is the import format. Status is the saved status with the screen's label (the entered value's own status, a provider value's own status from `provider_originals[].quality`, "Different statuses" for an hour whose half hours differ): a row saved as Normal reads Normal also while a recorded outage covers it, although the screen shows the outage's status. Source is the saved source text of an entered value and the provider kind's label (UEVM, Real-time (EPİAŞ)) of a provider value.
- Outages, one row per outage including cancelled ones: Plant, Title, Type, Status, Start, End, the three capacities still in service (MW), Notes.
- Technical details: Plant, "Latitude (°)", "Longitude (°)", Time zone, "Panel capacity (MWp)", "Inverter capacity (MW AC)", "Grid export limit (MW)", Meter point, Mounting, "Production start date", "EIC code"; no revision. The panel capacity and grid export limit come from the current capacity row.

## Tests

- `web/tests/csv.spec.ts`: encoder (BOM, CRLF, quoting, empty missing values, formula characters with plain signed numbers kept, non-finite numbers, header-only output).
- `web/tests/exports.spec.ts`: the whole header row of every file in both languages with a data row, the plant file name helper (shortened plant, refused kind), published forecast filenames and rows, the production round trip in both languages, the technical details file (not through its button), empty list gives the header only.
- Playwright downloads cover the forecast CSV in `workspace.spec.ts`, outage scenarios and forecast columns in `forecast-coverage.spec.ts` and `forecast-intervals.spec.ts`, reloading outages in `outages.spec.ts`, and production reloads and empty days in `epias-production.spec.ts` and `production-export.spec.ts`.
- Gaps: no test of the technical details CSV button, exception handling or very large exports.
