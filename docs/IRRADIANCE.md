# Irradiance and power conventions

[Forecasts](FORECAST_METHOD.md) combine model runs and plant history. The [public catalogue](flows/public-site.md) credits service inputs without exposing per-issue selection or raw weather.

## Where

- `src/pyracast/solar.py` — solar geometry and irradiance helpers.
- `src/pyracast/openmeteo/series.py`, `src/pyracast/openmeteo/light.py` — Open-Meteo series parsing and light refusal checks.
- `src/pyracast/weather_centres/` — free weather-centre run readers.
- `src/pyracast/plants/layout.py`, `src/pyracast/plants/forecasting.py` — `method_cap_mw` and `power_limit`.
- `src/pyracast/epias.py`, `src/pyracast/metering/` — EPİAŞ meter conventions and ingestion.

## Conventions

- Missing stays missing; zero is a real value. Day or daylight totals exist only with full coverage; otherwise report partial energy and coverage.
- Weather intake treats exact zero under bright sun and implausibly dark covered local days as missing or mis-scaled light; interval beam ceilings allow for sloped ground.
- Days run between plant-local midnights (23- and 25-hour DST days).
- Open-Meteo timestamp `T` denotes `[T − 1 h, T)`: radiation is the hourly mean; temperature, wind and cloud are instants at `T`.
- EPİAŞ label `10:00+03:00` denotes `[10:00, 11:00)` Istanbul time (established empirically; schema says only "hour"). Real-time generation is provisional; settlement injection (UEVM) is the benchmark. Runs of provisional zeros can revise positive while remaining distinct from missing gaps; replays must use readings known at the decision cutoff.
- On solar-only meters, compare both provisional and settlement series against local daylight: daily MWh can match despite an hourly shift, and settlement can carry misaligned dark-hour energy. Hold the scoring series fixed when testing training changes.
- Incoming solar energy (kWh/m²) is never electrical generation (MWh).

## Plant power limit

- A temporary [grid maximum](FORECAST_METHOD.md#a-part-of-the-plant-out) in AC MW may be zero; it clips net export after equipment losses without altering provider data, panel DC, inverter AC or permanent method cap.
- Forecasts and outage scenarios clip at `pyracast.plants.layout.method_cap_mw` ([FORECAST_METHOD.md](FORECAST_METHOD.md)): `net_export` refuses an export limit of `0` or `None`; `ac_generation` refuses unknown inverter capacity or an export limit below it.
- Meter checks use `pyracast.plants.forecasting.power_limit` (applies `export_limit_mw`, including `0`, only on `net_export`; `ac_generation` ignores the export limit and uses known inverter capacity).
- Clipping applies at each native interval before hourly aggregation.

## Sources

- [EPİAŞ electricity API](https://seffaflik.epias.com.tr/electricity-service/technical/tr/index.html)
- [DUY articles 81–85, official English translation](https://www.epias.com.tr/wp-content/uploads/2026/02/Electricity-Market-Balancing-and-Settlement-Regulation-29.12.2025.pdf)
