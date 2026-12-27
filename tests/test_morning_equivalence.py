from dataclasses import replace

import pytest
from django.utils import timezone

from pyracast.forecast_method.contract import Member
from pyracast.method_forecasts.gate import gate_run
from pyracast.method_forecasts.inputs import WeatherSite, prepare
from pyracast.method_forecasts.issue import compute_rows
from pyracast.method_forecasts.runtime import plant_facts
from pyracast.openmeteo.access import Mode
from pyracast.plants.models import ProductionObservation
from tests.support.method_issues import capacity_of
from tests.support.morning import (
    AFTER,
    DAY,
    MINUTE,
    REFERENCE,
    TOMORROW,
    WINDOW,
    Morning,
    forecast_payloads,
    hold_run,
    morning_version,
)
from tests.support.morning import morning as morning

pytestmark = pytest.mark.django_db(transaction=True)


def _held_weather(morning: Morning) -> WeatherSite:
    morning.hold_previous()
    for member in Member:
        hold_run(member, gate_run(member, REFERENCE), REFERENCE)
    return WeatherSite(
        plant_facts(morning.system.region, morning.facts),
        morning.facts,
        capacity_of(morning.facts.plant),
        REFERENCE,
        Mode.PAID,
        "net_export",
    )


def test_the_same_held_inputs_make_the_same_forecasts_at_either_time(morning: Morning) -> None:
    site = _held_weather(morning)
    morning_version(morning)
    configuration = morning.plant.current_configuration
    assert configuration is not None
    as_of = REFERENCE
    yesterday = as_of.replace(hour=9, minute=0) - DAY
    with morning.monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: as_of)
        ProductionObservation.objects.create(
            plant=morning.plant,
            configuration=configuration,
            measurement_basis=configuration.measurement_basis,
            starts_at=yesterday,
            ends_at=yesterday + 60 * MINUTE,
            energy_mwh=12.0,
            source="Plant meter",
            recorded_by=morning.system.member,
        )
    saved = prepare(site, REFERENCE, {})
    assert [(hour.start, hour.energy_mwh) for hour in saved.inputs.meter] == [(yesterday, 12.0)]
    old_site = replace(site, slot=WINDOW[2])
    previous = prepare(old_site, REFERENCE, {})
    assert saved.target_runs == previous.target_runs
    assert saved.target_runs[TOMORROW.isoformat()]
    assert saved.inputs.target_days == (TOMORROW, AFTER)
    for digest in ("history_sha256", "meter_sha256"):
        assert saved.manifest[digest] == previous.manifest[digest]

    rows = compute_rows(site, configuration, saved, lambda: 0)
    old = compute_rows(old_site, configuration, previous, lambda: 0)
    alone = prepare(site, REFERENCE, {}, target_days=(TOMORROW,))
    for digest in ("history_sha256", "meter_sha256"):
        assert alone.manifest[digest] == saved.manifest[digest]
    single = compute_rows(site, configuration, alone, lambda: 0)
    assert all(row.status == "issued" and row.payloads is not None for row in rows)
    assert {(row.slot_at, row.issued_at) for row in rows} == {(REFERENCE, REFERENCE)}
    assert {(row.slot_at, row.issued_at) for row in old} == {(WINDOW[2], WINDOW[2])}
    assert [forecast_payloads(row) for row in rows] == [forecast_payloads(row) for row in old]
    assert forecast_payloads(rows[0]) == forecast_payloads(single[0])
    assert saved.target_runs[TOMORROW.isoformat()] == alone.target_runs[TOMORROW.isoformat()]


def test_a_morning_without_readings_keeps_the_weather_and_refuses_each_day(
    morning: Morning,
) -> None:
    site = _held_weather(morning)
    configuration = morning.plant.current_configuration
    assert configuration is not None
    prepared = prepare(site, REFERENCE, {}, target_days=(TOMORROW, AFTER))
    rows = compute_rows(site, configuration, prepared, lambda: 0)
    assert [row.target_date for row in rows] == [TOMORROW, AFTER]
    for row in rows:
        assert row.status == "short_meter_history"
        assert row.payloads is None
        assert row.inputs["target_runs"] == prepared.target_runs[row.target_date.isoformat()]
        assert set(prepared.target_runs[row.target_date.isoformat()]) == set(Member)
        assert row.inputs["calculation"] == {"corrected": False}
        assert row.diagnostics["history_progress"] == {
            "stage": "short_meter_history",
            "member_meter_counts": [[0, 0] for _ in Member],
        }
