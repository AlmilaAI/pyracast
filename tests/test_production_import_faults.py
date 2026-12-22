from datetime import UTC, datetime, timedelta

import pytest

from pyracast.irradiance import local_day_bounds
from pyracast.plants.measurements import select_production_measurements
from tests.support.production_changes import provider
from tests.support.provisional_measurements import DAY, acquisition
from tests.test_production_import_bulk import Screen

pytestmark = pytest.mark.django_db(transaction=True)
SETTLED = [0, 0, 0, 0, 0, 0, 0, 1, 5, 9, 14, 18, 20, 19, 17, 8, 2, 0, 0, 0, 0, 0, 0, 0]
FROZEN = [0, 0, 0, 0, 0, 0, 0, 1, 5, 9, 9, 9, 9, 9, 9, 8, 2, 0, 0, 0, 0, 0, 0, 0]


def counted(screen: Screen) -> list[tuple[float, str]]:
    """The hours that count for the plant, whoever measured them."""
    screen.plant.refresh_from_db()
    start, end = local_day_bounds(DAY, "Europe/Istanbul")
    selected = select_production_measurements(
        screen.plant,
        screen.plant.current_configuration,
        start,
        end,
        datetime(2026, 11, 9, 13, tzinfo=UTC),
    )
    return [(row.energy_mwh, row.quality) for row in selected.selection.effective]


def settle(screen: Screen, values: list[int]) -> None:
    connection = provider(screen.system, screen.plant)
    screen.plant.refresh_from_db()
    configuration = screen.plant.current_configuration
    assert configuration
    acquisition(
        (configuration, connection), "settlement_injection", values=[str(v) for v in values]
    )


def send(screen: Screen, header: str, tail: str = "") -> None:
    start = datetime.combine(DAY, datetime.min.time())
    rows = [
        f"{start + timedelta(hours=i)},{start + timedelta(hours=i + 1)},{v}{tail}"
        for i, v in enumerate(FROZEN)
    ]
    screen.upload("\n".join([header, *rows]).encode())
    review = screen.deliver().review
    assert review["findings"]["frozen"]["count"] == 6
    assert review["refused_by_reason"] == {"frozen": 6}
    screen.finish()


def test_a_frozen_logger_does_not_replace_settled_hours(monkeypatch: pytest.MonkeyPatch) -> None:
    screen = Screen(monkeypatch)
    settle(screen, SETTLED)
    send(screen, "Start,End,MW")
    assert counted(screen) == [(float(v), "valid") for v in SETTLED]


def test_a_download_with_the_same_values_leaves_the_meter_valid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    screen = Screen(monkeypatch)
    settle(screen, FROZEN)
    send(screen, "Start,End,Actual (MWh),Status,Source", ",Normal,EPIAS settlement")
    assert counted(screen) == [(float(v), "valid") for v in FROZEN]


def test_settled_hours_that_arrive_later_count_where_the_logger_froze(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    screen = Screen(monkeypatch)
    send(screen, "Start,End,MW")
    settle(screen, SETTLED)
    assert counted(screen)[9:15] == [(float(v), "valid") for v in SETTLED[9:15]]
