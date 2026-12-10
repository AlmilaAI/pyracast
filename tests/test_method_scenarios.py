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
from tests.support.method_issues import SLOT, VERSION, neutral_plant

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize(
    ("dc_mw", "export_mw", "recorded_before", "status", "expected"),
    [
        (None, 50, True, "estimated", 50),
        (65, None, True, None, None),
        (None, None, True, "unknown_impact", None),
        (None, 50, False, None, None),
    ],
)
def test_outage_scenario_uses_the_method_steps_and_slot_vintage_and_skips_partial_records(
    monkeypatch: pytest.MonkeyPatch,
    dc_mw: float | None,
    export_mw: float | None,
    recorded_before: bool,
    status: str | None,
    expected: float | None,
) -> None:
    from pyracast.plants.models import MethodIssue

    system, plant = neutral_plant(monkeypatch)
    day = SLOT.date() + timedelta(days=1)
    start, _ = local_day_bounds(day, system.region.timezone)
    recorded_at = SLOT + timedelta(minutes=-1 if recorded_before else 1)
    monkeypatch.setattr(timezone, "now", lambda: recorded_at)
    save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="grid",
        title="Export restricted",
        notes="",
        starts_at=SLOT - timedelta(hours=1),
        ends_at=None,
        available_dc_mw=dc_mw,
        available_inverter_mw=None,
        available_export_mw=export_mw,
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
