from datetime import UTC, date, datetime, timedelta

import pytest

from pyracast.connections.models import ProviderAccount
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts.outage_sources import (
    PowerEvidence,
    measured_hours,
    satellite_request,
    solcast_hours,
)
from pyracast.plants.capacity import capacity_rows
from pyracast.plants.measurements import Measurement
from pyracast.plants.models import PlantConfiguration
from tests.support.domain import NOW
from tests.support.historical_reference_import import allow_import
from tests.support.method_issues import capacity_of
from tests.support.plant_operations import half_hours, make_plant, snapshot_for

HOUR = timedelta(hours=1)
HALF_HOUR = HOUR / 2
START = datetime(2026, 5, 1, 8, tzinfo=UTC)


@pytest.mark.django_db(transaction=True)
def test_solcast_prefers_newer_native_intervals_and_drops_unrepresentable_plant_power(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    allow_import(system)
    ProviderAccount.objects.filter(pk=system.account.pk).update(
        authorization_reference="Test license", authorized_by=system.admin, authorized_at=NOW - HOUR
    )
    configuration = PlantConfiguration.objects.get(plant=plant)
    recent = half_hours(START, START + 2 * HOUR, 0.4)
    recent[2]["power_kw"] = 1e308
    snapshots = [
        snapshot_for(
            system,
            START.date(),
            normalized_intervals=rows,
            collected_at=collected,
            available_at=collected,
            source_kind="estimated_actuals",
        )
        for collected, rows in (
            (NOW - HOUR, half_hours(START, START + HOUR, 0.2)),
            (NOW, recent),
        )
    ]
    for snapshot in snapshots:
        snapshot.job.endpoint = "estimated_actuals"
        snapshot.job.status = "succeeded"
        snapshot.job.save(update_fields=("endpoint", "status"))

    hours = solcast_hours(
        configuration, START, START + 2 * HOUR, NOW, capacity_rows(capacity_of(configuration.plant))
    )

    assert set(hours) == {START}
    assert [part.snapshot_id for part in hours[START]] == [snapshots[1].pk] * 2
    assert [part.power_mw for part in hours[START]] == [52, 52]


def test_meter_coverage_requires_contiguous_valid_values_and_keeps_measured_zero() -> None:
    rows = [
        Measurement(START, START + HALF_HOUR, 0, "valid", "operator", 10, START + HOUR),
        Measurement(START + HALF_HOUR, START + HOUR, 6, "valid", "operator", 11, START + HOUR),
        Measurement(
            START + HOUR, START + 2 * HOUR, 18, "invalid", "operator", 12, START + 2 * HOUR
        ),
        Measurement(
            START + 2 * HOUR,
            START + 3 * HOUR + HALF_HOUR,
            12,
            "valid",
            "operator",
            13,
            START + 4 * HOUR,
        ),
        Measurement(
            START + 4 * HOUR,
            START + 4 * HOUR + HALF_HOUR,
            0,
            "valid",
            "operator",
            14,
            START + 5 * HOUR,
        ),
        Measurement(
            START + 6 * HOUR, START + 7 * HOUR, 0, "valid", "operator", 15, START + 7 * HOUR
        ),
    ]
    hours = measured_hours(rows)
    assert hours[START] == PowerEvidence(6.0, ("manual",), (10, 11), ())
    assert hours[START + HOUR].value_mwh is None
    assert hours[START + 2 * HOUR].value_mwh is None
    assert hours[START + 3 * HOUR].value_mwh is None
    assert hours[START + 4 * HOUR].value_mwh is None
    assert START + 5 * HOUR not in hours
    assert hours[START + 6 * HOUR].value_mwh == 0


def test_satellite_request_respects_local_day_grid_geometry_and_archive_scope() -> None:
    plant = PlantConfiguration(
        latitude=35.7,
        longitude=51.4,
        timezone="Asia/Tehran",
        mounting_type="fixed",
    )
    day = date(2026, 5, 1)
    request = satellite_request(plant, *local_day_bounds(day, plant.timezone))
    assert request is not None
    assert request.start == datetime(2026, 4, 30, 21, tzinfo=UTC)
    assert request.end == datetime(2026, 5, 1, 20, tzinfo=UTC)
    assert (request.tilt, request.azimuth) == ("0", "0")

    plant.mounting_type = "tracking"
    request = satellite_request(plant, *local_day_bounds(day, plant.timezone))
    assert request is not None
    assert (request.tilt, request.azimuth) == ("nan", "0")
    assert satellite_request(plant, *local_day_bounds(date(2025, 5, 1), plant.timezone)) is None

    plant.latitude = 70
    assert satellite_request(plant, *local_day_bounds(day, plant.timezone)) is None


def test_fixed_panels_use_horizontal_satellite_geometry(monkeypatch: pytest.MonkeyPatch) -> None:
    configuration = PlantConfiguration(latitude=39, longitude=35, mounting_type="fixed")
    monkeypatch.setattr(configuration, "surface_tilt_degrees", 30.0, raising=False)
    monkeypatch.setattr(configuration, "surface_azimuth_degrees", 225.0, raising=False)
    request = satellite_request(
        configuration, *local_day_bounds(date(2026, 5, 1), "Europe/Istanbul")
    )

    assert request is not None
    assert (request.tilt, request.azimuth) == ("0", "0")
