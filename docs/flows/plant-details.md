# Plant details over time

How technical details, dated capacity and location change (`src/pyracast/plants/`, `src/pyracast/regions/`).

## Technical details
- A change appends an immutable configuration revision holding meter point and production start; a
  save read at an older revision is refused, a name-only change appends none, and a suspended plant refuses
  every edit.
- Mounting and inverter AC capacity live on each dated capacity row rather than on the configuration. While a
  plant still holds a single assumed fixed or tracking array across its rows, workspace administrators can
  switch between fixed and tracking and update total AC from Technical details; once a platform administrator
  declares a layout on the console, Technical details omits the mounting radio and refuses mounting overrides
  while keeping name, meter point, production start and AC editable.
- While the location awaits approval, edits wait in the plant's submission and apply at approval.
- A new configuration starts uncalibrated and supersedes open calibration runs and the previous
  configuration's meter jobs ([calibration](calibration.md)).
- The plant's EPİAŞ EIC code is not a technical detail: workspace administrators manage it in the Settings EIC
  code panel, separate from technical details saves ([epias-collection](epias-collection.md)). A proposed code
  must pass the code's own rules (characters, length, shape, check character) in the web field and again on the
  server (`src/pyracast/eic.py`), so a mistyped code never reaches the EPİAŞ lookup; a code previously connected
  on that plant skips the check-character refusal when proposed again. A code not starting with 40W draws only a
  warning, since no evidence shows that every Turkish plant code does.

## Capacity and layout
- Panel capacity, export limit (positive, `0` for zero grid export, or `None` when not known), declared
  inverter AC capacity, the optional number of inverter stations (1 to 100), panel arrays (`dc_share` summing
  to `1.000000`, placement, mount geometry or one-sentence `other` description, bifacial and thermal fields),
  numbered stations (`1..N`), inline storage and other-generation presence/details, and per-field provenance
  (`assumed` or `derived`) form one dated list, saved whole as a new immutable revision. Forecast issues,
  past-day requests and calibration runs pin the revision they used, so a later save never changes them.
- Workspace administrators add, correct and delete dated rows via `POST /plants/{id}/capacity/` (keeping a
  console-declared `0` or `None` export limit read-only and preserving declared arrays, storage, other
  generation and stations; if a station-count or AC change leaves every station holding AC with a sum differing
  from declared total AC, station AC values clear to not known while names, makes and the total stand). All
  workspace roles read the in-force row's layout lines directly under the current row of the Capacity list.
- Platform administrators declare any row's full layout via the console per-row layout page
  (`/admin/plants/<region_id>/capacity/<entry>/layout/`, `DeclareLayout`), entering exact shares or per-array
  DC powers converted via Hamilton largest-remainder (`dc_share` marked `derived`). The console layout form
  always keeps `first_day` and `dc_capacity_mw` read-only and refuses changes to them (on a plant awaiting
  its first approval, row 1's date and panel capacity are edited on Edit plant).
- A save is refused on the field when a value is invalid, and as stale when its row or that row's
  neighbours changed since it was read. A correction states the row's station count; null clears it.
- A save that records a new revision supersedes open calibration runs; repeating the list as it stands
  records nothing. A change of panel capacity, export limit or declared inverter AC (`Row.limits`) on a day
  already scanned restarts the outage scan from the start of its history, and calibration history starts no
  earlier than the changed day. A change of station count, station metadata or array geometry alone restarts
  no scan and shortens no calibration history.

## Location
- A move needs platform approval and returns the plant to review, so forecasts stop until it is approved
  again. A plant in review, never approved and without a Solcast site, moves at once.
- Work queued for the old location is not cancelled at approval: workers close it when they claim or publish.
