from datetime import date, datetime, timedelta
from typing import Any, cast

import pytest
from django.db import transaction
from django.utils import timezone

from pyracast.accounts.authorization import Member, Platform
from pyracast.errors import DomainError
from pyracast.incidents.models import IncidentRevision, PlantIncident
from pyracast.incidents.operations import finish_incident, save_incident
from pyracast.local_time import local_day_bounds
from pyracast.plants import training
from pyracast.plants.activation import activate_calibration
from pyracast.plants.automation import set_calibration_automation
from pyracast.plants.calibration_data import build_calibration_dataset
from pyracast.plants.calibration_runs import pin_inputs
from pyracast.plants.forecast_archive import prepare_forecast_issuances
from pyracast.plants.incident_policy import exclusions_changed
from pyracast.plants.measurements import select_measurements
from pyracast.plants.models import (
    CalibrationActivation,
    CalibrationRun,
    ForecastIssuance,
    Plant,
    PlantEvent,
    ProductionObservation,
)
from pyracast.plants.numerics import POLICY_VERSION, FitResult, fit_calibration
from pyracast.plants.operations import request_calibration
from pyracast.plants.preparation import prepare_calibration
from tests.support.calibration_automation import evaluated_run
from tests.support.concurrency import paused_in
from tests.support.domain import NOW, ProviderSystem
from tests.support.incident_calibration import incident
from tests.support.plant_operations import (
    make_provider_plant,
    publish_snapshot,
    ready_run,
    request_run,
    snapshot_for,
)
from tests.support.plant_training import history

pytestmark = pytest.mark.django_db(transaction=True)


def _scope(system: ProviderSystem, plant: Plant) -> tuple[Member, int, int, int]:
    return Member(system.member), system.tenant.pk, system.region.pk, plant.pk


def _edit(
    system: ProviderSystem, plant: Plant, outage: PlantIncident, **changes: object
) -> PlantIncident:
    values = {
        "kind": outage.kind,
        "title": outage.title,
        "notes": outage.notes,
        "starts_at": outage.starts_at,
        "ends_at": outage.ends_at,
        "effect": outage.effect,
        "stations_out": outage.stations_out,
        "available_dc_mw": outage.available_dc_mw,
    }
    access, tenant_id, region_id, plant_id = _scope(system, plant)
    return save_incident(
        access,
        tenant_id,
        region_id,
        plant_id,
        incident_id=outage.pk,
        expected_revision=outage.revision,
        **(values | changes),
    )


def _training_night(system: ProviderSystem) -> datetime:
    start, _ = local_day_bounds(date(2026, 11, 4), system.binding.timezone)
    return start


def _reason(run: CalibrationRun) -> str:
    return str(
        PlantEvent.objects.get(
            action="calibration_completed", details__calibration_id=run.pk
        ).details["reason"]
    )


def _calibration_events(plant: Plant) -> list[int]:
    return list(
        PlantEvent.objects.filter(
            plant=plant,
            action__in=("calibration_completed", "calibration_scheduled"),
        )
        .order_by("pk")
        .values_list("pk", flat=True)
    )


def _settled_calibration(
    system: ProviderSystem,
    plant: Plant,
    monkeypatch: pytest.MonkeyPatch,
    *,
    start_date: date | None = None,
) -> CalibrationRun:
    with transaction.atomic():
        history(system, plant)
        if start_date is None:
            run = prepare_calibration(plant.pk)
            assert run is not None
        else:
            assert plant.current_configuration_id is not None
            run = request_calibration(
                Platform(system.admin),
                *_scope(system, plant)[1:],
                configuration_id=plant.current_configuration_id,
                start_date=start_date,
                end_date=date(2026, 11, 8),
            )
    assert training.run_calibration(run.pk, NOW)
    run.refresh_from_db()
    assert run.status == "ready"
    assert run.result["policy_version"] == POLICY_VERSION
    completed_at = run.completed_at
    assert completed_at is not None
    monkeypatch.setattr(timezone, "now", lambda: completed_at)
    activate_calibration(Platform(system.admin), *_scope(system, plant)[1:], run.pk)
    return run


def test_an_unchanged_settled_calibration_does_not_prepare_another_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    run = _settled_calibration(system, plant, monkeypatch)

    assert prepare_calibration(plant.pk) is None
    assert CalibrationRun.objects.get(plant=plant).pk == run.pk


@pytest.mark.parametrize("empty_digest", [False, True], ids=["with-digest", "without-digest"])
def test_an_outage_before_the_first_meter_day_prepares_a_successor(
    monkeypatch: pytest.MonkeyPatch, empty_digest: bool
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    first_day = date(2026, 11, 1)
    start, end = local_day_bounds(first_day, system.binding.timezone)
    run = _settled_calibration(system, plant, monkeypatch, start_date=first_day)
    if empty_digest:
        run.input_sha256 = ""
        run.save(update_fields=("input_sha256",))
    assert not ProductionObservation.objects.filter(plant=plant, starts_at__lt=end).exists()
    assert prepare_calibration(plant.pk) is None

    incident(system, plant, start, start + timedelta(hours=1))

    assert exclusions_changed(run, timezone.now())
    successors = CalibrationRun.objects.filter(plant=plant).exclude(pk=run.pk)
    assert successors.count() == 1
    successor = successors.get()
    assert successor.status == "pending"
    assert successor.window_start == date(2026, 11, 2)


def test_a_run_without_a_digest_keeps_its_pinned_outage_before_the_first_meter_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    first_day = date(2026, 11, 1)
    start, end = local_day_bounds(first_day, system.binding.timezone)
    outage = incident(system, plant, start, start + timedelta(hours=1))
    with transaction.atomic():
        run = _settled_calibration(system, plant, monkeypatch, start_date=first_day)
        run.input_sha256 = ""
        run.save(update_fields=("input_sha256",))
        assert not ProductionObservation.objects.filter(plant=plant, starts_at__lt=end).exists()
        assert run.incident_revision_ids == [outage.revisions.get().pk]
        assert not exclusions_changed(run, timezone.now())

        assert prepare_calibration(plant.pk) is None

    assert CalibrationRun.objects.get(plant=plant).pk == run.pk


def test_changed_outage_evidence_blocks_a_candidate_and_automatic_promotion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    scope = _scope(system, plant)
    set_calibration_automation(Platform(system.admin), *scope[1:], enabled=True)
    run = evaluated_run(system, plant)
    start = _training_night(system)
    incident(system, plant, start, start + timedelta(hours=1))
    with pytest.raises(DomainError) as refusal:
        activate_calibration(Platform(system.admin), *scope[1:], run.pk)

    assert (refusal.value.code, refusal.value.messages) == (
        "outage_history_changed",
        [
            "Outages in its period changed after this calibration was calculated. "
            "Calculate a new calibration."
        ],
    )
    skip = PlantEvent.objects.get(plant=plant, action="calibration_automatic_skipped")
    assert (skip.details["calibration_id"], skip.details["reason"]) == (
        run.pk,
        "outage_history_changed",
    )
    assert not CalibrationActivation.objects.filter(plant=plant).exists()


def test_late_outage_supersedes_fit_preserves_meter_readings_and_cancel_restores_eligibility(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    history(system, plant)
    pending = request_run(system, plant)
    config = plant.current_configuration
    assert config is not None
    start, end = local_day_bounds(date(2026, 11, 4), system.binding.timezone)
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(seconds=10))
    outage = incident(
        system,
        plant,
        start + timedelta(hours=9, minutes=15),
        start + timedelta(hours=9, minutes=45),
    )
    pending.refresh_from_db()
    assert pending.status == "superseded"
    assert _reason(pending) == "outage_history_changed"
    diagnostic = CalibrationRun.objects.get(status="pending")
    assert diagnostic.pk != pending.pk
    assert diagnostic.incident_revision_ids == [outage.revisions.get().pk]
    assert training.run_calibration(diagnostic.pk, timezone.now())
    diagnostic.refresh_from_db()
    assert diagnostic.status == "insufficient"
    assert diagnostic.factor is None
    assert diagnostic.result["valid_days"] == 6
    assert diagnostic.result["included_day_dates"] == [
        f"2026-11-{day:02d}" for day in (2, 3, 5, 6, 7, 8)
    ]
    assert not CalibrationActivation.objects.exists()
    rows, _ = select_measurements(config, start, end, timezone.now())
    assert sum(row.quality == "outage" for row in rows) == 1
    assert not ProductionObservation.objects.exclude(quality="valid").exists()
    old_rows, _ = select_measurements(
        config, start, end, pending.cutoff_at, incident_revision_ids=[]
    )
    assert all(row.quality == "valid" for row in old_rows)
    assert exclusions_changed(pending, timezone.now())
    finish_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=outage.pk,
        expected_revision=1,
        cancel=True,
    )
    replacement = CalibrationRun.objects.get(status="pending")
    assert replacement.pk != pending.pk
    assert replacement.pk != diagnostic.pk
    assert replacement.incident_revision_ids == []
    assert training.run_calibration(replacement.pk, timezone.now())
    replacement.refresh_from_db()
    assert replacement.status == "ready"
    assert replacement.result["valid_days"] == 7
    assert replacement.result["included_day_dates"] == [f"2026-11-{day:02d}" for day in range(2, 9)]
    assert not ProductionObservation.objects.exclude(quality="valid").exists()
    assert not CalibrationActivation.objects.exists()


def test_outage_recorded_while_fitting_prevents_publication(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    history(system, plant)
    run = request_run(system, plant)
    start, _ = local_day_bounds(date(2026, 11, 4), system.binding.timezone)

    def changed(*args: Any, **kwargs: Any) -> FitResult:
        monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(seconds=10))
        incident(system, plant, start + timedelta(hours=9), start + timedelta(hours=10))
        return fit_calibration(*args, **kwargs)

    monkeypatch.setattr(training, "fit_calibration", changed)
    assert not training.run_calibration(run.pk, NOW)
    run.refresh_from_db()
    assert run.status == "superseded"
    assert _reason(run) == "outage_history_changed"
    assert run.dataset_manifest == {}


def test_fit_pins_night_outage_and_ignores_changes_outside_its_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    history(system, plant)
    start, _ = local_day_bounds(date(2026, 11, 4), system.binding.timezone)
    night = incident(system, plant, start, start + timedelta(hours=1))
    run = request_run(system, plant)
    evidence_id = night.revisions.get().pk
    assert run.incident_revision_ids == [evidence_id]
    incident(system, plant, NOW - timedelta(minutes=1), None)
    run.refresh_from_db()
    assert run.status == "pending"
    assert not exclusions_changed(run, NOW)
    assert training.run_calibration(run.pk, NOW)
    run.refresh_from_db()
    assert run.status == "ready"
    assert run.dataset_manifest["incident_revision_ids"] == [evidence_id]
    assert run.dataset_manifest["incident_policy"] == "exclude-whole-overlapping-meter-interval-v1"
    assert run.result["selection"]["unmatched_days"] == []


def test_preparing_an_issuance_keeps_the_calibration_when_outage_evidence_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    scope = _scope(system, plant)
    with transaction.atomic():
        history(system, plant)
        ready = ready_run(system, plant)
        activate_calibration(Platform(system.admin), *scope[1:], ready.pk)
    assert not CalibrationRun.objects.filter(plant=plant, status="pending").exists()
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(days=1))
    target = date(2026, 11, 11)
    source = publish_snapshot(snapshot_for(system, target, collected_at=timezone.now()))
    saved = ForecastIssuance.objects.get(plant=plant, snapshot=source)
    original_payload = saved.payloads["60"]
    assert original_payload["factor"] == 0.5
    start = _training_night(system)
    incident(system, plant, start, start + timedelta(hours=1))

    assert CalibrationRun.objects.get(plant=plant, status="pending").pk != ready.pk
    prepared = prepare_forecast_issuances(source)[0]
    normal = cast(dict[str, Any], prepared.payloads["60"])
    assert prepared.calibration_id == ready.pk
    assert normal["factor"] == 0.5
    assert normal["energy_mwh"] == original_payload["energy_mwh"]
    assert "calibration_evidence_changed" in normal["quality_flags"]
    assert "uncalibrated" not in normal["quality_flags"]
    saved.refresh_from_db()
    assert saved.payloads["60"] == original_payload


def test_replacing_the_calibration_clears_the_changed_evidence_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    scope = _scope(system, plant)
    activate_calibration(Platform(system.admin), *scope[1:], ready_run(system, plant).pk)
    target = date(2026, 11, 10)
    source = publish_snapshot(snapshot_for(system, target, collected_at=NOW))
    start = _training_night(system)
    incident(system, plant, start, start + timedelta(hours=1))
    previous = prepare_forecast_issuances(source)[0]
    assert "calibration_evidence_changed" in cast(
        list[str], previous.payloads["60"]["quality_flags"]
    )

    successor = ready_run(system, plant)
    activate_calibration(Platform(system.admin), *scope[1:], successor.pk)

    outlook = prepare_forecast_issuances(source)[0]
    assert outlook.calibration_id == successor.pk
    assert "calibration_evidence_changed" not in cast(
        list[str], outlook.payloads["60"]["quality_flags"]
    )


def test_the_calibration_in_use_can_be_chosen_again_after_its_evidence_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    scope = _scope(system, plant)
    run = ready_run(system, plant)
    activation = activate_calibration(Platform(system.admin), *scope[1:], run.pk)
    start = _training_night(system)
    incident(system, plant, start, start + timedelta(hours=1))
    assert activate_calibration(Platform(system.admin), *scope[1:], run.pk).pk == activation.pk


def test_a_successor_compares_against_the_factor_still_in_use(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    with transaction.atomic():
        history(system, plant)
        run = ready_run(system, plant)
        activate_calibration(Platform(system.admin), *_scope(system, plant)[1:], run.pk)
    start = _training_night(system)
    incident(system, plant, start, start + timedelta(hours=1))
    successor = CalibrationRun.objects.get(plant=plant, status="pending")

    assert build_calibration_dataset(successor, successor.configuration).incumbent_factor == 0.5


def test_an_issuance_keeps_its_payload_and_scenario_after_later_outage_edits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    ready = ready_run(system, plant)
    scope = _scope(system, plant)
    activate_calibration(Platform(system.admin), *scope[1:], ready.pk)
    target = date(2026, 11, 10)
    outage = incident(system, plant, NOW - timedelta(hours=1), None)
    source = publish_snapshot(snapshot_for(system, target, collected_at=NOW))
    saved = ForecastIssuance.objects.get(snapshot=source)
    assert saved.outage_scenarios["60"] is not None
    frozen = ForecastIssuance.objects.values().get(pk=saved.pk)
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(days=2))
    finish_incident(
        *scope, incident_id=outage.pk, expected_revision=1, ends_at=NOW + timedelta(hours=1)
    )
    start = _training_night(system)
    incident(system, plant, start, start + timedelta(hours=1))
    assert exclusions_changed(ready, timezone.now())

    saved.refresh_from_db()
    assert saved.factor == 0.5
    assert saved.calibration_id == ready.pk
    assert "calibration_evidence_changed" not in saved.payloads["60"]["quality_flags"]
    assert ForecastIssuance.objects.values().get(pk=saved.pk) == frozen


def test_pinned_outage_replay_keeps_the_original_meter_interval_labels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    history(system, plant)
    start = _training_night(system)
    outage = incident(system, plant, start, start + timedelta(hours=1))
    run = request_run(system, plant)
    configuration = run.configuration
    end = start + timedelta(days=1)
    original, _ = select_measurements(configuration, start, end, NOW)
    assert sum(row.quality == "outage" for row in original) == 1
    finish_incident(*_scope(system, plant), incident_id=outage.pk, expected_revision=1, cancel=True)

    current, _ = select_measurements(configuration, start, end, NOW)
    replayed, _ = select_measurements(
        configuration, start, end, run.cutoff_at, incident_revision_ids=run.incident_revision_ids
    )
    assert all(row.quality == "valid" for row in current)
    assert replayed == original


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({"title": "Updated title"}, id="title"),
        pytest.param({"notes": "Updated notes"}, id="notes"),
        pytest.param({"kind": "grid"}, id="kind"),
        pytest.param({"effect": "unknown"}, id="effect"),
    ],
)
def test_editing_outage_details_keeps_the_open_run_and_the_factor_in_use(
    monkeypatch: pytest.MonkeyPatch, changes: dict[str, object]
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    start = _training_night(system)
    outage = incident(system, plant, start, start + timedelta(hours=1))
    ready = _settled_calibration(system, plant, monkeypatch)
    pending = request_run(system, plant)
    target = date(2026, 11, 10)
    source = publish_snapshot(snapshot_for(system, target, collected_at=timezone.now()))
    previous = prepare_forecast_issuances(source)[0]
    assert previous.calibration_id == ready.pk
    events = _calibration_events(plant)

    updated = _edit(system, plant, outage, **changes)

    assert updated.revision == 2
    pending.refresh_from_db()
    assert pending.status == "pending"
    assert CalibrationRun.objects.filter(plant=plant).count() == 2
    assert _calibration_events(plant) == events
    outlook = prepare_forecast_issuances(source)[0]
    assert outlook.calibration_id == ready.pk
    assert outlook.payloads["60"] == previous.payloads["60"]


@pytest.mark.parametrize("empty_digest", [False, True])
def test_editing_an_outage_title_does_not_duplicate_a_settled_run(
    monkeypatch: pytest.MonkeyPatch, empty_digest: bool
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    start = _training_night(system)
    outage = incident(system, plant, start, start + timedelta(hours=1))
    ready = _settled_calibration(system, plant, monkeypatch)
    if empty_digest:
        ready.input_sha256 = ""
        ready.save(update_fields=("input_sha256",))
    events = _calibration_events(plant)
    assert prepare_calibration(plant.pk) is None

    _edit(system, plant, outage, title="Updated title")

    assert prepare_calibration(plant.pk) is None
    assert CalibrationRun.objects.get(plant=plant).pk == ready.pk
    assert _calibration_events(plant) == events


def test_an_outage_title_edit_leaves_a_ready_candidate_activatable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    start = _training_night(system)
    outage = incident(system, plant, start, start + timedelta(hours=1))
    run = ready_run(system, plant)

    _edit(system, plant, outage, title="Updated title")

    assert (
        activate_calibration(
            Platform(system.admin), *_scope(system, plant)[1:], run.pk
        ).calibration_id
        == run.pk
    )


def test_ending_an_outage_after_the_calibration_window_does_not_prepare_a_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    _, end = local_day_bounds(date(2026, 11, 8), system.binding.timezone)
    outage = incident(system, plant, end - timedelta(hours=1), None)
    ready = _settled_calibration(system, plant, monkeypatch)
    assert ready.window_end == date(2026, 11, 8)
    pending = request_run(system, plant)
    assert pending.window_end == ready.window_end
    events = _calibration_events(plant)

    finish_incident(
        *_scope(system, plant),
        incident_id=outage.pk,
        expected_revision=1,
        ends_at=end + timedelta(hours=1),
    )

    pending.refresh_from_db()
    assert pending.status == "pending"
    assert CalibrationRun.objects.filter(plant=plant).count() == 2
    assert CalibrationActivation.objects.get(plant=plant).calibration_id == ready.pk
    assert not exclusions_changed(ready, timezone.now())
    assert _calibration_events(plant) == events


def test_the_fingerprint_tracks_outage_periods_across_revisions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    history(system, plant)
    configuration = plant.current_configuration
    assert configuration is not None
    start = _training_night(system)
    outage = incident(system, plant, start, start + timedelta(minutes=20))
    watermark = ProductionObservation.objects.latest("pk").pk

    before = pin_inputs(configuration, date(2026, 11, 2), date(2026, 11, 8), NOW, watermark)
    updated = _edit(system, plant, outage, title="Updated title")
    renamed = pin_inputs(configuration, date(2026, 11, 2), date(2026, 11, 8), NOW, watermark)
    _edit(system, plant, updated, ends_at=start + timedelta(minutes=40))
    moved = pin_inputs(configuration, date(2026, 11, 2), date(2026, 11, 8), NOW, watermark)

    assert before.incident_revision_ids != renamed.incident_revision_ids
    assert before.input_sha256 == renamed.input_sha256
    assert moved.input_sha256 != renamed.input_sha256


def test_an_outage_write_waits_for_fit_publication_and_prepares_one_successor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    history(system, plant)
    run = request_run(system, plant)
    start = _training_night(system)

    published, outage = paused_in(
        monkeypatch,
        training,
        "_holds_lease",
        lambda: training.run_calibration(run.pk, NOW),
        lambda: incident(system, plant, start, start + timedelta(hours=1)),
        require_blocking=True,
    )

    run.refresh_from_db()
    assert published
    assert run.status == "ready"
    successor = CalibrationRun.objects.exclude(pk=run.pk).get(plant=plant)
    assert successor.status == "pending"
    assert successor.incident_revision_ids == [outage.revisions.get().pk]


@pytest.mark.parametrize("change_period", [False, True], ids=["title", "period"])
def test_a_fit_waits_for_the_outage_revision_before_checking_its_evidence(
    monkeypatch: pytest.MonkeyPatch, change_period: bool
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    history(system, plant)
    start = _training_night(system)
    outage = incident(system, plant, start, start + timedelta(hours=1))
    run = request_run(system, plant)
    changes = (
        {"ends_at": start + timedelta(hours=2)} if change_period else {"title": "Updated title"}
    )

    revised, published = paused_in(
        monkeypatch,
        IncidentRevision.objects,
        "create",
        lambda: _edit(system, plant, outage, **changes),
        lambda: training.run_calibration(run.pk, NOW),
        after=True,
        require_blocking=True,
    )

    assert revised.revision == 2
    run.refresh_from_db()
    if change_period:
        assert run.status == "superseded"
        assert _reason(run) == "outage_history_changed"
        assert not published
    else:
        assert run.status == "ready"
        assert published
