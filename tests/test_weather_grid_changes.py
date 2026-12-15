from datetime import datetime

import pytest
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.hosted_weather.plan import DAY, HistoryItem
from pyracast.hosted_weather.store import store_series
from pyracast.openmeteo.series import HourWindow
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.regions.models import Region
from pyracast.trash import RETENTION, purge_expired, trash_region
from tests.support.method_issues import neutral_plant
from tests.support.trash_operations import sibling_plant
from tests.support.weather_acquisitions import NAMED, POINT, START, series

pytestmark = pytest.mark.django_db(transaction=True)


def _store(day: int, variant: str = "", version: int = 1) -> None:
    start = START + day * DAY
    item = HistoryItem(NAMED.model, NAMED.kind, start, HourWindow(start, start + 3 * DAY))
    fetched = start + version * DAY / 8
    reply = series(item, fetched, variant)
    assert store_series(item, reply, POINT, version=version, clock=lambda: fetched) == "stored"


def _open(at: datetime) -> int:
    report = delivery_health(at)
    assert "weather_grid_cell_changed" not in report.alarms
    return report.counts["weather_grid_cell_changed"]


@pytest.mark.parametrize("variant", ["latitude", "elevation"])
def test_confirmed_cell_and_height_changes_stay_open_beyond_fourteen_days(
    monkeypatch: pytest.MonkeyPatch, variant: str
) -> None:
    neutral_plant(monkeypatch)
    _store(-1)
    _store(0, variant)

    assert _open(START + DAY) == 1
    assert _open(START + 15 * DAY) == 1
    assert _open(START + 90 * DAY) == 1


def test_same_initialisation_replacement_and_reversal_stay_visible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    neutral_plant(monkeypatch)
    _store(-1)
    _store(0, "latitude")
    _store(0, version=2)

    assert _open(START + DAY) == 2


def test_grid_change_count_is_independent_of_plant_count_and_plant_purge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _store(-1)
    _store(0, "latitude")
    at = START + DAY
    empty = _open(at)
    system, plant = neutral_plant(monkeypatch)
    second = sibling_plant(system)
    Region.objects.filter(pk=second.region_id).update(latitude=39.001, longitude=35)
    shared = _open(at)
    for region_id in (plant.region_id, second.region_id):
        trash_region(Member(system.member), system.tenant.pk, region_id)
    assert purge_expired(timezone.now() + RETENTION + DAY) == {"regions": 2, "plants": 2}

    assert (empty, shared, _open(at)) == (1, 1, 1)
