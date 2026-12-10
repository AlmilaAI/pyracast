# Outages

Recorded outages and detected candidates (`src/pyracast/incidents/`, `src/pyracast/plants/outage_signals.py`).

- Every outage states one effect: full outage, inverter stations out (numbered within the station count),
  less panel capacity in service (the absolute MWp still in service), or effect unknown. Periods are
  half-open; an open outage has no end. Full and unknown-effect outages may not overlap each other; partial
  ones cover whole plant days and may overlap anything.
- A day's capacity in service is the row's panels scaled by the distinct stations out, capped by the lowest
  panel total; a day with every station out is refused. Capacity changes keep stations records within one
  count and panel totals under the row's panels. Training per effect:
  [FORECAST_METHOD.md](../FORECAST_METHOD.md#conventions); the second figure:
  [forecast-and-comparison.md](forecast-and-comparison.md). Detection compares a partial outage's hours
  against expected energy scaled to the capacity in service, leaves out the hours of full and unknown-effect
  outages, and names a recorded outage as the reason when those keep recent hours from being checked.
- Every write adds an immutable revision; a read as of a past time sees the revision known then.
- Detection only proposes candidates; an administrator confirms one, links it to an outage or rejects it.
  It finds stops and lasting derating and skips hours near the export ceiling, so a small loss or one only
  at the ceiling is never found; record those by hand.
- Detection runs only once a reference source is recorded for the plant's configuration and meter: Solcast
  estimated actuals or Open-Meteo satellite horizontal radiation, which is used only from its archive start
  and inside the area set in `src/pyracast/method_forecasts/outage_sources.py`. A tracking plant turns that
  radiation into the tracker plane with the reference path's tracker model; a fixed plant stays horizontal.
  A tilted fixed plane's ratio to the horizontal drifts with the season by more than the detector's
  thresholds, and a short holdout can miss that drift, so choose a satellite reference for a fixed plant only
  on a holdout that spans the seasons.
- A recorded reference steers only while the series it compared are the plant's current ones ([reference
  models](../IRRADIANCE.md#tracking-geometry-transfer)); otherwise the plant waits for a new benchmark. A
  release that renames a reference model therefore stops detection on every plant whose reference names the
  old one until a new benchmark is recorded, and its pending candidates of the renamed series are retired at
  the plant's next scan. While a plant waits, the earlier series' detector state and the pending candidates
  of series the product still builds are kept, not continued. Recording a reference retires them when its
  series differs from the checkpoint's. When the checkpoint already holds that series, a plant on its first
  meter keeps them and one on a replacement meter restarts from that meter's first full day. A rescan
  retires them. The shadow reads references as recorded.
- A possible outage stays open for review only while the detector stands behind it. At every scan and
  recording, a pending candidate whose reference series the product no longer builds for its configuration
  is retired. A pending candidate still observed, whose configuration, meter, source or series the scan no
  longer evaluates, reads "evidence out of date" and stays reviewable. Reviewed candidates never change.
- A restart (a rescan, a changed reference source or reference model, a capacity change, or, at the next
  scan, a write that involves a partial outage and changes what detection reads on days already scanned)
  replays from the history limit and retires the restarted scope's pending candidates. It keeps recorded
  outages, reviewed candidates, recorded references and the candidates of other configurations or meters.
  Until an owed restart runs, the possible outages it will replace are not listed and a review of one is
  answered as not found; detection reads as pending and no review is taken, also after a configuration
  change or a meter disconnect.
- Under a partial outage the plant in its recorded state reads about 1, so lasting derating raises a further
  loss above 15 % of the capacity in service, as on a plant without one, once the baseline froze on days
  healthy for the recorded state; a loss present through the seed days is absorbed into the baseline, so
  record an outage from its own first day. Stops are found as on a healthy plant, with near zero scaled to
  the panels in service. A candidate confirmed as or linked to a partial outage does not cover a further
  loss on the days that outage is in force, which gets a candidate of its own; a pending candidate of an event
  takes its later figures and recovery before a reviewed one. A scan in flight does not publish while a
  restart is owed or once the outages over its days changed.
- The meter a scan and a reference belong to is the first revision of its meter period
  ([epias-collection.md](epias-collection.md)), so a same-meter reconnect keeps the cursor, candidates and
  reference, while a replacement meter's history starts at its first full day. A scan claimed before a
  reconnect or disconnect is not published after it.
- While the meter is disconnected, a scan of it waits, and a rescan or capacity correction in the gap keeps
  it; the scan runs without a meter only when it already did, after a configuration change, or once a
  reference is recorded for no meter. Re-recording an identical reference moves the scan to its scope and
  series.
- A scan reads the time once under the plant lock and does not pass a day an open collection job of the meter
  period may still fill; an hour whose readings do not count, or that a manual reading covers, is not waited
  for.
- Operator steps: the console cannot record a reference. On the host, pipe the plant's scoped hourly series,
  each naming its reference model, into `pyracast build_outage_reference_benchmark`, then pass its report to
  `pyracast select_outage_reference` (see its `--help`); a report of other series is refused with the models
  the plant expects. After correcting older data, `pyracast rescan_outages` scans one plant again.
- Once a reference is recorded under the current reference models, repair forward. An earlier image accepts
  a recorded reference by its source alone, so it would apply the factor fitted on the new series to its old
  geometry, and it cannot read the comparison windows stored now. A rescan clears those windows but does not
  make the recorded benchmark valid for the old geometry.
