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
- Forecast (today and later) and Outages ask about each active, open partial outage. Forecast filters
  before paging. Outages checks the complete list. “Still so” reads the record again and acknowledges
  that revision only on this visit. It writes nothing. A failed check can be retried on either page.
- Administrators record a return and viewers can propose one for approval. The question remains until
  the record closes. After saving, the page refreshes and confirms the return or proposal once.
  The form defaults to today in plant time. A loss beginning today can first be
  reported back tomorrow because partial outages cover whole days. The morning cutoff comes from the
  forecast clock (05:40 UTC, 08:40 in Istanbul). Later changes wait for the next morning update.
- Detection only proposes candidates; an administrator confirms one, links it to an outage or rejects it.
  Reviewed candidates never change.
- A candidate confirmed as or linked to a partial outage does not cover a further loss on the days that
  outage is in force, which gets a candidate of its own; a pending candidate of an event takes its later
  figures and recovery before a reviewed one.
- A write that involves a partial outage and changes what detection read on days already scanned owes a
  restart. Until it runs, the candidates it will replace are not listed and a review of one is answered as
  not found; detection reads as pending and no review is taken, also after a configuration change or a
  meter disconnect.
