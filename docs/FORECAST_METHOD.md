# Open blend forecast

`open-blend-v2` estimates a plant's hourly generation from four weather models with equal weights.
Each target day has its own members, fit and diagnostics. The calculation uses the supplied slot
and inputs and produces the same result for the same inputs.

`pyracast.forecast_method.method.forecast("open-blend-v2", inputs)` takes a `MethodInput` and
returns the version and one result per target day, in target-day order. `VERSIONS` registers
`open-blend-v2`. The entry point builds the solar calendar and runs the plant chain for each
member present on a target day before fitting levels, blending and estimating the median.

## Inputs and hours

The world spans contiguous plant-local days through the last target day, starting with the first
day of history or meter readings, or the first target day when both are empty. Local dates select
the plant facts in force for each hour, including the DC in service and export limit, both in MW.
UTC hour starts cover each local day, including 23- and 25-hour days at daylight-saving changes.

Each weather run represents one member and local day. The required daylight inputs are GHI,
DNI and DHI in W/m² and 2 m temperature in °C. Retain an hour with null values when its weather
is unavailable. An absent run removes that member from the target day. The [plant chain](IRRADIANCE.md#forecast-method-chain)
uses 1 m/s for missing wind and produces six ten-minute power estimates and six clear-sky
reference estimates in MW per hour. Meter readings are usable hourly energy in MWh, supplied
at the slot. The calculation uses only readings through D−2 for a target day D.

The forecast method passes finite negative irradiance values as supplied to the plant chain,
which floors diffuse light and power at zero.

For the day after tomorrow, the [morning update](flows/method-issues.md) can fill a missing
ICON 00:00 UTC input from the previous day's 18:00 UTC run. That target uses ICON's usual
level fitted on the 00:00 UTC history.

## Input refusals

The entry point raises `ValueError` before calculating solar positions or power if any of these apply.

- The version is unregistered, a timestamp is naive, or the plant timezone is unknown or uses a
  fractional-hour UTC offset in the forecast calendar.
- Target days are empty, repeated, out of order or before the slot's plant-local date.
- A member has two runs for a local day, a target run is outside the requested days, or a
  historical run is on or after the first target day.
- A run's timestamps fail to match every UTC hour start of its plant-local day in order.
- A meter start is off the UTC hour, appears twice or marks an hour that ends after the slot.
  Meter energy must be finite and non-negative.
- A supplied irradiance, temperature or wind value is non-finite.
- Dated plant facts are missing, repeated, out of order or begin after the first world day.
  Both capacities must be finite and positive.

## Calculation

1. Fit a level for each member using the absolute error of its hourly estimates after capping each
   sub-step. A day contributes if it has at least three metered daylight hours with a complete,
   positive-mean member estimate. Plateau readings contribute. The float64 grid runs from 0.30 to
   1.60 in steps of 0.0025, with parabolic refinement. Losses decay with a 14-day half-life. The
   fit requires seven counted days and 40 eligible hours on counted days. Fitted levels can move
   by at most 1% a day. A target day uses the fitted level from two days earlier.
2. Select the target day's members with runs and fitted levels. Apply each member's daily level
   series to its power and clear-sky estimates throughout the world. An hour needs at least two
   members with all six sub-steps of both estimates. Average their available values with equal
   weights. The hard blend first caps each member's sub-steps at the export limit, then averages
   them. Model spread is the population standard deviation of members' uncapped hourly means.
3. Build analog history from metered daylight hours with finite blended power and a clear-sky
   mean of at least 2 MW. Invert the capped power calculation to get the clearness error and
   treat meter readings at or above 98% of the export limit as right-censored. With at least 400
   eligible history hours, select up to 300 nearest neighbors using hourly and daily clearness,
   sine of the sun elevation and normalized model spread. Scale each feature by its history
   standard deviation plus `1e-9`. Daily clearness uses all usable hours, including hours
   without meter data.
4. Estimate the median error with Kaplan–Meier probabilities. Place the unresolved tail at a
   clear-sky ceiling estimated from the last 60 history days, using 1.05 as the realized clearness
   ceiling when fewer than 100 eligible hours support the estimate. Evaluate the median using
   the six sub-steps capped at the export limit.
5. From the first day with an analog median, low-sun daylight hours start from the capped mean of
   the blended sub-steps. With 100 eligible low-sun history hours, add their median meter residual
   and clip the result to the export range. Use the hard blend when a daylight hour has no median
   or low-sun result. Night hours are 0 MW with source `blend`, including hours with missing weather.

## Results

The first applicable condition determines the day's status.

| Status | Condition | Hours returned |
| --- | --- | --- |
| `too_few_members` | Fewer than two members have a run | None |
| `short_meter_history` | Fewer than two members have both a run and a fitted level | None |
| `short_analog_history` | Fewer than 400 usable analog history hours | None |
| `missing_hours` | At least one daylight hour has no estimate | All |
| `issued` | Every hour has an estimate | All |

An hour's source is `analog`, `low_sun`, `blend` or `missing`. Its value is the capped mean MW,
numerically equal to MWh for the hour, or `None` for a missing daylight estimate. Internal arrays
use NaN for missing data. Diagnostics give the members' levels and run times, the number of
eligible analog hours and the number of meter days through D−2. The `blend_mwh` diagnostic sums
the day's finite hard-blend values during daylight and is `None` when no daylight hour has one.

Each issued day can carry seven arrays in forecast-hour order. The power values are hourly mean MW,
numerically equal to MWh for the hour. An unavailable checkpoint is `None`.

| Field | Value |
| --- | --- |
| `daylight` | The method's daylight flag for each hour. |
| `unity_mw` | The hard blend using the same members with levels set to one and the per-member cap in force. |
| `blend_mw` | The levelled hard blend with the cap applied to each member. |
| `pooled_mw` | The pooled levelled sub-steps clipped to zero and the export limit before the hourly mean. |
| `uncapped_mw` | The hourly mean of the pooled levelled sub-steps before clipping. |
| `corrected_mw` | The hourly mean after the analog P50 correction or, on low-sun hours, `pooled_mw` plus the median residual when at least 100 residuals are available and `pooled_mw` otherwise, with `None` when no correction applies or the value is nonfinite. |
| `floored_mw` | The corrected hourly mean with the zero floor applied per analog sub-step or per low-sun hour. |

Subtract unity from blend for the levels adjustment. On analog and low-sun hours, subtract blend
from pooled for pooling. On analog hours, subtract pooled from uncapped for uncapping and uncapped
from corrected for the P50 change.
On low-sun hours, subtract pooled from corrected. Subtract corrected from floored for the zero
floor and floored from issued for the export cap. For blend hours, issued minus blend gives the
night or fallback change. Outage effects are in the stored scenarios, and the guarded 60-minute
payload minus the issued steps gives the payload adjustment. To score a step, compare its two
checkpoints against the meter over the same daylight hours.

## In the product

The morning job prepares weather for each ready day and uses meter history known at its
reference. It commits ready future days first when today is ready at the same check.
Generation, forecast
CSV, saved days and Comparison follow the recorded series for each
date. Generation and the saved forecast show its update time. A forecast CSV includes that time
in its filename. Forecast emails use the latest eligible live method issue for each day. See
[method issues and publication](flows/method-issues.md).
A platform administrator can calculate past days from stored inputs as [retrospective values](flows/retrospective-values.md).

## Parity and budget

The synthetic fixture covers full and missing members, partial slot-day meter and short history.
The weather entry point matches reference hourly estimates within 0.0001 MW. The chain matches
reference power and clear-sky matrices within 0.000001 MW. A change to a released method creates
a new version with its own shadow days.

The end-to-end test allows 60 seconds and 300 MB of peak traced allocation for 395 history days,
four members and two target days. It measures the entire call from weather to both issued days.
On Windows with an Intel Core i5-1240P, the call took 9.28 seconds and peaked at 23.81 MB of traced
allocation. The pre-release parity check also compares the method with the reference on plant
data outside the repository.

Workstation measurements estimate that a separate one-day call adds 4 to 8 seconds.
Its cost on the production worker has yet to be measured.
