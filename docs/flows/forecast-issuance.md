# Issuing the forecast

Each morning `src/pyracast/method_forecasts/` issues the customer forecast per plant for today, tomorrow and
the day after; the method itself is in [FORECAST_METHOD.md](../FORECAST_METHOD.md#weather-to-power-chain).

## When a morning runs
- One predicate (`pyracast.plants.layout.layout_refusal`) governs every forecast reader (morning runtime,
  retrospective runs, enrollment, weather-history eligibility and reconciliation, customer parameters and
  plant review): a plant is served once every row has computable fixed or single-axis arrays with declared
  azimuth on fixed arrays, satisfies its meter basis's cap and equipment rules, has forecast details in the
  current weather grid cell, and is approved in a supported time zone.
- `pyracast.forecast_method.method.choose_version` selects `open-blend-v2` for the default tracker and
  `open-blend-v3` otherwise; `methodissue_slot_day_uniq` enforces one row per plant, slot and target day.
- Unmodelled declarations stop before compute by one status in `LAYOUT_REFUSALS` (`UNSUPPORTED_MOUNTING`,
  `UNDECLARED_ARRAY_DIRECTION`, `UNSUPPORTED_EXPORT_LIMIT`, `MISSING_INVERTER_CAPACITY`,
  `UNSUPPORTED_SITE_EQUIPMENT`; unknown equipment presence is assumed absent). A refused morning job ends
  `failed` with `last_error` set to that status, without retries, alarms (`failed_method_jobs`,
  `tomorrow_missing`) or same-day requeue; refused and warming-up plants appear under non-alarm
  `plants_not_forecast_yet`. `tomorrow_missing` alarms only after a plant's first live paid issue at its
  current location.
- Each morning has one job at a fixed UTC reference (`src/pyracast/update_clock.py`): window checks, then
  catch-up checks that can still issue a missing day. A location change ends the job; committed issues stay.
- A morning missed in downtime still runs: the dispatcher opens its job until the reference's local midnight,
  and missed checks collapse into the one due check, so an unfinished job can run its final check late that day.
- Each check is paid at most once, by the fresh claim that starts it: the claim records its started check
  before any request. A reclaim of an interrupted check stays unpaid: it replays a saved attempt, even past its
  label deadline; without one it leaves a later check to a fresh claim or recomputes the final check from held
  weather.
- Attempts are counted per phase: a spent window hands over to catch-up if the key was not refused and a
  catch-up check is still unstarted; otherwise the job ends, as it does when catch-up is spent.
- A check started at or after its label deadline shows the time its weather was in hand; a retry reuses the
  snapshot and label only of a saved attempt. A claim after the check grid writes only days whose cutoff is
  still ahead; any other day keeps its newest issue, if one exists.

## Which weather a day uses
- A model's run is tried only after its inferred publication time
  (`src/pyracast/forecast_method/availability.py`). The lags come from observed arrivals, not a provider
  promise: adjust them there when arrivals shift.
- Fallbacks go from the newest published run to older ones, down to a fixed floor before the target day
  (`src/pyracast/method_forecasts/gate.py`).
- A run counts once radiation and air temperature cover every daylight hour; hours a model never delivers
  (`src/pyracast/hosted_weather/completeness.py`) are final gaps, not reasons to wait.
- A refused weather key stops requests for the rest of the morning and days are computed from stored weather;
  a provider wait is never shortened.
- Issues are immutable and pin the facts, capacity and weather digests they used, a digest of the dated facts
  (`facts_sha256`, one per change of panel capacity in service or power cap from `method_cap_mw`: a row that
  changes only the station count adds none), a digest of the canonical dated layout (`layout_sha256`, checked
  on replay when present on the recorded issue so pre-layout issues stay valid),
  and the outage revisions they read as known at the meter's cutoff (the slot, or a past-day estimate's own
  time). A replay reads those revisions, never a time filter, so a later edit of a record changes no past
  issue; an issue made before outage pinning replays with the records known at its cutoff.
- Every check, retry and reclaim of one morning reads the same outage revisions: its claim and every outage
  writer lock the plant row (`lock_incident_plant`), so no revision stamped by the slot appears after the
  first claim. A capacity save takes the same lock, as it is checked against the partial outages. A writer
  that skips that lock breaks this.
- `forecast_method_status` shows a plant's mornings read-only; its input export holds customer data, so keep
  it out of the repository. `day_ahead_accuracy` scores the issue each day had at its decision time against
  each meter and beside the First KGÜP, read-only; screens keep their own pick.
- `replay_forecast_method` replays past target days on each counted issue's recorded inputs (other days are
  labelled stand-ins, prepared from what is stored now), compares two method versions or record sets per slot
  with the same scoring, and fails when a recorded issue does not reproduce; run it with
  `bash deploy/one-off.sh pyracast replay_forecast_method` and its options, in a one-off container that the
  watchdog ignores and a release waits for, never inside the serving `api`.
