# Shared correction fixture

`laboratory.npz` holds what the code that fitted `src/pyracast/shared_correction/open_blend_v5.npz` gives for
invented rows. No number comes from a real plant.

| Array | Contents |
| --- | --- |
| `rows`, `lightgbm` | 400 random rows in the file's order of inputs, a fifth of the values exactly at a threshold and some missing, and the sum of the 600 trees of the model `long` by LightGBM 4. |
| `starts`, `ghi`, `temperature_c`, `wind_ms` | 48 UTC hours (seconds) at 39.0° N, 35.0° E, 1000 m; one row a weather model in the order ICON, GFS, IFS, AIFS, with gaps. |
| `input_<name>` | The weather inputs computed from them. |
| `corrected_mw` | The corrected forecast in MW of 22, 23 and 24 December 2026 for `tests.support.shared_correction.invented_plant` with 130 days of history. |
