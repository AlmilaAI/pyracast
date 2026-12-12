# Irradiance and the reference path

Customers see only the forecast of [FORECAST_METHOD.md](FORECAST_METHOD.md), built on Open-Meteo weather. This
page holds the provider data conventions, the Solcast reference path behind calibration and outage detection,
and the satellite outage reference; its code is in `src/pyracast/irradiance/`, `src/pyracast/solar.py`
and `src/pyracast/plants/`.

## Conventions
- A missing value stays missing and zero is a value. A day or daylight total exists only when valid values
  cover it whole; otherwise only partial energy and coverage are reported.
- A day runs between local midnights in the plant's time zone, so daylight-saving days last 23 or 25 hours.
- A Solcast row is 30 minutes labelled by its end: it covers [end − 30 min, end) UTC. The Hobby response has
  no issue time and its central value is not a P50, so the issue time stays empty and is never invented.
- An Open-Meteo stamp T is the row [T − 1 h, T): radiation is the mean over that hour, while temperature, wind
  and cloud are instants at T.
- An EPİAŞ label `10:00+03:00` is the hour [10:00, 11:00) Istanbul time, established from data: the published
  schema says only "hour". Real-time generation is provisional; settlement injection (UEVM) is the benchmark.
- Solcast estimated actuals are model output, not measurements: keep them apart from meter readings and never
  feed later estimated actuals into a forecast. Incoming solar energy (kWh/m²) is never electrical generation
  (MWh).

## Irradiance proxy
- `1000 × power / capacity` turns Solcast rooftop power into an unvalidated horizontal GHI proxy, not measured
  irradiance. Power and capacity must share one AC/DC basis and the reference site must be horizontal. Do not
  assume 1 kW of capacity means 1 m², or that a 0% loss setting disables Solcast's temperature and snow
  losses.
- Live Solcast intervals carry unknown sunlight, so a zero never proves zero irradiance; missing, negative or
  ambiguous power leaves the GHI empty with a flag.
- Daylight energy keeps every whole native interval that touches daylight, so sunrise and sunset never split
  an interval mean into invented day and night parts.

## Reference power transfer
- Normalized reference power scales to the plant's DC capacity and clips at `pyracast.plants.forecasting.power_limit`:
  the row's inverter capacity, and for a `net_export` meter basis also the row's export limit — a positive limit
  clips at that value, `0` clips to zero output, and `None` (not known) leaves the export limit out, never
  invented.
- The forecast method uses its own single cap function (`pyracast.plants.layout.method_cap_mw`): on `net_export`
  it caps at `min(export_limit_mw, inverter_capacity_mw)` (using `export_limit_mw` when inverter capacity is
  unknown) and refuses `0` or `None`; on `ac_generation` it caps at `inverter_capacity_mw` and refuses unknown
  inverter capacity or any declared export limit below inverter capacity (including `0`).
- Clipping applies to each native interval before hourly aggregation: a mean cannot recover finer clipping.

## Tracking geometry transfer
- One scalar cannot map a horizontal reference to a tracker, so a plant whose capacity rows share a single
  single-axis array (`single_axis_for_reference`) and whose reference site declares DC capacity multiplies
  reference power by a solar-geometry gain. Axis, row spacing, bifacial gain and terrain are assumed on the
  reference path, not modelled; `scripts/check_scientific.py` holds the gains to an independent pvlib chain in
  CI.
- Erbs decomposition takes the true zenith and tracker geometry the apparent zenith. v2 follows this; v1 feeds
  the refraction-adjusted zenith to both. `scripts/evaluate_tracker_geometry.py` decides whether
  `pyracast.plants.tracking.DEFAULT_MODEL` moves to v2 and prints its rule with the verdict.
- Every result records its transfer model and replays under it; stored results are never recomputed. A
  calibration applies only within the transfer family it was fitted under, so a calibrated plant changes model
  only by a refit.
- The rooftop reference includes Solcast's snow soiling, and the gain only multiplies it, so a snow-covered
  reference near zero stays near zero.
- The satellite outage reference requests only Open-Meteo satellite GHI, since the provider's tracking plane
  keeps a fixed azimuth and tilts with the sun's height, turning about an east-west axis rather than the
  plant tracker's north-south one. A tracking plant applies the same gain to that GHI at the hour's midpoint;
  a fixed plant uses GHI unchanged. Both outage references are computed for the day's capacity in service,
  the panels a recorded partial outage leaves ([outages](flows/outage-management.md)).
- A reference model names how a series is built, and any change of how it is built changes the name: every
  outage signal, detector state and recorded reference keeps the model of the series it compared.

## Calibration fit
- The fit finds one positive factor against metered energy, with Solcast estimated actuals as the reference,
  never archived forecasts. It corrects the combined transfer bias; it is no degradation or irradiance
  estimate.
- Night readings are never filled with zeros; recorded outages exclude meter intervals, low output alone
  never.
- Intervals near the cap and samples without reference power cannot identify a factor, so training skips them;
  the holdout keeps them. The holdout is the last days of the series and is never refitted.
- The improvement margin `pyracast.plants.numerics.MIN_IMPROVEMENT` is an operational rule, not a significance
  test. The production diagnostic's median ratio signals a shortfall; it is no fault diagnosis or capacity
  estimate.
- `scripts/calibrate_irradiance.py` is research only: no database, queue or network, and no product code reads
  its output. It never refits on its validation or test days.

## Sources
- [Solcast Hobby contract](https://docs.solcast.com.au/docs/section/rooftop-sites-hobbyist),
  [EPİAŞ electricity API](https://seffaflik.epias.com.tr/electricity-service/technical/tr/index.html),
  [pvlib Erbs decomposition](https://pvlib-python.readthedocs.io/en/stable/reference/generated/pvlib.irradiance.erbs.html).
- [DUY articles 81–85, official English translation](https://www.epias.com.tr/wp-content/uploads/2026/02/Electricity-Market-Balancing-and-Settlement-Regulation-29.12.2025.pdf).
