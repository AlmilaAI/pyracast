# Issuing the forecast

Each morning `src/pyracast/method_forecasts/` issues [forecasts](../FORECAST_METHOD.md#weather-to-power-chain)
per plant for today and the following two days.

## When a morning runs
- Approved plants need a supported time zone, current-site facts and a layout passing
  `pyracast.plants.layout.layout_refusal` (fixed arrays with declared azimuth or single-axis arrays,
  compatible equipment and valid meter cap; unknown equipment is assumed absent). A day is judged and
  computed with the capacity rows begun by then (`forecast_rows`, `capacity_until`): a planned row stops
  only its own days.
- `src/pyracast/method_forecasts/readiness.py` explains a missing forecast on the page, in the email,
  the console and delivery health: before the first live paid issue at the current location and meter
  point, and for each day whose newest check found production above the declared power or too few counted
  days. Missing production follows `meter_evidence` in `weather_history_eligibility.py`.
- Outside live priority, `reconcile` picks the first [eligible altitude](hosted-weather.md) and starts
  history 365 days before approval or, if later, plant creation, bounded by production and
  capacity dates. Moves carry the bounded start and need fresh altitude evidence; administrators can
  correct both.
- Fewer than seven counted days add no requests, write refusals at window end and keep catch-ups.
  Reads show a refusal's counts only when it matches current configuration, capacity and facts.
- `src/pyracast/method_forecasts/issue.py` picks each target day's version
  [by its record](../FORECAST_METHOD.md#by-the-record). `open-blend-v4` stands in where one fails
  (`method_version_failed`) or withholds a long record's day (`method_version_withheld`), and for a
  short record's past days. A short record's level above the declared power is stored as `facts_incomplete`.
  One customer-visible and one shadow row per plant, slot and day (`methodissue_slot_day_uniq`).
- `LAYOUT_REFUSALS` stops calculation without retry or [failure alarm](delivery-health-check.md).
- One morning job per day follows `src/pyracast/update_clock.py`
  ([mailed plants first](background-processing.md), window before catch-up; moves end
  it, issues stay; missed checks collapse until local midnight). The window's last look, at 08:50 local,
  issues with the weather there is, ahead of the [email](forecast-email.md#the-daily-email); catch-up
  looks for late runs half-hourly from 09:25.
- `SHADOW_SCHEDULES` in `src/pyracast/update_clock.py` opens one zero-purchase `phase='shadow'` job at
  `10:15 UTC` reading held `00 UTC` runs; without a newer run or same-day baseline it ends `no_new_run`
  (`no_baseline`).
- Every customer reader calls `MethodIssue.objects.customer_visible()`, and a PostgreSQL trigger on
  `notifications_notificationdelivery` forbids linking `origin='shadow'` issues to email.
- Each admitted point collects all three days via `MorningOpportunity` (spending once; reclaim seals
  held weather). Private jobs share its weather and cutoff and reuse saved attempts.
- Attempts count per phase: a spent window hands over to catch-up. A refused key ends the job;
  cleared before the first catch-up check, it reopens there. Late opportunities stamp weather-in-hand
  time; claims past the grid write only days whose cutoff lies ahead.

## Which weather a day uses
- Model runs are tried only after inferred publication (`src/pyracast/forecast_method/availability.py`),
  falling back to a fixed floor (`src/pyracast/method_forecasts/gate.py`).
- Checks exclude withdrawn [weather](hosted-weather.md) through publication, pin one snapshot across
  horizons, and keep original cutoffs on replay. Repairs use request-point daylight; plan comparisons
  and calculation use site daylight. Permanent model gaps
  (`src/pyracast/hosted_weather/completeness.py`) never trigger waits.
- Buyers share leases and rate limits; [account refusals](hosted-weather.md#point-feeds) stop history
  work, not morning fallbacks.
- Live issues (`origin='live'`) stay immutable for mail and as-issued evaluation readers; later outage or
  capacity changes append `MethodIssueVersion` rows (or `MethodIssueRefusal` rows on permanent refusal) from
  each live call's recorded weather and pre-exclusion meter inputs without provider calls, bounding
  same-day replay meters before local midnight. [Past-day estimates](retrospective-values.md)
  (`origin='retrospective'`) replace atomically when plant records change. Both pin facts, capacity,
  weather digests, dated facts (`facts_sha256`), canonical layout (`layout_sha256`), meter withdrawals
  and outage revisions known at cutoff.
  Claims and outage/capacity writers share `lock_incident_plant`.
- The dispatcher rotates through marked plants in bounded pages, newest calls first, and resumes only
  against unchanged evidence. The mark survives interruptions and suspension; the last verified page
  clears it. Approval, configuration activation and restoration wake existing history
  (`src/pyracast/method_forecasts/forecast_update_reconcile.py`).
- Replay assesses each call over its own evidence window outside write locks, computes days issued at
  different checks apart, and checks target, eligibility and withdrawals before writing. A moved target
  costs no attempt; a timeout on the final one excludes only that target.
- Issuance writes `"60"` and coherent `"15"` payloads and outage scenarios. `"15"` is left out when
  building it fails (`method_quarter_payload_failed`, `archive_quarter_payload_failed`) and on archive
  rows with a refused layout.
- `forecast_method_status` inspects morning and shadow slots read-only (`--export-inputs --origin shadow`
  replays shadow slots; keep exports out of the repo). `intraday_accuracy` scores morning and shadow
  issues on common post-lead daylight hours, with excess energy under `--tolerance-percent`.
  `day_ahead_accuracy` selects paid live issues on the current basis; other readers keep the recorded one.
  Both leave [false zeros](full-stops.md) and curtailed hours out with outages, and count them.
- `replay_forecast_method` replays recorded inputs (other days are stand-ins), compares versions or
  record sets per day and hour, and fails on drift. Run
  `bash deploy/one-off.sh pyracast replay_forecast_method` outside `api`.
