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


def test_manual_writes_allow_aligned_quarters(monkeypatch: pytest.MonkeyPatch) -> None:
    _, plant = make_plant(monkeypatch)
    config = plant.current_configuration
    assert config is not None
    start, _ = local_day_bounds(DAY, config.timezone)
    values = [edit(start + QUARTER, 2, minutes=15)]
    (row,) = prepare_production_changes(config, "MWh", values)
    from decimal import Decimal

    assert (row.starts_at, row.ends_at, row.energy_mwh) == (
        start + QUARTER,
        start + 2 * QUARTER,
        Decimal(2),
    )
    with pytest.raises(ValidationError):
        prepare_production_changes(config, "MWh", [edit(start + QUARTER, 2, minutes=60)])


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


def test_quarters_are_editable_in_native_view_and_read_only_in_hourly_view(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plant = quarters(monkeypatch, list(range(40, 47)))
    hourly = production_history(plant, start_date=DAY, end_date=DAY, native_intervals=False)[
        "intervals"
    ]
    assert len(hourly) == 24
    assert hourly[10]["effective"]["energy_mwh"] == 4
    assert hourly[11]["effective"] is None
    assert not hourly[10]["can_edit"]
    assert not hourly[11]["can_edit"]

    native = production_history(plant, start_date=DAY, end_date=DAY, native_intervals=True)[
        "intervals"
    ]
    assert len(native) == 96
    assert all(native[i]["effective"]["energy_mwh"] == 1 for i in range(40, 47))
    assert native[47]["effective"] is None
    assert all(row["can_edit"] for row in native)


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
    assert len(day.slots) == 96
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


def test_editing_one_quarter_updates_all_hourly_consumers_and_invalid_or_gap_drops_hour(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from decimal import Decimal
    from types import SimpleNamespace
    from typing import Any, cast

    from pyracast.method_forecasts.outage_shadow import Trial, _score
    from pyracast.method_forecasts.outage_sources import measured_hours
    from pyracast.plants.compared_hours import compared_hours
    from pyracast.plants.measurements import select_measurements
    from tests.support.production_changes import revert_token, write

    system, plant = make_plant(monkeypatch, mounting_type="tracking")
    config = plant.current_configuration
    assert config is not None
    start, end = local_day_bounds(DAY, config.timezone)
    h10 = start + timedelta(hours=10)
    h11 = start + timedelta(hours=11)
    h12 = start + timedelta(hours=12)

    ProductionObservation.objects.bulk_create(
        ProductionObservation(
            plant=plant,
            configuration=config,
            code_run=config.code_run,
            measurement_basis=config.measurement_basis,
            starts_at=start + i * QUARTER,
            ends_at=start + (i + 1) * QUARTER,
            energy_mwh=Decimal("0.250000"),
            source="meter",
            recorded_by=system.member,
        )
        for i in range(96)
    )

    q10_1 = ProductionObservation.objects.get(plant=plant, starts_at=h10 + QUARTER)
    # Edit one quarter in hour 10 from 0.25 -> 0.50 MWh (new hour sum = 1.25 MWh).
    write(system, plant, [edit(h10 + QUARTER, 0.5, minutes=15, revision_id=q10_1.pk)])

    # Mark one quarter in hour 11 as invalid.
    q11_0 = ProductionObservation.objects.get(plant=plant, starts_at=h11)
    write(
        system,
        plant,
        [edit(h11, 0.25, minutes=15, quality="invalid", revision_id=q11_0.pk)],
    )

    # Revert one quarter in hour 12 to leave a gap.
    q12_0 = ProductionObservation.objects.get(plant=plant, starts_at=h12)
    write(
        system,
        plant,
        [
            edit(
                h12,
                minutes=15,
                revision_id=q12_0.pk,
                action="revert",
                expected_revert_token=revert_token(plant, h12, minutes=15),
            )
        ],
    )

    # 1. select_plant_meter (training read)
    meter_rows, _ = select_plant_meter(plant, start, end, NOW)
    meter_by_hour = {row.starts_at: row.energy_mwh for row in meter_rows}
    assert meter_by_hour[h10] == 1.25
    assert h11 not in meter_by_hour
    assert h12 not in meter_by_hour
    assert meter_by_hour[start + timedelta(hours=9)] == 1.0

    # 2. outage_sources.measured_hours
    effective, _ = select_measurements(config, start, end, NOW)
    evidence = measured_hours(effective)
    assert evidence[h10].value_mwh == 1.25
    assert evidence[h11].value_mwh is None
    assert evidence[h12].value_mwh is None

    # 3. compared_hours
    day_rows = native_production_days(plant, DAY, DAY, NOW).days[0]
    forecast_slots = [
        {
            "start": hour.isoformat(),
            "end": (hour + timedelta(hours=1)).isoformat(),
            "energy_mwh": 1.0,
        }
        for hour in (h10, h11, h12)
    ]
    compared = {
        row.start: row for row in compared_hours(forecast_slots, day_rows, daylight_only=False)
    }
    assert compared[h10].measured_energy_mwh == 1.25
    assert compared[h11].measured_energy_mwh is None
    assert compared[h12].measured_energy_mwh is None

    # 4. outage_shadow._score
    fake_issue = cast(
        Any,
        SimpleNamespace(plant=plant, target_date=DAY, configuration=config),
    )
    report = _score(
        Trial(date=DAY, status="pending", issue_id=1),
        fake_issue,
        forecast_slots,
        forecast_slots,
        NOW,
    )
    # Only h10 has a valid complete 4-quarter hour; |1.0 - 1.25| == 0.25.
    assert report.status == "paired"
    assert report.errors == ((0.25, 0.25),)
