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
- Forecast (today and later) and Outages name each open partial loss in its question. Forecast filters
  before paging. Outages gathers all pages and puts the questions first so an older loss stays visible.
  Its card keeps editing and cancellation without repeating the return action or approval link.
- “Still so” rereads the record and acknowledges that revision for this visit only, without writing.
  Both pages keep a failed check beside its question and let the reader retry it there.
  If the record changed, the notice names the record the reader checked.
- Only a viewer's own pending return (a resolution or an edit with an end day) replaces the question
  with a receipt and approval link. A pending edit without an end or a cancellation holds new proposals
  but keeps “Still so”. If a newer change also waits, Outages labels its link on the card separately
  from the latest return above. A decision or withdrawal reveals the remaining pending proposals on refresh.
- Recording a return from either the question or the editor uses the label “First day back in service” and
  shows one receipt for that record. The viewer's receipt takes focus once beside the matching approval link
  (or names the record if the first refresh cannot show it); later refreshes show only the current proposal.
  Returns default to today in plant time, and a partial outage starting today can first end tomorrow because
  it covers whole days.
- Forecast-affecting outage and capacity writes stamp `Plant.forecast_updates_dirty_since` and schedule
  zero-spend replay updates (`src/pyracast/method_forecasts/forecast_update_reconcile.py`); direct admin
  writes and inbox approvals return an updating-days receipt (`forecast_update`) instead of a morning cutoff.
  Any outage write or proposal whose effective capacity or stop spans change more than 31 eligible live
  forecast days requires atomic confirmation (`409 outage_update_confirmation_required`, retried with
  `confirm_large_update=true` without consuming the idempotency key); pending inbox proposals show the same
  line inline from `forecast_update_impact`.
- Detection only proposes candidates; an administrator confirms one, links it to an outage or rejects it.
  Reviewed candidates never change.
- A candidate confirmed as or linked to a partial outage does not cover a further loss on the days that
  outage is in force, which gets a candidate of its own; a pending candidate of an event takes its later
  figures and recovery before a reviewed one.
- A write that involves a partial outage and changes what detection read on days already scanned owes a
  restart. Until it runs, the candidates it will replace are not listed and a review of one is answered as
  not found; detection reads as pending and no review is taken, also after a configuration change or a
  meter disconnect.
