# Excel files

Every spreadsheet Pyracast writes must open silently in Excel (desktop and phone), LibreOffice and Google Sheets, and display numbers and dates in the reader's locale.

## Where a file is made

Build a file where its data already lives:

- **Browser** (`web/src/lib/workbook.ts`): screen downloads whose data the page already holds (production day, retrospective forecast, all-plants summary, outages, settings).
- **Server** (`src/pyracast/xlsx/`): everything without a browser, shared between mail and screen, or not wholly on the page (daily mail and forecast page download via `src/pyracast/notifications/workbook.py`, multi-day ranges, portfolio workbooks, comparisons, error cost, refused rows, outreach tables, mail test probe). Builders construct a typed `Workbook` (`TableSheet`, `FactsSheet`, `DocumentSheet`, closed cell values) and call `render` or `render_to` on `xlsxwriter` (`constant_memory=True` for multi-day exports). Ruff `TID251` bans direct `xlsxwriter` and `openpyxl` writer imports outside `src/pyracast/xlsx/`; `openpyxl` stays only for reading uploads and tests.

## Non-obvious rules
- Outage rows keep the temporary AC maximum separate from panel MWp. Forecast files show its
  period and distinguish zero export from a blank. Lifting one limit in a return trial leaves
  every other limit and scheduled loss in place.

- **Only hours with sun** appear in every forecast table, list and file. The one exception is the twenty-four hourly values copied to the clipboard for the market plan form (`Copy plan` / `Planı kopyala`), which requires all hours of the delivery day.
- **Production day** stays a single sheet (`Start`, `End`, `Actual`, `Status`, `Source`) with stored precision and UTC offsets in the cell format on clock changes so `tests/test_browser_exports.py` uploads it back unchanged.
- **A date stands once in a row**: beside a date column, start and end show the clock time only; outages keep full moments because they may end on another day.
- **No locale tags** in number or date formats (`dd mmm yyyy`, `hh:mm`, `#,##0.000`); the reader's program supplies separators and month names without swapping day and month.
- **Widths, limits and missingness**: every used column names a width in `8..40` that holds its longest shown value (accounting for wide month names, separators and UTC offsets) with wrapped text beyond that. Non-finite numbers and missing values write empty cells (never `0`, text or a dash), dates before 1900 write ISO text, text clamps at 32,767 characters, and text cells never write formulas or URLs.
- **Interactive return-hour formulas**: on a forecast workbook with 1 to 3 running outages without a known end, the writer emits plain Excel-97 lookup formulas (`ROUND`, `SUM`, `INDEX`, `IF`, `IFERROR`, `SUMPRODUCT`, `EXACT`) backed by a `veryHidden` lookup sheet and mandatory cached results (`<v>`) on every formula cell; no macros, no hidden rows, and all user-supplied text (such as outage names) remains literal `@`-formatted text.
- **No Excel tables**; auto-filters only on multi-day range files.
- **Time zones**: both browser and server workbooks use customer words (`Türkiye saati (UTC+3)` / `Türkiye time (UTC+3)`, or the UTC offset for other zones).

## Adding an export

1. Build an `ExportFile` in `web/src/lib/exports.ts` (never call `write-excel-file` directly) or a typed `Workbook` via `pyracast.xlsx` in `src/pyracast/`.
2. Save browser fixtures via `web/tests/workbook.spec.ts --update-snapshots` into `tests/fixtures/browser_exports/`.
3. Register the kind in `tests/test_excel_standard.py`. The gate runs Microsoft's Open XML SDK validator (`scripts/excel_validator/`, requires `dotnet`, enforced in CI) plus XML rules the SDK omits (`tests/support/excel_standard.py`).
4. After changing a writer library or its version, open the saved samples once in Excel on a phone.
