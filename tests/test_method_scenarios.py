from datetime import timedelta

import pytest
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.incidents.operations import save_incident
from pyracast.irradiance import local_day_bounds
from pyracast.plants.capacity import Row
from pyracast.plants.incident_forecasts import MethodDayPower, incident_scenario
from pyracast.plants.numerics import PowerInterval
from pyracast.solar import daylight_window
from tests.support.method_issues import SLOT, VERSION, count_stations, neutral_plant

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize(
    ("effect", "recorded_before", "status", "expected"),
    [
        ("plant_stopped", True, "estimated", 0.0),
        ("reduced_capacity", True, None, None),
        ("stations_out", True, None, None),
        ("unknown", True, "unknown_impact", None),
        ("plant_stopped", False, None, None),
    ],
)
def test_outage_scenario_uses_the_method_steps_and_slot_vintage_and_skips_partial_records(
    monkeypatch: pytest.MonkeyPatch,
    effect: str,
    recorded_before: bool,
    status: str | None,
    expected: float | None,
) -> None:
    from pyracast.plants.models import MethodIssue

    system, plant = neutral_plant(monkeypatch)
    day = SLOT.date() + timedelta(days=1)
    start, _ = local_day_bounds(day, system.region.timezone)
    recorded_at = SLOT + timedelta(minutes=-1 if recorded_before else 1)
    count_stations(plant, system.admin, recorded_at - timedelta(minutes=1))
    monkeypatch.setattr(timezone, "now", lambda: recorded_at)
    partial = effect in ("reduced_capacity", "stations_out")
    save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="grid",
        title="Grid outage",
        notes="",
        starts_at=local_day_bounds(SLOT.date(), system.region.timezone)[0]
        if partial
        else SLOT - timedelta(hours=1),
        ends_at=None,
        effect=effect,
        stations_out=[3, 7] if effect == "stations_out" else [],
        available_dc_mw=1 if effect == "reduced_capacity" else None,
    )
    steps = tuple(
        PowerInterval(
            start + timedelta(hours=index),
            start + timedelta(hours=index + 1),
            70.0 if 9 <= index < 15 else 0.0,
        )
        for index in range(24)
    )
    result = incident_scenario(
        {
            "plant_id": plant.pk,
            "configuration_id": plant.current_configuration_id,
            "calibration_id": None,
            "result": {
                "model_version": VERSION,
                "factor": 1.0,
                "configuration": {},
                "limit_mw": 70.0,
                "quality_flags": [],
                "provenance": {"series": VERSION},
            },
        },
        day,
        60,
        SLOT,
        method_day=MethodDayPower(
            steps,
            daylight_window(
                day, system.region.timezone, system.region.latitude, system.region.longitude
            ),
            Row(1, day, 70.0, 130.0),
        ),
    )
    assert not MethodIssue.objects.filter(plant=plant).exists()
    assert result.evidence_changed is False
    if status is None:
        assert result.scenario is None
    else:
        assert result.scenario is not None
        assert result.scenario["status"] == status
        assert result.scenario["evaluated_at"] == SLOT.isoformat()
        forecast = result.scenario["result"]
        assert isinstance(forecast, dict)
        assert forecast["intervals"][12]["mean_power_mw"] == expected
        if status == "unknown_impact":
            assert forecast["complete"] is False
            assert forecast["energy_mwh"] is None
            assert "incomplete" in forecast["quality_flags"]
