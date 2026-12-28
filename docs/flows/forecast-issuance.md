# Issuing the forecast

Morning [forecasts](../FORECAST_METHOD.md#weather-to-power-chain) cover today and two days ahead.

## When a morning runs
- Approved plants need a supported time zone, current facts and an eligible layout
  (`layout_refusal`). Each day uses capacity already in service. Planned changes block only
  the affected days. Layout refusals end without retry or [alarm](delivery-health-check.md).
- Outside live priority, reconciliation selects the first [eligible altitude](hosted-weather.md).
  History starts 365 days before approval or later creation, bounded by production and capacity.
  Moves keep that bound and need fresh altitude evidence. Administrators can correct both.
- `readiness.py` explains missing forecasts, short records and production above declared power.
  Warnings allow issuance. Fewer than seven counted days add no requests. Refusals at window
  end allow catch-up and appear only against matching configuration, capacity and facts.
- `issue.py` tries [versions in order](../FORECAST_METHOD.md#versions) after failure or withholding.
  A level at the limit gives `facts_incomplete`, during catch-up only for newly refused capacity.
  Only one customer issue per plant, slot and day can stand.
- One job follows [customer priority](background-processing.md) and `update_clock.py`.
  The 08:50 check uses available weather before [email](forecast-email.md#the-daily-email).
  Half-hourly catch-ups from 09:25 through 11:55 use current capacity unless an outage edit
  requires morning capacity. Missed checks collapse. Moves end the job and keep its issues.
- Morning checks share one reference. Each minute `newer_for_day` compares shown runs and
  usable production against stored inputs. What a person enters or withdraws counts at any age,
  a market reading for seven days; an older one joins the next weather run or morning. The page
  reports the latest used arrival and last production day. Each refresh gets its own reference.
- Gather for 90 quiet seconds, three minutes maximum. Skip gathering at the last safe pre-bid start.
  Protect 08:30–09:20 and 12:10–12:25 plus a lease beforehand. Outages lead, then bids until
  15:10 (plan filers first until sale closes). Publish days independently.
- From midnight only today renews, nearest open [gate](../MARKET.md#clock) first, without email,
  including 18 UTC IFS, AIFS and GFS arrivals; by day 00 UTC IFS and AIFS renew today, and tomorrow
  only with nothing lost. Keep evening training days and weather gates. The last daylight plan
  deadline stops weather renewals; meter corrections still pass.
- Recheck under the plant lock before publishing. New weather or changed production triggers
  renewal. A replacement for a withdrawn run counts even at the same start time.
- A renewal with older weather or a missing source or correction waits unless production,
  capacity or outages changed. A withdrawal excuses only its source. A morning retry yields
  to a newer issue if every shared run regresses.
- Publish tomorrow before today. Terminal jobs remember refused and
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
- Live issues (`origin='live'`) stay immutable for mail and as-issued readers; later outage or
  capacity changes append `MethodIssueVersion` rows (or `MethodIssueRefusal` rows on permanent refusal) from
  each live call's recorded weather and pre-exclusion meter inputs without provider calls, bounding
  same-day replay meters before local midnight. [Past-day estimates](retrospective-values.md)
  (`origin='retrospective'`) replace atomically when plant records change. Both pin facts, capacity,
  weather, layout, meter withdrawals and outage revisions known at cutoff.
  Claims and outage/capacity writers share `lock_incident_plant`.
- A person's outage, stop-refusal or capacity commit (or a morning issue behind one) assesses today
  and tomorrow immediately and dispatches forward; older days wait for the dispatcher round (the
  safety net for broker faults, locks and retries).
- The dispatcher rotates marked plants in bounded pages, newest first, resuming on unchanged
  evidence until the last verified page clears the mark. Approval, configuration activation and
  restoration wake existing history (`src/pyracast/method_forecasts/forecast_update_reconcile.py`).
- Replay assesses each call over its evidence window outside write locks, computes days from
  different checks apart, and rechecks target, eligibility and withdrawals before writing. Moved
  targets cost no attempt; final timeouts exclude only that target.
- Issuance writes `"60"` and coherent `"15"` payloads and outage scenarios. `"15"` is left out when
  building it fails (`method_quarter_payload_failed`).
- `forecast_method_status` inspects slots read-only.
- `bash deploy/one-off.sh pyracast replay_forecast_method` replays recorded inputs (other days are
  stand-ins), compares versions or record sets by the hour, and fails on drift.
