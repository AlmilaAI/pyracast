# Outages

Recorded outages and detected candidate review (`src/pyracast/incidents/`); detection itself is in
[outage-detection.md](outage-detection.md).

- Every outage states one effect: full outage, inverter stations out (within the station count), less panel
  capacity in service (stored in MWp; shown and entered in `dc_power`), or effect unknown. Periods are
  half-open; open outages have no end. Full and unknown-effect outages cannot overlap each other; partial
  ones cover whole plant days and may overlap anything.
- Daily capacity in service scales the row's panels by distinct stations out, capped by the lowest panel
  total; every station out is refused. Capacity edits keep station records within one count and panel totals
  under the row's panels. Training per effect: [FORECAST_METHOD.md](../FORECAST_METHOD.md#conventions); the
  second figure: [forecast-and-comparison.md](forecast-and-comparison.md).
- An open full outage is compared with the plant's readings in the dispatcher cycle after either changes
  (`open_stop_runtime.py`). It ends by itself at the first of two consecutive complete daylight hours above 2 % of
  AC capacity that follow a measured standstill (two at zero or at one constant value below 0.5 % of AC
  capacity) or the moment it was recorded; the card says the end comes from production data. Edited or
  invalid values, and meters that also carry a battery or another source, end nothing. After a person
  reopens it, only later hours count. A measured standstill rests the question below; without either, the
  plant is asked.
- Every write adds an immutable revision; reads as of a past time see the revision known then.
- Forecast (today onward) shows active open-loss questions in their own section (filtered before paging);
  Outages gathers all pages, orders active-question cards first, and places a short question (`Still so?` or
  `Is it back in service?`) and buttons inside an administrator's outage card (viewers see only
  `Propose return`; cards keep edit and cancel without duplicating return or link). A full outage asks
  `Has production resumed?` and takes a day and hour. While resting, Forecast hides the question and the
  card shows no next-ask day, keeping the return action (a partial loss from the day after start, plant
  time). An open return form stays mounted while its revision stays eligible.
- For administrators (or editing support visits), “Still so” and “Not yet” append an `OpenLossAnswer`
  (`POST .../still-open/`) without writing a revision or changing forecasts. The question rests seven plant
  days (or until an earlier expected return day), returning at plant midnight. The focused receipt confirms
  the loss as ongoing without a next-ask day and clears once superseded. The hold follows loss state
  (`effect`, `starts_at`, `ends_at`, `cancelled_at`, `stations_out`, `available_dc_mw`): metadata or
  expected-day edits, unchanged proposals, restores within seven days and configuration switches keep it;
  loss-state edits, returns, cancellations or reopens end it without reviving earlier answers. Read-only
  support visits get one refusal (`403 support_read_only`) at the support-strip editing switch.
- An open partial outage (or its create/edit proposal) may carry an optional expected return day after its
  start day; closed, full and unknown-effect records hold none, and return or cancellation clears it.
  Forecasts ignore it and it closes nothing. On that day, Forecast opens with the full state sentence
  before asking if it is back, while Outages asks `Is it back in service?` inside the card; both prefill
  the return form without submitting and offer administrators “Not yet” (consuming the passed day and resting
  seven plant days; stale edits or proposals carrying it fail). A new expected day after “Not yet” ends the
  hold at the earlier of that day or seven plant days after the answer.
- Viewers omit “Still so” and “Not yet”, keeping “Propose return” once eligible. Failed administrator checks
  (including uncertain saves whose follow-up read fails, naming the action) stay beside the question for
  retry. Conflict notices sit inside the card without its title while listed, or above with it once unlisted.
- Only a viewer's pending return replaces the question with a receipt and approval link (visible while
  resting). Pending open edits or cancellations block new proposals and show their approval link; when
  another change waits too, Outages labels each link inside the card. Decisions or withdrawals reveal
  remaining pending proposals on refresh.
- Recording a partial loss's return uses “First day back in service” and shows one receipt; a viewer's focuses beside its
  approval link (naming the record if the first refresh omits it). Returns default to plant today unless the
  expected-return question prefills its day; a partial loss starting today first ends tomorrow.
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
