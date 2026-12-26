# Excel files

Every spreadsheet Pyracast writes must open silently in Excel (desktop and phone), LibreOffice and Google Sheets, and display numbers and dates in the reader's locale.

## Where a file is made

Build a file where its data already lives:

- **Browser** (`web/src/lib/workbook.ts`): screen downloads whose data the page already holds.
- **Server** (`src/pyracast/xlsx/`): everything without a browser or not wholly on the page (multi-day ranges, comparisons, refused rows, outreach tables; daily mail moves onto it next). Builders construct a typed `Workbook` (`TableSheet`, `FactsSheet`, closed cell values) and call `render` or `render_to` on `xlsxwriter` (`constant_memory=True` for multi-day exports). Ruff `TID251` bans direct `xlsxwriter` and `openpyxl` writer imports outside `src/pyracast/xlsx/` (and the mail builder until migrated); `openpyxl` stays only for reading uploads and tests.

## Non-obvious rules

- **Production day** stays a single sheet (`Start`, `End`, `Actual`, `Status`, `Source`) with stored precision and UTC offsets in the cell format on clock changes so `tests/test_browser_exports.py` uploads it back unchanged.
- **A date stands once in a row**: beside a date column, start and end show the clock time only; outages keep full moments because they may end on another day.
- **No locale tags** in number or date formats (`dd mmm yyyy`, `hh:mm`, `#,##0.000`); the reader's program supplies separators and month names without swapping day and month.
- **Widths, limits and missingness**: every used column names a width in `8..40` that holds its longest shown value (accounting for wide month names, separators and UTC offsets) with wrapped text beyond that. Non-finite numbers and missing values write empty cells (never `0`, text or a dash), dates before 1900 write ISO text, text clamps at 32,767 characters, and text cells never write formulas or URLs.
- **No Excel tables**; auto-filters only on multi-day range files.
- **Time zones**: both browser and server workbooks use customer words (`Türkiye saati (UTC+3)` / `Türkiye time (UTC+3)`, or the UTC offset for other zones).

## Adding an export

1. Build an `ExportFile` in `web/src/lib/exports.ts` (never call `write-excel-file` directly) or a typed `Workbook` via `pyracast.xlsx` in `src/pyracast/`.
2. Save browser fixtures via `web/tests/workbook.spec.ts --update-snapshots` into `tests/fixtures/browser_exports/`.
3. Register the kind in `tests/test_excel_standard.py`. The gate runs Microsoft's Open XML SDK validator (`scripts/excel_validator/`, requires `dotnet`, enforced in CI) plus XML rules the SDK omits (`tests/support/excel_standard.py`).
4. After changing a writer library or its version, open the saved samples once in Excel on a phone.
