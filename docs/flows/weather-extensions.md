# Earlier weather

Extending an existing [hosted weather](hosted-weather.md) point backward in time for approved
external plants and handling bad provider answers across ordinary and earlier work.

## Where

- `src/pyracast/method_forecasts/weather_extension_*.py` — discovery, planning, budgeting,
  preview and completion estimates.
- `src/pyracast/hosted_weather/plan.py` (`SINGLE_RUNS_FROM`), `rechecks.py`,
  `extension_evidence.py` — archive boundaries, bad-answer backoffs and floor evidence.

## How it works

1. **Authority:** approved plants in ordinary workspaces with supported layouts may add earlier
   local days at an existing point, using the latest valid recorded start at the current site
   (each move, even within one cell, requires a new record; the day of a move is excluded and
   ambiguous location history withholds authority for earlier days), bounded by production and
   dated capacity. Without a record, count back from the later of creation and approval.
   Readings, imports, incidents, subscriptions and internal-plant edits never authorize
   purchases.
2. **Discovery and expansion:** approval, fact corrections and periodic discovery expand
   admitted half-open intervals to UTC days and published named runs, deduplicating overlapping
   work, crediting compatible observations and leaving fixed slots immutable.
   **Before named runs of all models** (until `FIXED_THROUGH`) an entry asks only for what is
   learnt. With `PYRACAST_WEATHERNEXT_PAST=all` past days from 1 January 2026 also read ICON and
   GFS at two days' lead (`fixed_48h`), which is out before the sale closes, and ECMWF's runs
   from the [country copy](country-weather.md), all at once when it has every run that it can get;
   no service is ever asked for those (`only_in_our_copy`). Runs that it cannot get hold nothing
   back, nor does a place outside it wait.
3. **Budgeting:** earlier work uses lifetime entry room after ordinary entry and point repair
   room for rechecks, always protecting ordinary entry, forward publication and fundable
   repairs before spending shared monthly capacity. What the copy gives needs no room.

## Must hold

- **Point-union persistence:** each point retains the union of admitted intervals across plant
  departure, purge and contract changes without consumer identity. Adding weather leaves
  existing forecasts, inputs and mail untouched and makes no estimate stale, but for a run of
  the country copy that [came late](retrospective-values.md).
- **Lock and exposure guards:** approval and move previews lock the point when checking
  exposure; every purchase checks shared limits and archive floors under lock at reservation
  and before send.
- **Bad answers (`rechecks.py`, ordinary and earlier alike):** unreadable answers back off and
  retire into a cooldown; failing spans wait without blocking other history. Repeated
  consecutive failures stop work and self-probe after outages or unreadable replies (re-stopping
  on the next failure, keeping the alarm active until recovery). Refused requests, processing
  faults and empty archives wait for an operator. Access refusals and rate limits remain shared;
  retries target only the displayed stop generation.

## Check

1. On a migrated copy, run the ordinary rehearsal and
   `inventory_earlier_weather --username USER` (re-run with `--compare-before FILE` after
   acquisition).
2. Named coverage starts at `SINGLE_RUNS_FROM`. Migrations record the fixed coverage that was
   audited; more is recorded with
   `record_weather_archive_floor --username USER --model MODEL --kind fixed_24h --floor-utc YYYY-MM-DD --evidence-kind archive_audit --evidence-reference REFERENCE --expected-revision N`.
