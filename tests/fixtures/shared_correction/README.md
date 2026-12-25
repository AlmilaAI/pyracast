# Shared correction fixture

`laboratory.npz` holds what the code that fitted `src/pyracast/shared_correction/open_blend_v5_shared.npz` gives for
invented rows. No number comes from a real plant.

| Array | Contents |
| --- | --- |
| `rows`, `lightgbm` | 400 random rows in the file's order of inputs, a fifth of the values exactly at a threshold and some missing, and the sum of the 600 trees of the model `long` by LightGBM 4. |
| `starts`, `ghi`, `temperature_c`, `wind_ms` | 48 UTC hours (seconds) at 39.0° N, 35.0° E, 1000 m; one row a weather model in the order ICON, GFS, IFS, AIFS, with gaps. |
| `input_<name>` | The weather inputs computed from them. |
| `<case>_mw` | The new base in MW, hour by hour, for each case of `tests.support.shared_correction.BASE_CASES`. |
| `<case>_corrected_mw` | The same with the correction, for each case of `CORRECTED_CASES`. |

`day_net.npz` holds two invented days in the order of inputs of `open_blend_v6_net.npz`: `<day>_rows`,
`<day>_hours` (UTC), `<day>_asked`, and `<day>_share`, the mean of the ten nets by the code that fitted them.

`last_days.npz` holds, for each case of `tests.support.last_days.CENTRE_CASES`, what the code that fitted
`open-blend-v7` gives for tomorrow: `<case>_mw`, its power hour by hour, and `<case>_last_days`, the inputs named in
`last_days_names` at the daylight hours.

`december_fit.npz` holds the same for `DECEMBER_CASES`, invented days of March by the fit of `open-blend-v7` that
ends in December 2025.
