from datetime import UTC, datetime, timedelta

import pytest

from pyracast.hosted_weather.completeness import can_complete
from pyracast.openmeteo.series import Model

RUN = datetime(2026, 11, 28, tzinfo=UTC)
HOUR = timedelta(hours=1)
EARLY = RUN + 5 * HOUR + timedelta(minutes=50)


@pytest.mark.parametrize(
    ("model", "fetched", "missing", "expected"),
    [
        (Model.ICON_GLOBAL, EARLY, (7,), True),
        (Model.ICON_GLOBAL, RUN + 24 * HOUR, (7,), False),
        (Model.ICON_GLOBAL, EARLY, (), False),
        (Model.ICON_GLOBAL, EARLY, (-1, 72), False),
        (Model.GFS_GLOBAL, EARLY, (0, 71), True),
        (Model.ECMWF_AIFS025_SINGLE, EARLY, (0, 1, 2), False),
        (Model.ECMWF_AIFS025_SINGLE, EARLY, (3,), True),
        (Model.ECMWF_IFS025, EARLY, (0,), False),
        (Model.ECMWF_IFS025, EARLY, (1,), True),
    ],
)
def test_only_unsettled_daylight_gaps_inside_the_model_window_can_complete(
    model: Model, fetched: datetime, missing: tuple[int, ...], expected: bool
) -> None:
    assert can_complete(model, RUN, fetched, (RUN + hour * HOUR for hour in missing)) is expected
