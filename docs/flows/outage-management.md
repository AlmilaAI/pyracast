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
  hides (leaving no empty heading); its Outages card notes the next-ask day quietly and keeps the return
  action (`Back in service` / `Propose return`) from the day after the start in plant time. An open return
  form stays mounted if the loss goes to rest while its revision stays eligible.
- For an administrator (or editing support visit), “Still so” records an append-only `OpenLossAnswer`
  (`POST .../still-open/`) without writing a revision or changing any forecast. The question rests seven
  plant calendar days and returns on day eight at plant-local midnight. The focused receipt names the loss
  and next-ask day and clears once that answer no longer governs. The hold follows the recorded loss state
  (`effect`, `starts_at`, `ends_at`, `cancelled_at`, `stations_out`, `available_dc_mw`): metadata edits,
  unchanged proposals, restores within seven days and configuration switches keep it without extending it;
  any loss-state change, return, cancellation or reopen ends it without resurrecting earlier answers. A
  read-only support visit is refused (`403 support_read_only`) once through the support strip (focusing the
  editing switch), keeps the question unchanged and writes nothing.
- For a viewer, “Still so” rereads without writing and acknowledges the revision for this visit only, noting
  that only an administrator's answer is saved. Both pages keep a failed check (including an uncertain save
  whose follow-up read also fails) beside its question for retry while leaving the list refresh banner to its
  own owner. A conflict notice stands inside its loss card without repeating the title while the card stays
  listed, or above with the title once it leaves.
- Only a viewer's own pending return (a resolution or an edit with an end day) replaces the question
  with a receipt and approval link (and stays visible above the cards even while the loss rests). A pending
  edit without an end or a cancellation holds new proposals but keeps “Still so” while asked. If a newer
  change also waits, Outages labels its link on the card separately from the latest return above. A decision
  or withdrawal reveals the remaining pending proposals on refresh.
- Recording a return from either the question or the editor uses the label “First day back in service” and
  shows one receipt for that record. The viewer's receipt takes focus once beside the matching approval link
  (or names the record if the first refresh cannot show it); later refreshes show only the current proposal.
  Returns default to today in plant time, and a partial outage starting today can first end tomorrow because
  it covers whole days.
- The release marks active approved plants once so previously saved changes follow the same replay bounds.
- Forecast-affecting outage and capacity writes stamp `Plant.forecast_updates_dirty_since` for zero-spend
  replay updates (`src/pyracast/method_forecasts/forecast_update_reconcile.py`); admin writes and inbox
  approvals return an updating-days receipt (`forecast_update`) instead of a morning cutoff. Writes or
  proposals changing more than 31 eligible live forecast days require atomic confirmation
  (`409 outage_update_confirmation_required`, retried with `confirm_large_update=true` without consuming
  the idempotency key); pending inbox proposals show the same line inline from `forecast_update_impact`.
- Detection only proposes candidates; an administrator confirms one, links it to an outage or rejects it.
  Reviewed candidates never change.
- A candidate confirmed as or linked to a partial outage does not cover a further loss on the days that
  outage is in force, which gets a candidate of its own; a pending candidate of an event takes its later
  figures and recovery before a reviewed one.
- A write that involves a partial outage and changes what detection read on days already scanned owes a
  restart. Until it runs, the candidates it will replace are not listed and a review of one is answered as
  not found; detection reads as pending and no review is taken, also after a configuration change or a
  meter disconnect.
