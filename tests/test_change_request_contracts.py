from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.test import Client
from django.test.utils import CaptureQueriesContext

from pyracast.accounts.authorization import Member
from pyracast.change_requests.models import ChangeRequest, IncidentChange
from pyracast.change_requests.operations import (
    approve_request,
    mark_seen,
    reject_request,
    submit_incident,
    submit_production,
    withdraw_request,
)
from pyracast.change_requests.preparation import production_context
from pyracast.change_requests.queries import request_detail
from pyracast.errors import ConflictError, ErrorCode
from pyracast.incidents.operations import save_incident
from pyracast.irradiance import local_day_bounds
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasJobStatus,
    EpiasSnapshot,
    EpiasSourceKind,
)
from pyracast.plants.measurements import select_measurements
from pyracast.plants.production_changes import (
    ProductionChange,
    change_production,
    prepare_production_changes,
    production_change_warnings,
)
from tests.support.change_request_boundaries import (
    RequestCase,
    incident_values,
    make_request_case,
    production_request,
)
from tests.support.domain import NOW
from tests.support.metering import connect
from tests.support.production_changes import provider, revert_token
from tests.support.provisional_measurements import DAY, acquisition, hourly_readings
from tests.support.settlement_calibration import settlement

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize(
    ("language", "expected"),
    [
        ("en", "Another outage already covers part of this time. Change the start or the end."),
        (
            "tr",
            "Bu zaman\u0131n bir k\u0131sm\u0131nda başka bir kesinti kay\u0131tl\u0131. "
            "Başlang\u0131c\u0131 veya bitişi değiştirin.",
        ),
    ],
)
def test_approval_validation_detail_is_plain_localized_text(
    monkeypatch: pytest.MonkeyPatch,
    language: str,
    expected: str,
) -> None:
    case = make_request_case(monkeypatch)
    request = submit_incident(
        *case.scope(case.proposer),
        action="create",
        idempotency_key=uuid4(),
        values=incident_values(),
    )
    save_incident(*case.scope(case.system.member), **incident_values())
    detail = request_detail(Member(case.system.member), case.system.tenant.pk, request.pk)
    client = Client(headers={"accept-language": language})
    client.force_login(case.system.member)
    response = client.post(
        f"{case.detail_path(request)}approve/",
        {"review_fingerprint": detail["review_fingerprint"]},
        content_type="application/json",
    )
    assert response.status_code == 409
    assert response.json() == {
        "code": "request_conflict",
        "message": expected,
    }


def production_kwargs(case: RequestCase) -> dict[str, Any]:
    assert case.plant.current_configuration_id is not None
    return {
        "configuration_id": case.plant.current_configuration_id,
        "unit": "MWh",
        "changes": [ProductionChange(NOW - timedelta(hours=1), NOW, None, "set", 1)],
        "reason": "Meter evidence",
        "idempotency_key": uuid4(),
    }


@pytest.mark.parametrize("reason", ["", "   ", "x" * 501])
def test_request_reason_limits_leave_no_pending_request(
    monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    case = make_request_case(monkeypatch)
    kwargs = production_kwargs(case)
    kwargs["reason"] = reason
    with pytest.raises(ValidationError, match="at most 500 characters"):
        submit_production(*case.scope(case.proposer), **kwargs)
    assert not ChangeRequest.objects.exists()


@pytest.mark.parametrize("count", [0, 101])
def test_member_batch_limit_is_independent_of_canonical_import_limit(
    monkeypatch: pytest.MonkeyPatch, count: int
) -> None:
    case = make_request_case(monkeypatch)
    kwargs = production_kwargs(case)
    kwargs["changes"] = kwargs["changes"] * count
    with pytest.raises(ValidationError, match="1 to 100"):
        submit_production(*case.scope(case.proposer), **kwargs)
    assert not ChangeRequest.objects.exists()


@pytest.mark.parametrize(
    ("action", "target", "values", "ends"),
    [
        ("unknown", False, True, False),
        ("create", False, False, False),
        ("create", False, True, True),
        ("update", True, False, False),
        ("resolve", True, True, True),
        ("cancel", True, False, True),
    ],
)
def test_incident_action_rejects_unrelated_or_missing_fields(
    monkeypatch: pytest.MonkeyPatch, action: str, target: bool, values: bool, ends: bool
) -> None:
    case = make_request_case(monkeypatch)
    incident = save_incident(*case.scope(case.system.member), **incident_values())
    with pytest.raises(ValidationError):
        submit_incident(
            *case.scope(case.proposer),
            action=action,
            idempotency_key=uuid4(),
            incident_id=incident.pk if target else None,
            expected_revision=1 if target else None,
            values=incident_values() if values else None,
            ends_at=NOW if ends else None,
        )
    assert not ChangeRequest.objects.exists()
    incident.refresh_from_db()
    assert incident.revision == 1


def test_incident_key_replays_terminal_decision_without_new_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    key = uuid4()
    request = submit_incident(
        *case.scope(case.proposer), action="create", idempotency_key=key, values=incident_values()
    )
    rejected = reject_request(
        Member(case.system.member), case.system.tenant.pk, request.pk, reason="Not confirmed"
    )
    replay = submit_incident(
        *case.scope(case.proposer), action="create", idempotency_key=key, values=incident_values()
    )
    assert replay.pk == rejected.pk
    assert replay.status == "rejected"
    assert IncidentChange.objects.count() == 1


@pytest.mark.parametrize("action", ["withdraw", "seen"])
def test_administrator_cannot_consume_another_members_personal_request_actions(
    monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    case = make_request_case(monkeypatch)
    request = production_request(case)
    if action == "seen":
        reject_request(
            Member(case.system.member), case.system.tenant.pk, request.pk, reason="Not confirmed"
        )
    operation = withdraw_request if action == "withdraw" else mark_seen
    with pytest.raises(ChangeRequest.DoesNotExist):
        operation(Member(case.system.member), case.system.tenant.pk, request.pk)
    request.refresh_from_db()
    assert request.status == ("pending" if action == "withdraw" else "rejected")
    assert request.outcome_seen_at is None


def test_withdrawal_retry_preserves_the_first_outcome(monkeypatch: pytest.MonkeyPatch) -> None:
    case = make_request_case(monkeypatch)
    request = production_request(case)
    first = withdraw_request(Member(case.proposer), case.system.tenant.pk, request.pk)
    repeated = withdraw_request(Member(case.proposer), case.system.tenant.pk, request.pk)
    assert repeated.closed_at == first.closed_at
    assert repeated.status == "withdrawn"


def test_workspace_admin_api_decisions_and_filtered_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    request = production_request(case)
    client = Client()
    client.force_login(case.system.member)
    detail = client.get(case.detail_path(request)).json()
    response = client.post(
        f"{case.detail_path(request)}approve/",
        {"review_fingerprint": detail["review_fingerprint"]},
        content_type="application/json",
    )
    assert response.status_code == 200
    assert response.json()["status"] == "approved"
    kwargs = production_kwargs(case)
    kwargs["changes"] = [
        ProductionChange(
            NOW - timedelta(hours=1),
            NOW,
            request.production_items.get().applied_observation_id,
            "set",
            2,
        )
    ]
    rejected = submit_production(*case.scope(case.proposer), **kwargs)
    response = client.post(
        f"{case.detail_path(rejected)}reject/",
        {"reason": "Not confirmed"},
        content_type="application/json",
    )
    assert response.status_code == 200
    assert response.json()["status"] == "rejected"
    repeated = client.post(
        f"{case.detail_path(rejected)}reject/",
        {"reason": "Different explanation"},
        content_type="application/json",
    )
    assert repeated.status_code == 200
    assert repeated.json()["decision_reason"] == "Not confirmed"
    history = client.get(
        f"/api/tenants/{case.system.tenant.pk}/change-requests/?scope=history&plant_id={case.plant.pk}"
    )
    assert history.status_code == 200
    assert {row["id"] for row in history.json()["results"]} == {request.pk, rejected.pk}
    assert all(not row["can_review"] for row in history.json()["results"])
    assert (
        client.get(
            f"/api/tenants/{case.system.tenant.pk}/change-requests/?plant_id={case.plant.pk + 1}"
        ).json()["results"]
        == []
    )


def test_compiled_turkish_review_conflict_text_is_exact(monkeypatch: pytest.MonkeyPatch) -> None:
    case = make_request_case(monkeypatch)
    request = production_request(case)
    client = Client(headers={"accept-language": "tr"})
    client.force_login(case.system.member)
    response = client.post(
        f"{case.detail_path(request)}approve/",
        {"review_fingerprint": "stale"},
        content_type="application/json",
    )
    assert response.status_code == 409
    assert response.json() == {
        "code": "review_context_changed",
        "message": (
            "Bu değişiklik talebi veya santral siz açt\u0131ktan sonra değişti. "
            "Sayfay\u0131 yenileyip yeniden kontrol edin."
        ),
    }


def test_rejected_production_history_preserves_decision_time_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    configuration = case.plant.current_configuration
    assert configuration is not None
    source = configuration, provider(case.system, case.plant)
    acquisition(source)
    start, end = local_day_bounds(DAY, case.system.binding.timezone)
    request = submit_production(
        *case.scope(case.proposer),
        configuration_id=configuration.pk,
        unit="MWh",
        changes=[ProductionChange(start, start + timedelta(hours=1), None, "set", 1)],
        reason="Meter evidence",
        idempotency_key=uuid4(),
    )
    acquisition(source, minute=1, values=["30"] * 24)
    reject_request(
        Member(case.system.member), case.system.tenant.pk, request.pk, reason="Not confirmed"
    )
    frozen = request_detail(Member(case.system.member), case.system.tenant.pk, request.pk)[
        "production_items"
    ]
    assert frozen[0]["baseline_energy_mwh"] == 26
    assert frozen[0]["current"]["energy_mwh"] == 30
    acquisition(source, minute=2, values=["40"] * 24)
    assert (
        request_detail(
            Member(case.system.member),
            case.system.tenant.pk,
            request.pk,
        )["production_items"]
        == frozen
    )
    assert select_measurements(configuration, start, end, NOW)[0][0].energy_mwh == 40


def test_reverting_the_only_manual_half_hour_restores_a_complete_provider_hour(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    configuration = case.plant.current_configuration
    assert configuration is not None
    acquisition((configuration, provider(case.system, case.plant)))
    start, _ = local_day_bounds(DAY, case.system.binding.timezone)
    saved = change_production(
        *case.scope(case.system.member),
        configuration_id=configuration.pk,
        unit="MWh",
        changes=[ProductionChange(start, start + timedelta(minutes=30), None, "set", 1)],
    )
    with transaction.atomic():
        prepared = prepare_production_changes(
            configuration,
            "MWh",
            [ProductionChange(start, start + timedelta(minutes=30), saved["ids"][0], "revert")],
        )
        assert production_change_warnings(configuration, prepared) == []


def test_approved_member_revert_over_pre_meter_entry_shows_and_restores_the_pre_meter_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    start, end = local_day_bounds(DAY, case.system.binding.timezone)
    slot10 = start + timedelta(hours=10)
    slot11 = start + timedelta(hours=11)
    configuration = case.plant.current_configuration
    assert configuration is not None

    # Pre-meter run-0 entry of 2 MWh before first meter connects.
    change_production(
        *case.scope(case.system.member),
        configuration_id=configuration.pk,
        unit="MWh",
        changes=[ProductionChange(slot10, slot11, None, "set", 2.0)],
    )
    conn = connect(case.plant, case.system.admin)
    case.plant.refresh_from_db()
    configuration = case.plant.current_configuration
    assert configuration is not None
    assert configuration.code_run == 1

    # Meter reports 3 MWh on slot10 and slot11 only; slot12 has neither meter nor pre-meter.
    slot12 = slot11 + timedelta(hours=1)
    slot13 = slot12 + timedelta(hours=1)

    readings = hourly_readings(
        ["3.0" if hour != 12 else None for hour in range(24)],
        DAY,
    )
    job = EpiasCollectionJob.objects.create(
        plant=case.plant,
        connection=conn,
        configuration=configuration,
        connection_revision=conn.revision,
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        target_date=DAY,
        provider_plant={"id": conn.provider_plant_id, "eic": conn.eic, "name": conn.name},
        status=EpiasJobStatus.SUCCEEDED,
        scheduled_for=NOW + timedelta(minutes=1),
        available_at=NOW,
    )
    EpiasSnapshot.objects.create(
        job=job,
        connection=conn,
        configuration=configuration,
        attempt=1,
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        target_date=DAY,
        provider_plant=job.provider_plant,
        raw_payload={"items": []},
        readings=readings,
        content_sha256="m" * 64,
        collected_at=NOW,
        available_at=NOW,
    )
    saved = change_production(
        *case.scope(case.system.member),
        configuration_id=configuration.pk,
        unit="MWh",
        changes=[
            ProductionChange(slot10, slot11, None, "set", 4.0),
            ProductionChange(slot11, slot12, None, "set", 5.0),
            ProductionChange(slot12, slot13, None, "set", 6.0),
        ],
    )
    request = submit_production(
        *case.scope(case.proposer),
        configuration_id=configuration.pk,
        unit="MWh",
        idempotency_key=uuid4(),
        reason="Revert corrections",
        changes=[
            ProductionChange(
                slot10,
                slot11,
                saved["ids"][0],
                "revert",
                expected_revert_token=revert_token(case.plant, slot10),
            ),
            ProductionChange(
                slot11,
                slot12,
                saved["ids"][1],
                "revert",
                expected_revert_token=revert_token(case.plant, slot11),
            ),
            ProductionChange(
                slot12,
                slot13,
                saved["ids"][2],
                "revert",
                expected_revert_token=revert_token(case.plant, slot12),
            ),
        ],
    )
    detail = request_detail(Member(case.system.member), case.system.tenant.pk, request.pk)
    shown10 = detail["production_items"][0]["proposed"]
    assert shown10["energy_mwh"] == 2.0
    assert shown10["source_kind"] == "manual"
    assert detail["production_items"][0]["automatic"]["energy_mwh"] == 3.0
    shown11 = detail["production_items"][1]["proposed"]
    assert shown11["energy_mwh"] == 3.0
    assert shown11["source_kind"] == "realtime_generation"
    assert detail["production_items"][2]["proposed"] is None

    approve_request(
        Member(case.system.member),
        case.system.tenant.pk,
        request.pk,
        review_fingerprint=detail["review_fingerprint"],
    )
    selected, _ = select_measurements(configuration, start, end, NOW)
    by_slot = {row.starts_at: row for row in selected}
    assert by_slot[slot10].energy_mwh == shown10["energy_mwh"]
    assert by_slot[slot10].snapshot is None
    assert by_slot[slot11].energy_mwh == shown11["energy_mwh"]
    slot11_snapshot = by_slot[slot11].snapshot
    assert slot11_snapshot is not None
    assert slot11_snapshot.source_kind == shown11["source_kind"]
    assert slot12 not in by_slot


def test_member_request_review_counts_pre_meter_half_hour_coverage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    start, _ = local_day_bounds(DAY, case.system.binding.timezone)
    h10 = start + timedelta(hours=10)
    h10_30 = h10 + timedelta(minutes=30)
    h11 = h10 + timedelta(hours=1)
    h12 = start + timedelta(hours=12)
    h12_30 = h12 + timedelta(minutes=30)
    h13 = h12 + timedelta(hours=1)
    h14 = start + timedelta(hours=14)
    h14_30 = h14 + timedelta(minutes=30)
    h15 = h14 + timedelta(hours=1)
    h15_30 = h15 + timedelta(minutes=30)
    h16 = h15 + timedelta(hours=1)
    h17 = start + timedelta(hours=17)
    h17_30 = h17 + timedelta(minutes=30)
    h18 = start + timedelta(hours=18)
    h18_30 = h18 + timedelta(minutes=30)
    h19 = h18 + timedelta(hours=1)
    configuration = case.plant.current_configuration
    assert configuration is not None

    # Pre-meter entries: 10:00-10:30 (eligible), 14:30-15:30 (suppressed by 14:00-15:00),
    # and 17:30-18:30 (suppressed by 18:00-19:00).
    change_production(
        *case.scope(case.system.member),
        configuration_id=configuration.pk,
        unit="MWh",
        changes=[
            ProductionChange(h10, h10_30, None, "set", 1.5),
            ProductionChange(h14_30, h15_30, None, "set", 1.6),
            ProductionChange(h17_30, h18_30, None, "set", 1.7),
        ],
    )
    conn = connect(case.plant, case.system.admin)
    case.plant.refresh_from_db()
    configuration = case.plant.current_configuration
    assert configuration is not None
    assert configuration.code_run == 1
    settlement(
        conn,
        configuration,
        DAY,
        source_kind="realtime_generation",
        value=3,
        identity={"id": conn.provider_plant_id, "eic": conn.eic, "name": conn.name},
    )
    change_production(
        *case.scope(case.system.member),
        configuration_id=configuration.pk,
        unit="MWh",
        changes=[
            ProductionChange(h14, h15, None, "set", 4.0),
            ProductionChange(h18, h19, None, "set", 4.1),
        ],
    )

    request = submit_production(
        *case.scope(case.proposer),
        configuration_id=configuration.pk,
        unit="MWh",
        idempotency_key=uuid4(),
        reason="Fill second half",
        changes=[
            ProductionChange(h10_30, h11, None, "set", 2.0),
            ProductionChange(h12_30, h13, None, "set", 2.0),
        ],
    )
    items = production_context(request)
    assert items[0]["warnings"] == []
    assert items[1]["warnings"] == [
        {"code": "provider_hour_incomplete", "starts_at": h12, "ends_at": h13}
    ]

    # Start boundary suppression: 15:30-16:00 over suppressed 14:30-15:30 warns on 15:00-16:00.
    start_req = submit_production(
        *case.scope(case.proposer),
        configuration_id=configuration.pk,
        unit="MWh",
        idempotency_key=uuid4(),
        reason="Start boundary half",
        changes=[ProductionChange(h15_30, h16, None, "set", 2.1)],
    )
    assert production_context(start_req)[0]["warnings"] == [
        {"code": "provider_hour_incomplete", "starts_at": h15, "ends_at": h16}
    ]

    # End boundary mirror: 17:00-17:30 over suppressed 17:30-18:30 warns on 17:00-18:00.
    end_req = submit_production(
        *case.scope(case.proposer),
        configuration_id=configuration.pk,
        unit="MWh",
        idempotency_key=uuid4(),
        reason="End boundary half",
        changes=[ProductionChange(h17, h17_30, None, "set", 2.2)],
    )
    assert production_context(end_req)[0]["warnings"] == [
        {"code": "provider_hour_incomplete", "starts_at": h17, "ends_at": h18}
    ]


def test_completed_incident_proposal_preserves_its_bounded_period(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    values = {**incident_values(), "ends_at": NOW - timedelta(hours=1)}
    request = submit_incident(
        *case.scope(case.proposer), action="create", idempotency_key=uuid4(), values=values
    )
    detail = request_detail(Member(case.system.member), case.system.tenant.pk, request.pk)
    approved = approve_request(
        Member(case.system.member),
        case.system.tenant.pk,
        request.pk,
        review_fingerprint=detail["review_fingerprint"],
    )
    revision = approved.incident_change.applied_revision
    assert revision is not None
    assert revision.snapshot["ends_at"] == values["ends_at"].isoformat()


def test_production_review_query_count_does_not_grow_with_existing_head_items(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    configuration_id = case.plant.current_configuration_id
    assert configuration_id is not None
    changes = [
        ProductionChange(
            NOW - timedelta(hours=5 - index), NOW - timedelta(hours=4 - index), None, "set", 1
        )
        for index in range(5)
    ]
    saved = change_production(
        *case.scope(case.system.member),
        configuration_id=configuration_id,
        unit="MWh",
        changes=changes,
    )
    query_counts = []
    for count in (1, 2, 5):
        corrections = [
            ProductionChange(row.starts_at, row.ends_at, head_id, "set", 2)
            for row, head_id in zip(changes[:count], saved["ids"][:count], strict=True)
        ]
        request = submit_production(
            *case.scope(case.proposer),
            configuration_id=configuration_id,
            unit="MWh",
            changes=corrections,
            reason="Verified corrections",
            idempotency_key=uuid4(),
        )
        request = ChangeRequest.objects.select_related("configuration__binding").get(pk=request.pk)
        with CaptureQueriesContext(connection) as captured:
            context = production_context(request)
        assert len(context) == count
        assert all(item["current"]["energy_mwh"] == 1 for item in context)
        assert all(item["proposed"]["energy_mwh"] == 2 for item in context)
        query_counts.append(len(captured))
    assert query_counts == [query_counts[0]] * 3


TRIAGE_FIELDS = (
    "timezone",
    "item_count",
    "period_start",
    "period_end",
    "incident_action",
    "incident_title",
)


def _inbox(case: RequestCase) -> tuple[Client, dict[int, dict[str, Any]]]:
    client = Client()
    client.force_login(case.system.member)
    response = client.get(f"/api/tenants/{case.system.tenant.pk}/change-requests/?scope=pending")
    assert response.status_code == 200
    return client, {row["id"]: row for row in response.json()["results"]}


def _moment(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value)


def test_inbox_summaries_name_the_period_item_count_and_outage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    configuration_id = case.plant.current_configuration_id
    assert configuration_id is not None
    production = submit_production(
        *case.scope(case.proposer),
        configuration_id=configuration_id,
        unit="MWh",
        changes=[
            ProductionChange(NOW - timedelta(hours=3), NOW - timedelta(hours=2), None, "set", 1),
            ProductionChange(NOW - timedelta(hours=2), NOW - timedelta(hours=1), None, "set", 2),
        ],
        reason="Verified meter readings",
        idempotency_key=uuid4(),
    )
    created = submit_incident(
        *case.scope(case.proposer),
        action="create",
        idempotency_key=uuid4(),
        values={**incident_values(), "starts_at": NOW - timedelta(hours=6)},
    )
    ongoing = save_incident(*case.scope(case.system.member), **incident_values())
    updated = submit_incident(
        *case.scope(case.proposer),
        action="update",
        idempotency_key=uuid4(),
        values={**incident_values(), "title": "Inverter replaced"},
        incident_id=ongoing.pk,
        expected_revision=ongoing.revision,
    )
    resolved = submit_incident(
        *case.scope(case.proposer),
        action="resolve",
        idempotency_key=uuid4(),
        ends_at=NOW - timedelta(minutes=30),
        incident_id=ongoing.pk,
        expected_revision=ongoing.revision,
    )
    cancelled = submit_incident(
        *case.scope(case.proposer),
        action="cancel",
        idempotency_key=uuid4(),
        incident_id=ongoing.pk,
        expected_revision=ongoing.revision,
    )
    timezone_name = case.system.region.timezone
    expected = {
        production.pk: (2, NOW - timedelta(hours=3), NOW - timedelta(hours=1), None, None),
        created.pk: (1, NOW - timedelta(hours=6), None, "create", "Inverter maintenance"),
        updated.pk: (1, ongoing.starts_at, None, "update", "Inverter replaced"),
        resolved.pk: (
            1,
            ongoing.starts_at,
            NOW - timedelta(minutes=30),
            "resolve",
            "Inverter maintenance",
        ),
        cancelled.pk: (1, ongoing.starts_at, None, "cancel", "Inverter maintenance"),
    }
    client, rows = _inbox(case)
    assert rows.keys() == expected.keys()
    for request_id, (count, start, end, action, title) in expected.items():
        summary = rows[request_id]
        assert summary["timezone"] == timezone_name
        assert summary["item_count"] == count
        assert _moment(summary["period_start"]) == start
        assert _moment(summary["period_end"]) == end
        assert summary["incident_action"] == action
        assert summary["incident_title"] == title
        detail = client.get(f"/api/tenants/{case.system.tenant.pk}/change-requests/{request_id}/")
        assert {field: detail.json()[field] for field in TRIAGE_FIELDS} == {
            field: summary[field] for field in TRIAGE_FIELDS
        }


def test_resolve_and_cancel_summaries_describe_the_revision_they_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    ongoing = save_incident(*case.scope(case.system.member), **incident_values())
    resolved = submit_incident(
        *case.scope(case.proposer),
        action="resolve",
        idempotency_key=uuid4(),
        ends_at=NOW - timedelta(minutes=30),
        incident_id=ongoing.pk,
        expected_revision=ongoing.revision,
    )
    cancelled = submit_incident(
        *case.scope(case.proposer),
        action="cancel",
        idempotency_key=uuid4(),
        incident_id=ongoing.pk,
        expected_revision=ongoing.revision,
    )
    save_incident(
        *case.scope(case.system.member),
        incident_id=ongoing.pk,
        expected_revision=ongoing.revision,
        **{**incident_values(), "title": "Grid outage", "starts_at": NOW - timedelta(minutes=20)},
    )
    client, rows = _inbox(case)
    for request, end, action in (
        (resolved, NOW - timedelta(minutes=30), "resolve"),
        (cancelled, None, "cancel"),
    ):
        summary = rows[request.pk]
        assert summary["incident_action"] == action
        assert summary["incident_title"] == "Inverter maintenance"
        assert _moment(summary["period_start"]) == ongoing.starts_at
        assert _moment(summary["period_end"]) == end
        detail = client.get(case.detail_path(request)).json()
        assert {field: detail[field] for field in TRIAGE_FIELDS} == {
            field: summary[field] for field in TRIAGE_FIELDS
        }


def test_inbox_query_count_does_not_grow_with_items(monkeypatch: pytest.MonkeyPatch) -> None:
    case = make_request_case(monkeypatch)
    configuration_id = case.plant.current_configuration_id
    assert configuration_id is not None
    client = Client()
    client.force_login(case.system.member)
    path = f"/api/tenants/{case.system.tenant.pk}/change-requests/?scope=pending"
    assert client.get(path).status_code == 200
    query_counts = []
    for round_number in range(3):
        end = NOW - timedelta(hours=4 * round_number)
        submit_production(
            *case.scope(case.proposer),
            configuration_id=configuration_id,
            unit="MWh",
            changes=[
                ProductionChange(
                    end - timedelta(hours=2), end - timedelta(hours=1), None, "set", 1
                ),
                ProductionChange(end - timedelta(hours=1), end, None, "set", 1),
            ],
            reason="Verified meter readings",
            idempotency_key=uuid4(),
        )
        incident = save_incident(
            *case.scope(case.system.member),
            **{
                **incident_values(),
                "starts_at": end - timedelta(hours=3),
                "ends_at": end - timedelta(hours=2),
            },
        )
        submit_incident(
            *case.scope(case.proposer),
            action="cancel",
            idempotency_key=uuid4(),
            incident_id=incident.pk,
            expected_revision=incident.revision,
        )
        with CaptureQueriesContext(connection) as captured:
            response = client.get(path)
        assert response.status_code == 200
        assert len(response.json()["results"]) == 2 * (round_number + 1)
        query_counts.append(len(captured))
    assert query_counts == [query_counts[0]] * 3


def test_changing_a_revert_proposed_outcome_invalidates_review_fingerprint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    start, _ = local_day_bounds(DAY, case.system.binding.timezone)
    slot10 = start + timedelta(hours=10)
    slot11 = start + timedelta(hours=11)
    configuration = case.plant.current_configuration
    assert configuration is not None

    # Pre-meter run-0 entry is valid; after connecting, an invalid run-1 correction covers it.
    change_production(
        *case.scope(case.system.member),
        configuration_id=configuration.pk,
        unit="MWh",
        changes=[ProductionChange(slot10, slot11, None, "set", 2.0, quality="valid")],
    )
    connect(case.plant, case.system.admin)
    case.plant.refresh_from_db()
    configuration = case.plant.current_configuration
    assert configuration is not None
    assert configuration.code_run == 1

    saved = change_production(
        *case.scope(case.system.member),
        configuration_id=configuration.pk,
        unit="MWh",
        changes=[ProductionChange(slot10, slot11, None, "set", 4.0, quality="invalid")],
    )
    request = submit_production(
        *case.scope(case.proposer),
        configuration_id=configuration.pk,
        unit="MWh",
        idempotency_key=uuid4(),
        reason="Revert invalid entry",
        changes=[
            ProductionChange(
                slot10,
                slot11,
                saved["ids"][0],
                "revert",
                expected_revert_token=revert_token(case.plant, slot10),
            )
        ],
    )
    before = request_detail(Member(case.system.member), case.system.tenant.pk, request.pk)
    before_item = before["production_items"][0]
    assert before_item["current"]["quality"] == "invalid"
    assert before_item["proposed"]["energy_mwh"] == 2.0
    assert before_item["proposed"]["quality"] == "valid"

    # An incident over the hour leaves the invalid current entry and heads unchanged,
    # while changing the post-revert proposed quality from valid to outage.
    save_incident(
        *case.scope(case.system.member),
        **{**incident_values(), "starts_at": slot10, "ends_at": slot11},
    )
    after = request_detail(Member(case.system.member), case.system.tenant.pk, request.pk)
    after_item = after["production_items"][0]
    assert after_item["current"] == before_item["current"]
    assert after_item["automatic"] == before_item["automatic"]
    assert after_item["provider_intervals"] == before_item["provider_intervals"]
    assert after_item["warnings"] == before_item["warnings"]
    assert after_item["proposed"]["quality"] == "outage"
    assert after["review_fingerprint"] != before["review_fingerprint"]

    with pytest.raises(ConflictError) as error:
        approve_request(
            Member(case.system.member),
            case.system.tenant.pk,
            request.pk,
            review_fingerprint=before["review_fingerprint"],
        )
    assert error.value.code == ErrorCode.REVIEW_CONTEXT_CHANGED


def test_member_revert_inbox_preserves_actual_bounds_for_half_hour_offset_and_partial_fallbacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    start, end = local_day_bounds(DAY, case.system.binding.timezone)
    h09 = start + timedelta(hours=9)
    h09_30 = h09 + timedelta(minutes=30)
    h10 = start + timedelta(hours=10)
    h10_30 = h10 + timedelta(minutes=30)
    h11 = start + timedelta(hours=11)
    h11_30 = h11 + timedelta(minutes=30)
    h12 = start + timedelta(hours=12)
    h12_30 = h12 + timedelta(minutes=30)
    h13 = start + timedelta(hours=13)
    configuration = case.plant.current_configuration
    assert configuration is not None

    # Pre-meter run-0 half-hour entry at 12:00-12:30 with sensitive free-text source.
    change_production(
        *case.scope(case.system.member),
        configuration_id=configuration.pk,
        unit="MWh",
        changes=[
            ProductionChange(
                h12, h12_30, None, "set", 1.25, source="EPİAŞ Solcast site 987654"
            )
        ],
    )
    conn = connect(case.plant, case.system.admin)
    conn.settlement_plant_id = 77
    conn.save(update_fields=("settlement_plant_id",))
    case.plant.refresh_from_db()
    configuration = case.plant.current_configuration
    assert configuration is not None
    assert configuration.code_run == 1

    meter_by_hour = {9: "3.0", 10: "4.0", 11: "3.5", 12: "2.5"}
    job = EpiasCollectionJob.objects.create(
        plant=case.plant,
        connection=conn,
        configuration=configuration,
        connection_revision=conn.revision,
        source_kind=EpiasSourceKind.SETTLEMENT_INJECTION,
        target_date=DAY,
        provider_plant={"id": conn.settlement_plant_id, "eic": conn.eic, "name": conn.name},
        status=EpiasJobStatus.SUCCEEDED,
        scheduled_for=NOW + timedelta(minutes=1),
        available_at=NOW,
    )
    EpiasSnapshot.objects.create(
        job=job,
        connection=conn,
        configuration=configuration,
        attempt=1,
        source_kind=EpiasSourceKind.SETTLEMENT_INJECTION,
        target_date=DAY,
        provider_plant=job.provider_plant,
        raw_payload={"items": []},
        readings=hourly_readings([meter_by_hour.get(hour) for hour in range(24)], DAY),
        content_sha256="u" * 64,
        collected_at=NOW,
        available_at=NOW,
    )
    saved = change_production(
        *case.scope(case.system.member),
        configuration_id=configuration.pk,
        unit="MWh",
        changes=[
            ProductionChange(h09_30, h10_30, None, "set", 0.75),
            ProductionChange(h11_30, h12, None, "set", 0.50),
            ProductionChange(h12, h13, None, "set", 6.00),
        ],
    )["ids"]

    request = submit_production(
        *case.scope(case.proposer),
        configuration_id=configuration.pk,
        unit="MWh",
        idempotency_key=uuid4(),
        reason="Restore underlying readings",
        changes=[
            ProductionChange(
                h09_30,
                h10_30,
                saved[0],
                "revert",
                expected_revert_token=revert_token(case.plant, h09_30),
            ),
            ProductionChange(
                h11_30,
                h12,
                saved[1],
                "revert",
                expected_revert_token=revert_token(case.plant, h11_30, minutes=30),
            ),
            ProductionChange(
                h12,
                h13,
                saved[2],
                "revert",
                expected_revert_token=revert_token(case.plant, h12),
            ),
        ],
    )
    detail = request_detail(Member(case.system.member), case.system.tenant.pk, request.pk)
    items = detail["production_items"]
    assert len(items) == 3

    def intervals_of(item: dict[str, Any]) -> list[tuple[Any, ...]]:
        outcome = item["revert_effective"]
        assert outcome is not None
        return [
            (
                item_row["starts_at"],
                item_row["ends_at"],
                item_row["energy_mwh"],
                item_row["quality"],
                item_row["source_kind"],
                item_row["provisional"],
            )
            for item_row in outcome["intervals"]
        ]

    # Offset 09:30-10:30 restores both meter hours; exact-slot proposed stays None.
    assert items[0]["proposed"] is None
    assert intervals_of(items[0]) == [
        (h09, h10, 3.0, "valid", "meter", False),
        (h10, h11, 4.0, "valid", "meter", False),
    ]
    # Half-hour 11:30-12:00 restores 11:00-12:00 meter; exact-slot proposed stays None.
    assert items[1]["proposed"] is None
    assert intervals_of(items[1]) == [(h11, h12, 3.5, "valid", "meter", False)]
    # Full hour 12:00-13:00 restores 12:00-12:30 pre-meter without copying free-text source.
    assert items[2]["proposed"] is None
    assert intervals_of(items[2]) == [(h12, h12_30, 1.25, "valid", "earlier_entered", False)]
    assert "source" not in items[2]["revert_effective"]["intervals"][0]

    # Updating the 11:00-12:00 meter reading invalidates the earlier review_fingerprint even though
    # the half-hour item's exact-slot proposed stays None.
    updated_meter = {**meter_by_hour, 11: "4.5"}
    EpiasSnapshot.objects.create(
        job=job,
        connection=conn,
        configuration=configuration,
        attempt=2,
        source_kind=EpiasSourceKind.SETTLEMENT_INJECTION,
        target_date=DAY,
        provider_plant=job.provider_plant,
        raw_payload={"items": []},
        readings=hourly_readings([updated_meter.get(hour) for hour in range(24)], DAY),
        content_sha256="v" * 64,
        collected_at=NOW,
        available_at=NOW,
    )
    with pytest.raises(ConflictError) as stale_err:
        approve_request(
            Member(case.system.member),
            case.system.tenant.pk,
            request.pk,
            review_fingerprint=detail["review_fingerprint"],
        )
    assert stale_err.value.code == ErrorCode.REVIEW_CONTEXT_CHANGED

    refreshed = request_detail(Member(case.system.member), case.system.tenant.pk, request.pk)
    assert refreshed["production_items"][1]["proposed"] is None
    assert intervals_of(refreshed["production_items"][1]) == [(h11, h12, 4.5, "valid", "meter", False)]

    # Approving with the refreshed fingerprint restores the exact promised native intervals.
    approve_request(
        Member(case.system.member),
        case.system.tenant.pk,
        request.pk,
        review_fingerprint=refreshed["review_fingerprint"],
    )
    selected, _ = select_measurements(configuration, start, end, NOW)
    selected_bounds = [
        (row.starts_at, row.ends_at, row.energy_mwh, row.snapshot is None) for row in selected
    ]
    assert selected_bounds == [
        (h09, h10, 3.0, False),
        (h10, h11, 4.0, False),
        (h11, h12, 4.5, False),
        (h12, h12_30, 1.25, True),
    ]


def test_set_only_proposal_review_context_omits_proposed_and_revert_effective(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.change_requests.preparation import review_context

    case = make_request_case(monkeypatch)
    configuration = case.plant.current_configuration
    assert configuration is not None
    start, _ = local_day_bounds(DAY, case.system.binding.timezone)
    request = submit_production(
        *case.scope(case.proposer),
        configuration_id=configuration.pk,
        unit="MWh",
        idempotency_key=uuid4(),
        reason="Verified meter reading",
        changes=[ProductionChange(start, start + timedelta(hours=1), None, "set", 1.234567)],
    )
    items = production_context(request)
    ctx = review_context(request, case.plant, production_items=items)
    assert set(ctx["items"][0]) == {
        "starts_at",
        "ends_at",
        "current",
        "automatic",
        "provider_intervals",
        "warnings",
    }


def test_member_revert_proposal_refuses_when_settlement_changes_displayed_outcome(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    start, _ = local_day_bounds(DAY, case.system.binding.timezone)
    h10 = start + timedelta(hours=10)
    h11 = start + timedelta(hours=11)
    h14 = start + timedelta(hours=14)
    h14_30 = h14 + timedelta(minutes=30)
    h15 = start + timedelta(hours=15)

    conn = connect(case.plant, case.system.admin)
    conn.settlement_plant_id = 77
    conn.save(update_fields=("settlement_plant_id",))
    case.plant.refresh_from_db()
    cfg = case.plant.current_configuration
    assert cfg is not None

    realtime_job = EpiasCollectionJob.objects.create(
        plant=case.plant,
        connection=conn,
        configuration=cfg,
        connection_revision=conn.revision,
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        target_date=DAY,
        provider_plant={"id": conn.provider_plant_id, "eic": conn.eic, "name": conn.name},
        status=EpiasJobStatus.SUCCEEDED,
        scheduled_for=NOW + timedelta(minutes=1),
        available_at=NOW,
    )
    EpiasSnapshot.objects.create(
        job=realtime_job,
        connection=conn,
        configuration=cfg,
        attempt=1,
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        target_date=DAY,
        provider_plant=realtime_job.provider_plant,
        raw_payload={"items": []},
        readings=hourly_readings(
            ["3.0" if h == 10 else ("5.0" if h == 14 else None) for h in range(24)], DAY
        ),
        content_sha256="d" * 64,
        collected_at=NOW,
        available_at=NOW,
    )
    saved = change_production(
        *case.scope(case.system.member),
        configuration_id=cfg.pk,
        unit="MWh",
        changes=[
            ProductionChange(h10, h11, None, "set", 5.0),
            ProductionChange(h14, h14_30, None, "set", 1.5),
            ProductionChange(h14_30, h15, None, "set", 1.7),
        ],
    )["ids"]

    member_client = Client()
    member_client.force_login(case.proposer)
    prod_url = (
        f"/api/tenants/{case.system.tenant.pk}/regions/{case.system.region.pk}"
        f"/plants/{case.plant.pk}/production/"
    )
    req_url = (
        f"/api/tenants/{case.system.tenant.pk}/regions/{case.system.region.pk}"
        f"/plants/{case.plant.pk}/change-requests/production/"
    )
    preview = member_client.get(
        prod_url,
        {"start_date": DAY.isoformat(), "end_date": DAY.isoformat(), "native_intervals": "true"},
    )
    assert preview.status_code == 200
    by_slot = {
        (datetime.fromisoformat(row["starts_at"]), datetime.fromisoformat(row["ends_at"])): row
        for row in preview.json()["intervals"]
    }
    token_prov3 = by_slot[(h10, h11)]["revert_effective"]["token"]
    token_h14 = by_slot[(h14, h14_30)]["revert_effective"]["token"]
    token_h14_30 = by_slot[(h14_30, h15)]["revert_effective"]["token"]
    assert by_slot[(h14, h14_30)]["revert_effective"]["intervals"] == []
    assert by_slot[(h14_30, h15)]["revert_effective"]["intervals"] == []

    # Submitting both sibling half-hour reverts together with their single-interval empty tokens is
    # refused because the submitted batch restores the 5.0 MWh meter hour instead of empty.
    batch_mismatch = member_client.post(
        req_url,
        {
            "configuration_id": cfg.pk,
            "unit": "MWh",
            "idempotency_key": str(uuid4()),
            "reason": "Remove both halves",
            "changes": [
                {
                    "starts_at": h14.isoformat(),
                    "ends_at": h14_30.isoformat(),
                    "expected_revision_id": saved[1],
                    "action": "revert",
                    "expected_revert_token": token_h14,
                },
                {
                    "starts_at": h14_30.isoformat(),
                    "ends_at": h15.isoformat(),
                    "expected_revision_id": saved[2],
                    "action": "revert",
                    "expected_revert_token": token_h14_30,
                },
            ],
        },
        content_type="application/json",
    )
    assert batch_mismatch.status_code == 409, batch_mismatch.content
    assert batch_mismatch.json()["code"] == "production_revision_changed"

    # Settlement supplies 4.0 MWh for 10:00-11:00 between preview and submit.
    settlement_job = EpiasCollectionJob.objects.create(
        plant=case.plant,
        connection=conn,
        configuration=cfg,
        connection_revision=conn.revision,
        source_kind=EpiasSourceKind.SETTLEMENT_INJECTION,
        target_date=DAY,
        provider_plant={"id": conn.settlement_plant_id, "eic": conn.eic, "name": conn.name},
        status=EpiasJobStatus.SUCCEEDED,
        scheduled_for=NOW + timedelta(minutes=1),
        available_at=NOW,
    )
    EpiasSnapshot.objects.create(
        job=settlement_job,
        connection=conn,
        configuration=cfg,
        attempt=1,
        source_kind=EpiasSourceKind.SETTLEMENT_INJECTION,
        target_date=DAY,
        provider_plant=settlement_job.provider_plant,
        raw_payload={"items": []},
        readings=hourly_readings(["4.0" if h == 10 else None for h in range(24)], DAY),
        content_sha256="e" * 64,
        collected_at=NOW,
        available_at=NOW,
    )

    stale = member_client.post(
        req_url,
        {
            "configuration_id": cfg.pk,
            "unit": "MWh",
            "idempotency_key": str(uuid4()),
            "reason": "Restore meter reading",
            "changes": [
                {
                    "starts_at": h10.isoformat(),
                    "ends_at": h11.isoformat(),
                    "expected_revision_id": saved[0],
                    "action": "revert",
                    "expected_revert_token": token_prov3,
                }
            ],
        },
        content_type="application/json",
    )
    assert stale.status_code == 409, stale.content
    assert stale.json()["code"] == "production_revision_changed"
    assert not ChangeRequest.objects.exists()

    # Reloading gives the 4.0 MWh settlement token; submission succeeds and idempotent replay holds.
    refreshed = member_client.get(
        prod_url,
        {"start_date": DAY.isoformat(), "end_date": DAY.isoformat(), "native_intervals": "true"},
    )
    row10 = next(
        row
        for row in refreshed.json()["intervals"]
        if datetime.fromisoformat(row["starts_at"]) == h10
    )
    token_sett4 = row10["revert_effective"]["token"]
    assert token_sett4 != token_prov3

    replay_key = str(uuid4())
    fresh_body = {
        "configuration_id": cfg.pk,
        "unit": "MWh",
        "idempotency_key": replay_key,
        "reason": "Restore settlement reading",
        "changes": [
            {
                "starts_at": h10.isoformat(),
                "ends_at": h11.isoformat(),
                "expected_revision_id": saved[0],
                "action": "revert",
                "expected_revert_token": token_sett4,
            }
        ],
    }
    created = member_client.post(req_url, fresh_body, content_type="application/json")
    assert created.status_code == 201, created.content

    EpiasSnapshot.objects.create(
        job=settlement_job,
        connection=conn,
        configuration=cfg,
        attempt=2,
        source_kind=EpiasSourceKind.SETTLEMENT_INJECTION,
        target_date=DAY,
        provider_plant=settlement_job.provider_plant,
        raw_payload={"items": []},
        readings=hourly_readings(["4.5" if h == 10 else None for h in range(24)], DAY),
        content_sha256="f" * 64,
        collected_at=NOW,
        available_at=NOW,
    )
    replayed = member_client.post(req_url, fresh_body, content_type="application/json")
    assert replayed.status_code == 201, replayed.content
    assert replayed.json()["id"] == created.json()["id"]
