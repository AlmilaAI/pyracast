# Shared correction fixtures

All arrays hold synthetic data; no number comes from a real plant.

| File | Contents | Consumer |
| --- | --- | --- |
| `laboratory.npz` | 48 UTC hours at 39.0° N, 35.0° E, 1000 m (`starts`, `ghi`, `temperature_c`, `wind_ms` in order ICON, GFS, IFS, AIFS with gaps), `input_<name>` and `<case>_mw` for `tests.support.shared_correction.BASE_CASES`. | `tests/test_shared_correction_version.py` |
| `day_net.npz` | Two synthetic days ordered like `open_blend_v6_net.npz`: `<day>_rows`, `<day>_hours` (UTC), `<day>_asked` and `<day>_share` (mean of ten fitted nets). | `tests/test_centre_version.py` |
| `last_days.npz` | Tomorrow outputs for `tests.support.last_days.CENTRE_CASES`: `<case>_mw` and daylight `<case>_last_days` (`last_days_names`). | `tests/test_last_days_version.py` |
| `second_learner.npz` | `<case>_second`: the second learner alone as shares of the cap for `tests.support.last_days.SECOND_CASES`, NaN at night. | `tests/test_second_learner.py` |
| `december_fit.npz` | Same schema for `DECEMBER_CASES` (synthetic March days under the `open-blend-v7` fit ending December 2025). | `tests/test_last_days_version.py` |
