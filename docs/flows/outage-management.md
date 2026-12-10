# Outages

Recorded outages and detected candidates (`src/pyracast/incidents/`, `src/pyracast/plants/outage_signals.py`).

- Every outage states one effect: a full outage, inverter stations out (their numbers in the station count
  of the capacity row in force), less panel capacity in service (the MWp still in service, an absolute total
  counting every fault of those days), or effect unknown. Periods are half-open and an open outage has no
  end. Full outages and outages of unknown effect may touch but not overlap each other; the two partial
  effects cover whole plant days, from a plant midnight to one, and may overlap anything.
- Each day the capacity in service is the capacity row's panel capacity scaled by the stations still in
  service, a station named in two records counting once, and capped by the lowest panel total; a day with
  every station out is refused, as a full outage. The station count cannot change inside a stations record:
  a capacity save that would change it is refused, and a stations record cannot span two counts.
- The method trains on the capacity in service from each record's first day and keeps those meter hours,
  and from the next issue the forecast carries it; a partial record adds no second figure. A full outage
  drops its meter hours and gives a second figure of zero; an unknown effect keeps its hours and gives a
  second figure without a value.
- Detection still leaves out the hours of every recorded outage, partial ones included.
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
- A restart (a rescan, a changed reference source or reference model, or a capacity change) replays from the
  history limit and also retires the restarted scope's pending candidates; recorded outages stay.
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
