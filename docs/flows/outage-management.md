# Outages

Recorded outages and detected candidates (`src/pyracast/incidents/`, `src/pyracast/plants/outage_signals.py`).

- Periods are half-open per plant and may touch but not overlap; an open outage blocks a new one. An empty
  available capacity means unknown, never zero, and applies no limit.
- Every write adds an immutable revision; a read as of a past time sees the revision known then.
- Detection only proposes candidates; an administrator confirms one, links it to an outage or rejects it.
  It finds stops and lasting derating and skips hours near the export ceiling, so a small loss or one only
  at the ceiling is never found; record those by hand.
- Detection runs only once a reference source is recorded for the plant's configuration and meter: Solcast
  estimated actuals or Open-Meteo satellite radiation, which is used only from its archive start and inside
  the area set in `src/pyracast/method_forecasts/outage_sources.py`.
- A restart (a rescan, a changed reference source or capacity change) replays from the history limit and
  retires pending candidates; reviewed candidates and recorded outages stay.
- Operator steps: the console cannot record a reference. On the host, pipe the plant's scoped hourly series
  into `pyracast build_outage_reference_benchmark`, then pass its report to `pyracast select_outage_reference`
  (see its `--help`). After correcting older data, `pyracast rescan_outages` scans one plant again.
