from datetime import date, timedelta

import pytest

from pyracast.accounts.authorization import Platform
from pyracast.plants.activation import activate_calibration
from pyracast.plants.automation import set_calibration_automation
from pyracast.plants.models import (
    CalibrationActivation,
    CalibrationRun,
    PlantEvent,
)
from tests.support.calibration_automation import declare_native_sources, evaluated_run, promote
from tests.support.plant_operations import make_provider_plant

pytestmark = pytest.mark.django_db(transaction=True)

SUSPECTED = {
    "policy": "strong-unclipped-power-diagnostics-v2",
    "status": "suspected",
    "baseline_factor": 0.5,
    "performance_ratio": 0.8,
    "threshold": 0.92,
    "window_start": "2026-10-30",
    "window_end": "2026-11-08",
    "days": [
        {
            "day": "2026-11-08",
            "performance_index": 0.8,
            "hours": 6.0,
            "status": "shortfall",
            "observed_zero": False,
        }
    ],
    "limit_reached": False,
    "reference_kind": "active_calibration",
    "latest_matched_day": "2026-11-08",
    "latest_day_status": "shortfall",
    "latest_performance_index": 0.8,
}


def _suspect(run: CalibrationRun, **changes: object) -> None:
    run.result["derating"] = SUSPECTED | changes
    run.save(update_fields=("result",))


def test_first_calibration_is_promoted_despite_a_suspected_derating(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    run = evaluated_run(system, plant)
    _suspect(run)
    set_calibration_automation(
        Platform(system.admin), system.tenant.pk, system.region.pk, plant.pk, enabled=True
    )
    assert CalibrationActivation.objects.get().calibration_id == run.pk


def test_suspected_derating_pauses_promotion_over_an_active_calibration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    first = evaluated_run(system, plant)
    first.window_start, first.window_end = date(2026, 10, 1), date(2026, 10, 30)
    first.result["holdout_day_dates"] = [date(2026, 10, day).isoformat() for day in range(24, 31)]
    declare_native_sources(first)
    first.save()
    activate_calibration(
        Platform(system.admin), system.tenant.pk, system.region.pk, plant.pk, first.pk
    )
    candidate = evaluated_run(system, plant)
    candidate.window_start, candidate.window_end = date(2026, 10, 1), date(2026, 11, 6)
    candidate.result["holdout_day_dates"] = [
        (date(2026, 10, 31) + timedelta(days=offset)).isoformat() for offset in range(7)
    ]
    candidate.result["derating"] = dict(SUSPECTED)
    declare_native_sources(candidate)
    candidate.save()
    assert not promote(plant.pk, candidate)
    assert PlantEvent.objects.latest("pk").details["reason"] == "derating_suspected"
    assert CalibrationActivation.objects.latest("pk").calibration_id == first.pk
    candidate.result["derating"] = SUSPECTED | {"status": "normal"}
    candidate.save()
    assert promote(plant.pk, candidate)
    assert CalibrationActivation.objects.latest("pk").calibration_id == candidate.pk
