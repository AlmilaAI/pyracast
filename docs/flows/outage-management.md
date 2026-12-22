# Outages

Recorded outages and detected candidate review (`src/pyracast/incidents/`); detection itself is in
[outage-detection.md](outage-detection.md).

- Every outage states one effect: full outage, inverter stations out (within the station count), less panel
  capacity in service (stored in MWp; shown and entered in `dc_power`), or effect unknown. Periods are
  half-open; open outages have no end. Full and unknown-effect outages cannot overlap each other, except a
  plan and a recorded one; partial ones cover whole plant days and may overlap anything.
- A full outage stated before its end is a plan (`planned`): whole plant hours, up to 14 days ahead, one or
  several intervals, named by its reason. Forecasts and mails count it at once, also beside an open outage.
  Once an hour passes, the plan leaves it when the plant produced, on average above 2 % of that day's AC
  capacity (`standing.py`); such an hour is scored against the forecast without the plan. Readings never move
  its stated end, and ended early or approved late it stays a plan. Without its end it becomes an open outage.
- Daily capacity in service scales the row's panels by distinct stations out, capped by the lowest panel
  total; every station out is refused. Capacity edits keep station records within one count and panel totals
  under the row's panels. Training per effect: [FORECAST_METHOD.md](../FORECAST_METHOD.md#conventions); the
  second figure: [forecast-and-comparison.md](forecast-and-comparison.md).
- An open full outage is compared with the readings right after either changes (`open_stop_runtime.py`);
  It ends at the first of two consecutive daylight hours that produced.
  Production that only ran on from the recorded start until the outage was recorded, corrected or invalid
  values, and meters that also carry a battery or another source end nothing. After a person reopens it, only
  later hours count; an end a person was entering meanwhile outweighs it. A measured standstill (two such
  hours at zero or one constant value below 0.5 % of AC capacity) rests the question below.
- Every write adds an immutable revision; past reads see the revision known then.
- Forecast (today onward) asks open-loss questions in their own section; Outages asks inside the card,
  question cards first. A full outage asks `Has production resumed?` and takes a day and hour. While resting, Forecast hides the question and the card keeps the return action (a partial loss from
  the day after start, plant time). An open return form stays mounted while its revision stays eligible.
- For administrators (or editing support visits), “Still so”, “Still stopped” and “Not yet” append an
  `OpenLossAnswer` (`POST .../still-open/`) without a revision or forecast change. The question rests seven plant
  days (or until an earlier expected return day), returning at plant midnight. The hold follows loss state
  (`effect`, `starts_at`, `ends_at`, `cancelled_at`, `stations_out`, `available_dc_mw`): metadata or
  expected-day edits, unchanged proposals, restores within seven days and configuration switches keep it;
  loss-state edits, returns, cancellations or reopens end it without reviving earlier answers. Read-only
  support visits get one refusal (`403 support_read_only`) at the support-strip editing switch.
- An open partial outage (or its create/edit proposal) may carry an optional expected return day after its
  start day; closed, full and unknown-effect records hold none, and return or cancellation clears it.
  Forecasts ignore it and it closes nothing. On that day both screens ask if it is back, prefill the return
  form and offer administrators “Not yet”, which consumes the day (stale edits or proposals carrying it fail).
- Viewers only propose a return; it replaces the question with a receipt and approval link (visible while
  resting). Pending open edits or cancellations block new proposals and show their approval link. Failed
  administrator checks stay beside the question for retry.
- Partial returns default to plant today unless the expected-return question prefills its day; a partial loss
  starting today first ends tomorrow.
- Outage and capacity changes mark affected approved plants for [replay](forecast-issuance.md). Admin writes
  and approvals return `forecast_update`. Writes or proposals affecting over 31 eligible live forecast days
  require atomic confirmation (`409 outage_update_confirmation_required`, retried with
  `confirm_large_update=true` on the same idempotency key); pending proposals show `forecast_update_impact`.
- Detection only proposes candidates; cards show Start (and End once not ongoing) in plant time without
  timezone suffix and the whole-percent drop below expected. Administrators answer directly on each card
  (`Record as outage`, `Already recorded` preselecting a sole match, `Not an outage`), and reviewed
  candidates never change. Members see one note under `Possible outages`; `Recorded outages` appears only
  while candidates are shown. Empty candidate states hide except missing production (`Add production data`).
- A candidate confirmed as or linked to a partial outage does not cover a further loss on those days; a
  pending candidate takes later figures and recovery before a reviewed one.
- A partial-outage write changing scanned-day detection inputs owes a restart. Until it runs, replaced
  candidates stay unlisted and reviewing one returns not found; detection reads pending with no reviews
  taken, also after a configuration change or meter disconnect.
