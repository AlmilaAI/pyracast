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
- Forecast (today and later) and Outages name each open partial loss whose question is active. Forecast
  filters before paging. Outages gathers all pages and puts the active questions first so an older loss
  stays visible. While a question is active, its card keeps editing and cancellation without repeating the
  return action or approval link; while a loss rests, the question is hidden (with no empty section heading)
  and its Outages card keeps the return action.
- For a workspace administrator (or an editing support visit), “Still so” records an append-only
  `OpenLossAnswer` (`POST .../still-open/`) without writing an `IncidentRevision` or changing any forecast.
  The question rests for seven plant calendar days and returns on day eight at plant-local midnight; the
  focused receipt names that day (`Saved. We will ask again on {day}.` /
  `Kaydedildi. {day} tarihinde yeniden soracağız.`). The hold follows the recorded loss state (`effect`,
  `starts_at`, `ends_at`, `cancelled_at`, `stations_out`, `available_dc_mw`): edits to title, notes or kind,
  proposals that do not change the loss state, restores from trash within seven days and configuration
  switches keep the hold without extending it, while any change to the loss state, a return, a cancellation
  or a reopen ends it immediately without resurrecting earlier answers. During a read-only support visit,
  “Still so” is refused (`403 support_read_only`) with an inline alert beside the question and writes nothing.
- For a viewer, “Still so” rereads the record without writing and acknowledges that revision and question
  for this visit only. Both pages keep a failed check beside its question and let the reader retry it there.
  If the record changed or was already answered, the notice names the record the reader checked.
- Only a viewer's own pending return (a resolution or an edit with an end day) replaces the question
  with a receipt and approval link (and stays visible above the cards even while the loss rests). A pending
  edit without an end or a cancellation holds new proposals but keeps “Still so” while asked. If a newer
  change also waits, Outages labels its link on the card separately from the latest return above. A decision
  or withdrawal reveals the remaining pending proposals on refresh.
- Recording a return from either the question or the editor shows one receipt for that record.
  The viewer's receipt takes focus once beside the matching approval link. If the first refresh
  cannot show that link, the receipt names the record instead. Once the link appears, later
  refreshes show only the current proposal, if any.
  The administrator's receipt gives the morning forecast cutoff once (05:40 UTC, 08:40 in Istanbul).
  Later changes wait until the next morning. Returns default to today in plant time, but a partial
  outage starting today can first end tomorrow because it covers whole days.
- Detection only proposes candidates; an administrator confirms one, links it to an outage or rejects it.
  Reviewed candidates never change.
- A candidate confirmed as or linked to a partial outage does not cover a further loss on the days that
  outage is in force, which gets a candidate of its own; a pending candidate of an event takes its later
  figures and recovery before a reviewed one.
- A write that involves a partial outage and changes what detection read on days already scanned owes a
  restart. Until it runs, the candidates it will replace are not listed and a review of one is answered as
  not found; detection reads as pending and no review is taken, also after a configuration change or a
  meter disconnect.
