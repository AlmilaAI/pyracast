# Plant details over time

How technical details, dated capacity and location change (`src/pyracast/plants/`, `src/pyracast/regions/`).

## Technical details
- A change appends an immutable configuration revision; a save read at an older revision is refused, a
  name-only change appends none, and a suspended plant refuses every edit.
- While the location awaits approval, edits wait in the plant's submission and apply at approval.
- A new configuration starts uncalibrated and supersedes open calibration runs and the previous
  configuration's meter jobs ([calibration](calibration.md)).
- The plant's EPİAŞ EIC code is not a technical detail: workspace administrators manage it in the Settings EIC
  code panel, separate from technical details saves ([epias-collection](epias-collection.md)). A proposed code
  must pass the code's own rules (characters, length, shape, check character) in the web field and again on the
  server (`src/pyracast/eic.py`), so a mistyped code never reaches the EPİAŞ lookup; a code previously connected
  on that plant skips the check-character refusal when proposed again. A code not starting with 40W draws only a
  warning, since no evidence shows that every Turkish plant code does.

## Capacity
- Panel capacity, export limit and the optional number of inverter stations (1 to 100) form one dated
  list, saved whole as a new revision. Forecast issues, past-day requests and calibration runs pin the
  revision they used, so a later save never changes them.
- A save is refused on the field when a value is invalid, and as stale when its row or that row's
  neighbours changed since it was read. A correction states the row's station count; null clears it.
- A save that records a new revision supersedes open calibration runs; repeating the list as it stands
  records nothing. A change of panel capacity or export limit on a day already scanned restarts the
  outage scan from the start of its history, and calibration history starts no earlier than the
  changed day. A change of the station count alone restarts no scan and shortens no calibration history.

## Location
- A move needs platform approval and returns the plant to review, so forecasts stop until it is approved
  again. A plant in review, never approved and without a Solcast site, moves at once.
- Work queued for the old location is not cancelled at approval: workers close it when they claim or publish.
