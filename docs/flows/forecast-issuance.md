# Issuing the forecast

Each morning `src/pyracast/method_forecasts/` issues [forecasts](../FORECAST_METHOD.md#weather-to-power-chain)
per plant for today and the following two days.

## When a morning runs
- Approved plants need a supported time zone, current-site facts and a layout passing
  `pyracast.plants.layout.layout_refusal` (fixed arrays with declared azimuth or single-axis arrays,
  compatible equipment and valid meter cap; unknown equipment is assumed absent). A day is judged and
  computed with the capacity rows begun by then (`forecast_rows`, `capacity_until`): a planned row stops
  only its own days.
- `src/pyracast/method_forecasts/readiness.py` explains a missing or doubtful forecast on the page, in the email,
  the console and delivery health: before the first live paid issue at the current location and meter
  point, and for each day whose newest check found production above the declared power or too few counted
  days. A warned [level](../FORECAST_METHOD.md#versions) still issues.
- Outside live priority, `reconcile` picks the first [eligible altitude](hosted-weather.md) and starts
  history 365 days before approval or, if later, plant creation, bounded by production and
  capacity dates. Moves carry the bounded start and need fresh altitude evidence; administrators can
  correct both.
- Fewer than seven counted days add no requests, write refusals at window end and keep catch-ups.
  Reads show a refusal's counts only when it matches current configuration, capacity and facts.
- `src/pyracast/method_forecasts/issue.py` picks each day's version
  [in one order](../FORECAST_METHOD.md#versions). The next version stands in where one fails
  (`method_version_failed`) or withholds a day (`method_version_withheld`). A level at the limit is stored as `facts_incomplete`,
  by a catch-up only for a capacity not yet refused.
  One customer-visible row per plant, slot and day (`methodissue_slot_day_uniq`).
- `LAYOUT_REFUSALS` stops calculation without retry or [failure alarm](delivery-health-check.md).
- One morning job per day follows `src/pyracast/update_clock.py`
  ([mailed plants first](background-processing.md), window before catch-up; moves end
  it, issues stay; missed checks collapse until local midnight). The window's last look, at 08:50 local,
  issues with the weather there is, ahead of the [email](forecast-email.md#the-daily-email); catch-up
  runs half-hourly from 09:25 to 11:55 with the capacity recorded by then, or the morning's once an outage
  was edited since; a later correction waits for the next morning.
- All looks of a morning share one `reference_at`. A refresh gets its own reference when
  scheduled. Each minute `newer_for_day` compares the shown runs and eligible production with
  the inputs now available for each morning forecast from today through the day after tomorrow.
  The page shows the latest arrival among the target runs used and the last usable production day.
  Outage and capacity corrections retain the weather of the forecast they revise.
- Arrivals gather for 90 seconds of quiet, at most three minutes from the first. The pre-bid
  round skips gathering if waiting would miss the last safe start. Refreshes stay clear of
  08:30–09:20 and 12:10–12:25 local and expire at midnight. Outage updates come first, then
  the pre-bid round until 15:10, then other refreshes. Within the pre-bid round, plants that
  file plans go first until the sale deadline.
- The plant lock protects both opening a single job and checking each result against the current
  forecast at publication. A refresh must advance weather or change usable production. A missing
  source alone neither triggers nor blocks a refresh. An older run from a shared source blocks a
  refresh unless the run it replaces was withdrawn. A previous morning never blocks a new one.
  A retry yields to a forecast from the same morning or later when every shared run is older
  in the retry. A newer shared run can justify publication even when a correction is withheld.
  Only runs used in the result are pinned.
  Meter withdrawals change the same hours in the scan and calculation, starting when both site
  history and capacity are available. Today can use yesterday's pre-bid
  WeatherNext run. A terminal job keeps each failed or refused input digest in `check_retry.outcomes`,
  including the plant's outage and capacity revisions. A refusal or exhausted retry applies only
  to those inputs.
- `of_the_morning` (`src/pyracast/plants/present_version.py`) scores each day, clears the
  missing-tomorrow alarm and sets correction weather (`morning_reference`); pages, downloads,
  copies and updated emails take the newest round.
- Every customer reader calls `MethodIssue.objects.customer_visible()`, and a PostgreSQL trigger on
  `notifications_notificationdelivery` refuses email links to stored `origin='shadow'` issues.
- Each admitted point collects all three days via `MorningOpportunity` (spending once; reclaim seals
  held weather). Private jobs share its weather and cutoff and reuse saved attempts.
- Attempts count per phase: a spent window hands over to catch-up. Late opportunities stamp
  weather-in-hand time; claims past the grid write only days whose cutoff lies ahead.

## Which weather a day uses
- Model runs are tried only after inferred publication (`src/pyracast/forecast_method/availability.py`),
  falling back to a fixed floor (`src/pyracast/method_forecasts/gate.py`).
- Checks exclude withdrawn [weather](hosted-weather.md) through publication, pin one snapshot across
  horizons, and keep original cutoffs on replay. Repairs use request-point daylight; plan comparisons
  and calculation use site daylight. Permanent model gaps
  (`src/pyracast/hosted_weather/completeness.py`) never trigger waits.
- Buyers share leases and rate limits; [account refusals](hosted-weather.md#point-feeds) stop history
  work, not morning fallbacks.
- Live issues (`origin='live'`) stay immutable for mail and as-issued readers; later outage or
  capacity changes append `MethodIssueVersion` rows (or `MethodIssueRefusal` rows on permanent refusal) from
  each live call's recorded weather and pre-exclusion meter inputs without provider calls, bounding
  same-day replay meters before local midnight. [Past-day estimates](retrospective-values.md)
  (`origin='retrospective'`) replace atomically when plant records change. Both pin facts, capacity,
  weather, layout, meter withdrawals and outage revisions known at cutoff.
  Claims and outage/capacity writers share `lock_incident_plant`.
- The dispatcher rotates through marked plants in bounded pages, newest calls first, and resumes only
  against unchanged evidence. The mark survives interruptions and suspension; the last verified page
  clears it. Approval, configuration activation and restoration wake existing history
  (`src/pyracast/method_forecasts/forecast_update_reconcile.py`).
- Replay assesses each call over its own evidence window outside write locks, computes days issued at
  different checks apart, and checks target, eligibility and withdrawals before writing. A moved target
  costs no attempt; a timeout on the final one excludes only that target.
- Issuance writes `"60"` and coherent `"15"` payloads and outage scenarios. `"15"` is left out when
  building it fails (`method_quarter_payload_failed`).
- `forecast_method_status` inspects slots read-only.
- `bash deploy/one-off.sh pyracast replay_forecast_method` replays recorded inputs (other days are
  stand-ins), compares versions or record sets by the hour, and fails on drift.
