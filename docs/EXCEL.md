# Excel files

Every spreadsheet must open cleanly in Excel (desktop and mobile), LibreOffice and Google Sheets, displaying numbers and dates in the reader's locale.

## Where

- `web/src/lib/workbook.ts`, `web/src/lib/exports.ts`, `web/src/lib/plants-forecast-export.ts` — browser downloads when the page already holds the data (never call `write-excel-file` directly).
- `src/pyracast/xlsx/` (`src/pyracast/xlsx/model.py`, `src/pyracast/xlsx/writer.py`) — server exports (mail, shared/multi-day/portfolio/evidence/trial packs and non-screen data).
- `tests/test_excel_standard.py`, `tests/support/excel_standard.py` — export registry and XML invariant checks.

## Writer selection

- **Browser**: screen downloads whose data the page already holds.
- **Server**: builders construct a typed `Workbook` (`TableSheet`, `FactsSheet`, `DocumentSheet`, closed cell values) and render via `xlsxwriter`. `Workbook.constant_memory = True` is the default (`src/pyracast/xlsx/model.py`); only `DocumentSheet` and tiny probe workbooks pass `constant_memory=False`. Ruff `TID251` bans direct `xlsxwriter` and `openpyxl` writer imports outside `src/pyracast/xlsx/`; `openpyxl` stays for reading uploads and tests only.

## File invariants

Paste only into matching price columns ([guide, fig. 32](https://www.epias.com.tr/wp-content/uploads/2020/01/G%C3%96P-KULLANICI-KILAVUZU-KOP%C4%B0-1.pdf#page=32)).
The [upload](https://www.epias.com.tr/wp-content/uploads/2026/12/Saatlik_teklif_ornegi.xlsx)
uses Saatlik, TRY at C11, levels from C12, hourly quantities from C13 through row 36.

- On the browser all-plants forecast, repeat the [unfiltered coverage](flows/frontend-data-layer.md) at A2 on both sheets as a wrapped literal spanning leading columns. Freeze row 1 and repeat it on print. Use the contributing plants’ local dates in the filename and About. If their zones differ, use UTC for the hourly clock and label each plant with its local day and zone.

- Outage rows keep temporary AC maximums separate from panel MWp. Forecast files show the limit period and distinguish zero export from blank; lifting one limit in a return trial leaves other limits and scheduled losses intact.
- Only daylight hours appear in forecast tables, lists and files — except the 24 hours of the home page's example table, the [hourly offer upload](MARKET.md#hourly-offers) in `src/pyracast/xlsx/hourly_offer.py`, the 24 hourly values copied for the market plan form (`Copy plan` / `Planı kopyala`) and the standalone 30-day comparison template (`src/pyracast/xlsx/blind_trial.py`), which uses a fixed 04:00–20:00 Türkiye possible-daylight grid (510 rows) because a start date alone has no plant coordinates.
- The public deviation check includes nights, hourly inputs and both charges. Summary facts total unrounded hours independently and identify partial coverage.
- Production day stays one sheet (`Start`, `End`, `Actual`, `Status`, `Source`) with stored precision and UTC offsets on clock changes so `tests/test_browser_exports.py` round-trips it unchanged.
- Dates stand once per row: beside a date column, start/end show clock time only; outages keep full timestamps because they may span days.
- No locale tags in number or date formats (`dd mmm yyyy`, `hh:mm`, `#,##0.000`).
- Every used column sets width in `8..40` sized for wide month names, separators and UTC offsets (wrapping longer text). Non-finite/missing values write empty cells; pre-1900 dates write ISO text; text clamps at 32,767 chars and never writes formulas or URLs.
- Comparison uses three numeric format sections for positive, negative and unsigned zero
  differences. Only an explicit `InternalLink` supplies a generated sheet name and zero-based
  row and column to [write_url](https://xlsxwriter.readthedocs.io/worksheet.html#worksheet-write-url).
  The writer generates the internal address. Labels stay literal, including in constant memory.
- Interactive return-hour formulas (forecast workbooks with 1–3 running outages without a known end and complete scenario data) emit plain Excel-97 lookup formulas (`ROUND`, `SUM`, `INDEX`, `IF`, `ISERROR`, `ISNUMBER`, `AND`, `MOD`, `ABS`, `SUMPRODUCT`, `EXACT`, `NA` — never `IFERROR`), backed by a `veryHidden` lookup sheet and mandatory cached `<v>` results; no macros, no hidden rows, and user text stays literal `@`-formatted text.
- No Excel tables; `auto_filter=True` is set on multi-day range files, comparisons, error cost, outreach comparison tables and evidence/trial packs.
- Time zones use customer wording (`Türkiye saati (UTC+3)` / `Türkiye time (UTC+3)`, or UTC offset elsewhere).

## Adding and checking an export

1. Build an `ExportFile` in `web/src/lib/exports.ts` (or `web/src/lib/plants-forecast-export.ts`) or a typed `Workbook` via `src/pyracast/xlsx/`.
2. Update browser fixtures (`web/tests/workbook.spec.ts`) with `npm --prefix web exec -- playwright test workbook.spec.ts --update-snapshots` (into `tests/fixtures/browser_exports/`).
3. Register the export in `tests/test_excel_standard.py` (runs Microsoft Open XML SDK validation via `scripts/excel_validator/`, requiring `dotnet` in CI, plus `tests/support/excel_standard.py`).
4. After changing a writer library or version, open saved samples once in mobile Excel.
