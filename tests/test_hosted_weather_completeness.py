from datetime import UTC, datetime, timedelta

import pytest

from pyracast.openmeteo.series import Model

RUN = datetime(2026, 11, 28, tzinfo=UTC)
HOUR = timedelta(hours=1)
EARLY = RUN + 5 * HOUR + timedelta(minutes=50)
NEXT = EARLY + HOUR


@pytest.mark.parametrize(
    ("model", "fetched", "missing", "expected"),
    [
        (Model.ICON_GLOBAL, EARLY, (7,), True),
        (Model.ICON_GLOBAL, RUN + 24 * HOUR, (7,), False),
        (Model.ICON_GLOBAL, NEXT, (7,), False),
        (Model.ICON_GLOBAL, EARLY, (), False),
        (Model.ICON_GLOBAL, EARLY, (-1, 72), False),
        (Model.GFS_GLOBAL, EARLY, (0, 71), True),
        (Model.ECMWF_AIFS025_SINGLE, EARLY, (0, 1, 2), False),
        (Model.ECMWF_AIFS025_SINGLE, EARLY, (3,), True),
        (Model.ECMWF_IFS025, EARLY, (0,), False),
        (Model.ECMWF_IFS025, EARLY, (1,), True),
    ],
)
def test_only_unsettled_daylight_gaps_inside_the_model_window_await_completion(
    model: Model, fetched: datetime, missing: tuple[int, ...], expected: bool
) -> None:
    from pyracast.hosted_weather.completeness import awaits_completion

    before = RUN + 25 * HOUR if fetched == RUN + 24 * HOUR else NEXT
    assert (
        awaits_completion(
            model, RUN, fetched, (RUN + hour * HOUR for hour in missing), before=before
        )
        is expected
    )
