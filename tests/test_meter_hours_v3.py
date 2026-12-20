from datetime import timedelta

import pytest
from django.conf import LazySettings
from django.core.exceptions import ValidationError

from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts.weather_history_eligibility import (
    history_site,
    manual_days,
    meter_evidence,
)
from pyracast.plants.measurements import MeterHourPolicy, select_plant_meter
from pyracast.plants.models import Plant, ProductionObservation
from pyracast.plants.production import native_production_days, production_history
from pyracast.plants.production_changes import prepare_production_changes
from tests.support.domain import NOW
from tests.support.forecast_replay import FIRST, replay_plant
from tests.support.plant_operations import make_plant
from tests.support.production_changes import edit
from tests.support.provisional_measurements import DAY

pytestmark = pytest.mark.django_db(transaction=True)
QUARTER = timedelta(minutes=15)


def quarters(monkeypatch: pytest.MonkeyPatch, indices: list[int]) -> Plant:
    system, plant = make_plant(monkeypatch, mounting_type="tracking")
    config = plant.current_configuration
    assert config is not None
    start, _ = local_day_bounds(DAY, config.timezone)
    ProductionObservation.objects.bulk_create(
        ProductionObservation(
            plant=plant,
            configuration=config,
            measurement_basis=config.measurement_basis,
            starts_at=start + i * QUARTER,
            ends_at=start + (i + 1) * QUARTER,
            energy_mwh=1,
            source="meter",
            recorded_by=system.member,
        )
        for i in indices
    )
    return plant


def test_only_file_writes_allow_quarters(monkeypatch: pytest.MonkeyPatch) -> None:
    _, plant = make_plant(monkeypatch)
    config = plant.current_configuration
    assert config is not None
    start, _ = local_day_bounds(DAY, config.timezone)
    values = [edit(start + QUARTER, 2, minutes=15)]
    with pytest.raises(ValidationError):
        prepare_production_changes(config, "MWh", values)
    (row,) = prepare_production_changes(config, "MWh", values, allowed_intervals=(15, 30, 60))
    from decimal import Decimal

    assert (row.starts_at, row.ends_at, row.energy_mwh) == (
        start + QUARTER,
        start + 2 * QUARTER,
        Decimal(2),
    )


def test_meter_sums_only_complete_quarters(monkeypatch: pytest.MonkeyPatch) -> None:
    plant = quarters(monkeypatch, list(range(40, 47)))
    start, end = local_day_bounds(DAY, plant.region.timezone)
    rows, dropped = select_plant_meter(plant, start, end, NOW)
    assert [(row.starts_at, row.energy_mwh) for row in rows] == [(start + 40 * QUARTER, 4)]
    assert dropped == 3
    for policy in (MeterHourPolicy.WHOLE_HOURS, MeterHourPolicy.COMPLETE_PAIRS):
        assert select_plant_meter(plant, start, end, NOW, meter_policy=policy) == ([], 7)


def test_weather_days_need_one_complete_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    plant = quarters(monkeypatch, [40, 41, 42, 43, 136, 137, 138])
    site = history_site(plant, NOW, approval=plant.current_configuration)
    assert site is not None
    assert manual_days(plant, site, meter_evidence(plant, site, NOW), NOW) == {DAY}


def test_quarters_are_read_only_hours(monkeypatch: pytest.MonkeyPatch) -> None:
    plant = quarters(monkeypatch, list(range(40, 47)))
    for native in (True, False):
        rows = production_history(plant, start_date=DAY, end_date=DAY, native_intervals=native)[
            "intervals"
        ]
        assert len(rows) == 24
        assert rows[10]["effective"]["energy_mwh"] == 4
        assert rows[11]["effective"] is None
        assert not rows[10]["can_edit"]
        assert not rows[11]["can_edit"]


def test_night_gap_excludes_the_partial_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    plant = quarters(monkeypatch, list(range(1, 96)))
    day = native_production_days(plant, DAY, DAY, NOW).days[0]
    assert day.total_mwh == 92
    assert not day.complete
    assert day.slots[0].effective is None
    assert production_history(plant, start_date=DAY, end_date=DAY)["days"][0]["total_mwh"] == 92


def test_daylight_gap_blanks_both_totals(monkeypatch: pytest.MonkeyPatch) -> None:
    plant = quarters(monkeypatch, [i for i in range(96) if i != 40])
    day = native_production_days(plant, DAY, DAY, NOW).days[0]
    assert len(day.slots) == 24
    assert day.total_mwh is None
    assert not day.complete
    assert production_history(plant, start_date=DAY, end_date=DAY)["days"][0]["total_mwh"] is None


def test_new_forecasts_record_complete_hours(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    replay = replay_plant(monkeypatch, settings)
    replay.register()
    replay.morning()
    assert replay.issue_on(FIRST).inputs["meter_policy"] == "complete_utc_hours_v3"


@pytest.mark.parametrize("missing", [0, 14])
def test_a_lone_half_hour_never_contributes_to_the_day(
    monkeypatch: pytest.MonkeyPatch, missing: int
) -> None:
    from tests.support.production_changes import write

    system, plant = make_plant(monkeypatch)
    start, _ = local_day_bounds(DAY, plant.region.timezone)
    write(
        system,
        plant,
        [edit(start + i * 2 * QUARTER, 1, minutes=30) for i in range(48) if i != missing],
    )
    day = native_production_days(plant, DAY, DAY, NOW).days[0]
    if missing:
        assert start + 15 * 2 * QUARTER < day.daylight_windows[0][0] < start + 16 * 2 * QUARTER
    expected = None if missing else 46
    assert not day.complete
    assert day.total_mwh == expected
    assert (
        production_history(plant, start_date=DAY, end_date=DAY)["days"][0]["total_mwh"] == expected
    )
