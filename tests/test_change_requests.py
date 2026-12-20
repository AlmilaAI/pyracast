import ast
import struct
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import Client
from django.utils.formats import date_format
from rest_framework.pagination import PageNumberPagination

from pyracast.accounts.authorization import Authority, Member, WorkspaceAccess, authorize
from pyracast.accounts.operations import reassign_workspace_admin
from pyracast.change_requests import operations, queries
from pyracast.change_requests.models import ChangeRequest, IncidentChange, ProductionChangeItem
from pyracast.change_requests.operations import (
    approve_request,
    submit_incident,
    submit_production,
)
from pyracast.change_requests.queries import request_detail
from pyracast.errors import ConflictError
from pyracast.incidents.models import IncidentRevision, PlantIncident
from pyracast.incidents.operations import save_incident
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts.capacity_save import save_capacity
from pyracast.plants.capacity import Add, Correct, capacity_rows
from pyracast.plants.measurements import select_measurements, selection_fingerprint
from pyracast.plants.models import ProductionObservation
from pyracast.plants.operations import revise_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.production import production_history
from pyracast.plants.production_changes import (
    ProductionAction,
    ProductionChange,
    change_production,
)
from pyracast.trash import RETENTION, purge_expired, restore_region, trash_region
from tests.support.change_request_boundaries import (
    RequestCase,
    incident_values,
    make_request_case,
    production_request,
)
from tests.support.domain import NOW, declared_start
from tests.support.method_issues import capacity_of
from tests.support.production_changes import provider, revert_token
from tests.support.provisional_measurements import DAY, acquisition

pytestmark = pytest.mark.django_db(transaction=True)


def approve(case: RequestCase, request: ChangeRequest) -> ChangeRequest:
    fingerprint = request_detail(Member(case.system.member), case.system.tenant.pk, request.pk)[
        "review_fingerprint"
    ]
    return approve_request(
        Member(case.system.member),
        case.system.tenant.pk,
        request.pk,
        review_fingerprint=fingerprint,
    )


def provider_request(
    case: RequestCase, *, action: ProductionAction = "set", expected: int | None = None
) -> ChangeRequest:
    start, _ = local_day_bounds(DAY, case.system.binding.timezone)
    assert case.plant.current_configuration_id is not None
    token = revert_token(case.plant, start) if action == "revert" else None
    return submit_production(
        *case.scope(case.proposer),
        configuration_id=case.plant.current_configuration_id,
        unit="MWh",
        changes=[
            ProductionChange(
                start,
                start + timedelta(hours=1),
                expected,
                action,
                3,
                expected_revert_token=token,
            )
        ],
        reason="Meter evidence",
        idempotency_key=uuid4(),
    )


def test_provider_review_tracks_semantic_values_and_freezes_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    configuration = case.plant.current_configuration
    assert configuration is not None
    source = configuration, provider(case.system, case.plant)
    acquisition(source)
    request = provider_request(case)
    before = request_detail(Member(case.system.member), case.system.tenant.pk, request.pk)
    assert before["production_items"][0]["current"]["energy_mwh"] == 26
    acquisition(source, minute=1)
    identical = request_detail(Member(case.system.member), case.system.tenant.pk, request.pk)
    assert identical["review_fingerprint"] == before["review_fingerprint"]
    acquisition(source, minute=2, values=["30"] * 24)
    with pytest.raises(ConflictError, match="changed after you opened it"):
        approve_request(
            Member(case.system.member),
            case.system.tenant.pk,
            request.pk,
            review_fingerprint=before["review_fingerprint"],
        )
    assert not ProductionObservation.objects.filter(plant=case.plant).exists()
    approve(case, request)
    frozen = request_detail(Member(case.system.member), case.system.tenant.pk, request.pk)
    assert frozen["production_items"][0]["current"]["energy_mwh"] == 30
    assert frozen["production_items"][0]["proposed"]["energy_mwh"] == 3
    acquisition(source, minute=3, values=["40"] * 24)
    assert (
        request_detail(
            Member(case.system.member),
            case.system.tenant.pk,
            request.pk,
        )["production_items"]
        == frozen["production_items"]
    )


def test_revert_proposal_restores_approval_time_automatic_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    configuration = case.plant.current_configuration
    assert configuration is not None
    source = configuration, provider(case.system, case.plant)
    acquisition(source)
    first = approve(case, provider_request(case))
    observation = first.production_items.get().applied_observation_id
    revert = provider_request(case, action="revert", expected=observation)
    detail = request_detail(Member(case.proposer), case.system.tenant.pk, revert.pk)
    assert detail["production_items"][0]["energy_mwh"] is None
    assert detail["production_items"][0]["proposed"]["energy_mwh"] == 26
    acquisition(source, minute=1, values=["31"] * 24)
    approve(case, revert)
    start, end = local_day_bounds(DAY, case.system.binding.timezone)
    assert select_measurements(configuration, start, end, NOW)[0][0].energy_mwh == 31
    assert ProductionObservation.objects.get(is_current=True, plant=case.plant).is_reverted


def test_half_hour_review_preserves_native_provider_evidence_and_coverage_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    configuration = case.plant.current_configuration
    assert configuration is not None
    source = configuration, provider(case.system, case.plant)
    acquisition(source)
    start, _ = local_day_bounds(DAY, case.system.binding.timezone)
    request = submit_production(
        *case.scope(case.proposer),
        configuration_id=configuration.pk,
        unit="MWh",
        changes=[ProductionChange(start, start + timedelta(minutes=30), None, "set", 3)],
        reason="Half-hour meter",
        idempotency_key=uuid4(),
    )
    detail = request_detail(Member(case.system.member), case.system.tenant.pk, request.pk)
    item = detail["production_items"][0]
    assert item["automatic"] is None
    assert item["provider_intervals"] == [
        {
            "starts_at": start,
            "ends_at": start + timedelta(hours=1),
            "energy_mwh": 26,
            "quality": "valid",
            "source_kind": "realtime_generation",
        }
    ]
    assert item["warnings"] == [
        {
            "code": "provider_hour_incomplete",
            "starts_at": start,
            "ends_at": start + timedelta(hours=1),
        }
    ]
    acquisition(source, minute=1, values=["27"] * 24)
    with pytest.raises(ConflictError, match="changed after you opened it"):
        approve_request(
            Member(case.system.member),
            case.system.tenant.pk,
            request.pk,
            review_fingerprint=detail["review_fingerprint"],
        )
    approve(case, request)
    observation = ProductionObservation.objects.get(plant=case.plant)
    revert = submit_production(
        *case.scope(case.proposer),
        configuration_id=configuration.pk,
        unit="MWh",
        changes=[
            ProductionChange(
                start,
                start + timedelta(minutes=30),
                observation.pk,
                "revert",
                expected_revert_token=revert_token(case.plant, start, minutes=30),
            )
        ],
        reason="Restore automatic",
        idempotency_key=uuid4(),
    )
    assert (
        request_detail(
            Member(case.system.member),
            case.system.tenant.pk,
            revert.pk,
        )["production_items"][0]["warnings"]
        == []
    )
    approve(case, revert)
    restored = select_measurements(configuration, start, start + timedelta(hours=1), NOW)[0]
    assert len(restored) == 1
    assert restored[0].energy_mwh == 27
    assert restored[0].ends_at - restored[0].starts_at == timedelta(hours=1)


@pytest.mark.parametrize("energy", [1234.567, 0.1, 1e-9])
def test_normalized_energy_is_exact_through_approval(
    monkeypatch: pytest.MonkeyPatch, energy: float
) -> None:
    case = make_request_case(monkeypatch)
    request = production_request(case, energy=energy)
    assert request.production_items.get().energy_mwh == energy / 1000
    approved = approve(case, request)
    observation = approved.production_items.get().applied_observation
    assert observation is not None
    assert observation.energy_mwh == energy / 1000


@pytest.mark.parametrize("energy", [float("nan"), float("inf"), -1.0, True])
def test_invalid_production_numbers_do_not_create_requests(
    monkeypatch: pytest.MonkeyPatch, energy: float
) -> None:
    case = make_request_case(monkeypatch)
    with pytest.raises(ValidationError):
        production_request(case, energy=energy)
    assert not ChangeRequest.objects.exists()


def test_pending_changes_do_not_enter_measurements_or_selection_fingerprint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    configuration = case.plant.current_configuration
    assert configuration is not None
    before = select_measurements(configuration, NOW - timedelta(days=1), NOW, NOW)[0]
    fingerprint = selection_fingerprint(configuration, before, NOW)
    production_request(case)
    submit_incident(
        *case.scope(case.proposer),
        action="create",
        idempotency_key=uuid4(),
        values=incident_values(),
    )
    after = select_measurements(configuration, NOW - timedelta(days=1), NOW, NOW)[0]
    assert before == after
    assert selection_fingerprint(configuration, after, NOW) == fingerprint
    assert not PlantIncident.objects.exists()
    assert not IncidentRevision.objects.exists()


def test_unrelated_production_change_does_not_change_review_fingerprint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    request = production_request(case)
    before = request_detail(Member(case.system.member), case.system.tenant.pk, request.pk)
    assert case.plant.current_configuration_id is not None
    change_production(
        *case.scope(case.system.member),
        configuration_id=case.plant.current_configuration_id,
        unit="MWh",
        changes=[
            ProductionChange(NOW - timedelta(hours=3), NOW - timedelta(hours=2), None, "set", 2)
        ],
    )
    assert (
        request_detail(
            Member(case.system.member),
            case.system.tenant.pk,
            request.pk,
        )["review_fingerprint"]
        == before["review_fingerprint"]
    )


def test_incident_create_update_resolve_cancel_use_canonical_revisions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    request = submit_incident(
        *case.scope(case.proposer),
        action="create",
        idempotency_key=uuid4(),
        values=incident_values(),
    )
    approve(case, request)
    incident = PlantIncident.objects.get()
    for action, values, ends_at in (
        ("update", {**incident_values(), "effect": "plant_stopped"}, None),
        ("resolve", None, NOW - timedelta(hours=1)),
        ("cancel", None, None),
    ):
        previous_revision = incident.revision
        proposed = submit_incident(
            *case.scope(case.proposer),
            action=action,
            idempotency_key=uuid4(),
            incident_id=incident.pk,
            expected_revision=incident.revision,
            values=values,
            ends_at=ends_at,
        )
        assert PlantIncident.objects.get(pk=incident.pk).revision == previous_revision
        approve(case, proposed)
        incident.refresh_from_db()
        assert incident.revision == previous_revision + 1
        proposed.refresh_from_db()
        assert proposed.incident_change.applied_revision is not None
    assert incident.cancelled_at is not None
    assert IncidentRevision.objects.count() == 4


@pytest.mark.parametrize("save", ["panels", "station count"])
def test_a_capacity_save_after_reading_a_stations_proposal_refuses_its_approval(
    monkeypatch: pytest.MonkeyPatch, save: str
) -> None:
    case = make_request_case(monkeypatch)
    reviewer = case.system.member
    tenant_id = case.system.tenant.pk
    original = capacity_rows(capacity_of(case.plant))[0]
    counted = replace(original, inverter_station_count=28)
    save_capacity(*case.scope(reviewer), capacity_of(case.plant).revision, Correct(counted))
    start, _ = local_day_bounds(original.first_day, case.system.region.timezone)
    values = incident_values() | {
        "effect": "stations_out",
        "stations_out": [3, 7],
        "starts_at": start,
    }
    request = submit_incident(
        *case.scope(case.proposer), action="create", idempotency_key=uuid4(), values=values
    )
    opened = request_detail(Member(reviewer), tenant_id, request.pk)
    operation = (
        Correct(replace(counted, dc_capacity_mw=131))
        if save == "panels"
        else Add(
            replace(
                counted,
                entry=0,
                first_day=NOW.date() + timedelta(days=7),
                inverter_station_count=20,
            )
        )
    )
    save_capacity(*case.scope(reviewer), capacity_of(case.plant).revision, operation)

    with pytest.raises(ConflictError, match="changed after you opened it"):
        approve_request(
            Member(reviewer), tenant_id, request.pk, review_fingerprint=opened["review_fingerprint"]
        )
    assert not PlantIncident.objects.filter(plant=case.plant).exists()
    if save == "station count":
        reloaded = request_detail(Member(reviewer), tenant_id, request.pk)
        assert "The number of inverter stations changes on " + date_format(
            NOW.date() + timedelta(days=7), "j F Y"
        ) in str(reloaded["conflict"])
        with pytest.raises(ConflictError) as conflict:
            approve(case, request)
        assert conflict.value.code == "request_conflict"
        assert not PlantIncident.objects.filter(plant=case.plant).exists()
        return
    approve(case, request)
    applied = PlantIncident.objects.get(plant=case.plant)
    assert (
        applied.effect,
        applied.stations_out,
        applied.starts_at,
        applied.ends_at,
        applied.available_dc_mw,
    ) == ("stations_out", [3, 7], start, None, None)


def test_incident_overlap_and_configuration_change_are_derived_conflicts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    request = submit_incident(
        *case.scope(case.proposer),
        action="create",
        idempotency_key=uuid4(),
        values=incident_values(),
    )
    save_incident(*case.scope(case.system.member), **incident_values())
    with pytest.raises(ConflictError) as conflict:
        approve(case, request)
    assert conflict.value.code == "request_conflict"
    request.refresh_from_db()
    assert request.status == "pending"
    assert (
        request_detail(
            Member(case.system.member),
            case.system.tenant.pk,
            request.pk,
        )["conflict"]
        is not None
    )
    revise_plant(
        *case.scope(case.system.member),
        PlantParameters(
            production_start=declared_start(case.plant) - timedelta(days=1),
            name="Plant",
        ),
    )
    with pytest.raises(ConflictError, match="changed after this change request was sent"):
        approve(case, request)
    detail = request_detail(Member(case.system.member), case.system.tenant.pk, request.pk)
    assert detail["can_review"]
    operations.reject_request(
        Member(case.system.member),
        case.system.tenant.pk,
        request.pk,
        reason="Configuration changed",
    )
    request.refresh_from_db()
    assert request.status == "rejected"


def test_approval_failure_rolls_back_effect_and_frozen_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    request = production_request(case)

    def unavailable(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("Database unavailable at decision recording")

    monkeypatch.setattr(operations, "_close", unavailable)
    with pytest.raises(RuntimeError, match="decision recording"):
        approve(case, request)
    request.refresh_from_db()
    assert request.status == "pending"
    assert request.reviewed_context == {}
    assert not ProductionObservation.objects.exists()
    assert request.production_items.get().applied_observation_id is None


def test_member_capabilities_preserve_direct_write_restrictions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    day = NOW.date() - timedelta(days=1)
    authority = authorize(Member(case.proposer), case.system.tenant.pk)
    result = production_history(case.plant, authority=authority, start_date=day, end_date=day)
    assert all(not row["can_edit"] for row in result["intervals"])
    assert all(row["can_propose"] for row in result["intervals"])
    assert all(not row["can_propose_revert"] for row in result["intervals"])

    slot, _ = local_day_bounds(day, case.system.binding.timezone)
    slot += timedelta(hours=10)
    assert case.plant.current_configuration_id is not None
    change_production(
        *case.scope(case.system.member),
        configuration_id=case.plant.current_configuration_id,
        unit="MWh",
        changes=[ProductionChange(slot, slot + timedelta(hours=1), None, "set", 1)],
    )
    result = production_history(case.plant, authority=authority, start_date=day, end_date=day)
    recorded = next(row for row in result["intervals"] if row["starts_at"] == slot)
    assert recorded["can_propose"]
    assert recorded["can_propose_revert"]
    assert not recorded["can_edit"]
    assert not recorded["can_revert"]


def test_trash_restore_and_purge_preserve_then_remove_request_children(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    production_request(case)
    submit_incident(
        *case.scope(case.proposer),
        action="create",
        idempotency_key=uuid4(),
        values=incident_values(),
    )
    location = case.scope(case.system.member)[:3]
    trash_region(*location)
    with pytest.raises(ChangeRequest.DoesNotExist):
        request_detail(
            Member(case.proposer),
            case.system.tenant.pk,
            ChangeRequest.objects.order_by("pk").get(kind="production").pk,
        )
    restore_region(*location)
    assert ChangeRequest.objects.count() == 2
    trash_region(*location)
    assert purge_expired(NOW + RETENTION) == {"regions": 1, "plants": 1}
    assert not ChangeRequest.objects.exists()
    assert not ProductionChangeItem.objects.exists()
    assert not IncidentChange.objects.exists()


def test_database_rejects_null_existing_incident_revision(monkeypatch: pytest.MonkeyPatch) -> None:
    case = make_request_case(monkeypatch)
    request = submit_incident(
        *case.scope(case.proposer),
        action="create",
        idempotency_key=uuid4(),
        values=incident_values(),
    )
    incident = save_incident(*case.scope(case.system.member), **incident_values())
    with pytest.raises(IntegrityError), transaction.atomic():
        IncidentChange.objects.filter(request=request).update(
            action="update", incident=incident, expected_revision=None
        )


def test_calculation_modules_do_not_import_requests() -> None:
    root = Path(__file__).resolve().parents[1] / "src" / "pyracast"
    for relative in (
        "plants/measurements.py",
        "plants/calibration_data.py",
        "plants/history.py",
        "plants/forecast_archive.py",
        "notifications/report_data.py",
    ):
        tree = ast.parse((root / relative).read_text(encoding="utf-8"))
        assert all(
            not (
                isinstance(node, ast.ImportFrom)
                and (node.module or "").startswith("pyracast.change_requests")
            )
            for node in ast.walk(tree)
        )


def test_inbox_pagination_preserves_strict_filter_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    first = production_request(case, energy=1)
    second = production_request(case, energy=2)
    monkeypatch.setattr(PageNumberPagination, "page_size", 1)
    client = Client()
    client.force_login(case.proposer)
    url = f"/api/tenants/{case.system.tenant.pk}/change-requests/?scope=mine"
    response = client.get(f"{url}&page=1")
    assert response.status_code == 200
    assert response.json()["count"] == 2
    assert [row["id"] for row in response.json()["results"]] == [second.pk]
    response = client.get(f"{url}&page=2")
    assert response.status_code == 200
    assert [row["id"] for row in response.json()["results"]] == [first.pk]
    assert client.get(f"{url}&unexpected=1").status_code == 400


def test_detail_rechecks_ownership_when_final_membership_read_sees_admin_transfer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    request = production_request(case)
    client = Client()
    client.force_login(case.system.member)

    def authorize_after_transfer(access: WorkspaceAccess, tenant_id: int) -> Authority:
        reassign_workspace_admin(
            case.system.admin, tenant_id, case.proposer.pk, expected_admin_id=case.system.member.pk
        )
        return authorize(access, tenant_id)

    monkeypatch.setattr(queries, "authorize", authorize_after_transfer)
    response = client.get(f"/api/tenants/{case.system.tenant.pk}/change-requests/{request.pk}/")
    assert response.status_code == 404
    assert response.json() == {"code": "not_found", "message": "The requested item was not found."}


def test_stale_production_proposal_answers_409_and_stores_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    approve(case, production_request(case))
    stored = list(ChangeRequest.objects.values_list("pk", flat=True))
    client = Client()
    client.force_login(case.proposer)
    response = client.post(
        f"/api/tenants/{case.system.tenant.pk}/regions/{case.system.region.pk}/"
        f"plants/{case.plant.pk}/change-requests/production/",
        {
            "idempotency_key": str(uuid4()),
            "reason": "Verified on site",
            "configuration_id": case.plant.current_configuration_id,
            "unit": "kWh",
            "changes": [
                {
                    "starts_at": NOW - timedelta(hours=1),
                    "ends_at": NOW,
                    "expected_revision_id": None,
                    "action": "set",
                    "energy": 1000,
                }
            ],
        },
        content_type="application/json",
    )
    assert response.status_code == 409, response.content
    assert response.json() == {
        "code": "production_revision_changed",
        "message": (
            "These production values changed in the meantime. "
            "Check the current values and save again."
        ),
    }
    assert list(ChangeRequest.objects.values_list("pk", flat=True)) == stored


def test_pending_production_request_follows_basis_and_code_run_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.epias import EpiasPlant
    from pyracast.errors import ErrorCode
    from pyracast.plants.models import MeasurementBasis
    from pyracast.plants.operations import revise_plant
    from pyracast.plants.parameters import PlantParameters
    from pyracast.plants.production_changes import DETAILS_CHANGED, ProductionChange
    from tests.support.domain import declared_start
    from tests.support.metering import PROVIDER_PLANT, FixtureClient, connect
    from tests.support.production_changes import edit, revert_token, write

    code_b = EpiasPlant(8, "40W000000000788C", "Solar plant B", "Solar")

    class _DualClient(FixtureClient):
        def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
            return (PROVIDER_PLANT, code_b)

    # 1. Pending request with set + revert survives a same-basis, same-run re-approval (C1 -> C2).
    case = make_request_case(monkeypatch)
    c1 = case.plant.current_configuration
    assert c1 is not None
    slot1 = NOW - timedelta(hours=2)
    slot2 = NOW - timedelta(hours=1)
    obs1_id = write(case.system, case.plant, [edit(slot1, 2.0)])["ids"][0]
    req = submit_production(
        *case.scope(case.proposer),
        configuration_id=c1.pk,
        unit="MWh",
        changes=[
            ProductionChange(
                slot1,
                slot1 + timedelta(hours=1),
                obs1_id,
                "revert",
                0.0,
                expected_revert_token=revert_token(case.plant, slot1),
            ),
            ProductionChange(slot2, slot2 + timedelta(hours=1), None, "set", 3.5),
        ],
        reason="Correct shift values",
        idempotency_key=uuid4(),
    )
    revise_plant(
        Member(case.system.member),
        case.system.tenant.pk,
        case.system.region.pk,
        case.plant.pk,
        PlantParameters(
            name="Same scope revision",
            production_start=declared_start(case.plant) - timedelta(days=1),
        ),
    )
    case.plant.refresh_from_db()
    c2 = case.plant.current_configuration
    assert c2 is not None
    assert c2.pk != c1.pk
    detail = request_detail(Member(case.system.member), case.system.tenant.pk, req.pk)
    assert detail["conflict"] is None
    approved = approve_request(
        Member(case.system.member),
        case.system.tenant.pk,
        req.pk,
        review_fingerprint=detail["review_fingerprint"],
    )
    applied_ids = list(
        approved.production_items.order_by("starts_at").values_list(
            "applied_observation_id", flat=True
        )
    )
    applied = list(ProductionObservation.objects.filter(pk__in=applied_ids).order_by("starts_at"))
    assert len(applied) == 2
    assert all(row.configuration_id == c2.pk for row in applied)
    assert applied[0].is_reverted is True
    assert applied[1].energy_mwh == 3.5

    # 2. First EPİAŞ connection (in-place code_run 0 -> 1) invalidates a pre-connection fingerprint.
    case2 = make_request_case(monkeypatch, label="conn")
    c_unconn = case2.plant.current_configuration
    assert c_unconn is not None
    req_conn = submit_production(
        *case2.scope(case2.proposer),
        configuration_id=c_unconn.pk,
        unit="MWh",
        changes=[ProductionChange(slot2, slot2 + timedelta(hours=1), None, "set", 1.5)],
        reason="Pre-connection entry",
        idempotency_key=uuid4(),
    )
    before_conn = request_detail(Member(case2.system.member), case2.system.tenant.pk, req_conn.pk)
    connect(case2.plant, case2.system.admin, client=_DualClient(), identity=PROVIDER_PLANT)
    with pytest.raises(ConflictError) as stale_fp:
        approve_request(
            Member(case2.system.member),
            case2.system.tenant.pk,
            req_conn.pk,
            review_fingerprint=before_conn["review_fingerprint"],
        )
    assert stale_fp.value.code == ErrorCode.REVIEW_CONTEXT_CHANGED

    # 3. Switching basis refuses pending request with DETAILS_CHANGED.
    case3 = make_request_case(monkeypatch, label="basis")
    c_net = case3.plant.current_configuration
    assert c_net is not None
    req_basis = submit_production(
        *case3.scope(case3.proposer),
        configuration_id=c_net.pk,
        unit="MWh",
        changes=[ProductionChange(slot2, slot2 + timedelta(hours=1), None, "set", 1.5)],
        reason="Before basis switch",
        idempotency_key=uuid4(),
    )
    revise_plant(
        Member(case3.system.member),
        case3.system.tenant.pk,
        case3.system.region.pk,
        case3.plant.pk,
        PlantParameters(
            name=case3.plant.name,
            production_start=declared_start(case3.plant),
            measurement_basis=MeasurementBasis.AC_GENERATION,
        ),
    )
    basis_detail = request_detail(Member(case3.system.member), case3.system.tenant.pk, req_basis.pk)
    assert str(DETAILS_CHANGED) in str(basis_detail["conflict"])
    with pytest.raises(ConflictError) as basis_err:
        approve_request(
            Member(case3.system.member),
            case3.system.tenant.pk,
            req_basis.pk,
            review_fingerprint=basis_detail["review_fingerprint"],
        )
    assert basis_err.value.code == ErrorCode.REQUEST_CONFLICT
    assert str(DETAILS_CHANGED) in str(basis_err.value)

    # 4. Switching EPİAŞ code (code_run 1 -> 2) refuses pending request with DETAILS_CHANGED.
    case2.plant.refresh_from_db()
    c_code1 = case2.plant.current_configuration
    assert c_code1 is not None
    assert c_code1.code_run == 1
    req_code = submit_production(
        *case2.scope(case2.proposer),
        configuration_id=c_code1.pk,
        unit="MWh",
        changes=[
            ProductionChange(slot1, slot1 + timedelta(hours=1), None, "set", 1.5),
        ],
        reason="Before code switch",
        idempotency_key=uuid4(),
    )
    connect(case2.plant, case2.system.admin, client=_DualClient(), identity=code_b)
    code_detail = request_detail(Member(case2.system.member), case2.system.tenant.pk, req_code.pk)
    assert str(DETAILS_CHANGED) in str(code_detail["conflict"])
    with pytest.raises(ConflictError) as code_err:
        approve_request(
            Member(case2.system.member),
            case2.system.tenant.pk,
            req_code.pk,
            review_fingerprint=code_detail["review_fingerprint"],
        )
    assert code_err.value.code == ErrorCode.REQUEST_CONFLICT
    assert str(DETAILS_CHANGED) in str(code_err.value)


def test_production_proposal_approval_preserves_mwh_energy_bit_for_bit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    cfg = case.plant.current_configuration
    assert cfg is not None
    start, _ = local_day_bounds(DAY, case.system.binding.timezone)
    h10 = start + timedelta(hours=10)
    h11 = h10 + timedelta(hours=1)
    exact_energy = 0.0010049999999999998
    initial_rev = change_production(
        *case.scope(case.system.member),
        configuration_id=cfg.pk,
        unit="MWh",
        changes=[ProductionChange(h10, h11, None, "set", exact_energy)],
    )["ids"][0]

    proposer_client = Client()
    proposer_client.force_login(case.proposer)
    submit_url = (
        f"/api/tenants/{case.system.tenant.pk}/regions/{case.system.region.pk}"
        f"/plants/{case.plant.pk}/change-requests/production/"
    )
    submitted = proposer_client.post(
        submit_url,
        {
            "configuration_id": cfg.pk,
            "unit": "MWh",
            "changes": [
                {
                    "starts_at": h10.isoformat(),
                    "ends_at": h11.isoformat(),
                    "expected_revision_id": initial_rev,
                    "action": "set",
                    "energy": exact_energy,
                    "quality": "curtailed",
                    "source": "operator",
                }
            ],
            "reason": "Curtailed hour",
            "idempotency_key": str(uuid4()),
        },
        content_type="application/json",
    )
    assert submitted.status_code == 201, submitted.content
    request_id = submitted.json()["id"]

    admin_client = Client()
    admin_client.force_login(case.system.member)
    detail_url = f"/api/tenants/{case.system.tenant.pk}/change-requests/{request_id}/"
    detail = admin_client.get(detail_url)
    assert detail.status_code == 200, detail.content
    approved = admin_client.post(
        detail_url + "approve/",
        {"review_fingerprint": detail.json()["review_fingerprint"]},
        content_type="application/json",
    )
    assert approved.status_code == 200, approved.content
    saved = ProductionObservation.objects.get(
        plant=case.plant, starts_at=h10, ends_at=h11, is_current=True
    )
    assert saved.quality == "curtailed"
    assert struct.pack("!d", saved.energy_mwh) == struct.pack("!d", exact_energy)
