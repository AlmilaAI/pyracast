# Irradiance and power conventions

Customers see only the forecast of [FORECAST_METHOD.md](FORECAST_METHOD.md), built on Open-Meteo weather. This
page holds the provider data conventions; the code is in `src/pyracast/irradiance/`,
`src/pyracast/solar.py` and `src/pyracast/plants/`.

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

## Plant power limit
- Outage scenarios clip at `pyracast.plants.forecasting.power_limit`: the row's inverter capacity, and for a `net_export` meter basis also the row's export limit — a positive limit
  clips at that value, `0` clips to zero output, and `None` (not known) leaves the export limit out, never
  invented.
- The forecast method has its own cap (`pyracast.plants.layout.method_cap_mw`,
  [FORECAST_METHOD.md](FORECAST_METHOD.md)): on `net_export` it refuses an export limit of `0` or `None` instead
  of clipping to zero or leaving it out, and on `ac_generation` an unknown inverter capacity or an export limit
  below it.
- Clipping applies to each native interval before hourly aggregation: a mean cannot recover finer clipping.

## Sources
- [Solcast Hobby contract](https://docs.solcast.com.au/docs/section/rooftop-sites-hobbyist),
  [EPİAŞ electricity API](https://seffaflik.epias.com.tr/electricity-service/technical/tr/index.html).
- [DUY articles 81–85, official English translation](https://www.epias.com.tr/wp-content/uploads/2026/02/Electricity-Market-Balancing-and-Settlement-Regulation-29.12.2025.pdf).
