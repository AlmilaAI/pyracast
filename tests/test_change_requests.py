import ast
import struct
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, cast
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
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.capacity_save import save_capacity
from pyracast.plants.capacity import Add, Correct, capacity_rows
from pyracast.plants.measurements import select_measurements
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
from tests.support.domain import NOW, declared_start, make_system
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
    start, _ = local_day_bounds(DAY, case.system.region.timezone)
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
                Decimal(3),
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


def test_a_proposed_reading_above_what_the_plant_can_deliver_is_marked_for_review(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)

    def reviewed(request: ChangeRequest) -> dict[str, Any]:
        return request_detail(Member(case.system.member), case.system.tenant.pk, request.pk)

    plausible = production_request(case, energy=500)
    assert reviewed(plausible)["production_items"][0]["warnings"] == []

    thousandfold = production_request(case, energy=500_000)
    marked = [
        {
            "code": "energy_exceeds_capacity",
            "starts_at": NOW - timedelta(hours=1),
            "ends_at": NOW,
        }
    ]
    before = reviewed(thousandfold)
    assert before["production_items"][0]["warnings"] == marked
    capacity = capacity_of(case.plant)
    larger = replace(capacity_rows(capacity)[0], export_limit_mw=900, dc_capacity_mw=950)
    save_capacity(*case.scope(case.system.member), capacity.revision, Correct(larger))
    after = reviewed(thousandfold)
    assert after["production_items"][0]["warnings"] == []
    assert after["review_fingerprint"] != before["review_fingerprint"]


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
    start, end = local_day_bounds(DAY, case.system.region.timezone)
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
    start, _ = local_day_bounds(DAY, case.system.region.timezone)
    mid = start + timedelta(minutes=30)
    end = start + timedelta(hours=1)
    # A single half-hour over a 60m provider hour is refused by the coverage rule.
    from pyracast.errors import DomainError, ErrorCode

    with pytest.raises(DomainError) as err:
        submit_production(
            *case.scope(case.proposer),
            configuration_id=configuration.pk,
            unit="MWh",
            changes=[ProductionChange(start, mid, None, "set", Decimal(3))],
            reason="Single half-hour meter",
            idempotency_key=uuid4(),
        )
    assert err.value.code == ErrorCode.PRODUCTION_PARTIAL_HOUR_COVERAGE
    assert err.value.messages == ["Change both halves of this hour together."]

    # Proposing both halves together succeeds with provider_intervals and no warnings.
    request = submit_production(
        *case.scope(case.proposer),
        configuration_id=configuration.pk,
        unit="MWh",
        changes=[
            ProductionChange(start, mid, None, "set", Decimal(3)),
            ProductionChange(mid, end, None, "set", Decimal(4)),
        ],
        reason="Half-hour meter",
        idempotency_key=uuid4(),
    )
    detail = request_detail(Member(case.system.member), case.system.tenant.pk, request.pk)
    item = detail["production_items"][0]
    assert item["automatic"] is None
    assert item["provider_intervals"] == [
        {
            "starts_at": start,
            "ends_at": end,
            "energy_mwh": 26,
            "quality": "valid",
            "source_kind": "realtime_generation",
        }
    ]
    assert item["warnings"] == []
    acquisition(source, minute=1, values=["27"] * 24)
    with pytest.raises(ConflictError, match="changed after you opened it"):
        approve_request(
            Member(case.system.member),
            case.system.tenant.pk,
            request.pk,
            review_fingerprint=detail["review_fingerprint"],
        )
    approve(case, request)
    obs1, obs2 = list(ProductionObservation.objects.filter(plant=case.plant).order_by("starts_at"))
    from pyracast.plants.production_changes import preview_production_changes

    preview = preview_production_changes(
        Member(case.proposer),
        case.system.tenant.pk,
        case.system.region.pk,
        case.plant.pk,
        configuration_id=configuration.pk,
        unit="MWh",
        changes=[
            ProductionChange(start, mid, obs1.pk, "revert"),
            ProductionChange(mid, end, obs2.pk, "revert"),
        ],
    )
    tokens = [row["revert_effective"]["token"] for row in preview["changes"]]
    revert = submit_production(
        *case.scope(case.proposer),
        configuration_id=configuration.pk,
        unit="MWh",
        changes=[
            ProductionChange(
                start,
                mid,
                obs1.pk,
                "revert",
                expected_revert_token=tokens[0],
            ),
            ProductionChange(
                mid,
                end,
                obs2.pk,
                "revert",
                expected_revert_token=tokens[1],
            ),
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


def test_normalized_energy_is_exact_through_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.plants.models import LicenceKind

    case = make_request_case(monkeypatch)
    request = production_request(case, energy=Decimal("1234"))
    assert request.production_items.get().energy_mwh == Decimal("1.234000")
    approved = approve(case, request)
    observation = approved.production_items.get().applied_observation
    assert observation is not None
    assert observation.energy_mwh == Decimal("1.234000")

    for sub_step in (Decimal("1234.567"), Decimal("1e-9")):
        with pytest.raises(ValidationError):
            production_request(case, energy=sub_step)

    micro = _tiered_request_case(
        monkeypatch, dc_mw=0.005, licence_kind=LicenceKind.UNLICENSED, label="micro5kw"
    )
    revision_id: int | None = None
    for kwh, expected_mwh in (
        (Decimal("1.23"), Decimal("0.001230")),
        (Decimal("0.01"), Decimal("0.000010")),
    ):
        req = production_request(micro, energy=kwh, expected_revision_id=revision_id)
        assert req.production_items.get().energy_mwh == expected_mwh
        obs = approve(micro, req).production_items.get().applied_observation
        assert obs is not None
        assert obs.energy_mwh == expected_mwh
        revision_id = obs.pk


@pytest.mark.parametrize(
    "energy", [Decimal("nan"), Decimal("inf"), Decimal("-1"), cast(Any, True), cast(Any, 1.0)]
)
def test_invalid_production_numbers_do_not_create_requests(
    monkeypatch: pytest.MonkeyPatch, energy: Decimal
) -> None:
    case = make_request_case(monkeypatch)
    with pytest.raises(ValidationError):
        production_request(case, energy=energy)
    assert not ChangeRequest.objects.exists()


@pytest.mark.parametrize("available_dc_mw", [float("nan"), float("inf")])
def test_non_finite_incident_values_do_not_create_requests(
    monkeypatch: pytest.MonkeyPatch, available_dc_mw: float
) -> None:
    case = make_request_case(monkeypatch)
    values = incident_values() | {"effect": "reduced_capacity", "available_dc_mw": available_dc_mw}
    with pytest.raises(ValidationError):
        submit_incident(
            *case.scope(case.proposer), action="create", idempotency_key=uuid4(), values=values
        )
    assert not ChangeRequest.objects.exists()


def test_pending_changes_do_not_enter_measurements(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    configuration = case.plant.current_configuration
    assert configuration is not None
    before = select_measurements(configuration, NOW - timedelta(days=1), NOW, NOW)[0]
    production_request(case)
    submit_incident(
        *case.scope(case.proposer),
        action="create",
        idempotency_key=uuid4(),
        values=incident_values(),
    )
    after = select_measurements(configuration, NOW - timedelta(days=1), NOW, NOW)[0]
    assert before == after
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
            ProductionChange(
                NOW - timedelta(hours=3), NOW - timedelta(hours=2), None, "set", Decimal(2)
            )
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

    slot, _ = local_day_bounds(day, case.system.region.timezone)
    slot += timedelta(hours=10)
    assert case.plant.current_configuration_id is not None
    change_production(
        *case.scope(case.system.member),
        configuration_id=case.plant.current_configuration_id,
        unit="MWh",
        changes=[ProductionChange(slot, slot + timedelta(hours=1), None, "set", Decimal(1))],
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
        "plants/history.py",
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
                Decimal("0.0"),
                expected_revert_token=revert_token(case.plant, slot1),
            ),
            ProductionChange(slot2, slot2 + timedelta(hours=1), None, "set", Decimal("3.5")),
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
        changes=[ProductionChange(slot2, slot2 + timedelta(hours=1), None, "set", Decimal("1.5"))],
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
        changes=[ProductionChange(slot2, slot2 + timedelta(hours=1), None, "set", Decimal("1.5"))],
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
            ProductionChange(slot1, slot1 + timedelta(hours=1), None, "set", Decimal("1.5")),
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
    from pyracast.plants.production_changes import ObservationInput
    from tests.support.production_files import import_file

    case = make_request_case(monkeypatch)
    cfg = case.plant.current_configuration
    assert cfg is not None
    start, _ = local_day_bounds(DAY, case.system.region.timezone)
    h10 = start + timedelta(hours=10)
    h11 = h10 + timedelta(hours=1)
    exact_energy = Decimal("0.001005")
    import_file(case.system, case.plant, [ObservationInput(h10, h11, exact_energy, source="meter")])
    initial_rev = ProductionObservation.objects.get(
        plant=case.plant, starts_at=h10, ends_at=h11, is_current=True
    ).pk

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
                    "energy": float(exact_energy),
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
    assert saved.energy_mwh == exact_energy
    assert struct.pack("!d", float(saved.energy_mwh)) == struct.pack("!d", float(exact_energy))


def _tiered_request_case(
    monkeypatch: pytest.MonkeyPatch,
    *,
    dc_mw: float,
    licence_kind: str,
    label: str,
) -> RequestCase:
    from datetime import date

    from django.contrib.auth.models import User
    from django.utils import timezone

    from pyracast.accounts.models import Membership
    from pyracast.plants.capacity import Values
    from pyracast.plants.models import LicenceKind, MeasurementBasis, SellerKind
    from pyracast.plants.operations import create_plant
    from pyracast.plants.regime import InitialRegime
    from tests.support.domain import username

    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system = make_system(approved=True, label=label)
    regime = (
        InitialRegime(
            licence_kind=LicenceKind.UNLICENSED,
            seller=SellerKind.INCUMBENT_SUPPLIER,
            feeds_consumer_at_connection_point=False,
        )
        if licence_kind == LicenceKind.UNLICENSED
        else InitialRegime(licence_kind=LicenceKind.LICENSED, seller=SellerKind.SELF)
    )
    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: NOW - timedelta(days=100))
        plant = create_plant(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            PlantParameters(
                production_start=date(2025, 10, 23),
                name=f"Plant {label}",
                measurement_basis=MeasurementBasis.NET_EXPORT,
            ),
            Values(dc_mw, dc_mw, date(2025, 10, 23), mounting_type="fixed"),
            regime=regime,
        )
    proposer = User.objects.create_user(username=username("proposer", label))
    Membership.objects.create(user=proposer, tenant=system.tenant)
    return RequestCase(system, plant, proposer)


def test_member_proposals_enforce_plant_step_exempt_untouched_energy_and_survive_tier_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from decimal import Decimal

    from django.core.files.uploadedfile import SimpleUploadedFile

    from pyracast.plants.models import LicenceKind, ProductionImportJob
    from pyracast.plants.production_import_jobs import review_action, upload
    from pyracast.plants.production_import_runtime import deliver_production_import
    from tests.support.metering import connect
    from tests.support.settlement_snapshots import settlement

    def post_proposal(
        case: RequestCase,
        start: datetime,
        *,
        unit: str,
        energy: object,
        rev_id: int | None = None,
        quality: str = "valid",
        lang: str = "en",
        key: str | None = None,
    ) -> Any:
        cfg = case.plant.current_configuration
        assert cfg is not None
        client = Client()
        client.force_login(case.proposer)
        return client.post(
            f"/api/tenants/{case.system.tenant.pk}/regions/{case.system.region.pk}/"
            f"plants/{case.plant.pk}/change-requests/production/",
            {
                "configuration_id": cfg.pk,
                "unit": unit,
                "reason": "Checked meter",
                "idempotency_key": key or str(uuid4()),
                "changes": [
                    {
                        "starts_at": start.isoformat(),
                        "ends_at": (start + timedelta(hours=1)).isoformat(),
                        "expected_revision_id": rev_id,
                        "action": "set",
                        "energy": energy,
                        "quality": quality,
                    }
                ],
            },
            content_type="application/json",
            headers={"Accept-Language": lang},
        )

    def import_csv(case: RequestCase, text: str, name: str) -> None:
        scope = (
            Member(case.system.member),
            case.system.tenant.pk,
            case.plant.region_id,
            case.plant.pk,
        )
        job, created = upload(*scope, SimpleUploadedFile(name, text.encode()))
        assert created
        assert isinstance(job, ProductionImportJob)
        deliver_production_import(
            job.pk, admit_background=lambda *_: True, mark_served=lambda *_: None
        )
        job.refresh_from_db()
        review_action(*scope, job.pk, "confirm", {"review_version": job.review_version})
        deliver_production_import(
            job.pk, admit_background=lambda *_: True, mark_served=lambda *_: None
        )
        job.refresh_from_db()
        assert job.status == "succeeded", job.review

    c800 = _tiered_request_case(
        monkeypatch, dc_mw=0.8, licence_kind=LicenceKind.UNLICENSED, label="cr800"
    )
    start800, _ = local_day_bounds(DAY, c800.system.region.timezone)
    h10 = start800 + timedelta(hours=10)
    for unit, bad in (
        ("kWh", 123.4),
        ("kWh", 123.0004),
        ("MWh", 0.1234),
        ("kWh", "123." + "0" * 35 + "1"),
    ):
        en = post_proposal(c800, h10, unit=unit, energy=bad, lang="en")
        assert en.status_code == 400, (unit, bad, en.content)
        assert "Enter a whole number." in str(en.json())
        tr = post_proposal(c800, h10, unit=unit, energy=bad, lang="tr")
        assert tr.status_code == 400, (unit, bad, tr.content)
        assert "Tam say\u0131 girin." in str(tr.json())
    ok800 = post_proposal(c800, h10, unit="kWh", energy=123)
    assert ok800.status_code == 201, ok800.content
    assert ProductionChangeItem.objects.get(request_id=ok800.json()["id"]).energy_mwh == Decimal(
        "0.123000"
    )

    c30 = _tiered_request_case(
        monkeypatch, dc_mw=0.03, licence_kind=LicenceKind.UNLICENSED, label="cr30"
    )
    start30, _ = local_day_bounds(DAY, c30.system.region.timezone)
    h10_30 = start30 + timedelta(hours=10)
    for bad in (24.45, 1234.0004):
        en = post_proposal(c30, h10_30, unit="kWh", energy=bad, lang="en")
        assert en.status_code == 400, (bad, en.content)
        assert "Enter up to 1 decimal place." in str(en.json())
        tr = post_proposal(c30, h10_30, unit="kWh", energy=bad, lang="tr")
        assert tr.status_code == 400, (bad, tr.content)
        assert "En fazla 1 ondal\u0131k basamak girin." in str(tr.json())
    key30 = str(uuid4())
    ok30 = post_proposal(c30, h10_30, unit="kWh", energy=24.4, key=key30)
    assert ok30.status_code == 201, ok30.content

    # Grow plant 30 kW -> 800 kW: idempotent replay and approval must still succeed
    row0 = capacity_rows(capacity_of(c30.plant))[0]
    save_capacity(
        *c30.scope(c30.system.member),
        capacity_of(c30.plant).revision,
        Correct(replace(row0, dc_capacity_mw=0.8, inverter_capacity_mw=0.8)),
    )
    replayed = post_proposal(c30, h10_30, unit="kWh", energy=24.4, key=key30)
    assert replayed.status_code == 201, replayed.content
    assert replayed.json()["id"] == ok30.json()["id"]
    approved30 = approve(c30, ChangeRequest.objects.get(pk=ok30.json()["id"]))
    obs30 = approved30.production_items.get().applied_observation
    assert obs30 is not None
    assert obs30.energy_mwh == Decimal("0.024400")

    c15 = _tiered_request_case(
        monkeypatch, dc_mw=15.0, licence_kind=LicenceKind.LICENSED, label="cr15"
    )
    start15, _ = local_day_bounds(DAY, c15.system.region.timezone)
    h10_15 = start15 + timedelta(hours=10)
    for bad in (1.2345, 1.2340004):
        en = post_proposal(c15, h10_15, unit="MWh", energy=bad, lang="en")
        assert en.status_code == 400, (bad, en.content)
        assert "Enter up to 3 decimal places." in str(en.json())
        tr = post_proposal(c15, h10_15, unit="MWh", energy=bad, lang="tr")
        assert tr.status_code == 400, (bad, tr.content)
        assert "En fazla 3 ondal\u0131k basamak girin." in str(tr.json())
    ok15 = post_proposal(c15, h10_15, unit="MWh", energy=1.234)
    assert ok15.status_code == 201, ok15.content
    assert ProductionChangeItem.objects.get(request_id=ok15.json()["id"]).energy_mwh == Decimal(
        "1.234000"
    )

    for huge in (1000000000, 999999999.9999995):
        en = post_proposal(c15, h10_15 + timedelta(hours=1), unit="MWh", energy=huge, lang="en")
        assert en.status_code == 400, (huge, en.content)
        assert "This value is too large." in str(en.json())
        tr = post_proposal(c15, h10_15 + timedelta(hours=1), unit="MWh", energy=huge, lang="tr")
        assert tr.status_code == 400, (huge, tr.content)
        assert "Bu değer çok büyük." in str(tr.json())

    # Quality-only exemption (X3) on 800 kW: live head, provider reading, and code_run==0 reading
    day_text = DAY.isoformat()
    cq = _tiered_request_case(
        monkeypatch, dc_mw=0.8, licence_kind=LicenceKind.UNLICENSED, label="crqual"
    )
    sq, _ = local_day_bounds(DAY, cq.system.region.timezone)
    qh10, qh11, qh12 = (sq + timedelta(hours=h) for h in (10, 11, 12))
    import_csv(
        cq,
        "Start,End,Actual (MWh),Status,Source\n"
        f"{day_text} 12:00,{day_text} 13:00,0.123456,valid,meter\n",
        "cr_run0.csv",
    )
    conn = connect(cq.plant, cq.system.admin)
    cq.plant.refresh_from_db()
    cfgq = cq.plant.current_configuration
    assert cfgq is not None
    assert cfgq.code_run > 0
    settlement(
        conn,
        cfgq,
        DAY,
        source_kind="realtime_generation",
        hours=range(11, 12),
        by_hour=cast(Any, {11: "0.123456"}),
        identity={"id": conn.provider_plant_id, "eic": conn.eic, "name": conn.name},
    )
    import_csv(
        cq,
        "Start,End,Actual (MWh),Status,Source\n"
        f"{day_text} 10:00,{day_text} 11:00,0.123456,valid,meter\n",
        "cr_run1.csv",
    )
    head = ProductionObservation.objects.get(
        plant=cq.plant, starts_at=qh10, code_run=cfgq.code_run, is_current=True
    )
    bad_tail = post_proposal(
        cq, qh10, unit="MWh", energy=0.1234564, rev_id=head.pk, quality="curtailed"
    )
    assert bad_tail.status_code == 400
    assert "Enter a whole number." in str(bad_tail.json())

    for slot_start, rev_id, unit, energy in (
        (qh10, head.pk, "MWh", 0.123456),
        (qh11, None, "kWh", 123.456),
        (qh12, None, "MWh", 0.123456),
    ):
        resp = post_proposal(
            cq, slot_start, unit=unit, energy=energy, rev_id=rev_id, quality="curtailed"
        )
        assert resp.status_code == 201, (slot_start, resp.content)
        approved_q = approve(cq, ChangeRequest.objects.get(pk=resp.json()["id"]))
        saved_q = approved_q.production_items.get().applied_observation
        assert saved_q is not None
        assert saved_q.quality == "curtailed"
        assert saved_q.energy_mwh == Decimal("0.123456")


def test_change_request_decimal_storage_reviewed_context_and_json_number_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from decimal import Decimal

    case = make_request_case(monkeypatch)
    cfg = case.plant.current_configuration
    assert cfg is not None
    start, _ = local_day_bounds(DAY, case.system.region.timezone)
    h10 = start + timedelta(hours=10)
    h11 = start + timedelta(hours=11)
    conn = provider(case.system, case.plant)
    acquisition((cfg, conn), values=["2.5"] * 24)

    proposer_client = Client()
    proposer_client.force_login(case.proposer)
    admin_client = Client()
    admin_client.force_login(case.system.member)
    submit_url = (
        f"/api/tenants/{case.system.tenant.pk}/regions/{case.system.region.pk}/"
        f"plants/{case.plant.pk}/change-requests/production/"
    )

    def submit(slot: datetime, energy: float) -> int:
        resp = proposer_client.post(
            submit_url,
            {
                "configuration_id": cfg.pk,
                "unit": "MWh",
                "reason": "Updated reading",
                "idempotency_key": str(uuid4()),
                "changes": [
                    {
                        "starts_at": slot.isoformat(),
                        "ends_at": (slot + timedelta(hours=1)).isoformat(),
                        "expected_revision_id": None,
                        "action": "set",
                        "energy": energy,
                    }
                ],
            },
            content_type="application/json",
        )
        assert resp.status_code == 201, resp.content
        return int(resp.json()["id"])

    req_approve_id = submit(h10, 1.234)
    req_reject_id = submit(h11, 2.345)

    item = ProductionChangeItem.objects.get(request_id=req_approve_id)
    assert isinstance(item.energy_mwh, Decimal)
    assert isinstance(item.baseline_energy_mwh, Decimal)
    assert item.energy_mwh == Decimal("1.234000")
    assert item.baseline_energy_mwh == Decimal("2.500000")

    detail = admin_client.get(
        f"/api/tenants/{case.system.tenant.pk}/change-requests/{req_approve_id}/"
    )
    assert detail.status_code == 200
    out_item = detail.json()["production_items"][0]
    assert isinstance(out_item["energy_mwh"], int | float)
    assert not isinstance(out_item["energy_mwh"], bool)
    assert isinstance(out_item["baseline_energy_mwh"], int | float)
    assert not isinstance(out_item["baseline_energy_mwh"], bool)

    approved = admin_client.post(
        f"/api/tenants/{case.system.tenant.pk}/change-requests/{req_approve_id}/approve/",
        {"review_fingerprint": detail.json()["review_fingerprint"]},
        content_type="application/json",
    )
    assert approved.status_code == 200, approved.content
    approved_req = ChangeRequest.objects.get(pk=req_approve_id)
    assert approved_req.reviewed_context["production_items"][0]["energy_mwh"] == 1.234

    rejected = admin_client.post(
        f"/api/tenants/{case.system.tenant.pk}/change-requests/{req_reject_id}/reject/",
        {"reason": "Not confirmed"},
        content_type="application/json",
    )
    assert rejected.status_code == 200, rejected.content
    rejected_req = ChangeRequest.objects.get(pk=req_reject_id)
    assert rejected_req.reviewed_context["production_items"][0]["energy_mwh"] == 2.345


def test_quarter_change_request_enforces_coverage_at_submission_and_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    cfg = case.plant.current_configuration
    assert cfg is not None
    start, _ = local_day_bounds(DAY, case.system.region.timezone)
    q = timedelta(minutes=15)
    h10 = start + timedelta(hours=10)
    h11 = start + timedelta(hours=11)
    conn = provider(case.system, case.plant)
    # Publish meter only for h10 initially (h11 has no provider reading yet).
    acquisition((cfg, conn), values=["3.0" if hr == 10 else None for hr in range(24)])

    proposer_client = Client()
    proposer_client.force_login(case.proposer)
    admin_client = Client()
    admin_client.force_login(case.system.member)
    submit_url = (
        f"/api/tenants/{case.system.tenant.pk}/regions/{case.system.region.pk}/"
        f"plants/{case.plant.pk}/change-requests/production/"
    )

    # (1) Submitting 1 quarter over 60m provider hour h10 is refused at creation (400).
    bad = proposer_client.post(
        submit_url,
        {
            "configuration_id": cfg.pk,
            "unit": "MWh",
            "reason": "Single quarter over meter",
            "idempotency_key": str(uuid4()),
            "changes": [
                {
                    "starts_at": h10.isoformat(),
                    "ends_at": (h10 + q).isoformat(),
                    "expected_revision_id": None,
                    "action": "set",
                    "energy": 0.5,
                }
            ],
        },
        content_type="application/json",
    )
    assert bad.status_code == 400
    assert bad.json()["code"] == "production_partial_hour_coverage"
    assert bad.json()["message"] == "Change all four quarters of this hour together."

    # (2) Submitting 1 quarter on h11 (no provider yet) succeeds.
    ok = proposer_client.post(
        submit_url,
        {
            "configuration_id": cfg.pk,
            "unit": "MWh",
            "reason": "Single quarter on empty hour",
            "idempotency_key": str(uuid4()),
            "changes": [
                {
                    "starts_at": h11.isoformat(),
                    "ends_at": (h11 + q).isoformat(),
                    "expected_revision_id": None,
                    "action": "set",
                    "energy": 0.5,
                }
            ],
        },
        content_type="application/json",
    )
    assert ok.status_code == 201, ok.content
    req_id = int(ok.json()["id"])
    detail_url = f"/api/tenants/{case.system.tenant.pk}/change-requests/{req_id}/"
    approve_url = f"{detail_url}approve/"
    initial_fp = admin_client.get(detail_url).json()["review_fingerprint"]

    # An intervening sibling quarter edit in the same hour invalidates
    # review_fingerprint (409 review_context_changed).
    from tests.support.production_changes import edit, write

    write(case.system, case.plant, [edit(h11 + q, 0.4, minutes=15)])
    stale = admin_client.post(
        approve_url,
        {"review_fingerprint": initial_fp},
        content_type="application/json",
    )
    assert stale.status_code == 409
    assert stale.json()["code"] == "review_context_changed"

    # Now an intervening 60m provider reading arrives on h11 too.
    refreshed_fp = admin_client.get(detail_url).json()["review_fingerprint"]
    acquisition(
        (cfg, conn), minute=1, values=["3.0" if hr in {10, 11} else None for hr in range(24)]
    )
    stale_after_meter = admin_client.post(
        approve_url,
        {"review_fingerprint": refreshed_fp},
        content_type="application/json",
    )
    assert stale_after_meter.status_code == 409
    assert stale_after_meter.json()["code"] == "review_context_changed"

    # (3) Approving with the FRESH review_fingerprint when h11 would now be
    # partly masked fails with 409 request_conflict.
    fresh_fp = admin_client.get(detail_url).json()["review_fingerprint"]
    conflict = admin_client.post(
        approve_url,
        {"review_fingerprint": fresh_fp},
        content_type="application/json",
    )
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "request_conflict"
    assert "Change all four quarters of this hour together." in conflict.json()["message"]


def test_production_proposals_parse_raw_json_decimals_and_canonicalize_idempotency_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.plants.models import LicenceKind

    case = _tiered_request_case(
        monkeypatch, dc_mw=0.8, licence_kind=LicenceKind.UNLICENSED, label="crraw"
    )
    cfg = case.plant.current_configuration
    assert cfg is not None
    start, _ = local_day_bounds(DAY, case.system.region.timezone)
    h10 = start + timedelta(hours=10)
    h11 = start + timedelta(hours=11)

    client = Client()
    client.force_login(case.proposer)
    url = (
        f"/api/tenants/{case.system.tenant.pk}/regions/{case.system.region.pk}/"
        f"plants/{case.plant.pk}/change-requests/production/"
    )

    def raw_body(
        slot: datetime, unit: str, energy_token: str, key: str, reason: str = "Fix"
    ) -> str:
        return (
            "{"
            f'"configuration_id": {cfg.pk}, '
            f'"unit": "{unit}", '
            f'"idempotency_key": "{key}", '
            f'"reason": "{reason}", '
            '"changes": [{'
            f'"starts_at": "{slot.isoformat()}", '
            f'"ends_at": "{(slot + timedelta(hours=1)).isoformat()}", '
            '"expected_revision_id": null, '
            '"action": "set", '
            f'"energy": {energy_token}'
            "}]"
            "}"
        )

    for bad_token in ("123.000000000000001", "1.2300000000000001e2"):
        refused = client.post(
            url, raw_body(h10, "kWh", bad_token, str(uuid4())), content_type="application/json"
        )
        assert refused.status_code == 400, (bad_token, refused.content)
        assert "Enter a whole number." in str(refused.json())

    huge = client.post(
        url, raw_body(h11, "MWh", "1e1000000", str(uuid4())), content_type="application/json"
    )
    assert huge.status_code == 400, huge.content
    assert "This value is too large." in str(huge.json())

    baseline = client.post("/api/session/language/", "{", content_type="application/json")
    assert baseline.status_code == 400
    assert baseline.json() == {
        "code": "bad_request",
        "message": "Something went wrong. Try again.",
    }

    for payload in (
        '{"configuration_id": ',
        raw_body(h11, "MWh", "1e99999999999999999999", str(uuid4())),
        raw_body(h11, "MWh", "NaN", str(uuid4())),
        raw_body(h11, "MWh", "Infinity", str(uuid4())),
    ):
        invalid = client.post(url, payload, content_type="application/json")
        assert invalid.status_code == baseline.status_code == 400, (payload, invalid.content)
        assert invalid.json() == baseline.json()
        text = invalid.content.decode("utf-8")
        for leaked in (
            "line ",
            "column ",
            "char ",
            "configuration_id",
            "NaN",
            "Infinity",
            "1e99999999999999999999",
            "JSONDecodeError",
            "InvalidOperation",
            "DecimalException",
            "ValueError",
            "ParseError",
            "Malformed JSON",
        ):
            assert leaked not in text, (payload, leaked, text)

    key = str(uuid4())
    first = client.post(url, raw_body(h10, "kWh", "123", key), content_type="application/json")
    assert first.status_code == 201, first.content
    first_id = first.json()["id"]

    for unit, spelling in (("kWh", "123.0"), ("kWh", "1.23e2"), ("MWh", "0.123")):
        replay = client.post(
            url, raw_body(h10, unit, spelling, key), content_type="application/json"
        )
        assert replay.status_code == 201, (unit, spelling, replay.content)
        assert replay.json()["id"] == first_id

    for unit, changed_energy in (("kWh", "124"), ("MWh", "123"), ("kWh", "123.000000000000001")):
        conflict = client.post(
            url, raw_body(h10, unit, changed_energy, key), content_type="application/json"
        )
        assert conflict.status_code == 409, (unit, changed_energy, conflict.content)
        assert conflict.json()["code"] == "idempotency_key_reused"

    changed_reason = client.post(
        url, raw_body(h10, "kWh", "123", key, reason="Different"), content_type="application/json"
    )
    assert changed_reason.status_code == 409, changed_reason.content
    assert changed_reason.json()["code"] == "idempotency_key_reused"


def test_a_proposed_status_change_keeps_the_untouched_energy_of_an_entry_of_an_earlier_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.plants.models import LicenceKind
    from pyracast.plants.production_changes import ObservationInput
    from tests.support.metering import connect
    from tests.support.production_files import import_file

    case = _tiered_request_case(
        monkeypatch, dc_mw=0.8, licence_kind=LicenceKind.UNLICENSED, label="crinv0"
    )
    start, _ = local_day_bounds(DAY, case.system.region.timezone)
    h12 = start + timedelta(hours=12)
    import_file(
        case.system,
        case.plant,
        [ObservationInput(h12, h12 + timedelta(hours=1), Decimal("0.123456"), "invalid", "meter")],
    )

    connect(case.plant, case.system.admin)
    case.plant.refresh_from_db()
    cfg = case.plant.current_configuration
    assert cfg is not None
    assert cfg.code_run > 0

    client = Client()
    client.force_login(case.proposer)
    url = (
        f"/api/tenants/{case.system.tenant.pk}/regions/{case.system.region.pk}/"
        f"plants/{case.plant.pk}/change-requests/production/"
    )
    entry = ProductionObservation.objects.get(plant=case.plant)

    def propose_valid(energy: float) -> Any:
        return client.post(
            url,
            {
                "configuration_id": cfg.pk,
                "unit": "MWh",
                "idempotency_key": str(uuid4()),
                "reason": "The reading was right",
                "changes": [
                    {
                        "starts_at": h12.isoformat(),
                        "ends_at": (h12 + timedelta(hours=1)).isoformat(),
                        "expected_revision_id": entry.pk,
                        "action": "set",
                        "energy": energy,
                        "quality": "valid",
                    }
                ],
            },
            content_type="application/json",
        )

    retyped = propose_valid(0.123457)
    assert retyped.status_code == 400, retyped.content
    assert "Enter a whole number." in str(retyped.json())
    kept = propose_valid(0.123456)
    assert kept.status_code == 201, kept.content


def test_a_correction_needs_no_reason_but_its_refusal_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    root = f"/api/tenants/{case.system.tenant.pk}"
    body = {
        "configuration_id": case.plant.current_configuration_id,
        "unit": "MWh",
        "changes": [
            {
                "starts_at": NOW - timedelta(hours=1),
                "ends_at": NOW,
                "expected_revision_id": None,
                "action": "set",
                "energy": 1,
            }
        ],
    }
    member, administrator = Client(), Client()
    member.force_login(case.proposer)
    administrator.force_login(case.system.member)
    submit = (
        f"{root}/regions/{case.system.region.pk}/plants/{case.plant.pk}/change-requests/production/"
    )
    sent = [
        member.post(
            submit,
            body | reason | {"idempotency_key": str(uuid4())},
            content_type="application/json",
        )
        for reason in ({"reason": "  "}, {})
    ]
    assert [response.status_code for response in sent] == [201, 201]
    assert [response.json()["reason"] for response in sent] == ["", ""]

    reject = f"{root}/change-requests/{sent[0].json()['id']}/reject/"
    for refused in ({"reason": " "}, {}):
        response = administrator.post(reject, refused, content_type="application/json")
        assert response.status_code == 400
        assert "reason" in response.json()["fields"]
    assert ChangeRequest.objects.filter(status="pending").count() == 2


def test_a_grid_proposal_cannot_be_approved_after_switching_to_gross_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.errors import DomainError

    case = make_request_case(monkeypatch)
    values = incident_values() | {"kind": "grid", "effect": "grid_limit", "grid_limit_mw": 25}
    request = submit_incident(
        *case.scope(case.proposer), action="create", idempotency_key=uuid4(), values=values
    )
    reviewer = case.system.member
    tenant = case.system.tenant.pk
    opened = request_detail(Member(reviewer), tenant, request.pk)
    revise_plant(
        *case.scope(reviewer),
        PlantParameters(
            name=case.plant.name,
            production_start=declared_start(case.plant),
            measurement_basis="ac_generation",
        ),
    )
    with pytest.raises(ConflictError):
        approve_request(
            Member(reviewer), tenant, request.pk, review_fingerprint=opened["review_fingerprint"]
        )
    with pytest.raises(DomainError):
        save_incident(*case.scope(reviewer), **values)
    assert not PlantIncident.objects.filter(plant=case.plant).exists()


def test_replaying_a_pre_limit_outage_proposal_still_matches_a_blank_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    key = uuid4()

    def propose(**extra: Any) -> ChangeRequest:
        return submit_incident(
            *case.scope(case.proposer),
            action="create",
            idempotency_key=key,
            values=incident_values() | extra,
        )

    original = propose()
    assert propose(grid_limit_mw=None).pk == original.pk
    with pytest.raises(ConflictError):
        propose(effect="grid_limit", kind="grid", grid_limit_mw=0)
