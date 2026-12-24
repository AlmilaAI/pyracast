import pytest
from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError
from psycopg.errors import LockNotAvailable

from pyracast.accounts.authorization import Platform
from pyracast.plants.activation import activate_calibration
from pyracast.plants.automation import set_calibration_automation
from pyracast.plants.management.commands import activate_calibration as command
from pyracast.plants.models import CalibrationRun, Plant, PlantEvent
from tests.support.calibration_automation import evaluated_run, promote
from tests.support.domain import NOW, System
from tests.support.plant_operations import (
    add_capacity_row,
    make_provider_plant,
    ready_run,
)

pytestmark = pytest.mark.django_db(transaction=True)


def two_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[System, Plant, CalibrationRun, CalibrationRun]:
    system, plant = make_provider_plant(monkeypatch)
    active = ready_run(system, plant)
    stale = evaluated_run(system, plant)
    activate_calibration(
        Platform(system.admin), system.tenant.pk, system.region.pk, plant.pk, active.pk
    )
    return system, plant, active, stale


def skip_reasons(plant: Plant) -> list[str]:
    return list(
        PlantEvent.objects.filter(plant=plant, action="calibration_automatic_skipped")
        .order_by("pk")
        .values_list("details__reason", flat=True)
    )


def test_an_automatic_promotion_records_the_blocker_code(monkeypatch: pytest.MonkeyPatch) -> None:
    _, plant, _, stale = two_candidates(monkeypatch)

    assert not promote(plant.pk, stale)

    assert skip_reasons(plant) == ["incumbent_changed"]


def test_the_operator_command_names_the_blocker(monkeypatch: pytest.MonkeyPatch) -> None:
    _, plant, _, stale = two_candidates(monkeypatch)

    with pytest.raises(CommandError, match=r"^Activation refused: incumbent_changed\.$"):
        call_command(
            "activate_calibration", username="admin", plant_id=plant.pk, calibration_id=stale.pk
        )


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"username": "nobody"}, "User nobody not found."),
        ({"plant_id": 0}, "Plant 0 not found."),
        ({"username": "outsider"}, "User outsider may not change plant"),
        ({"calibration_id": 0}, r"^Calibration 0 not found\.$"),
    ],
)
def test_the_operator_command_names_each_refusal(
    monkeypatch: pytest.MonkeyPatch, options: dict[str, object], message: str
) -> None:
    _, plant, active, _ = two_candidates(monkeypatch)
    User.objects.create_user(username="outsider")
    arguments = {"username": "admin", "plant_id": plant.pk, "calibration_id": active.pk}

    with pytest.raises(CommandError, match=message):
        call_command("activate_calibration", **(arguments | options))


def test_the_operator_command_reports_a_busy_workspace(monkeypatch: pytest.MonkeyPatch) -> None:
    _, plant, _, _ = two_candidates(monkeypatch)

    def held(*args: object) -> None:
        error = OperationalError("lock")
        error.__cause__ = LockNotAvailable("lock")
        raise error

    monkeypatch.setattr(command, "reset_calibration", held)

    with pytest.raises(CommandError, match=r"^Workspace busy; retry\.$"):
        call_command("activate_calibration", username="admin", plant_id=plant.pk, baseline=True)


def test_re_enabling_automation_does_not_reevaluate_the_active_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    scope = (Platform(system.admin), system.tenant.pk, system.region.pk, plant.pk)
    run = ready_run(system, plant)
    activate_calibration(*scope, run.pk)
    set_calibration_automation(*scope, enabled=False)

    set_calibration_automation(*scope, enabled=True)

    assert skip_reasons(plant) == []


@pytest.mark.parametrize(
    "change",
    [{"inverter_station_count": 28}, {"dc_capacity_mw": 131}],
    ids=["station-count", "panel-capacity"],
)
def test_a_run_of_the_capacity_list_before_a_save_cannot_be_activated(
    monkeypatch: pytest.MonkeyPatch, change: dict[str, object]
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    run = ready_run(system, plant)
    today = {"first_day": NOW.date().isoformat(), "export_limit_mw": 100, "dc_capacity_mw": 130}
    response = add_capacity_row(system, plant, **(today | change))
    assert response.status_code == 200, response.content

    with pytest.raises(CommandError, match=r"^Activation refused: configuration_changed\.$"):
        call_command(
            "activate_calibration", username="admin", plant_id=plant.pk, calibration_id=run.pk
        )
