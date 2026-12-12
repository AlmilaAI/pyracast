# Forecast method fixtures

| File | Contents |
| --- | --- |
| `open_blend_parity.json` | Synthetic plant, four members' hourly weather and runs, meter readings, and six cases with their expected days. |
| `open_blend_chain.npz` | `starts`, `daylight`, `mid_elevation`, and 1560 × 6 float64 matrices in MW for `<member>_power` and `<member>_clear`. |
| `open_blend_parity.manifest.json` | SHA-256 and byte counts for both data files, hashes of the generating code, library versions, and the time written. |
| `chain_golden.json` | Reference solar positions, daylight flags and plant chain matrices at synthetic sites; `FORECAST_METHOD.md`, "Weather-to-power chain", describes them. |
| `chain_golden.manifest.json` | SHA-256 and byte count of `chain_golden.json` and hashes of the generating code. |
| `layout_golden.json` | Reference `pvlib 0.16.1` `power_mw` and `clear_mw` matrices for fixed semi-integrated roof, east-west pair, three-face roof and custom single-axis tracker on the `chain_golden.json` weather days. |
| `layout_golden.manifest.json` | SHA-256 and byte count of `layout_golden.json`, generator and input hashes, and locked library versions. |

The tests check each data file's SHA-256 hash and byte count against its manifest and enforce the size limits.

The open blend data was produced outside the repository for an invented site at 39.0° N, 35.0° E, 1000 m, in `Europe/Istanbul`.
The plant-local world spans 2026-01-01 through 2026-03-06. DC capacity and export limit are 92.0 and 70.0 MW from
2026-01-01, and 100.0 and 76.0 MW from 2026-02-01. No data comes from a real plant.

- `numpy.random.default_rng(20261130)` supplies draws in a fixed order. The truth uses `k = clip(0.72 + 0.42 × AR(1, 0.95), 0.03, 1.12)`,
  temperature `2 + 0.15 × day + 6 × sin(local hour) + AR noise`, and wind `4 + 2.5 × AR`.
- ICON, IFS, AIFS, and GFS multiply `k` by 1.05, 0.97, 1.00, and 1.10 respectively, add `N(0, 0.05)`, and offset
  temperature by +1, −1, +1, and −1 °C. They use the same recipe, with radiation rounded to 0.1 W/m², temperature
  to 0.1 °C, and wind to 0.01 m/s. GFS has no runs on
  2026-02-05 and 2026-02-06. AIFS has a `null` GHI at 09:00Z on 2026-02-15.
- The meter uses the reference chain on the truth scaled by 0.88, takes the hourly mean of export-capped substeps,
  and multiplies by `1 + N(0, 0.03)`. It omits starts from 07:00 through 10:00Z on 2026-02-12 and all hours on
  plant-local days 2026-02-20 through 2026-02-22.
- Expected days come from the reference implementation with a float64 level table. For the `full` case, `lab_variant`
  records maximum differences from the float32 original of 8.3e-8 relative in levels and 8.2e-6 MW in hourly values.

JSON uses `repr` for floats, `null` for NaN, and ISO UTC timestamps ending in `Z`. A meter hour is held when
`start + 1 h <= meter_until`, so `meter_until` is exclusive. A member absent from a day's `target_members` has no
run for that day and its NPZ rows are dropped or blanked for the case.

Night hours have `source` equal to `blend` and power 0.0. `too_few_members` and `short_meter_history` have
`blend_mwh` equal to `null` and `analog_history_hours` equal to 0. Only `issued` and `missing_hours` carry hours.
