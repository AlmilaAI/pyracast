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
  configuration switches keep it without extending it, while a new expected day wakes on that day; any
  loss-state edit, return, cancellation or reopen ends it without resurrecting earlier answers. Read-only
  support visits get one refusal (`403 support_read_only`) at the support strip editing switch, write
  nothing and leave the question unchanged.
- An open partial outage (or its create/edit proposal) may carry an optional expected return day after
  its first day out; closed, full and unknown-effect records hold none, and resolving or cancelling
  clears it. Forecasts never read it and nothing auto-closes a record. On that day, both pages ask if it
  is back in service, prefill the return form with that day without submitting it, and offer “Not yet”
  (which consumes the passed day for an administrator and rests seven plant days; stale edits or
  proposals carrying the consumed day are refused). Entering a new expected day after “Not yet” keeps the
  hold until that day.
- For a viewer, “Still so” and “Not yet” reread without writing and confirm the revision and question for
  this visit only. Failed checks (including uncertain saves whose follow-up read fails) stay beside the
  question for retry while the list refresh banner keeps its own owner. Conflict notices sit inside the
  card without repeating its title while listed, or above with the title once unlisted.
- Only a viewer's own pending return replaces the question with a receipt and approval link (staying
  visible even while resting). Pending edits without an end or cancellations hold new proposals while
  keeping the active question; if a newer change also waits, Outages labels its card link separately.
  Decisions or withdrawals reveal remaining pending proposals on refresh.
- Recording a return shows one receipt. The viewer's focuses once beside the matching approval link (or
  names the record if the first refresh cannot show the link). The administrator's states the morning
  forecast cutoff once (05:40 UTC, 08:40 Istanbul); later changes wait until next morning. Returns default
  to today in plant time, except a partial loss starting today can first end tomorrow.
- Detection only proposes candidates; an administrator confirms one, links it to an outage or rejects it.
  Reviewed candidates never change.
- A candidate confirmed as or linked to a partial outage does not cover a further loss on the days that
  outage is in force, which gets a candidate of its own; a pending candidate of an event takes its later
  figures and recovery before a reviewed one.
- A write that involves a partial outage and changes what detection read on days already scanned owes a
  restart. Until it runs, the candidates it will replace are not listed and a review of one is answered as
  not found; detection reads as pending and no review is taken, also after a configuration change or a
  meter disconnect.
