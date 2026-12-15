# Outage detection

Possible outages found from measured production (`src/pyracast/method_forecasts/outage_runtime.py`,
`src/pyracast/plants/outage_signals.py`); recording and review are in [outage-management.md](outage-management.md).

- Detection finds stops and lasting derating and skips hours near the export ceiling, so a small loss or one
  only at the ceiling is never found; record those by hand.
- Detection runs once a reference source is recorded for the plant's configuration and meter: Solcast
  estimated actuals or Open-Meteo satellite horizontal radiation (from its archive start, inside the area
  in `src/pyracast/method_forecasts/outage_sources.py`). A plant whose rows share one single-axis array
  (`single_axis_for_reference`) turns that radiation into the tracker plane; every other layout stays
  horizontal. Because a tilted fixed plane's ratio to horizontal drifts seasonally beyond detector
  thresholds, choose a satellite reference for a fixed plant only on a multi-season holdout.
- `capacity_in_service` returns `DatedInService` entries (`export_limit_mw: float | None`), and `power_limit`
  reads dated AC and export limits from `Row.limits`. A `None` or `<= 0` ceiling on the current row or any
  scanned day refuses the claim with `UNSUPPORTED_CONFIGURATION`.
- A recorded reference steers only while its compared series match the plant's current ones ([reference
  models](../IRRADIANCE.md#tracking-geometry-transfer)); otherwise the plant waits for a new benchmark. A
  renamed reference model therefore stops detection until a new benchmark is recorded and retires pending
  candidates of the old series on the next scan. While waiting, earlier detector state and still-built
  pending candidates stay intact. Recording a reference retires them when its series differs; when the
  checkpoint already holds that series, a first meter keeps them and a replacement meter restarts from its
  first full day. Rescans retire them; the shadow reads references as recorded.
- A possible outage stays open for review only while the detector stands behind it. At every scan and
  recording, a pending candidate whose reference series the product no longer builds for its configuration
  is retired. A pending candidate still observed, whose configuration, meter, source or series the scan no
  longer evaluates, reads "evidence out of date" and stays reviewable.
- A restart (a rescan, a changed reference source or reference model, a capacity change, or, at the next
  scan, one an outage write owed: [outage-management.md](outage-management.md)) replays from the history
  limit and retires the restarted scope's pending candidates. It keeps recorded outages, reviewed candidates, recorded references and the candidates of
  other configurations or meters.
- Expected energy is scaled to the capacity in service, so under a partial outage the plant reads about 1
  and lasting derating raises a further loss above 15 % of that capacity once the baseline froze on days
  healthy for the recorded state; a loss present through the seed days is absorbed into the baseline, so
  record an outage from its own first day. Near zero for a stop is scaled to the panels in service. The hours
  of full and unknown-effect outages are left out, named as the reason when they keep recent hours unchecked.
  A scan in flight does not publish while a restart is owed or once the outages over its days changed.
- The meter a scan and a reference belong to is the first revision of its meter period
  ([epias-collection.md](epias-collection.md)), so a same-meter reconnect keeps the cursor, candidates and
  reference, while a replacement meter's history starts at its first full local day
  (activation day at midnight, next day otherwise). Settlement enrichment or omission keeps the period. A scan claimed before a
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
