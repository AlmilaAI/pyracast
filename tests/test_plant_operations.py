from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from threading import Barrier
from typing import Any, cast
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import close_old_connections, connection
from django.test import Client
from django.utils import timezone

from pyracast.accounts.acting import ActingRole
from pyracast.accounts.authorization import ActedBy, Member, Platform
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.errors import DomainError
from pyracast.forecasts.history import HISTORY_SELECTION_POLICY
from pyracast.forecasts.validation import validate_binding
from pyracast.metering.code_state import workspace_code_state
from pyracast.metering.models import EpiasConnection, PlantCodeProposal
from pyracast.metering.plant_codes import propose_code, remove_code
from pyracast.plants.activation import activate_calibration, reset_calibration
from pyracast.plants.capacity import Values
from pyracast.plants.models import (
    CalibrationActivation,
    CalibrationRun,
    Plant,
    PlantCapacityRow,
    PlantConfiguration,
    PlantEvent,
    PlantSubmission,
    ProductionObservation,
)
from pyracast.plants.operations import (
    StaleParametersError,
    create_plant,
    request_calibration,
    revise_plant,
    revise_plant_outcome,
)
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.production_changes import (
    ObservationImportResult,
    ObservationInput,
    ProductionChange,
    change_production,
)
from pyracast.regions.models import AuditEvent, Region
from tests.support.approvals import approve_region
from tests.support.domain import (
    NOW,
    FakeAdapter,
    System,
    declared_start,
    make_system,
    plant_today,
)
from tests.support.errors import raises_code
from tests.support.plant_operations import make_plant, ready_run, request_run, saved_actuals
from tests.support.production_files import enter_observations

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("policy", ["regularized-huber-v1", "regularized-huber-v2"])
def test_older_policy_ready_candidate_cannot_be_activated(
    monkeypatch: pytest.MonkeyPatch, policy: str
) -> None:
    system, plant = make_plant(monkeypatch)
    run = ready_run(system, plant)
    run.result["policy_version"] = policy
    run.save(update_fields=("result",))
    with pytest.raises(DomainError) as refusal:
        activate_calibration(
            Platform(system.admin), system.tenant.pk, system.region.pk, plant.pk, run.pk
        )
    assert refusal.value.code == "calibration_not_activatable"
    assert not CalibrationActivation.objects.exists()


def test_ready_candidate_cannot_replace_a_changed_incumbent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    run = ready_run(system, plant)
    reset = reset_calibration(Platform(system.admin), system.tenant.pk, system.region.pk, plant.pk)
    with pytest.raises(DomainError) as refusal:
        activate_calibration(
            Platform(system.admin), system.tenant.pk, system.region.pk, plant.pk, run.pk
        )
    assert (refusal.value.code, refusal.value.messages) == (
        "incumbent_changed",
        [
            "The calibration in use changed after this one was calculated. "
            "Calculate a new calibration."
        ],
    )
    assert CalibrationActivation.objects.get().pk == reset.pk


def test_manual_request_pins_current_activation(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    incumbent = ready_run(system, plant)
    activation = activate_calibration(
        Platform(system.admin), system.tenant.pk, system.region.pk, plant.pk, incumbent.pk
    )
    run = request_run(system, plant)
    assert run.comparison_activation_id == activation.pk
    assert request_run(system, plant).comparison_activation_id == activation.pk


def test_concurrent_candidates_cannot_both_replace_the_same_incumbent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    candidates = (ready_run(system, plant), ready_run(system, plant))
    barrier = Barrier(2)

    def activate(run: CalibrationRun) -> int | None:
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            try:
                return activate_calibration(
                    Platform(system.admin), system.tenant.pk, system.region.pk, plant.pk, run.pk
                ).pk
            except ValidationError:
                return None
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        activations = list(pool.map(activate, candidates))
    assert sum(value is not None for value in activations) == 1
    assert CalibrationActivation.objects.count() == 1


@pytest.mark.parametrize(
    "manifest",
    [
        {},
        {"selection_policy": "first-available-day-ahead-v1", "source_kind": "forecast"},
        {"selection_policy": HISTORY_SELECTION_POLICY, "source_kind": "forecast"},
        {
            "selection_policy": "latest-complete-estimated-actuals-v2",
            "source_kind": "estimated_actuals",
        },
    ],
)
def test_forecast_calibration_cannot_be_newly_activated(
    monkeypatch: pytest.MonkeyPatch, manifest: dict[str, str]
) -> None:
    system, plant = make_plant(monkeypatch)
    run = ready_run(system, plant)
    run.dataset_manifest = manifest
    run.save(update_fields=("dataset_manifest",))
    with pytest.raises(DomainError) as refusal:
        activate_calibration(
            Platform(system.admin), system.tenant.pk, system.region.pk, plant.pk, run.pk
        )
    assert (refusal.value.code, refusal.value.messages) == (
        "calibration_not_activatable",
        ["Only a calculated calibration that was checked on test days can be used."],
    )
    assert not CalibrationActivation.objects.exists()


def test_configuration_revision_and_activation_history(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    assert plant.current_configuration_id is not None
    first = PlantConfiguration.objects.get(pk=plant.current_configuration_id)
    run = ready_run(system, plant)
    activation = activate_calibration(
        Platform(system.admin), system.tenant.pk, system.region.pk, plant.pk, run.pk
    )
    assert (
        activate_calibration(
            Platform(system.admin), system.tenant.pk, system.region.pk, plant.pk, run.pk
        ).pk
        == activation.pk
    )
    reset = reset_calibration(Platform(system.admin), system.tenant.pk, system.region.pk, plant.pk)
    assert reset.calibration_id is None
    assert (
        reset_calibration(Platform(system.admin), system.tenant.pk, system.region.pk, plant.pk).pk
        == reset.pk
    )
    pending = request_run(system, plant)
    revised = revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(
            production_start=declared_start(plant) - timedelta(days=1),
            name="New",
        ),
    )
    pending.refresh_from_db()
    first.refresh_from_db()
    assert pending.status == "superseded"
    assert PlantCapacityRow.objects.get(capacity__plant=plant).dc_capacity_mw == 130
    assert revised.current_configuration is not None
    assert revised.current_configuration.revision == 2
    assert CalibrationActivation.objects.count() == 2
    assert PlantEvent.objects.filter(action="configuration_created").count() == 2


@pytest.mark.parametrize(
    "arguments",
    [
        {"name": " "},
        {"name": "x" * 201},
        {"measurement_basis": "dc"},
    ],
)
def test_invalid_configuration_is_atomic(
    monkeypatch: pytest.MonkeyPatch, arguments: dict[str, Any]
) -> None:
    system, plant = make_plant(monkeypatch)
    values: dict[str, Any] = {
        "name": "Plant",
        "production_start": declared_start(plant),
    }
    values.update(arguments)
    with pytest.raises(ValidationError):
        create_plant(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            PlantParameters(**values),
            Values(100, 130),
        )
    with pytest.raises(ValidationError):
        revise_plant(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            PlantParameters(**values),
        )
    assert Plant.objects.count() == PlantConfiguration.objects.count() == 1


def test_declaration_revisions_keep_the_previously_saved_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    initial = plant.current_configuration
    assert initial is not None
    assert (initial.measurement_basis, initial.eic) == ("net_export", "")
    start = initial.production_start - timedelta(days=1)
    first_edit = revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(
            name="Fixed",
            production_start=start,
            measurement_basis="net_export",
        ),
    ).current_configuration
    assert first_edit is not None
    assert (first_edit.production_start, first_edit.measurement_basis, first_edit.eic) == (
        start,
        "net_export",
        "",
    )
    second_edit = revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(name="Tracking", production_start=start, measurement_basis="ac_generation"),
    ).current_configuration
    assert second_edit is not None
    assert (second_edit.production_start, second_edit.measurement_basis, second_edit.eic) == (
        start,
        "ac_generation",
        "",
    )
    row = PlantCapacityRow.objects.get(capacity__plant=plant)
    assert row.export_limit_mw == 100
    assert row.inverter_capacity_mw is None
    initial.refresh_from_db()
    first_edit.refresh_from_db()
    assert (initial.measurement_basis, initial.eic) == ("net_export", "")
    assert (first_edit.production_start, first_edit.measurement_basis, first_edit.eic) == (
        start,
        "net_export",
        "",
    )


def test_tenant_and_binding_boundaries(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    stranger = User.objects.create(username="stranger")
    other = Tenant.objects.create(name="Other")
    Membership.objects.create(user=stranger, tenant=other, role=WorkspaceRole.ADMIN)
    with pytest.raises(PermissionDenied):
        create_plant(
            Member(stranger),
            system.tenant.pk,
            system.region.pk,
            PlantParameters(production_start=plant_today(), name="X"),
            Values(1, 1),
        )
    with pytest.raises(Region.DoesNotExist):
        revise_plant(
            Member(stranger),
            other.pk,
            system.region.pk,
            plant.pk,
            PlantParameters(production_start=declared_start(plant), name="X"),
        )
    Region.objects.filter(pk=system.region.pk).update(status="suspended")
    with pytest.raises(ValidationError):
        create_plant(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            PlantParameters(production_start=plant_today(), name="X"),
            Values(1, 1),
        )
    with pytest.raises(ValidationError):
        request_run(system, plant)
    Region.objects.filter(pk=system.region.pk).update(approved_binding=None)
    with pytest.raises(ValidationError):
        create_plant(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            PlantParameters(production_start=plant_today(), name="X"),
            Values(1, 1),
        )


def test_observation_replay_units_zero_and_atomic_overlap(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    assert plant.current_configuration_id is not None
    start = NOW - timedelta(days=2)
    saved_actuals(system, start.astimezone(ZoneInfo(system.binding.timezone)).date())
    item = ObservationInput(start, start + timedelta(hours=1), Decimal(0))
    arguments: dict[str, Any] = dict(
        configuration_id=plant.current_configuration_id, unit="kWh", observations=[item]
    )
    first = enter_observations(
        Member(system.member), system.tenant.pk, system.region.pk, plant.pk, **arguments
    )
    stamp = ProductionObservation.objects.get().created_at
    replay = enter_observations(
        Member(system.member), system.tenant.pk, system.region.pk, plant.pk, **arguments
    )
    assert first["created"] == replay["existing"] == 1
    assert ProductionObservation.objects.get().created_at == stamp
    second = ObservationInput(start + timedelta(hours=1), start + timedelta(hours=2), Decimal(500))
    conflict = ObservationInput(
        start + timedelta(minutes=30), start + timedelta(minutes=60), Decimal(1)
    )
    with pytest.raises(ValidationError):
        enter_observations(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            configuration_id=plant.current_configuration_id,
            unit="kWh",
            observations=[second, conflict],
        )
    assert ProductionObservation.objects.count() == 1
    enter_observations(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        configuration_id=plant.current_configuration_id,
        unit="kWh",
        observations=[second],
    )
    assert ProductionObservation.objects.latest("starts_at").energy_mwh == 0.5


def test_new_configuration_accepts_old_meter_history_and_future_batch_rolls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system = make_system(approved=True)
    start = NOW - timedelta(days=7)
    history_day = start.astimezone(ZoneInfo(system.binding.timezone)).date()
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=history_day, name="New"),
        Values(130, 130, history_day),
    )
    configuration = plant.current_configuration
    assert configuration is not None
    assert configuration.created_at == NOW
    saved_actuals(system, history_day)
    past = ObservationInput(start, start + timedelta(hours=1), Decimal(26))
    future = ObservationInput(NOW, NOW + timedelta(hours=1), Decimal(26))
    with pytest.raises(ValidationError, match="already ended"):
        enter_observations(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            configuration_id=configuration.pk,
            unit="MWh",
            observations=[past, future],
        )
    assert not ProductionObservation.objects.exists()
    assert not PlantEvent.objects.filter(action="observations_imported").exists()
    result = enter_observations(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        configuration_id=configuration.pk,
        unit="MWh",
        observations=[past],
    )
    assert result["created"] == 1
    observation = ProductionObservation.objects.get()
    assert observation.ends_at < configuration.created_at
    assert observation.created_at == NOW


@pytest.mark.parametrize(
    "case",
    [
        "unit",
        "empty",
        "large",
        "naive",
        "duration",
        "future",
        "alignment",
        "midnight",
        "negative",
        "bool",
        "infinite",
        "quality",
        "source",
        "long_source",
    ],
)
def test_invalid_observations(monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    system, plant = make_plant(monkeypatch)
    assert plant.current_configuration_id is not None
    start = NOW - timedelta(days=1)
    end, value, quality, source, unit = (
        start + timedelta(hours=1),
        Decimal(0),
        "valid",
        "operator",
        "MWh",
    )
    if case == "naive":
        start = start.replace(tzinfo=None)
    elif case == "duration":
        end += timedelta(minutes=30)
    elif case == "future":
        start, end = NOW, NOW + timedelta(hours=1)
    elif case == "alignment":
        start, end = start + timedelta(minutes=1), end + timedelta(minutes=1)
    elif case == "midnight":
        start = datetime(2026, 11, 7, 20, 30, tzinfo=UTC)
        end = start + timedelta(hours=1)
    elif case in {"negative", "bool", "infinite"}:
        value = {
            "negative": Decimal("-1"),
            "bool": cast(Any, True),
            "infinite": Decimal("inf"),
        }[case]
    elif case == "quality":
        quality = "untrusted"
    elif case in {"source", "long_source"}:
        source = " " if case == "source" else "x" * 201
    elif case == "unit":
        unit = "MW"
    records = [ObservationInput(start, end, value, quality, source)]
    if case == "empty":
        records = []
    elif case == "large":
        records *= 2001
    with pytest.raises(ValidationError):
        enter_observations(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            configuration_id=plant.current_configuration_id,
            unit=unit,
            observations=records,
        )
    assert not ProductionObservation.objects.exists()


def test_calibration_request_bounds_dedup_and_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    run = request_run(system, plant)
    assert request_run(system, plant).pk == run.pk
    assert plant.current_configuration_id is not None
    for config_id, start, end in [
        (0, date(2026, 11, 2), date(2026, 11, 8)),
        (plant.current_configuration_id, date(2026, 11, 2), date(2026, 11, 9)),
        (plant.current_configuration_id, date(2026, 11, 5), date(2026, 11, 8)),
        (plant.current_configuration_id, date(2026, 11, 1), date(2026, 11, 8)),
    ]:
        with pytest.raises(ValidationError):
            request_calibration(
                Platform(system.admin),
                system.tenant.pk,
                system.region.pk,
                plant.pk,
                configuration_id=config_id,
                start_date=start,
                end_date=end,
            )
    with pytest.raises(ValidationError):
        activate_calibration(
            Platform(system.admin), system.tenant.pk, system.region.pk, plant.pk, run.pk
        )


def test_concurrent_observation_replay_is_one_row(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    saved_actuals(system, (NOW - timedelta(days=1)).date())
    barrier = Barrier(2)
    configuration_id = plant.current_configuration_id
    assert configuration_id is not None

    def upload() -> ObservationImportResult:
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return enter_observations(
                Member(system.member),
                system.tenant.pk,
                system.region.pk,
                plant.pk,
                configuration_id=configuration_id,
                unit="MWh",
                observations=[
                    ObservationInput(NOW - timedelta(days=1), NOW - timedelta(hours=23), Decimal(0))
                ],
            )
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: upload(), range(2)))
    assert sorted(result["created"] for result in results) == [0, 1]
    assert ProductionObservation.objects.count() == 1


def test_configless_plant_cannot_activate_and_historical_imports_keep_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    other_region = Region.objects.create(
        tenant=system.tenant, name="Unfinished", latitude=41, longitude=29, timezone="UTC"
    )
    unfinished = Plant.objects.create(region=other_region, name="Unfinished")
    with raises_code("configuration_unavailable"):
        reset_calibration(Platform(system.admin), system.tenant.pk, other_region.pk, unfinished.pk)
    old_id = plant.current_configuration_id
    assert old_id is not None
    observation = ObservationInput(NOW - timedelta(days=1), NOW - timedelta(hours=23), Decimal(0))
    saved_actuals(system, (NOW - timedelta(days=1)).date())
    enter_observations(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        configuration_id=old_id,
        unit="MWh",
        observations=[observation],
    )
    revised = revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(
            production_start=declared_start(plant) - timedelta(days=1),
            name="Revised",
        ),
    )
    enter_observations(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        configuration_id=old_id,
        unit="MWh",
        observations=[observation],
    )
    saved = ProductionObservation.objects.get()
    assert saved.configuration_id == old_id
    assert saved.created_at == NOW
    assert revised.current_configuration_id is not None
    reimported = enter_observations(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        configuration_id=revised.current_configuration_id,
        unit="MWh",
        observations=[observation],
    )
    assert reimported == {"created": 0, "existing": 1, "count": 1, "ids": [saved.pk]}
    with raises_code("production_revision_changed"):
        change_production(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            configuration_id=revised.current_configuration_id,
            unit="MWh",
            changes=[
                ProductionChange(
                    NOW - timedelta(days=1), NOW - timedelta(hours=23), None, "set", Decimal(1)
                )
            ],
        )


def test_concurrent_calibration_requests_share_one_durable_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    barrier = Barrier(2)

    def enqueue() -> int:
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return request_run(system, plant).pk
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        ids = list(pool.map(lambda _: enqueue(), range(2)))
    assert len(set(ids)) == 1
    assert CalibrationRun.objects.count() == 1


def test_identical_save_keeps_configuration_calibration_and_jobs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.models import EpiasCollectionJob
    from tests.support.metering import connected

    system, plant, _ = connected(monkeypatch)
    configuration_id = plant.current_configuration_id
    Plant.objects.filter(pk=plant.pk).update(
        automatic_calibration_enabled=True,
        automatic_calibration_enabled_by=system.member,
        next_calibration_check_at=NOW,
    )
    pending = request_run(system, plant)
    jobs = EpiasCollectionJob.objects.count()
    events = PlantEvent.objects.count()
    saved = revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(production_start=declared_start(plant), name=" Plant "),
    )
    plant.refresh_from_db()
    pending.refresh_from_db()
    assert saved.current_configuration_id == plant.current_configuration_id == configuration_id
    assert (
        plant.automatic_calibration_enabled,
        plant.automatic_calibration_enabled_by_id,
        plant.next_calibration_check_at,
    ) == (True, system.member.pk, NOW)
    assert pending.status == "pending"
    assert PlantConfiguration.objects.count() == 1
    assert EpiasCollectionJob.objects.count() == jobs
    assert PlantEvent.objects.count() == events


def test_rename_only_updates_plant_and_region_names(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    configuration_id = plant.current_configuration_id
    renamed = revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(production_start=declared_start(plant), name=" Renamed "),
    )
    system.region.refresh_from_db()
    assert (renamed.name, system.region.name) == ("Renamed", "Renamed")
    assert renamed.current_configuration_id == configuration_id
    assert PlantConfiguration.objects.count() == 1
    assert PlantEvent.objects.filter(action="configuration_created").count() == 1
    event = PlantEvent.objects.get(action="plant_renamed")
    assert (event.actor_id, event.details) == (system.member.pk, {"old": "Plant", "new": "Renamed"})
    renamed_region = AuditEvent.objects.get(action="region_renamed")
    assert (renamed_region.actor_id, renamed_region.region_id, renamed_region.revision) == (
        system.member.pk,
        system.region.pk,
        system.region.revision,
    )


def test_plant_put_unchanged_returns_same_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    client = Client()
    client.force_login(system.member)
    path = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/"
    response = client.put(
        path,
        {
            "name": "Plant",
            "expected_revision": 1,
            "production_start": declared_start(plant),
        },
        content_type="application/json",
    )
    assert response.status_code == 200
    assert response.json()["current_configuration"]["id"] == plant.current_configuration_id
    assert response.json()["current_configuration"]["revision"] == 1
    assert PlantConfiguration.objects.count() == 1


def _set_stale_location_revision(system: System, plant: Plant) -> dict[str, Any]:
    assert plant.current_configuration_id is not None
    PlantConfiguration.objects.filter(pk=plant.current_configuration_id).update(
        region_revision=system.region.revision + 1
    )
    return {}


CONFIGURATION_FIELDS_OUTSIDE_SAVE = {
    "id",
    "plant",
    "region",
    "latitude",
    "longitude",
    "timezone",
    "binding",
    "revision",
    "eic",
    "code_run",
    "created_by",
    "created_at",
}
CONFIGURATION_FIELD_CHANGES: dict[str, Callable[[System, Plant], dict[str, Any]]] = {
    "region_revision": _set_stale_location_revision,
    "production_start": lambda system, plant: {
        "production_start": declared_start(plant) - timedelta(days=1)
    },
    "measurement_basis": lambda system, plant: {"measurement_basis": "ac_generation"},
}


@pytest.mark.parametrize(
    "field",
    [
        field.name
        for field in PlantConfiguration._meta.concrete_fields
        if field.name not in CONFIGURATION_FIELDS_OUTSIDE_SAVE
    ],
)
def test_a_change_of_any_saved_configuration_field_creates_a_revision(
    monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    system, plant = make_plant(monkeypatch)
    submission: dict[str, Any] = {
        "name": "Plant",
        "production_start": declared_start(plant),
    }
    base = revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(**submission),
    )
    assert base.current_configuration is not None
    submission.update(CONFIGURATION_FIELD_CHANGES[field](system, base))
    revised = revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(**submission),
    )
    configuration = revised.current_configuration
    assert configuration is not None
    assert configuration.revision == base.current_configuration.revision + 1
    assert configuration.binding_id == system.binding.pk
    for name, value in submission.items():
        if name != "name":
            assert getattr(configuration, name) == value


def test_rename_to_the_region_name_leaves_the_region_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    renamed = revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(production_start=declared_start(plant), name="Site"),
    )
    assert renamed.name == "Site"
    assert PlantEvent.objects.get(action="plant_renamed").details == {"old": "Plant", "new": "Site"}
    assert not AuditEvent.objects.filter(action="region_renamed").exists()


SUBMISSION_FIELDS_OUTSIDE_SAVE = {
    "id",
    "plant",
    "submitted_by",
    "base_configuration",
    "created_at",
    "updated_at",
}


def pending_submission(system: System) -> tuple[Plant, dict[str, Any]]:
    submission: dict[str, Any] = {
        "name": "Plant",
        "production_start": plant_today(),
    }
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(**submission),
        Values(100, 130),
    )
    assert plant.current_configuration_id is None
    return plant, submission


def second_workspace_admin(system: System) -> User:
    user = User.objects.create(username="second")
    Membership.objects.filter(tenant=system.tenant, role=WorkspaceRole.ADMIN).update(user=user)
    return user


def test_identical_pending_save_keeps_submission_attribution_and_events() -> None:
    system = make_system()
    plant, submission = pending_submission(system)
    other = second_workspace_admin(system)
    events = PlantEvent.objects.count()
    revise_plant(
        Member(other), system.tenant.pk, system.region.pk, plant.pk, PlantParameters(**submission)
    )
    saved = PlantSubmission.objects.get(plant=plant)
    assert saved.submitted_by_id == system.member.pk
    assert PlantEvent.objects.count() == events


def test_rename_only_pending_save_renames_plant_and_region_without_resubmitting() -> None:
    system = make_system()
    plant, submission = pending_submission(system)
    other = second_workspace_admin(system)
    revise_plant(
        Member(other),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(**{**submission, "name": " New "}),
    )
    plant.refresh_from_db()
    system.region.refresh_from_db()
    assert (plant.name, system.region.name) == ("New", "New")
    assert PlantSubmission.objects.get(plant=plant).submitted_by_id == system.member.pk
    assert not PlantEvent.objects.filter(action="submission_saved", actor=other).exists()
    event = PlantEvent.objects.get(action="plant_renamed")
    assert (event.actor_id, event.details) == (other.pk, {"old": "Plant", "new": "New"})
    assert AuditEvent.objects.get(action="region_renamed").actor_id == other.pk


@pytest.mark.parametrize(
    "field",
    [
        field.name
        for field in PlantSubmission._meta.concrete_fields
        if field.name not in SUBMISSION_FIELDS_OUTSIDE_SAVE
    ],
)
def test_a_change_of_any_submitted_field_resubmits(field: str) -> None:
    system = make_system()
    plant, submission = pending_submission(system)
    other = second_workspace_admin(system)
    submission.update(CONFIGURATION_FIELD_CHANGES[field](system, plant))
    revise_plant(
        Member(other), system.tenant.pk, system.region.pk, plant.pk, PlantParameters(**submission)
    )
    saved = PlantSubmission.objects.get(plant=plant)
    assert saved.submitted_by_id == other.pk
    assert PlantEvent.objects.filter(action="submission_saved", actor=other).count() == 1
    for name, value in submission.items():
        if name != "name":
            assert getattr(saved, name) == value


COMPARED_CONFIGURATION_FIELDS = [
    "binding",
    "latitude",
    "longitude",
    "timezone",
    "production_start",
    "eic",
    "measurement_basis",
]


def configuration_events(plant: Plant) -> list[tuple[object, int | None]]:
    return [
        (event.details.get("changed_fields"), event.actor_id)
        for event in PlantEvent.objects.filter(
            plant=plant, action="configuration_created"
        ).order_by("pk")
    ]


def save_as_member(system: System, plant: Plant, parameters: PlantParameters) -> Plant:
    return revise_plant(
        Member(system.member), system.tenant.pk, system.region.pk, plant.pk, parameters
    )


def test_each_configuration_event_names_the_fields_its_save_changed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace

    from pyracast.connections.models import SiteBinding

    system, plant = make_plant(monkeypatch)
    parameters = PlantParameters(production_start=declared_start(plant), name="Plant")
    save_as_member(system, plant, parameters)
    changed_basis = replace(parameters, measurement_basis="ac_generation")
    revised = save_as_member(system, plant, changed_basis)
    assert revised.current_configuration_id is not None
    replacement = SiteBinding.objects.get(pk=system.binding.pk)
    replacement.pk = None
    replacement.site_id = "replacement"
    replacement.region_revision = system.region.revision + 1
    replacement.save()
    Region.objects.filter(pk=system.region.pk).update(
        revision=replacement.region_revision,
        approved_revision=replacement.region_revision,
        approved_binding=replacement,
    )
    save_as_member(system, plant, changed_basis)

    assert configuration_events(plant) == [
        (COMPARED_CONFIGURATION_FIELDS, system.member.pk),
        (["measurement_basis"], system.member.pk),
        (["binding"], system.member.pk),
    ]


def test_a_workspace_code_removal_disconnects_the_meter_with_its_cause_and_person(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.support.metering import PROVIDER_PLANT, connect

    system, plant = make_plant(monkeypatch, eic=PROVIDER_PLANT.eic or "")
    connect(plant, system.admin)
    version = workspace_code_state(plant).version

    def fail_later(*_arguments: Any, **_kwargs: Any) -> None:
        raise RuntimeError("after the events")

    monkeypatch.setattr("pyracast.metering.plant_codes.record_plant_event", fail_later)
    with pytest.raises(RuntimeError):
        remove_code(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            code=PROVIDER_PLANT.eic or "",
            expected_version=version,
        )
    assert not PlantEvent.objects.filter(
        action__in=("epias_disconnected", "plant_code_removed"), plant=plant
    ).exists()
    assert len(configuration_events(plant)) == 1
    assert EpiasConnection.objects.get(plant=plant).enabled

    monkeypatch.undo()
    remove_code(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        code=PROVIDER_PLANT.eic or "",
        expected_version=version,
    )

    event = PlantEvent.objects.get(plant=plant, action="epias_disconnected")
    assert (event.actor_id, event.details["origin"], event.details["cause"]) == (
        system.member.pk,
        "workspace",
        "code_removed",
    )
    assert not EpiasConnection.objects.get(plant=plant).reconnect_required


def test_every_access_names_who_acted_and_in_which_role(monkeypatch: pytest.MonkeyPatch) -> None:
    from pyracast.accounts.authorization import Support, VisitAct
    from pyracast.accounts.models import SupportVisit

    system, _ = make_plant(monkeypatch)
    visit = SupportVisit(user=system.admin, tenant_id=system.tenant.pk)

    assert [
        (acted.user, acted.role)
        for acted in (
            ActedBy.of(Member(system.member)),
            ActedBy.of(Platform(system.admin)),
            ActedBy.of(Support(visit, VisitAct("PUT", "plant", None))),
            ActedBy.system(),
        )
    ] == [
        (system.member, "workspace"),
        (system.admin, "platform"),
        (system.admin, "support_visit"),
        (None, "system"),
    ]


MISTYPED = "This code looks mistyped. Check each character."
STORED_MISTYPED = "40W0000000000015"


def stored_code(monkeypatch: pytest.MonkeyPatch) -> tuple[System, Plant, Client, str]:
    system, plant = make_plant(monkeypatch)
    PlantConfiguration.objects.filter(plant=plant).update(eic=STORED_MISTYPED, code_run=1)
    PlantCodeProposal.objects.create(
        plant=plant,
        eic=STORED_MISTYPED,
        available_at=NOW,
    )
    EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=7,
        eic=STORED_MISTYPED,
        name="Plant",
        connected_by=system.admin,
    )
    client = Client()
    client.force_login(system.member)
    path = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/"
    return system, plant, client, path


def settings_save(client: Client, path: str, plant: Plant, **changes: object) -> Any:
    plant.refresh_from_db()
    values = {
        "name": plant.name,
        "mounting_type": "fixed",
        "production_start": declared_start(plant).isoformat(),
        "expected_revision": plant.parameters_revision,
        **changes,
    }
    return client.put(path, values, content_type="application/json")


def lookups_and_connection(plant: Plant) -> tuple[list[tuple[str, bool]], tuple[str, bool, int]]:
    lookups = [
        (lookup.eic, lookup.retired_at is None)
        for lookup in PlantCodeProposal.objects.filter(plant=plant).order_by("pk")
    ]
    connection = EpiasConnection.objects.get(plant=plant)
    return lookups, (connection.eic, connection.enabled, connection.revision)


@pytest.mark.parametrize("change", [{"name": "Renamed plant"}, {"inverter_capacity_mw": 4.5}])
def test_a_save_that_keeps_a_stored_plant_code_never_checks_it(
    monkeypatch: pytest.MonkeyPatch, change: dict[str, object]
) -> None:
    _, plant, client, path = stored_code(monkeypatch)
    before = lookups_and_connection(plant)

    response = settings_save(client, path, plant, **change)

    assert response.status_code == 200, response.content
    assert response.json()["market_code"] == {"code": STORED_MISTYPED, "registered_name": "Plant"}
    plant.refresh_from_db()
    assert plant.current_configuration is not None
    assert plant.current_configuration.eic == STORED_MISTYPED
    assert lookups_and_connection(plant) == before


def test_a_new_plant_code_is_checked_even_when_it_was_stored_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, plant, client, path = stored_code(monkeypatch)
    before = lookups_and_connection(plant)
    code_path = f"{path}code/"
    version = client.get(code_path).json()["version"]

    refused = client.post(
        code_path,
        {"operation": "propose", "code": "40W0000000000025", "expected_version": version},
        content_type="application/json",
    )

    assert refused.status_code == 400, refused.content
    assert refused.json()["fields"] == {"code": MISTYPED}
    assert lookups_and_connection(plant) == before
    EpiasConnection.objects.filter(plant=plant).update(eic="40W0000000000014")
    version2 = client.get(code_path).json()["version"]
    returned = client.post(
        code_path,
        {"operation": "propose", "code": STORED_MISTYPED, "expected_version": version2},
        content_type="application/json",
    )
    assert returned.status_code == 400, returned.content
    assert returned.json()["fields"] == {"code": MISTYPED}


def test_approval_keeps_a_proposed_plant_code_without_checking_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system = make_system()
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=date(2025, 10, 23), name="Plant"),
        Values(100, 130, date(2025, 10, 23)),
    )
    proposal = PlantCodeProposal.objects.create(plant=plant, eic=STORED_MISTYPED, available_at=NOW)
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), NOW - timedelta(hours=1))

    approve_region(
        system.admin, system.region.pk, system.binding.pk, NOW, verified_market_code=False
    )

    plant.refresh_from_db()
    assert plant.current_configuration is not None
    assert plant.current_configuration.eic == ""
    matching_open_proposals = PlantCodeProposal.objects.open().filter(
        pk=proposal.pk, eic=STORED_MISTYPED
    )
    assert matching_open_proposals.exists()


def test_the_writer_refuses_a_mistyped_new_code_before_locking_the_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    version = workspace_code_state(plant).version
    from django.test.utils import CaptureQueriesContext

    with CaptureQueriesContext(connection) as queries, pytest.raises(DomainError) as refused:
        propose_code(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            code=STORED_MISTYPED,
            expected_version=version,
        )

    assert (refused.value.field, refused.value.messages) == ("code", [MISTYPED])
    assert not any(
        'FROM "metering_epiasconnection"' in q["sql"] and "FOR UPDATE" in q["sql"] for q in queries
    )
    assert not any('FROM "plants_plant"' in q["sql"] and "FOR UPDATE" in q["sql"] for q in queries)
    assert not PlantCodeProposal.objects.exists()


@pytest.mark.parametrize("role", [ActingRole.WORKSPACE, ActingRole.SUPPORT_VISIT])
def test_only_the_platform_administrator_confirms_a_plant_code_as_registered(
    monkeypatch: pytest.MonkeyPatch, role: ActingRole
) -> None:
    from pyracast.accounts.authorization import Support, VisitAct
    from pyracast.accounts.models import SupportVisit
    from pyracast.errors import ForbiddenError

    system, plant = make_plant(monkeypatch)
    version = workspace_code_state(plant).version
    if role == ActingRole.WORKSPACE:
        access: Member | Support = Member(system.member)
    else:
        visit = SupportVisit.objects.create(
            user=system.admin,
            tenant_id=system.tenant.pk,
            workspace=system.tenant.name,
            reason="Test",
            session_digest="a" * 64,
            started_at=NOW,
            ends_at=NOW + timedelta(minutes=30),
        )
        access = Support(visit, VisitAct("POST", "plant_code", system.region.pk))
    with pytest.raises(ForbiddenError):
        propose_code(
            access,
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            code=STORED_MISTYPED,
            expected_version=version,
            confirmed_as_registered=True,
        )
    assert not PlantCodeProposal.objects.exists()


def test_revise_plant_refuses_stale_expected_revision_when_parameters_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    seen = plant.parameters_revision
    start = declared_start(plant)
    first = revise_plant_outcome(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(
            name="Plant",
            production_start=start,
            measurement_basis="ac_generation",
        ),
        expected_revision=seen,
    )
    assert (first.before, first.changed, first.plant.parameters_revision) == (seen, True, seen + 1)
    configurations_before = PlantConfiguration.objects.filter(plant=plant).count()
    events_before = PlantEvent.objects.filter(plant=plant).count()

    unchanged = revise_plant_outcome(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(
            name="Plant",
            production_start=start,
            measurement_basis="ac_generation",
        ),
        expected_revision=seen,
    )
    assert (unchanged.before, unchanged.changed, unchanged.plant.parameters_revision) == (
        seen + 1,
        False,
        seen + 1,
    )

    with pytest.raises(StaleParametersError) as refused:
        revise_plant(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            PlantParameters(
                name="Renamed",
                production_start=start,
                measurement_basis="ac_generation",
            ),
            expected_revision=seen,
        )
    assert refused.value.code == "plant_parameters_changed"
    assert refused.value.current.pk == plant.pk
    assert refused.value.current.parameters_revision == seen + 1
    assert refused.value.current.name == "Plant"
    plant.refresh_from_db()
    assert plant.parameters_revision == seen + 1
    assert plant.name == "Plant"
    assert PlantConfiguration.objects.filter(plant=plant).count() == configurations_before
    assert PlantEvent.objects.filter(plant=plant).count() == events_before

    retried = revise_plant_outcome(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(
            name="Renamed",
            production_start=start,
            measurement_basis="ac_generation",
        ),
        expected_revision=seen + 1,
    )
    assert (retried.before, retried.changed, retried.plant.parameters_revision) == (
        seen + 1,
        True,
        seen + 2,
    )
    assert retried.plant.name == "Renamed"
