# Outages

Recording, reviewing, meter-reconciling and desk-acknowledging plant outages and export
limits. See [full-stops.md](full-stops.md) for unrecorded full-stop detection.

## Where

- `src/pyracast/incidents/operations.py`, `open_losses.py`, `partial_contradictions.py`,
  `dbp_notice.py` — immutable outage revisions, open-loss follow-ups, partial contradictions
  and platform notices.
- `src/pyracast/incidents/acknowledgements.py`, `acknowledgements_api.py` — desk receipt
  confirmations (`IncidentAcknowledgement`, `acknowledge_incident`).
- `src/pyracast/plants/standing.py` — production-presence threshold (`ProducingLine`) used by
  outage and stop rules.
- `src/pyracast/method_forecasts/open_stop_runtime.py`, `forecast_update_impact.py`,
  `outage_impact.py` — meter end/reopen moves and forecast-impact estimation.
- `web/src/features/plant/outage/outage-receipt-sheet.tsx`, `outage-share-card.ts` — desk
  receipt confirmation sheet and shareable summary card.

## How it works

1. Workspace admins record (or viewers propose) half-open periods starting no earlier than
   production start: full outage, inverter stations out, panels out (remaining MWp), grid
   limit (net-export plants only, [MARKET.md](../MARKET.md#a-temporary-export-limit)) or
   unknown effect. Every write appends an immutable `IncidentRevision`.
2. Partial outages may overlap anything; full and unknown-effect outages overlap only between
   planned and observed records. Capacity in service deducts each out station's panel share
   (capped by lowest panel total; every station out is refused;
   [FORECAST_METHOD.md](../FORECAST_METHOD.md#a-part-of-the-plant-out)).
3. `open_stop_runtime.py` moves full-outage ends from meter readings (ending on sustained
   daylight production; reopening after a stated end on sustained daylight zeros or repeated
   constant low positive readings below the standing floor above the sun-angle threshold, never
   on gaps, shared meters or [price stops](low-price-stops.md)). Meters never end partial outages;
   `partial_contradictions.py` prompts when readings exceed remaining capacity.
4. Desk receipt confirmations (`acknowledgements.py`) track each active outage revision as
   `pending`, `acknowledged` or `stale` (any newer revision invalidates prior confirmation).
5. Outage changes trigger forecast [replay](forecast-issuance.md) and return
   `forecast_update` / `change_follow_up` ([forecast-email.md](forecast-email.md)).

## Must hold

- **Planned vs observed:** a full outage stated before its end is `planned` and drops from a
  passed hour's forecast when the plant averaged above the producing threshold in
  `src/pyracast/plants/standing.py` (scored without it), except a stop that the system entered.
  `dbp_notice.py` ignores this flag
  ("Planlı" means entered before start). `stated_as_estimate` distinguishes running estimates
  from advance plans.
- **Desk receipt acknowledgement:** `POST .../outages/<id>/acknowledge/` uses
  `Access.PERSONAL` (any workspace member confirms for themself; never admitted during a
  [support visit](support-visit.md)). First confirmation wins idempotently per
  `(incident, revision)` (an existing acknowledgement returns before the closed-outage check)
  and pins `estimated_impact_mwh` computed outside the lock and rechecked against
  revision-pinned `ImpactInputs` under lock (one retry on concurrent change; stores `null` if
  inputs still changed on retry). New confirmations refuse stale `expected_revision` (409) and
  cancelled or ended outages (`INCIDENT_CLOSED`).
- **A passed end:** stations or panels are asked about until a person answers, cancels or records
  the loss again; by email when the end comes and every seventh day after. Other records: that day
  and the next. "Still out" reopens only the stations asked about.
- **Open-loss answers and partial returns:** reporting `stations_back` atomically splits an
  ended record for returned stations and leaves the rest open. Answering "Still so" appends
  an `OpenLossAnswer` resting prompts without changing forecasts; any `loss_state_key` change
  ends the rest. Later human input outweighs earlier meter readings.
- **Large-update confirmation:** writes or proposals affecting more than the threshold of
  eligible live forecast days in `forecast_update_impact.py` require atomic confirmation
  (`409 outage_update_confirmation_required`, repeated with `confirm_large_update=true`).
