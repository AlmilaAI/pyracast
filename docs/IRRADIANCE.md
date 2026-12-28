# Irradiance and power conventions

Customers see only the forecast of [FORECAST_METHOD.md](FORECAST_METHOD.md), built on Open-Meteo weather. This
page holds the provider data conventions; the code is in `src/pyracast/solar.py`
and `src/pyracast/plants/`.

## Conventions
- A missing value stays missing and zero is a value. A day or daylight total exists only when valid values
  cover it whole; otherwise only partial energy and coverage are reported.
- Weather intake treats exact zero under a bright sun and an implausibly dark covered local day as
  signs of missing or mis-scaled light. The interval beam ceiling allows for sloped ground.
- A day runs between local midnights in the plant's time zone, so daylight-saving days last 23 or 25 hours.
- An Open-Meteo stamp T is the row [T − 1 h, T): radiation is the mean over that hour, while temperature, wind
  and cloud are instants at T.
- An EPİAŞ label `10:00+03:00` is the hour [10:00, 11:00) Istanbul time, established from data: the published
  schema says only "hour". Real-time generation is provisional; settlement injection (UEVM) is the benchmark.
  A whole run of provisional zeros can turn positive in later revisions while staying distinct from missing
  gaps; replays must use the readings available at the decision rather than later revisions.
- On solar-only meters, compare both provisional generation and settlement injection with local daylight:
  daily MWh can agree despite an hourly shift, and settlement itself can carry misaligned dark-hour energy.
  Hold the scoring series fixed when testing training changes.
- Incoming solar energy (kWh/m²) is never electrical generation (MWh).

## Plant power limit
- A temporary [grid maximum](FORECAST_METHOD.md#a-part-of-the-plant-out) in AC MW can be zero.
  It clips net export after equipment losses and leaves provider data, panel DC, inverter AC and
  the permanent method cap intact.
- Forecasts and their outage scenarios clip at `pyracast.plants.layout.method_cap_mw`
  ([FORECAST_METHOD.md](FORECAST_METHOD.md)): on `net_export` it refuses an export limit of `0` or `None`, and
  on `ac_generation` an unknown inverter capacity or an export limit below it.
- The checks of meter readings use `pyracast.plants.forecasting.power_limit`, which takes an export limit of
  `0` as zero and leaves an unknown one out.
- Clipping applies to each native interval before hourly aggregation: a mean cannot recover finer clipping.

## Sources
- [EPİAŞ electricity API](https://seffaflik.epias.com.tr/electricity-service/technical/tr/index.html).
- [DUY articles 81–85, official English translation](https://www.epias.com.tr/wp-content/uploads/2026/02/Electricity-Market-Balancing-and-Settlement-Regulation-29.12.2025.pdf).
