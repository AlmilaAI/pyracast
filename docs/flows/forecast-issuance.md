# Issuing the forecast

[Forecasts](../FORECAST_METHOD.md#weather-to-power-chain) cover today and the next two days.

## When a morning runs
- Approved plants need a supported zone, current facts and an eligible layout. Each day uses
  capacity in service. Planned changes block only affected days. Layout refusals end without
  retry or [alarm](delivery-health-check.md).
- Outside live priority, reconciliation selects the first [eligible altitude](hosted-weather.md).
  History starts 365 days before approval or later creation, bounded by production and capacity.
  Moves keep that bound and need fresh altitude evidence. Administrators can correct both.
- `readiness.py` explains gaps, short records and production above declared power. Warnings
  allow issuance. Fewer than seven counted days add no requests. Window-end refusals allow
  catch-up and require matching configuration, capacity and facts.
- After failure or withholding, `issue.py` tries [versions in order](../FORECAST_METHOD.md#versions).
  The level limit gives `facts_incomplete`, during catch-up only for newly refused capacity.
  Only one customer issue stands per plant, slot and day.
- One job follows [customer priority](background-processing.md) and `update_clock.py`.
  At 08:50 it uses available weather before the [email](forecast-email.md#the-daily-email).
  Half-hourly catch-ups from 09:25 through 11:55 use current capacity unless outage edits
  require morning capacity. Missed checks collapse. Moves end jobs but keep issues.
- Morning checks share one reference. Each minute `newer_for_day` compares runs and production
  with stored inputs. Manual entries and withdrawals count at any age, market readings for
  seven days. Older ones join the next weather run or morning. The page reports last arrival
  and production day. Each refresh gets its own reference.
- Gather arrivals for 90 seconds of quiet, at most three minutes. Skip gathering at the last safe
  pre-bid start. Refreshes pause 08:30–09:20 and 12:10–12:25 and expire at midnight. Outages go
  first, then pre-bid until 15:10, then ordinary refreshes. Plan filers lead pre-bid until sale closes.
- Under the plant lock, open one refresh and recheck before publishing. Weather must advance, a
  withdrawn run issued again included, or usable production change. Older shared runs block
  refreshes unless withdrawn. A retry of a morning yields to a result from this morning or later if
  every shared run regresses.
- A refresh without the learnt correction, or without a source of the plant's latest version, is
  not shown; a withdrawn run excuses its own source only. Changed production, a new outage or
  another capacity is always shown. Mornings are never held back.
- Today may use yesterday's 18 UTC or pre-bid WeatherNext. Terminal jobs remember refused and
  exhausted inputs including outage and capacity revisions in `check_retry.outcomes`.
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
- Live issues (`origin='live'`) stay immutable. Outage or capacity edits append `MethodIssueVersion`
  or permanent `MethodIssueRefusal` from recorded weather and pre-exclusion readings without provider
  calls. Same-day replay stops meters at local midnight. [Past-day estimates](retrospective-values.md)
  (`origin='retrospective'`) replace atomically. Both pin facts, capacity, weather, layout, meter
  withdrawals and outage revisions at cutoff. Claims and edits share `lock_incident_plant`.
- `forecast_update_reconcile.py` rotates bounded pages of marked plants, newest calls first.
  Marks survive interruptions and suspension until final verification. Resume requires unchanged
  evidence. Approval, configuration activation and restoration wake history.
- Replay assesses each call's evidence outside write locks, separates checks and verifies target,
  eligibility and withdrawals before writing. Moved targets cost no attempt. Final timeouts
  exclude only that target.
- Issuance writes hourly and coherent quarter-hour payloads and outage scenarios. Quarter failures
  omit `"15"` and log `method_quarter_payload_failed`.
- `forecast_method_status` inspects slots. `bash deploy/one-off.sh pyracast replay_forecast_method`
  compares versions or records hourly with recorded inputs and stand-in days, failing on drift.

## Kept past
`PYRACAST_KEPT_PAST` defaults to `shadow` (compare, always issue full). `off` bypasses it.
`on` requires a judged build, matching plant, day, members, selection and input fingerprint,
checked again at publication. Misses and withholding run full. Morning, refresh and outage
calculations keep their work. Power, weather and reading age come from each call.

Read the first checks and all timings on the [server](../DEPLOYMENT.md), replacing the date.

```sh
compose logs --no-color dispatcher background worker |
  compose exec -T worker python -m pyracast.method_forecasts.past_morning 2026-12-24
```

`prepare_s` accumulates by plant. `full_group_s` covers sibling days together.
