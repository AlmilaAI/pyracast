from datetime import date, datetime, timedelta

import pytest

from pyracast.incidents.capacity_in_service import (
    merged_spans,
)
from pyracast.irradiance import local_day_bounds

ZONE = "Europe/Istanbul"
DAY = timedelta(days=1)
D = date(2026, 11, 8)


def midnight(day: date) -> datetime:
    return local_day_bounds(day, ZONE)[0]


def stop(first: date, back: date | None) -> tuple[datetime, datetime | None]:
    return midnight(first), None if back is None else midnight(back)


@pytest.mark.parametrize(
    ("spans", "merged"),
    [
        pytest.param(
            (stop(D, D + DAY), stop(D + DAY, D + 2 * DAY)),
            (stop(D, D + 2 * DAY),),
            id="touching",
        ),
        pytest.param(
            (stop(D + 3 * DAY, D + 4 * DAY), stop(D, None)), (stop(D, None),), id="open-absorbs"
        ),
        pytest.param(
            (stop(D, D + DAY), stop(D + 2 * DAY, None)),
            (stop(D, D + DAY), stop(D + 2 * DAY, None)),
            id="apart",
        ),
    ],
)
def test_hidden_spans_merge_where_they_touch(
    spans: tuple[tuple[datetime, datetime | None], ...],
    merged: tuple[tuple[datetime, datetime | None], ...],
) -> None:
    assert merged_spans(spans) == merged
