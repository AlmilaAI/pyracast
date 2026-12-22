from datetime import date, datetime, timedelta

import pytest

from pyracast.incidents.capacity_in_service import (
    DetectionInputs,
    first_detection_change,
    merged_spans,
)
from pyracast.incidents.capacity_timeline import PartialOutage
from pyracast.irradiance import local_day_bounds
from pyracast.plants.capacity import Row

ZONE = "Europe/Istanbul"
DAY = timedelta(days=1)
D = date(2026, 11, 8)
ROWS = (Row(1, date(2026, 1, 1), 100, 130, 28),)


def midnight(day: date) -> datetime:
    return local_day_bounds(day, ZONE)[0]


def stations(first: date, back: date | None, *numbers: int) -> PartialOutage:
    return PartialOutage(
        midnight(first), None if back is None else midnight(back), frozenset(numbers), None
    )


def panels(first: date, back: date | None, panels_mw: float) -> PartialOutage:
    return PartialOutage(
        midnight(first), None if back is None else midnight(back), frozenset(), panels_mw
    )


def stop(first: date, back: date | None) -> tuple[datetime, datetime | None]:
    return midnight(first), None if back is None else midnight(back)


def inputs(
    *partial: PartialOutage, hidden: tuple[tuple[datetime, datetime | None], ...] = ()
) -> DetectionInputs:
    return DetectionInputs(partial, hidden)


NOTHING = inputs()
OPEN_3 = stations(D - 20 * DAY, None, 3)
CEILING_110 = panels(D - 20 * DAY, None, 110)
STOPPED = stop(D - 10 * DAY, D - 5 * DAY)


@pytest.mark.parametrize(
    ("before", "after", "since", "first_changed"),
    [
        pytest.param(NOTHING, inputs(OPEN_3), None, D - 20 * DAY, id="created"),
        pytest.param(
            inputs(OPEN_3),
            inputs(stations(D - 20 * DAY, D - 5 * DAY, 3)),
            None,
            D - 5 * DAY,
            id="ended",
        ),
        pytest.param(
            inputs(OPEN_3),
            inputs(stations(D - 20 * DAY, None, 3, 7)),
            None,
            D - 20 * DAY,
            id="station-added",
        ),
        pytest.param(inputs(OPEN_3), NOTHING, None, D - 20 * DAY, id="cancelled"),
        pytest.param(
            inputs(OPEN_3),
            inputs(hidden=(stop(D - 20 * DAY, None),)),
            None,
            D - 20 * DAY,
            id="became-a-stop",
        ),
        pytest.param(
            inputs(CEILING_110),
            inputs(CEILING_110, panels(D - 20 * DAY, None, 120)),
            None,
            None,
            id="higher-ceiling-under-a-lower-one",
        ),
        pytest.param(
            inputs(CEILING_110, hidden=(STOPPED,)),
            inputs(CEILING_110, panels(D - 10 * DAY, D - 5 * DAY, 120)),
            None,
            D - 10 * DAY,
            id="stop-became-a-dominated-ceiling",
        ),
        pytest.param(
            inputs(CEILING_110, panels(D - 10 * DAY, D - 5 * DAY, 120)),
            inputs(CEILING_110, hidden=(STOPPED,)),
            None,
            D - 10 * DAY,
            id="dominated-ceiling-became-a-stop",
        ),
        pytest.param(
            inputs(OPEN_3, stations(D - 20 * DAY, None, 3, 7)),
            inputs(stations(D - 20 * DAY, D - 5 * DAY, 3), stations(D - 20 * DAY, None, 3, 7)),
            None,
            None,
            id="station-still-out-under-another-record",
        ),
        pytest.param(
            NOTHING,
            inputs(stations(D + 2 * DAY, D + 4 * DAY, 3)),
            None,
            D + 2 * DAY,
            id="closed-after-the-day",
        ),
        pytest.param(
            NOTHING,
            inputs(stations(D - 20 * DAY, D - 15 * DAY, 3)),
            D - 10 * DAY,
            None,
            id="wholly-before-since",
        ),
        pytest.param(
            NOTHING,
            inputs(stations(D - 20 * DAY, D - 5 * DAY, 3)),
            D - 10 * DAY,
            D - 10 * DAY,
            id="reaching-into-since",
        ),
        pytest.param(
            inputs(hidden=(stop(D - 20 * DAY, None),)),
            inputs(OPEN_3),
            D - 10 * DAY,
            D - 10 * DAY,
            id="stop-became-stations-since",
        ),
    ],
)
def test_the_first_day_whose_detection_inputs_change(
    before: DetectionInputs, after: DetectionInputs, since: date | None, first_changed: date | None
) -> None:
    assert first_detection_change(ROWS, before, after, ZONE, since=since) == first_changed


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


def test_a_stop_that_starts_where_another_ends_changes_no_hidden_hour() -> None:
    before = inputs(hidden=(stop(D - 10 * DAY, D - 5 * DAY),))
    after = inputs(
        hidden=merged_spans((stop(D - 10 * DAY, D - 7 * DAY), stop(D - 7 * DAY, D - 5 * DAY)))
    )

    assert first_detection_change(ROWS, before, after, ZONE, since=None) is None
