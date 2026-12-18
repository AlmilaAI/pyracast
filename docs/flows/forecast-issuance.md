# Issuing the forecast

Each morning `src/pyracast/method_forecasts/` issues [forecasts](../FORECAST_METHOD.md#weather-to-power-chain)
per plant for today and the following two days.

## When a morning runs
- Approved plants need a supported time zone and current-site facts. Every dated layout must pass
  `pyracast.plants.layout.layout_refusal` with computable fixed arrays with declared azimuth or single-axis
  arrays, compatible equipment and a valid meter cap. Unknown equipment is assumed absent.
- Before the first live paid issue, `src/pyracast/method_forecasts/readiness.py` explains delays to
  customers, the console and delivery health. Missing production follows `meter_evidence`
  in `weather_history_eligibility.py`. Evidence can precede usable hours.
- Outside live priority, `reconcile` takes the first [eligible altitude](hosted-weather.md) and starts history
  365 days before local approval or plant creation, whichever came later, bounded by production and first
  capacity dates. Every move, including a return, carries the bounded history start and requires
  fresh altitude evidence. Administrators can correct both.
- Insufficient paired daylight history adds no requests. The guard records the check, writes refusals
  at window end and keeps scheduled catch-ups.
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
- Each admitted point collects all three days even without plants. A `MorningOpportunity` spends once.
  Reclaim seals held weather. Private jobs share its committed IDs and cutoff, including for history
  checks. A saved attempt retains its view through retries. If a private job exhausts its request
  budget across a boundary, it leaves the next check available to another delivery.
- Attempts count per phase: a spent window hands over to catch-up if the key was not refused and a catch-up
  check is unstarted; otherwise the job ends, as when catch-up is spent.
- An opportunity started at or after its label deadline stamps the time weather was in hand; retries reuse a saved
  attempt's snapshot and label. A private claim after the grid writes only days whose cutoff is still ahead;
  other days keep their newest issue.

## Which weather a day uses
- A model's run is tried only after its inferred publication time
  (`src/pyracast/forecast_method/availability.py`). Adjust inferred lags there when arrivals shift.
- Fallbacks move from newest published run to older ones down to a fixed floor
  (`src/pyracast/method_forecasts/gate.py`).
- Checks exclude withdrawn [weather](hosted-weather.md) through publication. Replay keeps the original cutoff.
  Checks pin the same snapshot for all horizons. Plan comparisons verify daylight in the recorded
  site's time zone and refuse unsupported zones. Repairs use request-point daylight and computation
  uses site daylight. Hours a model never delivers
  (`src/pyracast/hosted_weather/completeness.py`) are final gaps, not reasons to wait.
- Buyers join free and recheck leases before sending and publishing. Account refusals persist across
  mornings until resolved in Settings. Buyers respect shared rate limits and compute from held weather.
- A refused request stops matching history work. Morning checks can still try a fallback run and
  check again on schedule.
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
