# Plant details over time

How technical details, dated capacity and location change (`src/pyracast/plants/`, `src/pyracast/regions/`).

## Technical details
- A change appends an immutable configuration revision; a save read at an older revision is refused, a
  name-only change appends none, and a suspended plant refuses every edit.
- While the location awaits approval, edits wait in the plant's submission and apply at approval.
- A new configuration starts uncalibrated and supersedes open calibration runs and the previous
  configuration's meter jobs ([calibration](calibration.md)).

## Capacity
- Panel capacity and export limit form one dated list, saved whole as a new revision. Forecast issues,
  past-day requests and calibration runs pin the revision they used, so a later save never changes them.
- A save is refused only when its row or that row's neighbours changed since it was read.
- A changed list supersedes open calibration runs and restarts the outage scan if it reaches a scanned day.

## Location
- A move needs platform approval and returns the plant to review, so forecasts stop until it is approved
  again. A plant in review, never approved and without a Solcast site, moves at once.
- Work queued for the old location is not cancelled at approval: workers close it when they claim or publish.
