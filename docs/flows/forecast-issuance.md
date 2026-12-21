# Issuing the forecast

Each morning `src/pyracast/method_forecasts/` issues [forecasts](../FORECAST_METHOD.md#weather-to-power-chain)
per plant for today and the following two days.

## When a morning runs
- Approved plants need a supported time zone, current-site facts and a layout passing
  `pyracast.plants.layout.layout_refusal` (fixed arrays with declared azimuth or single-axis arrays,
  compatible equipment and valid meter cap; unknown equipment is assumed absent).
- Before the first live paid issue, `src/pyracast/method_forecasts/readiness.py` explains delays to
  customers, the console and delivery health. Missing production follows `meter_evidence` in
  `weather_history_eligibility.py`; evidence can precede usable hours.
- Outside live priority, `reconcile` picks the first [eligible altitude](hosted-weather.md) and starts
  history 365 days before approval or plant creation (whichever is later), bounded by production and
  capacity dates. Moves carry the bounded start and need fresh altitude evidence; administrators can
  correct both.
- Short paired daylight history adds no requests, writes refusals at window end and keeps catch-ups.
  Refusals record `diagnostics["history_coverage"]` or `diagnostics["history_progress"]`; reads show
  local check date and counts only when matching current configuration, capacity and facts.
- `pyracast.forecast_method.method.choose_version` picks `open-blend-v4`. `methodissue_slot_day_uniq`
  bounds customer-visible (`live`/`retrospective`) rows per plant, slot and day;
  `methodissue_shadow_slot_day_uniq` separately bounds `origin='shadow'` rows.
- `LAYOUT_REFUSALS` stops calculation without retry or alarm; refused and warming plants appear under
  [plants_not_forecast_yet](delivery-health-check.md).
- One morning job per day follows `src/pyracast/update_clock.py` (window before catch-up; moves end
  the job and keep issues; missed checks collapse until local midnight).
- From `2026-12-20`, `SHADOW_SCHEDULES` in `src/pyracast/update_clock.py` opens one zero-purchase
  `phase='shadow'` job at `10:15 UTC` reading held `00 UTC` runs with zero provider HTTP calls; without
  a newer run or same-day baseline it ends `no_new_run` (`no_baseline`). Same-day unpublished shadow
  issues (`origin='shadow'`, `phase='shadow'`) are distinct from outage-detection shadow scoring
  (`outage_shadow` / `OutageShadowSample`).
- Every customer reader calls `MethodIssue.objects.customer_visible()`, and a PostgreSQL trigger on
  `notifications_notificationdelivery` forbids linking `origin='shadow'` issues to email.
- Each admitted point collects all three days via `MorningOpportunity` (spending once; reclaim seals
  held weather). Private jobs share committed IDs and cutoff, reuse saved attempts across retries,
  and leave the next check open on budget exhaustion.
- Attempts count per phase: a spent window hands over to catch-up unless the key was refused;
  otherwise the job ends. Late opportunities stamp weather-in-hand time; claims past the grid write
  only days whose cutoff lies ahead.

## Which weather a day uses
- Model runs are tried only after inferred publication (`src/pyracast/forecast_method/availability.py`),
  falling back to a fixed floor (`src/pyracast/method_forecasts/gate.py`).
- Checks exclude withdrawn [weather](hosted-weather.md) through publication, pin one snapshot across
  horizons, and keep original cutoffs on replay. Plan comparisons check site-zone daylight; repairs
  use request-point daylight and calculation uses site daylight. Permanent model gaps
  (`src/pyracast/hosted_weather/completeness.py`) never trigger waits.
- Buyers share leases and rate limits, persist account refusals until resolved in Settings, and
  compute from held weather; refused requests stop history work while mornings still try fallbacks.
- Live issues (`origin='live'`) stay immutable for mail and as-issued evaluation readers; later outage or
  capacity changes append `MethodIssueVersion` rows (or `MethodIssueRefusal` rows on permanent refusal) from
  each live call's recorded weather and pre-exclusion meter inputs without calling weather providers, while
  bounding same-day replay meters strictly before local midnight. [Past-day estimates](retrospective-values.md)
  (`origin='retrospective'`) replace atomically when plant records change. Both pin facts, capacity,
  weather digests, dated facts (`facts_sha256`), canonical layout (`layout_sha256`), meter withdrawals
  and outage revisions known at cutoff. Unpublished winners hidden by exclusions are pinned separately.
  Replay preserves withdrawal-list presence and restores stopped hours only with verified coverage.
  Claims and outage/capacity writers share `lock_incident_plant`.
- The dispatcher rotates through marked plants in bounded pages, newest calls first. Each visit resumes
  only against unchanged evidence. The mark survives interruptions, damaged current inputs and suspension.
  Approval, configuration activation and restoration wake existing history. The last verified page clears
  the mark after cleanup. See `src/pyracast/method_forecasts/forecast_update_reconcile.py`.
- Replay assesses each call over its own evidence window outside write locks. Completion checks revision,
  issue, version and refusal identities, eligibility, the leased target and weather withdrawals before
  writing. A moved target costs no attempt. A timeout on the final attempt excludes only that target's
  siblings until the target changes. A permanent refusal remains attached to the recorded evidence.
- Issuance writes `"60"` and coherent `"15"` payloads and outage scenarios (with `"15"` omitted on
  legacy archive rows refused by `pyracast.plants.layout.layout_refusal`, and omitted with `"60"`
  unchanged when building it fails, logged as `method_quarter_payload_failed` for issues or
  `archive_quarter_payload_failed` for archive); no flat-split `"30"` payload is stored.
- `forecast_method_status` inspects morning and shadow slots read-only (`--export-inputs --origin shadow`
  replays shadow slots; keep exports out of the repo). `intraday_accuracy` scores paired morning and
  shadow issues on common post-lead daylight hours read-only, adding excess energy only when
  `--tolerance-percent` is passed. `day_ahead_accuracy`, fresh outage-shadow scoring and enrollment
  select paid live issues on the current basis (screens, stored shadow decisions, retrospective runs
  and frozen comparisons keep their recorded basis).
- `replay_forecast_method` replays recorded inputs (other days are stand-ins), compares versions or
  record sets, and fails on drift. Run `bash deploy/one-off.sh pyracast replay_forecast_method` outside
  `api`.
