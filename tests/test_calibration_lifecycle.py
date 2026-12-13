from datetime import date, timedelta

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError

from pyracast.accounts.authorization import Member, Platform
from pyracast.background.retry_policy import CALIBRATION
from pyracast.plants import training
from pyracast.plants.automation import set_calibration_automation
from pyracast.plants.management.commands import calibrate_plant
from pyracast.plants.models import CalibrationRun, Plant, PlantEvent
from pyracast.plants.operations import request_calibration, revise_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.preparation import prepare_calibration
from tests.support.calibration_preparation import add_days
from tests.support.concurrency import behind_open_transaction
from tests.support.domain import NOW, declared_start
from tests.support.plant_operations import make_plant, request_run

pytestmark = pytest.mark.django_db(transaction=True)

PREPARED_V2_SHA256 = "9a0aa4bf11417f25aa40a8d065b3a2fe08294e9afc46563c83dd39790555c60d"
REQUESTED_V2_SHA256 = "2d8801161943c6badf5bf69b382bf711826219e85bfc15978dd734d8c5a449ec"
PREPARED_SHA256 = "220cc2896c4e6e8b905a1c116e47164e41f948e5ab02f43e2c674ecc5566da2f"
REQUESTED_SHA256 = "9beda8b0f28062d353f3b9840ce0370fd88d7bf23702000f8ca27fca8e6772b1"


def completion(run: CalibrationRun) -> dict[str, object]:
    event = PlantEvent.objects.get(action="calibration_completed", details__calibration_id=run.pk)
    return dict(event.details)


def test_a_run_superseded_at_claim_records_its_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    run = request_run(system, plant)
    monkeypatch.setattr(training, "production_identity_current", lambda _: False)

    assert training.run_calibration(run.pk, NOW) is False

    run.refresh_from_db()
    assert (run.status, run.lease_token) == ("superseded", None)
    assert run.completed_at is not None
    assert completion(run) == {
        "calibration_id": run.pk,
        "status": "superseded",
        "reason": "production_source_changed",
        "dataset_sha256": "",
    }


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("provider_configuration_is_current", "configuration_changed"),
        ("binding", "binding_changed"),
        ("production_identity_current", "production_source_changed"),
        ("exclusions_changed", "outage_history_changed"),
        (None, None),
    ],
)
def test_a_run_is_superseded_for_the_first_input_that_changed(
    monkeypatch: pytest.MonkeyPatch, change: str | None, reason: str | None
) -> None:
    system, plant = make_plant(monkeypatch)
    run = request_run(system, plant)
    if change == "binding":
        run.binding_id += 1
    elif change is not None:
        monkeypatch.setattr(training, change, lambda *_: change == "exclusions_changed")

    assert training._supersede_reason(run, run.configuration, NOW) == reason


def test_a_run_failed_at_its_attempt_limit_records_its_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    run = request_run(system, plant)
    CalibrationRun.objects.filter(pk=run.pk).update(attempts=CALIBRATION.max_attempts)

    assert training.run_calibration(run.pk, NOW) is False

    run.refresh_from_db()
    assert (run.status, run.last_error) == ("failed", "attempt_limit")
    assert completion(run)["reason"] == "attempt_limit"


def test_a_configuration_revision_completes_open_runs_as_superseded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    scope = (Member(system.member), system.tenant.pk, system.region.pk, plant.pk)
    enabled = set_calibration_automation(Platform(system.admin), *scope[1:], enabled=True)
    run = request_run(system, plant)

    revise_plant(
        *scope,
        PlantParameters(
            production_start=declared_start(plant) - timedelta(days=1),
            name="Changed",
        ),
    )

    run.refresh_from_db()
    assert (run.status, run.completed_at, run.lease_token) == ("superseded", NOW, None)
    assert completion(run)["reason"] == "configuration_changed"
    plant.refresh_from_db()
    assert plant.automatic_calibration_enabled
    assert plant.automatic_calibration_enabled_by_id == enabled.automatic_calibration_enabled_by_id
    assert plant.next_calibration_check_at == enabled.next_calibration_check_at
    assert not PlantEvent.objects.filter(
        plant=plant, action="calibration_automation_disabled"
    ).exists()


@pytest.mark.parametrize(
    ("ahead", "status"), [(timedelta(minutes=1), "pending"), (timedelta(hours=1), "failed")]
)
def test_a_cutoff_ahead_of_the_worker_clock_waits_one_lease_before_failing(
    monkeypatch: pytest.MonkeyPatch, ahead: timedelta, status: str
) -> None:
    system, plant = make_plant(monkeypatch)
    run = request_run(system, plant)
    CalibrationRun.objects.filter(pk=run.pk).update(cutoff_at=NOW + ahead)

    assert training.run_calibration(run.pk, NOW) is False

    run.refresh_from_db()
    assert run.status == status
    assert run.attempts == 0


@pytest.mark.parametrize(
    ("reason", "age", "retried"),
    [
        ("attempt_limit", timedelta(days=1, minutes=1), True),
        ("invalid_cutoff", timedelta(days=1, minutes=1), True),
        ("attempt_limit", timedelta(hours=1), False),
        ("invalid_calibration_data", timedelta(days=3), False),
    ],
)
def test_preparation_retries_a_run_that_failed_without_a_data_error_once_a_day(
    monkeypatch: pytest.MonkeyPatch, reason: str, age: timedelta, retried: bool
) -> None:
    system, plant = make_plant(monkeypatch)
    add_days(system, plant, 1, 7)
    failed = CalibrationRun.objects.get()
    CalibrationRun.objects.filter(pk=failed.pk).update(
        status="failed", last_error=reason, completed_at=NOW - age
    )

    run = prepare_calibration(plant.pk, NOW)

    assert (run is not None) is retried
    if run is not None:
        assert run.input_sha256 == failed.input_sha256


def test_concurrent_workers_claim_a_run_exactly_once(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    run = request_run(system, plant)

    def claim() -> bool:
        return training._claim(run.pk, NOW) is not None

    assert behind_open_transaction(claim, claim) == (True, False)
    run.refresh_from_db()
    assert (run.status, run.attempts) == ("running", 1)


def calibrate(plant: Plant, **options: object) -> None:
    arguments: dict[str, object] = {
        "username": "admin",
        "plant_id": plant.pk,
        "configuration_id": plant.current_configuration_id,
        "start_date": "2026-11-02",
        "end_date": "2026-11-08",
    }
    call_command("calibrate_plant", **(arguments | options))


@pytest.mark.parametrize(
    ("options", "message"),
    [
        (
            {"start_date": "2026-11-07"},
            r"^Calibration refused: Choose a period of 7 to 90 days that ends before today\.$",
        ),
        ({"end_date": "11/08/2026"}, r"^Use ISO dates \(YYYY-MM-DD\)\.$"),
        ({"plant_id": 0}, r"^Plant 0 not found\.$"),
    ],
)
def test_the_calibration_command_names_each_refusal(
    monkeypatch: pytest.MonkeyPatch, options: dict[str, object], message: str
) -> None:
    _, plant = make_plant(monkeypatch)

    with pytest.raises(CommandError, match=message):
        calibrate(plant, **options)

    assert not CalibrationRun.objects.exists()


def test_the_calibration_command_reports_a_run_it_could_not_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, plant = make_plant(monkeypatch)
    monkeypatch.setattr(calibrate_plant, "run_calibration", lambda _: False)

    with pytest.raises(CommandError, match="is held by another worker or waits for its cutoff"):
        calibrate(plant, run=True)

    assert CalibrationRun.objects.get().status == "pending"


def test_an_operator_command_passes_on_a_database_error_that_is_not_a_held_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, plant = make_plant(monkeypatch)

    def broken(*args: object, **kwargs: object) -> None:
        raise OperationalError("connection lost")

    monkeypatch.setattr(calibrate_plant, "request_calibration", broken)

    with pytest.raises(OperationalError, match="connection lost"):
        calibrate(plant)


@pytest.mark.django_db(transaction=True, reset_sequences=True)
def test_prepared_and_requested_runs_keep_their_input_fingerprints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.irradiance import local_day_bounds
    from pyracast.plants.measurement_policy import LEGACY_MEASUREMENT_POLICY, MEASUREMENT_POLICY
    from pyracast.plants.measurements import select_measurements, selection_fingerprint

    system, plant = make_plant(monkeypatch)
    add_days(system, plant, 1, 7)
    prepared = CalibrationRun.objects.get()
    CalibrationRun.objects.filter(pk=prepared.pk).update(status="insufficient", completed_at=NOW)

    requested = request_run(system, plant)

    assert prepared.measurement_selection_policy == MEASUREMENT_POLICY
    assert requested.measurement_selection_policy == MEASUREMENT_POLICY
    assert (prepared.input_sha256, requested.input_sha256) == (PREPARED_SHA256, REQUESTED_SHA256)

    # Recorded v2 golden fingerprints remain reproducible for the exact same pinned rows.
    configuration = plant.current_configuration
    assert configuration is not None
    v2_fingerprints = []
    for run in (prepared, requested):
        start, _ = local_day_bounds(run.window_start, configuration.timezone)
        _, end = local_day_bounds(run.window_end, configuration.timezone)
        rows, _ = select_measurements(
            configuration,
            start,
            end,
            run.cutoff_at,
            observation_id_cutoff=run.observation_id_cutoff,
            code_run=run.code_run,
            policy=LEGACY_MEASUREMENT_POLICY,
        )
        v2_sha, _ = selection_fingerprint(
            configuration, rows, run.cutoff_at, policy=LEGACY_MEASUREMENT_POLICY
        )
        v2_fingerprints.append(v2_sha)
    assert tuple(v2_fingerprints) == (PREPARED_V2_SHA256, REQUESTED_V2_SHA256)


def test_a_requested_and_a_prepared_run_wait_from_their_creation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    add_days(system, plant, 1, 7)
    prepared = CalibrationRun.objects.get()
    CalibrationRun.objects.filter(pk=prepared.pk).update(status="insufficient", completed_at=NOW)

    requested = request_run(system, plant)

    assert (prepared.available_at, requested.available_at) == (NOW, NOW)
    assert (prepared.created_at, requested.created_at) == (NOW, NOW)


def test_requested_and_prepared_runs_pin_the_same_inputs_for_one_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    add_days(system, plant, 1, 7)
    prepared = CalibrationRun.objects.get()
    CalibrationRun.objects.filter(pk=prepared.pk).update(status="insufficient", completed_at=NOW)
    assert plant.current_configuration_id is not None

    requested = request_calibration(
        Platform(system.admin),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        configuration_id=plant.current_configuration_id,
        start_date=date(2026, 11, 1),
        end_date=date(2026, 11, 7),
    )

    pinned = (
        "configuration_id",
        "binding_id",
        "comparison_activation_id",
        "window_start",
        "window_end",
        "cutoff_at",
        "observation_id_cutoff",
        "production_snapshot_ids",
        "measurement_selection_policy",
        "reference_snapshot_ids",
        "incident_revision_ids",
        "input_sha256",
    )
    assert {name: getattr(requested, name) for name in pinned} == {
        name: getattr(prepared, name) for name in pinned
    }
    assert Plant.objects.get(pk=plant.pk).current_configuration_id == requested.configuration_id
