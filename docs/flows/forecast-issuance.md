# Issuing the forecast

Each morning `src/pyracast/method_forecasts/` issues the customer forecast per plant for today, tomorrow and
the day after; the method itself is in [FORECAST_METHOD.md](../FORECAST_METHOD.md#weather-to-power-chain).

## When a morning runs
- One predicate (`pyracast.plants.layout.layout_refusal`) governs every forecast reader: a plant is served
  once every row has computable fixed (with declared azimuth) or single-axis arrays, meets its meter basis's
  cap and equipment rules, has forecast details in its current weather cell, and is approved in a supported
  time zone.
- Outside live priority, `reconcile` writes method facts automatically once a hosted weather run is held at
  the cell (`altitude_m` from the earliest-fetched run, `history_from` from the start date within the past
  year or carried and clamped on a move). Facts apply by current cell (returning reuses that cell's latest
  revision whole); platform administrators may still correct either value as a person revision.
- Before requesting morning weather, the runtime checks whether daylight meter hours paired with held weather
  history can reach the method's thresholds for any checked target day; if not, it skips provider requests,
  writes refusal rows at the window's end, records the check and stays on its ordinary schedule for catch-ups.
- `pyracast.forecast_method.method.choose_version` selects `open-blend-v4` for every computable layout;
  `methodissue_slot_day_uniq` enforces one row per plant, slot and target day.
- Unmodelled declarations stop before compute with one `LAYOUT_REFUSALS` status (`UNSUPPORTED_MOUNTING`,
  `UNDECLARED_ARRAY_DIRECTION`, `UNSUPPORTED_EXPORT_LIMIT`, `MISSING_INVERTER_CAPACITY`,
  `UNSUPPORTED_SITE_EQUIPMENT`; unknown equipment is assumed absent). A refused job ends `failed` without
  retries, alarms (`failed_method_jobs`, `tomorrow_missing`) or same-day requeue; refused and warming-up
  plants appear under non-alarm `plants_not_forecast_yet`. `tomorrow_missing` alarms only after a plant's
  first live paid issue at its current location.
- Each morning has one job at a fixed UTC reference (`src/pyracast/update_clock.py`): window checks, then
  catch-ups that can still issue a missing day. A location change ends the job; committed issues stay.
- A morning missed in downtime still runs until the reference's local midnight; missed checks collapse into
  the one due check, so an unfinished job can run its final check late that day.
- Each check is paid at most once, by the fresh claim that starts it (recorded before any request). Reclaiming
  an interrupted check stays unpaid: it replays a saved attempt, even past its label deadline; without one it
  leaves a later check to a fresh claim or recomputes the final check from held weather.
- Attempts count per phase: a spent window hands over to catch-up if the key was not refused and a catch-up
  check is unstarted; otherwise the job ends, as when catch-up is spent.
- A check started at or after its label deadline stamps the time weather was in hand; retries reuse a saved
  attempt's snapshot and label. A claim after the check grid writes only days whose cutoff is still ahead;
  other days keep their newest issue.

## Which weather a day uses
- A model's run is tried only after its inferred publication time
  (`src/pyracast/forecast_method/availability.py`). The lags come from observed arrivals, not a provider
  promise: adjust them there when arrivals shift.
- Fallbacks move from newest published run to older ones down to a fixed floor
  (`src/pyracast/method_forecasts/gate.py`).
- A run counts once radiation and air temperature cover every daylight hour; hours a model never delivers
  (`src/pyracast/hosted_weather/completeness.py`) are final gaps, not reasons to wait.
- A refused weather key stops requests for the rest of the morning and computes from stored weather; a
  provider wait is never shortened.
- Issues are immutable and pin facts, capacity, weather digests, dated facts (`facts_sha256`, per change of
  in-service panel capacity or `method_cap_mw`: a row changing only the station count adds none), canonical
  dated layout (`layout_sha256`, checked on replay when present), and outage revisions known at the meter's
  cutoff (slot, or a past-day estimate's time). Replays read those revisions, never a time filter, so later
  edits never alter past issues; an issue made before outage pinning replays with the records known at its
  cutoff.
- Every check, retry and reclaim reads the same outage revisions: claims and outage writers lock the plant row
  (`lock_incident_plant`) so no revision stamped by the slot appears after the first claim. A capacity save
  takes the same lock, as it is checked against partial outages. A writer that skips that lock breaks this.
- `forecast_method_status` shows a plant's mornings read-only (keep its input export out of the repository).
  `day_ahead_accuracy` scores each day's decision-time issue against meter and First KGÜP, read-only; it and
  fresh outage-shadow scoring and enrollment select only paid live issues matching the plant's current
  measurement basis (screens keep their pick; stored shadow decisions, retrospective generation and frozen
  plan comparisons do not move on a basis switch).
- `replay_forecast_method` replays recorded inputs—including earlier-basis issues under their recorded
  measurement policy—(other days are labelled stand-ins), compares two versions or record sets per slot, and
  fails when an issue does not reproduce; run `bash deploy/one-off.sh pyracast replay_forecast_method` in a
  one-off container that the watchdog ignores and a release waits for, never inside `api`.
