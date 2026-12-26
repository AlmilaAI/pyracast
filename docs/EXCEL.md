# Excel files

Every spreadsheet Pyracast writes must open silently in Excel (desktop and phone), LibreOffice and Google Sheets, and display numbers and dates in the reader's locale.

## Where a file is made

Build a file where its data already lives:

- **Browser** (`web/src/lib/workbook.ts`): screen downloads whose data the page already holds.
- **Server** (`src/pyracast/`): everything without a browser or not wholly on the page (daily mail, multi-day ranges, comparisons, refused rows, outreach tables). Move a browser download to the server if it ever needs server proof of which issued forecast produced it.

## Non-obvious rules

- **Production day** stays a single sheet (`Start`, `End`, `Actual`, `Status`, `Source`) with stored precision and UTC offsets in the cell format on clock changes so `tests/test_browser_exports.py` uploads it back unchanged.
- **No locale tags** in number or date formats (`dd mmm yyyy`, `hh:mm`, `#,##0.000`); the reader's program supplies separators and month names without swapping day and month.
- **No Excel tables**; auto-filters only on multi-day range files. Missing values are empty cells, never `0`, text or a dash.
- **Time zones** use customer words (`Türkiye saati (UTC+3)` / `Türkiye time (UTC+3)`, or the UTC offset for other zones), never IANA keys.

## Adding an export

1. Build an `ExportFile` in `web/src/lib/exports.ts` (never call `write-excel-file` directly) or a server builder in `src/pyracast/`.
2. Save browser fixtures via `web/tests/workbook.spec.ts --update-snapshots` into `tests/fixtures/browser_exports/`.
3. Register the kind in `tests/test_excel_standard.py`. The gate runs Microsoft's Open XML SDK validator (`scripts/excel_validator/`, requires `dotnet`, enforced in CI) plus XML rules the SDK omits (`tests/support/excel_standard.py`).
4. After changing a writer library or its version, open the saved samples once in Excel on a phone.
