# The kept past of a forecast

Caching each plant's fitted historical state so live issues and eligible outage updates only
apply forecast weather, in-service capacity and reading age.

## Where

- `src/pyracast/method_forecasts/kept_past.py` — kept-past store, selection and verification.
- `src/pyracast/method_forecasts/past_inputs.py` — full transactional input verification
  (guarded by `tests/test_past_inputs.py`).
- `src/pyracast/method_forecasts/past_build.py` — calculation build hash (`_ENTRIES`).
- `src/pyracast/method_forecasts/past_preparation.py`, `past_delivery.py`, `past_schedule.py`
  — background preparation, delivery split and scheduling cadence.
- `src/pyracast/method_forecasts/forecast_update_runtime.py` — version-7 outage-update reuse.

## How it works

1. Background preparation (`past_preparation.py`, `past_schedule.py`) builds each plant's kept
   past once yesterday is complete, yielding to live forecasts, outage updates, mornings and
   bid closes while preceding retrospective renewals. Today's is also kept with yesterday's
   readings where today's rounds may learn from them.
   A call with time left compares [settled months](settled-terms.md) under the same lease.
2. Eligible live issues and corrected version-7 outage update groups (where all changed days
   and the recorded calculation are version 7 and at least one target is today or later in
   Istanbul) reuse a kept past once one plant of that calculation build has passed bit-exact
   verification. When every day in a group is served from kept pasts, weather history arrays
   are skipped; meter selection still runs in full.
3. Inside the publishing transaction — before writing any issue or version — `past_inputs.py`
   re-verifies every input row (outages, capacity, newer readings). On mismatch, it rolls back
   and recalculates in full once without spending a retry attempt.

## Must hold

- **Build-hash import boundary (`past_build.py`):** `_ENTRIES` (`kept_past.py` and
  `past_preparation.py`) are the entry points for recursive import traversal plus `*.npz`
  files; `past_delivery.py` stays separate so delivery or orchestration edits never invalidate
  kept-past hashes (enforced by `tests/test_past_inputs.py`). Any new column read by the calculation must be added to `past_inputs.py` (never narrower than
  the calculation's own filter).
- **Safe fallback:** missing, damaged, locked or mismatched kept pasts fall back to full
  calculation without error or attempt cost. Updates pinned to an older fit leave the current
  fit's stored past intact.
- **Three reuse gates:**
  - A pending verification comparison blocks only its plant until it matches.
  - A recorded difference (including an interrupted comparison recovered on restart) discards
    that plant's stored pasts and blocks it until next Istanbul midnight or a new calculation
    build (check server logs for the first differing field).
  - A `past_difference` lane row in `accounts_servicecursor` stops fleet-wide reuse until
    deleted.
- **A refused claim frees its place:** a reservation without a lease stops every computation, so
  the refused job clears the one it arrived with; one that failed keeps it as a rest
  (`tests/test_refused_reservations.py`).
- **Ephemeral table:** the kept-past table is `UNLOGGED` and excluded from backups, so it may
  be truncated safely at any time.

## Check

Inspect `diagnostics->>'past'` and `diagnostics->>'compute_seconds'` on `plants_methodissue`
(`origin = 'live'`, `status = 'issued'`) to compare kept-past hits vs full runs.
