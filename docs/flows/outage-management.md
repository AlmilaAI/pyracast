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
- Forecast (today and later) and Outages name each open partial loss with an active question. Forecast
  filters before paging; Outages gathers all pages and puts active questions first. While asked, its card
  keeps editing and cancellation without repeating the return action or link. While resting, the question
  hides (leaving no empty heading); its Outages card notes the next-ask day and keeps `Back in service` /
  `Propose return` from the day after the start in plant time. An open return form stays mounted if the
  loss goes to rest while its revision stays eligible.
- For an administrator (or editing support visit), “Still so” and “Not yet” append an `OpenLossAnswer`
  (`POST .../still-open/`) without writing a revision or changing forecasts. The question rests seven
  plant days (or until an earlier expected return day), returning at plant-local midnight. The focused
  receipt names the loss and next-ask day and clears once that answer no longer governs. The hold follows
  the recorded loss state (`effect`, `starts_at`, `ends_at`, `cancelled_at`, `stations_out`,
  `available_dc_mw`): metadata or expected-day edits, unchanged proposals, restores within seven days and
  configuration switches keep it without extending it; any loss-state edit, return, cancellation or reopen
  ends it without resurrecting earlier answers. Read-only support visits get one refusal
  (`403 support_read_only`) at the support strip editing switch, write nothing and keep the question.
- An open partial outage (or its create/edit proposal) may carry an optional expected return day after
  its first day out; closed, full and unknown-effect records hold none, and resolving or cancelling clears
  it. Forecasts never read it and nothing auto-closes a record. On that day, both pages open with the
  record's state sentence (“Inverter station(s) … out since …” or “Panel capacity in service is recorded as
  … since …”) before asking whether it is back in service, prefill the return form with that day without
  submitting, and offer “Not yet” (consuming the passed day for an administrator and resting seven plant
  days; stale edits or proposals carrying it are refused). A new expected day entered after “Not yet” ends
  the hold at the earlier of that day and seven plant days after the answer.
- For a viewer, “Still so” and “Not yet” reread without writing and confirm the revision and question for
  this visit only. Failed checks (including uncertain saves whose follow-up read fails, naming the action)
  stay beside the question for retry while the list refresh banner keeps its owner. Conflict notices sit in
  the card without its title while listed, or above with the title once unlisted.
- Only a viewer's pending return replaces the question with a receipt and approval link (staying visible
  while resting). Pending open edits or cancellations hold new proposals while keeping the question; if
  another change waits too, Outages labels its card link separately. Decisions or withdrawals reveal
  remaining pending proposals on refresh.
- Recording a return from either the question or the editor uses the label “First day back in service” and
  shows one receipt for that record. The viewer's focuses beside its approval link (or names the record if
  the first refresh omits it). Returns default to today in plant time, except when the expected-return
  question prefills its day; a partial loss starting today can first end tomorrow.
- The release marks active approved plants once for earlier changes. Subsequent outage and capacity
  changes mark affected plants for [replay](forecast-issuance.md). Admin writes and approvals return
  an updating-days receipt (`forecast_update`). Writes or
  proposals changing more than 31 eligible live forecast days require atomic confirmation
  (`409 outage_update_confirmation_required`, retried with `confirm_large_update=true` without consuming
  the idempotency key); pending inbox proposals show the same line inline from `forecast_update_impact`.
- Detection only proposes candidates; an administrator confirms, links or rejects each. Reviewed candidates
  never change.
- A candidate confirmed as or linked to a partial outage does not cover a further loss on those days, which
  gets its own candidate; a pending candidate takes its later figures and recovery before a reviewed one.
- A partial-outage write changing what detection read on scanned days owes a restart. Until it runs, replaced
  candidates stay unlisted and reviewing one returns not found; detection reads pending with no reviews
  taken, also after a configuration change or meter disconnect.
