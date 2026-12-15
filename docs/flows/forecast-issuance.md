# Issuing the forecast

Each morning `src/pyracast/method_forecasts/` issues [forecasts](../FORECAST_METHOD.md#weather-to-power-chain)
per plant for today and the following two days.

## When a morning runs
- Approved plants need a supported time zone and current-cell facts. Every dated layout must pass
  `pyracast.plants.layout.layout_refusal` with computable fixed arrays with declared azimuth or single-axis
  arrays, compatible equipment and a valid meter cap. Unknown equipment is assumed absent.
- Before the first live paid issue, `src/pyracast/method_forecasts/readiness.py` explains delays to
  customers, the console and delivery health. Missing production follows the planner's `meter_evidence`
  in `weather_history_eligibility.py`. Evidence can precede usable hours.
- Outside live priority, `reconcile` takes the first [eligible altitude](hosted-weather.md) and starts history
  365 days before local approval or plant creation, whichever came later, bounded by production and first
  capacity dates. Moves carry history. Returning reuses the cell's revision. Platform administrators can
  correct both values.
- If daylight meter hours paired with held weather cannot qualify any target, the guard skips requests,
  records the check, writes refusals at window end and keeps scheduled catch-ups.
- Short-history refusals store preliminary `diagnostics["history_coverage"]` or measured per-member
  `diagnostics["history_progress"]`. Reads show the local check date and paired counts only if the latest
  live check here matches configuration, capacity and facts.
- `pyracast.forecast_method.method.choose_version` selects `open-blend-v4` for computable layouts.
  `methodissue_slot_day_uniq` allows one row per plant, slot and target day.
- A `LAYOUT_REFUSALS` status stops calculation without retry, same-day requeue or alarms. Refused and
  warming plants appear under [plants_not_forecast_yet](delivery-health-check.md).
- One job per morning follows a UTC reference (`src/pyracast/update_clock.py`). Window checks precede
  catch-ups for missing days. Moving ends the job and preserves issues. After downtime, missed checks
  collapse into one due check until local midnight.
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
  (`src/pyracast/forecast_method/availability.py`). Adjust inferred lags there when arrivals shift.
- Fallbacks move from newest published run to older ones down to a fixed floor
  (`src/pyracast/method_forecasts/gate.py`).
- Morning checks, facts and replay use [held weather](hosted-weather.md) available by the cutoff.
  Checks pin the same snapshot for all horizons. Plan comparisons verify daylight in the recorded
  site's time zone and refuse unsupported zones. Repairs use request-point daylight and computation
  uses site daylight. Hours a model never delivers
  (`src/pyracast/hosted_weather/completeness.py`) are final gaps, not reasons to wait.
- Buyers join without locks or charges, share refusals and rate limits by mode and slot, and recheck leases before sending and publishing.
- A refused weather key stops requests for the rest of the morning and computes from stored weather; a
  provider wait is never shortened.
- Live forecasts (`origin='live'`) are immutable. [Past-day estimates](retrospective-values.md)
  (`origin='retrospective'`) can be replaced atomically when plant records change.
- Both pin facts, capacity, weather digests, dated facts (`facts_sha256` changes with in-service panel
  capacity or `method_cap_mw`), canonical dated layout
  (`layout_sha256`, checked on replay when present) and outage revisions known at the meter cutoff
  (live slot or estimate request time). A station count change alone adds no dated fact. Replays read
  pinned outage revisions or, for older issues without pins, the records known at the cutoff.
  Issues using meter editions pin withdrawals too, including an empty set. Later notices cannot change
  replay. The input export includes meter lineage and weather availability.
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
  one-off container outside `api`.
