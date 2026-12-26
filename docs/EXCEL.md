# Excel files

Every spreadsheet Pyracast writes follows one standard so it opens silently in Excel on desktop and phone, LibreOffice and Google Sheets, and renders numbers and dates in the reader's locale.

## Where a file is made

A file is built where its data already lives:

- **Browser** (`web/src/lib/workbook.ts`): the six screen downloads whose data the page already holds (forecast day, past-weather day, production day, outages, plant technical details, all plants tomorrow). The download agrees with the screen by construction and adds no endpoint or access rule.
- **Server** (`src/pyracast/`): everything without a browser or not wholly on the page — daily forecast mail, multi-day range exports, comparison workbooks, refused-row downloads and outreach comparison tables.

Rule for a new export: if the data is not wholly on the page, or has no browser, build it on the server. If a browser download ever needs the server to prove which issued forecast produced it, move that download to the server.

## Visible standard

| Element | Rule |
| --- | --- |
| Font | Arial 11 everywhere (12 in the mail workbook), explicitly named on every style, with no theme reference. |
| Header | Row 1, bold white on `#09383A`, wrapped, frozen, with the unit in the heading (`Tahmin (MWh)`). |
| Layout | One table from `A1`, no merges, no inline totals row, localised sheet name by content. |
| Facts sheet | Second sheet (`Bilgi` / `About`) holding plant or workspace, date, complete day totals with unit (omitted whenever an hour is missing), time zone and forecast time. Omitted on the production download (which uploads back) and plant technical details (which is already the plant's facts). |
| Day files to read | Columns `Date`, `Start`, `End`, then values so the table fits a phone screen. Repeated clock-change hours keep their UTC offset in the time format. |
| Production day | Keeps its single-sheet layout (`Start`, `End`, `Actual`, `Status`, `Source`) so it uploads back unchanged. |
| Technical details | Two columns (`Field`, `Value`), one setting per row. |
| Dates and times | `dd mmm yyyy`, `hh:mm`, `dd mmm yyyy hh:mm`, with no locale tags, so day and month cannot swap. |
| Numbers | Real numeric cells with `#,##0` / `#,##0.00` / `#,##0.000` (decimals from `src/pyracast/plants/display_units.py`); the reader's program supplies decimal and thousands separators. |
| Missing values | Empty cell — never `0`, text or a dash. |
| Tables and filters | No Excel table objects; auto-filter only on multi-day range files. |
| Widths | Longest shown value plus cushion for wide month names and substitute fonts, clamped to `8`–`40`. |
| Print | A4, fit to one page wide (`fitToHeight=0`), row 1 repeated as print titles. |

Documents with a different layout by design (daily mail, comparison summary, outreach table) keep their own structure while following the font, format and conformance rules.

## How to add an export

1. **Browser**: build an `ExportFile` in `web/src/lib/exports.ts` naming its sheet key, column kinds, headers, rows and optional facts; add translations in `web/messages/{en,tr}/core.json`. Callers never touch `write-excel-file` or styles directly — `web/src/lib/workbook.ts` is the sole browser writer and validates numbers, dates, sheet names and the 32,767-character cell limit before writing.
2. **Sample**: save Turkish (and English where text differs) fixtures in `tests/fixtures/browser_exports/` via `web/tests/workbook.spec.ts`.
3. **Gate**: register the new workbook kind in `tests/test_excel_standard.py`. The gate fails if a fixture or server writer module is missing from its registry.
4. **Phone check**: after changing a writer library or its version, open the saved samples once in Excel on a phone.

## The gate

`tests/test_excel_standard.py` runs every browser fixture and every real server builder through:

1. Microsoft's Open XML SDK validator (`scripts/excel_validator/`, locked with `scripts/excel_validator/packages.lock.json`) in a single invocation per run — zero errors allowed. Requires `dotnet` (skips locally if absent, fails in CI).
2. Explicit XML checks the SDK does not enforce: pane/split/selection consistency, named fonts without theme references, `Normal` style, intact package part references, no non-finite numbers, text within Excel's character limit, formula-safe `@` text cells, valid sheet names, and the visible standard (font, header, number formats, widths, no table objects, A4 print setup).

Round-trip upload fidelity for the production download is enforced by `tests/test_browser_exports.py`.
