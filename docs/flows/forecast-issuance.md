# Issuing the forecast

Each morning `src/pyracast/method_forecasts/` issues the customer forecast per plant for today, tomorrow and
the day after; the method itself is in [FORECAST_METHOD.md](../FORECAST_METHOD.md#weather-to-power-chain).

## When a morning runs
- A tracking plant is forecast once a platform administrator has saved its forecast details for its current
  weather grid cell and its approved location is in a supported time zone.
- Each morning has one job at a fixed UTC reference (`src/pyracast/update_clock.py`): window checks, then
  catch-up checks that can still issue a missing day. A location change ends the job; committed issues stay.

## Which weather a day uses
- A model's run is tried only after its inferred publication time
  (`src/pyracast/forecast_method/availability.py`). The lags come from observed arrivals, not a provider
  promise: adjust them there when arrivals shift.
- Fallbacks go from the newest published run to older ones, down to a fixed floor before the target day
  (`src/pyracast/method_forecasts/gate.py`).
- A run counts once radiation and air temperature cover every daylight hour; hours a model never delivers
  (`src/pyracast/hosted_weather/completeness.py`) are final gaps, not reasons to wait.
- A refused weather key stops requests for the rest of the morning and days are computed from stored weather;
  a provider wait is never shortened.
- Issues are immutable and pin the facts, capacity and weather digests they used. `forecast_method_status`
  shows a plant's mornings read-only; its input export holds customer data, so keep it out of the repository.
