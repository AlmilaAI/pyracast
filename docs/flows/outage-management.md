# Outages

Recorded outages and the review of detected candidates (`src/pyracast/incidents/`); how candidates are found
is in [outage-detection.md](outage-detection.md).

- Every outage states one effect: full outage, inverter stations out (numbered within the station count),
  less panel capacity in service (stored in MWp; shown and entered in the plant's `dc_power` display unit), or
  effect unknown. Periods are half-open; an open outage has no end. Full and unknown-effect outages may not
  overlap each other; partial ones cover whole plant days and may overlap anything.
- A day's capacity in service is the row's panels scaled by the distinct stations out, capped by the lowest
  panel total; a day with every station out is refused. Capacity changes keep stations records within one
  count and panel totals under the row's panels. Training per effect:
  [FORECAST_METHOD.md](../FORECAST_METHOD.md#conventions); the second figure:
  [forecast-and-comparison.md](forecast-and-comparison.md).
- Every write adds an immutable revision; a read as of a past time sees the revision known then.
- Forecast (today onward) shows active open-loss questions in their own section (filtering before paging);
  Outages gathers all pages, puts cards with active questions first, and places each question and its
  buttons inside its outage card (keeping edit and cancel without repeating return or link). While resting,
  Forecast hides the question with no empty heading and the card shows no next-ask day, keeping
  `Back in service` / `Propose return` from the day after start (plant time). An open return form stays
  mounted while its revision stays eligible.
- For an administrator (or editing support visit), “Still so” and “Not yet” append an `OpenLossAnswer`
  (`POST .../still-open/`) without writing a revision or changing forecasts. The question rests seven
  plant days (or until an earlier expected return day), returning at plant midnight. The focused
  receipt names the loss as confirmed ongoing without a next-ask day, clearing once superseded. The hold
  follows recorded loss state (`effect`, `starts_at`, `ends_at`, `cancelled_at`, `stations_out`,
  `available_dc_mw`): metadata or expected-day edits, unchanged proposals, restores within seven days and
  configuration switches keep it; any loss-state edit, return, cancellation or reopen ends it without
  reviving earlier answers. Read-only support visits get one refusal (`403 support_read_only`) at the
  support-strip editing switch, writing nothing and keeping the question.
- An open partial outage (or its create/edit proposal) may carry an optional expected return day after
  its start day; closed, full and unknown-effect records hold none, and return or cancellation clears
  it. Forecasts ignore it and nothing auto-closes a record. On that day, both pages open with the
  state sentence (“Inverter station(s) … out since …” or “Panel capacity in service is recorded as
  … since …”) before asking if it is back, prefill the return form without submitting, and offer
  administrators “Not yet” (consuming the passed day and resting seven plant days; stale edits or proposals
  carrying it fail). A new expected day after “Not yet” ends the hold at the earlier of that day or seven
  plant days after the answer.
- Viewers do not get “Still so” or “Not yet”; they keep “Propose return” once eligible. Failed
  administrator checks (including uncertain saves whose follow-up read fails, naming the action) stay
  beside the question for retry. Conflict notices sit inside the card without its title while listed, or
  above with it once unlisted.
- Only a viewer's pending return replaces the question with a receipt and approval link (visible while
  resting). Pending open edits or cancellations block new proposals and show the approval link; if
  another change waits too, Outages labels each link inside the card. Decisions or withdrawals reveal
  remaining pending proposals on refresh.
- Recording a return from question or editor uses “First day back in service” and shows one receipt; a
  viewer's focuses beside its approval link (naming the record if the first refresh omits it). Returns
  default to plant today unless the expected-return question prefills its day; a partial loss starting
  today first ends tomorrow.
- The release marks active approved plants once for earlier changes; later outage and capacity
  changes mark affected plants for [replay](forecast-issuance.md). Admin writes and approvals return
  an updating-days receipt (`forecast_update`). Writes or proposals affecting over 31 eligible live
  forecast days require atomic confirmation (`409 outage_update_confirmation_required`, retried with
  `confirm_large_update=true` without spending the idempotency key); pending proposals show the same line
  inline from `forecast_update_impact`.
- Detection only proposes candidates; administrators answer on each candidate card (`Record as outage`,
  `Already recorded`, `Not an outage`), and reviewed candidates never change. Empty candidate states hide
  except missing production, which links to Production.
- A candidate confirmed as or linked to a partial outage does not cover a further loss on those days, which
  gets its own candidate; a pending candidate takes its later figures and recovery before a reviewed one.
- A partial-outage write changing what detection read on scanned days owes a restart. Until it runs, replaced
  candidates stay unlisted and reviewing one returns not found; detection reads pending with no reviews
  taken, also after a configuration change or meter disconnect.
