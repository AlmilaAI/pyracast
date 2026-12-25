from datetime import UTC, datetime, timedelta
from decimal import Decimal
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
from pyracast.change_requests.preparation import production_context, review_context
from pyracast.change_requests.queries import request_detail
from pyracast.errors import ConflictError, DomainError, ErrorCode
from pyracast.incidents.models import PlantIncident
from pyracast.incidents.operations import finish_incident, save_incident
from pyracast.local_time import local_day_bounds
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasJobStatus,
    EpiasSnapshot,
    EpiasSourceKind,
)
from pyracast.plants.measurements import select_measurements
from pyracast.plants.models import ProductionObservation
from pyracast.plants.production_changes import (
    ProductionChange,
    change_production,
    prepare_production_changes,
)
from tests.support.change_request_boundaries import (
    RequestCase,
    incident_values,
    make_request_case,
    production_request,
)
from tests.support.domain import NOW, declared_start
from tests.support.meter_periods import record_settlement_identity
from tests.support.metering import connect
from tests.support.production_changes import provider, revert_token
from tests.support.provisional_measurements import DAY, acquisition, hourly_readings
from tests.support.settlement_snapshots import settlement

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize(
    ("language", "expected"),
    [
        (
            "en",
            "The outage that starts on 9 November 14:00 covers part of this time. "
            "Correct that outage, or change the start or the end.",
        ),
        (
            "tr",
            "9 Kas\u0131m 14:00 başlang\u0131çl\u0131 kesinti bu zaman\u0131n bir "
            "k\u0131sm\u0131n\u0131 kaps\u0131yor. O kesintiyi düzeltin veya başlang\u0131c\u0131 "
            "ya da bitişi değiştirin.",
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


YEAR_226 = datetime(226, 11, 9, 11, tzinfo=UTC)


def test_a_start_before_production_is_refused_when_saved_and_when_proposed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    opening = local_day_bounds(declared_start(case.plant), case.system.region.timezone)[0]
    for starts_at in (datetime.min.replace(tzinfo=UTC), YEAR_226, opening - timedelta(minutes=1)):
        values = {**incident_values(), "starts_at": starts_at}
        with pytest.raises(DomainError) as saved:
            save_incident(*case.scope(case.system.member), **values)
        with pytest.raises(DomainError) as proposed:
            submit_incident(
                *case.scope(case.proposer), action="create", idempotency_key=uuid4(), values=values
            )
        for refused in (saved.value, proposed.value):
            assert (refused.code, refused.field) == (ErrorCode.INVALID_REQUEST, "starts_at")
            assert refused.messages == ["Choose the production start date or a later day."]
    assert not PlantIncident.objects.exists()
    assert not ChangeRequest.objects.exists()

    first_day = {**incident_values(), "starts_at": opening, "ends_at": opening + timedelta(hours=1)}
    assert save_incident(*case.scope(case.system.member), **first_day).starts_at == opening


def test_an_outage_that_already_starts_before_production_can_be_edited_and_ended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    row = save_incident(*case.scope(case.system.member), **incident_values())
    PlantIncident.objects.filter(pk=row.pk).update(starts_at=YEAR_226)
    values = {**incident_values(), "starts_at": YEAR_226, "title": "Corrected title"}
    edited = save_incident(
        *case.scope(case.system.member), incident_id=row.pk, expected_revision=1, **values
    )
    assert (edited.title, edited.revision) == ("Corrected title", 2)
    with pytest.raises(DomainError) as moved:
        save_incident(
            *case.scope(case.system.member),
            incident_id=row.pk,
            expected_revision=2,
            **{**values, "starts_at": YEAR_226 + timedelta(days=1)},
        )
    assert moved.value.field == "starts_at"
    ended = finish_incident(
        *case.scope(case.system.member), incident_id=row.pk, expected_revision=2, ends_at=NOW
    )
    assert ended.ends_at == NOW


def production_kwargs(case: RequestCase) -> dict[str, Any]:
    assert case.plant.current_configuration_id is not None
    return {
        "configuration_id": case.plant.current_configuration_id,
        "unit": "MWh",
        "changes": [ProductionChange(NOW - timedelta(hours=1), NOW, None, "set", Decimal(1))],
        "reason": "Meter evidence",
        "idempotency_key": uuid4(),
    }


def test_a_too_long_request_reason_leaves_no_pending_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    kwargs = production_kwargs(case)
    kwargs["reason"] = "x" * 501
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
            Decimal(2),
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
    start, end = local_day_bounds(DAY, case.system.region.timezone)
    request = submit_production(
        *case.scope(case.proposer),
        configuration_id=configuration.pk,
        unit="MWh",
        changes=[ProductionChange(start, start + timedelta(hours=1), None, "set", Decimal(1))],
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
    start, _ = local_day_bounds(DAY, case.system.region.timezone)
    legacy = ProductionObservation.objects.create(
        plant=case.plant,
        configuration=configuration,
        code_run=configuration.code_run,
        measurement_basis=configuration.measurement_basis,
        starts_at=start,
        ends_at=start + timedelta(minutes=30),
        energy_mwh=Decimal("1.000000"),
        quality="valid",
        source="operator",
        recorded_by=case.system.member,
    )
    with transaction.atomic():
        prepared = prepare_production_changes(
            configuration,
            "MWh",
            [ProductionChange(start, start + timedelta(minutes=30), legacy.pk, "revert")],
        )
        assert len(prepared) == 1
        assert prepared[0].reverted is True


def test_approved_member_revert_over_pre_meter_entry_shows_and_restores_the_pre_meter_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    start, end = local_day_bounds(DAY, case.system.region.timezone)
    slot10 = start + timedelta(hours=10)
    slot11 = start + timedelta(hours=11)
    configuration = case.plant.current_configuration
    assert configuration is not None

    # Pre-meter run-0 entry of 2 MWh before first meter connects.
    change_production(
        *case.scope(case.system.member),
        configuration_id=configuration.pk,
        unit="MWh",
        changes=[ProductionChange(slot10, slot11, None, "set", Decimal("2.0"))],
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
            ProductionChange(slot10, slot11, None, "set", Decimal("4.0")),
            ProductionChange(slot11, slot12, None, "set", Decimal("5.0")),
            ProductionChange(slot12, slot13, None, "set", Decimal("6.0")),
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
    start, _ = local_day_bounds(DAY, case.system.region.timezone)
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
    configuration = case.plant.current_configuration
    assert configuration is not None

    # Pre-meter entries: 10:00-10:30 (eligible), plus legacy shifted 14:30-15:30 and 17:30-18:30.
    change_production(
        *case.scope(case.system.member),
        configuration_id=configuration.pk,
        unit="MWh",
        changes=[ProductionChange(h10, h10_30, None, "set", Decimal("1.5"))],
    )
    for slot, energy in (
        (h14_30, Decimal("1.600000")),
        (h17_30, Decimal("1.700000")),
    ):
        ProductionObservation.objects.create(
            plant=case.plant,
            configuration=configuration,
            code_run=0,
            measurement_basis=configuration.measurement_basis,
            starts_at=slot,
            ends_at=slot + timedelta(hours=1),
            energy_mwh=energy,
            quality="valid",
            source="operator",
            recorded_by=case.system.member,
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
    for slot, energy in ((h14, Decimal("4.000000")), (h18, Decimal("4.100000"))):
        ProductionObservation.objects.create(
            plant=case.plant,
            configuration=configuration,
            code_run=configuration.code_run,
            measurement_basis=configuration.measurement_basis,
            starts_at=slot,
            ends_at=slot + timedelta(hours=1),
            energy_mwh=energy,
            quality="valid",
            source="operator",
            recorded_by=case.system.member,
        )

    from pyracast.errors import DomainError

    # 10:30-11:00 completes pre-meter 10:00-10:30, so submitting it alone succeeds with no warnings.
    ok_req = submit_production(
        *case.scope(case.proposer),
        configuration_id=configuration.pk,
        unit="MWh",
        idempotency_key=uuid4(),
        reason="Fill second half",
        changes=[ProductionChange(h10_30, h11, None, "set", Decimal("2.0"))],
    )
    assert production_context(ok_req)[0]["warnings"] == []

    # 12:30-13:00 (empty first half), 15:30-16:00 (suppressed 14:30-15:30), and 17:00-17:30
    # (suppressed 17:30-18:30) are all refused by the coverage rule.
    for begin, finish in ((h12_30, h13), (h15_30, h16), (h17, h17_30)):
        with pytest.raises(DomainError) as err:
            submit_production(
                *case.scope(case.proposer),
                configuration_id=configuration.pk,
                unit="MWh",
                idempotency_key=uuid4(),
                reason="Partial half",
                changes=[ProductionChange(begin, finish, None, "set", Decimal("2.1"))],
            )
        assert err.value.code == ErrorCode.PRODUCTION_PARTIAL_HOUR_COVERAGE
        assert err.value.messages == ["Change both halves of this hour together."]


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
            NOW - timedelta(hours=5 - index),
            NOW - timedelta(hours=4 - index),
            None,
            "set",
            Decimal(1),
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
            ProductionChange(row.starts_at, row.ends_at, head_id, "set", Decimal(2))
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
    "incident_kind",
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
            ProductionChange(
                NOW - timedelta(hours=3), NOW - timedelta(hours=2), None, "set", Decimal(1)
            ),
            ProductionChange(
                NOW - timedelta(hours=2), NOW - timedelta(hours=1), None, "set", Decimal(2)
            ),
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
        assert summary["incident_kind"] == (None if action is None else "inverter")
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
        **{
            **incident_values(),
            "kind": "grid",
            "title": "Grid outage",
            "starts_at": NOW - timedelta(minutes=20),
        },
    )
    client, rows = _inbox(case)
    for request, end, action in (
        (resolved, NOW - timedelta(minutes=30), "resolve"),
        (cancelled, None, "cancel"),
    ):
        summary = rows[request.pk]
        assert summary["incident_action"] == action
        assert (summary["incident_kind"], summary["incident_title"]) == (
            "inverter",
            "Inverter maintenance",
        )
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
                    end - timedelta(hours=2), end - timedelta(hours=1), None, "set", Decimal(1)
                ),
                ProductionChange(end - timedelta(hours=1), end, None, "set", Decimal(1)),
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
    start, _ = local_day_bounds(DAY, case.system.region.timezone)
    slot10 = start + timedelta(hours=10)
    slot11 = start + timedelta(hours=11)
    configuration = case.plant.current_configuration
    assert configuration is not None

    # Pre-meter run-0 entry is valid; after connecting, an invalid run-1 correction covers it.
    change_production(
        *case.scope(case.system.member),
        configuration_id=configuration.pk,
        unit="MWh",
        changes=[ProductionChange(slot10, slot11, None, "set", Decimal("2.0"), quality="valid")],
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
        changes=[ProductionChange(slot10, slot11, None, "set", Decimal("4.0"), quality="invalid")],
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
    start, end = local_day_bounds(DAY, case.system.region.timezone)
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
                h12, h12_30, None, "set", Decimal("1.25"), source="EPİAŞ Solcast site 987654"
            )
        ],
    )
    conn = connect(case.plant, case.system.admin)
    record_settlement_identity(conn, 77)
    case.plant.refresh_from_db()
    configuration = case.plant.current_configuration
    assert configuration is not None
    assert configuration.code_run == 1

    meter_by_hour = {9: "3.0", 10: "4.0", 11: "3.5"}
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
    legacy_offset = ProductionObservation.objects.create(
        plant=case.plant,
        configuration=configuration,
        code_run=configuration.code_run,
        measurement_basis=configuration.measurement_basis,
        starts_at=h09_30,
        ends_at=h10_30,
        energy_mwh=Decimal("0.750000"),
        quality="valid",
        source="operator",
        recorded_by=case.system.member,
    )
    legacy_half = ProductionObservation.objects.create(
        plant=case.plant,
        configuration=configuration,
        code_run=configuration.code_run,
        measurement_basis=configuration.measurement_basis,
        starts_at=h11_30,
        ends_at=h12,
        energy_mwh=Decimal("0.500000"),
        quality="valid",
        source="operator",
        recorded_by=case.system.member,
    )
    full_hour = change_production(
        *case.scope(case.system.member),
        configuration_id=configuration.pk,
        unit="MWh",
        changes=[ProductionChange(h12, h13, None, "set", Decimal("6.00"))],
    )["ids"][0]
    saved = [legacy_offset.pk, legacy_half.pk, full_hour]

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
    assert intervals_of(refreshed["production_items"][1]) == [
        (h11, h12, 4.5, "valid", "meter", False)
    ]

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
    case = make_request_case(monkeypatch)
    configuration = case.plant.current_configuration
    assert configuration is not None
    start, _ = local_day_bounds(DAY, case.system.region.timezone)
    request = submit_production(
        *case.scope(case.proposer),
        configuration_id=configuration.pk,
        unit="MWh",
        idempotency_key=uuid4(),
        reason="Verified meter reading",
        changes=[
            ProductionChange(start, start + timedelta(hours=1), None, "set", Decimal("1.234"))
        ],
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
    start, _ = local_day_bounds(DAY, case.system.region.timezone)
    h10 = start + timedelta(hours=10)
    h11 = start + timedelta(hours=11)
    h14 = start + timedelta(hours=14)
    h14_30 = h14 + timedelta(minutes=30)
    h15 = start + timedelta(hours=15)

    conn = connect(case.plant, case.system.admin)
    record_settlement_identity(conn, 77)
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
            ProductionChange(h10, h11, None, "set", Decimal("5.0")),
            ProductionChange(h14, h14_30, None, "set", Decimal("1.5")),
            ProductionChange(h14_30, h15, None, "set", Decimal("1.7")),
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
    # refused because removing both restores the 5.0 MWh meter hour; batch preview supplies the
    # combined outcome tokens (tested separately below).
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


def test_batch_revert_preview_enables_sibling_removals_meter_update_check_and_adjacent_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    start, _ = local_day_bounds(DAY, case.system.region.timezone)
    h14 = start + timedelta(hours=14)
    h14_30 = h14 + timedelta(minutes=30)
    h15 = start + timedelta(hours=15)
    h16 = start + timedelta(hours=16)
    h16_30 = h16 + timedelta(minutes=30)
    h17 = start + timedelta(hours=17)

    conn = connect(case.plant, case.system.admin)
    record_settlement_identity(conn, 77)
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
            ["5.0" if h == 14 else None for h in range(24)],
            DAY,
        ),
        content_sha256="1" * 64,
        collected_at=NOW,
        available_at=NOW,
    )
    saved = change_production(
        *case.scope(case.system.member),
        configuration_id=cfg.pk,
        unit="MWh",
        changes=[
            ProductionChange(h14, h14_30, None, "set", Decimal("1.5")),
            ProductionChange(h14_30, h15, None, "set", Decimal("1.7")),
            ProductionChange(h16, h16_30, None, "set", Decimal("1.2")),
        ],
    )["ids"]

    member_client = Client()
    member_client.force_login(case.proposer)
    preview_url = (
        f"/api/tenants/{case.system.tenant.pk}/regions/{case.system.region.pk}"
        f"/plants/{case.plant.pk}/production/changes/preview/"
    )
    req_url = (
        f"/api/tenants/{case.system.tenant.pk}/regions/{case.system.region.pk}"
        f"/plants/{case.plant.pk}/change-requests/production/"
    )

    # Previewing both sibling half-hour removals returns the restored 14:00-15:00 5.0 MWh hour.
    pair_preview = member_client.post(
        preview_url,
        {
            "configuration_id": cfg.pk,
            "unit": "MWh",
            "changes": [
                {
                    "starts_at": h14.isoformat(),
                    "ends_at": h14_30.isoformat(),
                    "expected_revision_id": saved[0],
                    "action": "revert",
                },
                {
                    "starts_at": h14_30.isoformat(),
                    "ends_at": h15.isoformat(),
                    "expected_revision_id": saved[1],
                    "action": "revert",
                },
            ],
        },
        content_type="application/json",
    )
    assert pair_preview.status_code == 200, pair_preview.content
    preview_items = pair_preview.json()["changes"]
    assert len(preview_items) == 2
    for row in preview_items:
        assert row["revert_effective"]["intervals"] == [
            {
                "starts_at": h14.isoformat().replace("+00:00", "Z"),
                "ends_at": h15.isoformat().replace("+00:00", "Z"),
                "energy_mwh": 5.0,
                "quality": "valid",
                "source_kind": "meter",
                "provisional": True,
            }
        ]
    prov5_tokens = [row["revert_effective"]["token"] for row in preview_items]
    assert prov5_tokens[0] == prov5_tokens[1]

    # A settlement update (5.0 -> 6.0 MWh) between preview and submit refuses the old tokens.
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
        readings=hourly_readings(["6.0" if h == 14 else None for h in range(24)], DAY),
        content_sha256="2" * 64,
        collected_at=NOW,
        available_at=NOW,
    )
    stale = member_client.post(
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
                    "expected_revision_id": saved[0],
                    "action": "revert",
                    "expected_revert_token": prov5_tokens[0],
                },
                {
                    "starts_at": h14_30.isoformat(),
                    "ends_at": h15.isoformat(),
                    "expected_revision_id": saved[1],
                    "action": "revert",
                    "expected_revert_token": prov5_tokens[1],
                },
            ],
        },
        content_type="application/json",
    )
    assert stale.status_code == 409, stale.content
    assert stale.json()["code"] == "production_revision_changed"
    assert not ChangeRequest.objects.exists()

    # Re-previewing yields the settled 6.0 MWh tokens; submission and approval restore 6.0 MWh.
    refreshed_preview = member_client.post(
        preview_url,
        {
            "configuration_id": cfg.pk,
            "unit": "MWh",
            "changes": [
                {
                    "starts_at": h14.isoformat(),
                    "ends_at": h14_30.isoformat(),
                    "expected_revision_id": saved[0],
                    "action": "revert",
                },
                {
                    "starts_at": h14_30.isoformat(),
                    "ends_at": h15.isoformat(),
                    "expected_revision_id": saved[1],
                    "action": "revert",
                },
            ],
        },
        content_type="application/json",
    )
    assert refreshed_preview.status_code == 200, refreshed_preview.content
    sett6_tokens = [row["revert_effective"]["token"] for row in refreshed_preview.json()["changes"]]
    assert sett6_tokens[0] == sett6_tokens[1] != prov5_tokens[0]
    created_pair = member_client.post(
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
                    "expected_revision_id": saved[0],
                    "action": "revert",
                    "expected_revert_token": sett6_tokens[0],
                },
                {
                    "starts_at": h14_30.isoformat(),
                    "ends_at": h15.isoformat(),
                    "expected_revision_id": saved[1],
                    "action": "revert",
                    "expected_revert_token": sett6_tokens[1],
                },
            ],
        },
        content_type="application/json",
    )
    assert created_pair.status_code == 201, created_pair.content
    pair_detail = request_detail(
        Member(case.system.member), case.system.tenant.pk, created_pair.json()["id"]
    )
    for item in pair_detail["production_items"]:
        assert item["revert_effective"]["intervals"] == [
            {
                "starts_at": h14,
                "ends_at": h15,
                "energy_mwh": 6.0,
                "quality": "valid",
                "source_kind": "meter",
                "provisional": False,
            }
        ]
    approve_request(
        Member(case.system.member),
        case.system.tenant.pk,
        created_pair.json()["id"],
        review_fingerprint=pair_detail["review_fingerprint"],
    )
    restored_14, _ = select_measurements(cfg, h14, h15, NOW)
    assert [
        (r.starts_at, r.ends_at, r.energy_mwh, r.snapshot is not None) for r in restored_14
    ] == [(h14, h15, 6.0, True)]

    # A revert beside a new set in the same meter hour previews as empty and submits cleanly.
    mixed_preview = member_client.post(
        preview_url,
        {
            "configuration_id": cfg.pk,
            "unit": "MWh",
            "changes": [
                {
                    "starts_at": h16.isoformat(),
                    "ends_at": h16_30.isoformat(),
                    "expected_revision_id": saved[2],
                    "action": "revert",
                },
                {
                    "starts_at": h16_30.isoformat(),
                    "ends_at": h17.isoformat(),
                    "expected_revision_id": None,
                    "action": "set",
                    "energy": 2.0,
                },
            ],
        },
        content_type="application/json",
    )
    assert mixed_preview.status_code == 200, mixed_preview.content
    mixed_items = mixed_preview.json()["changes"]
    assert mixed_items[0]["revert_effective"]["intervals"] == []
    assert mixed_items[1]["revert_effective"] is None
    created_mixed = member_client.post(
        req_url,
        {
            "configuration_id": cfg.pk,
            "unit": "MWh",
            "idempotency_key": str(uuid4()),
            "reason": "Move correction to second half",
            "changes": [
                {
                    "starts_at": h16.isoformat(),
                    "ends_at": h16_30.isoformat(),
                    "expected_revision_id": saved[2],
                    "action": "revert",
                    "expected_revert_token": mixed_items[0]["revert_effective"]["token"],
                },
                {
                    "starts_at": h16_30.isoformat(),
                    "ends_at": h17.isoformat(),
                    "expected_revision_id": None,
                    "action": "set",
                    "energy": 2.0,
                },
            ],
        },
        content_type="application/json",
    )
    assert created_mixed.status_code == 201, created_mixed.content
    mixed_detail = request_detail(
        Member(case.system.member), case.system.tenant.pk, created_mixed.json()["id"]
    )
    assert mixed_detail["production_items"][0]["revert_effective"]["intervals"] == []
    assert mixed_detail["production_items"][1]["proposed"]["energy_mwh"] == 2.0
    approve_request(
        Member(case.system.member),
        case.system.tenant.pk,
        created_mixed.json()["id"],
        review_fingerprint=mixed_detail["review_fingerprint"],
    )
    restored_16, _ = select_measurements(cfg, h16, h17, NOW)
    assert [(r.starts_at, r.ends_at, r.energy_mwh, r.snapshot is None) for r in restored_16] == [
        (h16_30, h17, 2.0, True)
    ]


def test_intervening_admin_removal_refuses_new_revert_proposal_while_retry_replays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    start, _ = local_day_bounds(DAY, case.system.region.timezone)
    h10 = start + timedelta(hours=10)
    h11 = start + timedelta(hours=11)
    h12 = start + timedelta(hours=12)
    h13 = start + timedelta(hours=13)
    cfg = case.plant.current_configuration
    assert cfg is not None

    saved = change_production(
        *case.scope(case.system.member),
        configuration_id=cfg.pk,
        unit="MWh",
        changes=[
            ProductionChange(h10, h11, None, "set", Decimal("4.0")),
            ProductionChange(h12, h13, None, "set", Decimal("5.0")),
        ],
    )["ids"]
    token_h10 = revert_token(case.plant, h10)
    token_h12 = revert_token(case.plant, h12)

    # Admin removes h10 before the member submits their first proposal.
    admin_removal = change_production(
        *case.scope(case.system.member),
        configuration_id=cfg.pk,
        unit="MWh",
        changes=[ProductionChange(h10, h11, saved[0], "revert", expected_revert_token=token_h10)],
    )["ids"][0]

    member_client = Client()
    member_client.force_login(case.proposer)
    req_url = (
        f"/api/tenants/{case.system.tenant.pk}/regions/{case.system.region.pk}"
        f"/plants/{case.plant.pk}/change-requests/production/"
    )
    stale_first = member_client.post(
        req_url,
        {
            "configuration_id": cfg.pk,
            "unit": "MWh",
            "idempotency_key": str(uuid4()),
            "reason": "Remove h10",
            "changes": [
                {
                    "starts_at": h10.isoformat(),
                    "ends_at": h11.isoformat(),
                    "expected_revision_id": saved[0],
                    "action": "revert",
                    "expected_revert_token": token_h10,
                }
            ],
        },
        content_type="application/json",
    )
    assert stale_first.status_code == 409, stale_first.content
    assert stale_first.json()["code"] == "production_revision_changed"
    assert not ChangeRequest.objects.exists()

    # Targeting an already-reverted revision directly is also refused without creating a request.
    already_reverted = member_client.post(
        req_url,
        {
            "configuration_id": cfg.pk,
            "unit": "MWh",
            "idempotency_key": str(uuid4()),
            "reason": "Remove already removed h10",
            "changes": [
                {
                    "starts_at": h10.isoformat(),
                    "ends_at": h11.isoformat(),
                    "expected_revision_id": admin_removal,
                    "action": "revert",
                    "expected_revert_token": token_h10,
                }
            ],
        },
        content_type="application/json",
    )
    assert already_reverted.status_code == 400, already_reverted.content
    assert not ChangeRequest.objects.exists()

    # A genuine retry of a created proposal still returns the original request via idempotency key.
    retry_key = str(uuid4())
    valid_body = {
        "configuration_id": cfg.pk,
        "unit": "MWh",
        "idempotency_key": retry_key,
        "reason": "Remove h12",
        "changes": [
            {
                "starts_at": h12.isoformat(),
                "ends_at": h13.isoformat(),
                "expected_revision_id": saved[1],
                "action": "revert",
                "expected_revert_token": token_h12,
            }
        ],
    }
    created = member_client.post(req_url, valid_body, content_type="application/json")
    assert created.status_code == 201, created.content
    change_production(
        *case.scope(case.system.member),
        configuration_id=cfg.pk,
        unit="MWh",
        changes=[ProductionChange(h12, h13, saved[1], "revert", expected_revert_token=token_h12)],
    )
    replayed = member_client.post(req_url, valid_body, content_type="application/json")
    assert replayed.status_code == 201, replayed.content
    assert replayed.json()["id"] == created.json()["id"]
    assert ChangeRequest.objects.count() == 1


def test_hourly_revert_over_mixed_quality_pre_meter_half_hours_preserves_both_intervals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    start, _ = local_day_bounds(DAY, case.system.region.timezone)
    h12 = start + timedelta(hours=12)
    h12_30 = h12 + timedelta(minutes=30)
    h13 = start + timedelta(hours=13)
    cfg0 = case.plant.current_configuration
    assert cfg0 is not None

    change_production(
        *case.scope(case.system.member),
        configuration_id=cfg0.pk,
        unit="MWh",
        changes=[
            ProductionChange(h12, h12_30, None, "set", Decimal("1.0"), quality="valid"),
            ProductionChange(h12_30, h13, None, "set", Decimal("1.5"), quality="curtailed"),
        ],
    )
    connect(case.plant, case.system.admin)
    case.plant.refresh_from_db()
    cfg1 = case.plant.current_configuration
    assert cfg1 is not None

    rev_hour = change_production(
        *case.scope(case.system.member),
        configuration_id=cfg1.pk,
        unit="MWh",
        changes=[ProductionChange(h12, h13, None, "set", Decimal("4.0"))],
    )["ids"][0]
    request = submit_production(
        *case.scope(case.proposer),
        configuration_id=cfg1.pk,
        unit="MWh",
        idempotency_key=uuid4(),
        reason="Restore pre-meter half hours",
        changes=[
            ProductionChange(
                h12,
                h13,
                rev_hour,
                "revert",
                expected_revert_token=revert_token(case.plant, h12),
            )
        ],
    )
    detail = request_detail(Member(case.system.member), case.system.tenant.pk, request.pk)
    item = detail["production_items"][0]
    assert item["proposed"]["quality"] == "mixed"
    assert item["revert_effective"]["intervals"] == [
        {
            "starts_at": h12,
            "ends_at": h12_30,
            "energy_mwh": 1.0,
            "quality": "valid",
            "source_kind": "earlier_entered",
            "provisional": False,
        },
        {
            "starts_at": h12_30,
            "ends_at": h13,
            "energy_mwh": 1.5,
            "quality": "curtailed",
            "source_kind": "earlier_entered",
            "provisional": False,
        },
    ]
    approve_request(
        Member(case.system.member),
        case.system.tenant.pk,
        request.pk,
        review_fingerprint=detail["review_fingerprint"],
    )
    restored, _ = select_measurements(cfg1, h12, h13, NOW)
    assert [(r.starts_at, r.ends_at, r.energy_mwh, r.quality) for r in restored] == [
        (h12, h12_30, 1.0, "valid"),
        (h12_30, h13, 1.5, "curtailed"),
    ]


@pytest.mark.parametrize("decision", ["approved", "rejected"])
def test_decided_requests_in_pre_release_format_return_null_revert_effective_and_frozen_proposed(
    monkeypatch: pytest.MonkeyPatch,
    decision: str,
) -> None:
    case = make_request_case(monkeypatch)
    start, _ = local_day_bounds(DAY, case.system.region.timezone)
    h10 = start + timedelta(hours=10)
    h11 = start + timedelta(hours=11)
    cfg = case.plant.current_configuration
    assert cfg is not None

    rev = change_production(
        *case.scope(case.system.member),
        configuration_id=cfg.pk,
        unit="MWh",
        changes=[ProductionChange(h10, h11, None, "set", Decimal("4.0"))],
    )["ids"][0]
    request = submit_production(
        *case.scope(case.proposer),
        configuration_id=cfg.pk,
        unit="MWh",
        idempotency_key=uuid4(),
        reason="Pre-release decision",
        changes=[
            ProductionChange(
                h10, h11, rev, "revert", expected_revert_token=revert_token(case.plant, h10)
            )
        ],
    )
    detail = request_detail(Member(case.system.member), case.system.tenant.pk, request.pk)
    if decision == "approved":
        approve_request(
            Member(case.system.member),
            case.system.tenant.pk,
            request.pk,
            review_fingerprint=detail["review_fingerprint"],
        )
    else:
        reject_request(
            Member(case.system.member),
            case.system.tenant.pk,
            request.pk,
            reason="Keep entered value",
        )
    request.refresh_from_db()
    # Rewrite stored reviewed_context to main's pre-release format: no revert_effective key,
    # with a frozen 3.0 MWh meter reading saved in proposed.
    legacy_item = dict(request.reviewed_context["production_items"][0])
    legacy_item.pop("revert_effective", None)
    legacy_item["proposed"] = {
        "energy_mwh": 3.0,
        "quality": "valid",
        "source": "epias_settlement",
        "source_kind": "settlement_injection",
        "provisional": False,
        "aggregated": False,
    }
    request.reviewed_context = {**request.reviewed_context, "production_items": [legacy_item]}
    request.save(update_fields=("reviewed_context",))

    client = Client()
    client.force_login(case.system.member)
    response = client.get(f"/api/tenants/{case.system.tenant.pk}/change-requests/{request.pk}/")
    assert response.status_code == 200, response.content
    item = response.json()["production_items"][0]
    assert item["revert_effective"] is None
    assert item["proposed"]["energy_mwh"] == 3.0
    assert item["proposed"]["source_kind"] == "settlement_injection"


def test_a_member_revert_offers_the_value_entered_under_a_previous_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.support.meter_periods import OTHER_CODE, Meter, attach
    from tests.support.production_changes import edit, write

    case = make_request_case(monkeypatch)
    start, _ = local_day_bounds(DAY, case.system.region.timezone)
    slot = start + timedelta(hours=10)
    plant = case.plant
    write(case.system, plant, [edit(slot, 1)])
    attach(monkeypatch, plant, case.system.admin, NOW, Meter(11, 21))
    attach(monkeypatch, plant, case.system.admin, NOW, Meter(12, code=OTHER_CODE))
    plant.refresh_from_db()
    saved = write(case.system, plant, [edit(slot, 2)])
    configuration = plant.current_configuration
    assert configuration is not None
    assert configuration.code_run == 2
    request = submit_production(
        *case.scope(case.proposer),
        configuration_id=configuration.pk,
        unit="MWh",
        idempotency_key=uuid4(),
        reason="Revert correction",
        changes=[
            ProductionChange(
                slot,
                slot + timedelta(hours=1),
                saved["ids"][0],
                "revert",
                expected_revert_token=revert_token(plant, slot),
            )
        ],
    )
    detail = request_detail(Member(case.system.member), case.system.tenant.pk, request.pk)
    [item] = detail["production_items"]
    assert (item["proposed"]["energy_mwh"], item["proposed"]["source"]) == (1, "earlier_entered")
    approve_request(
        Member(case.system.member),
        case.system.tenant.pk,
        request.pk,
        review_fingerprint=detail["review_fingerprint"],
    )
    left, _ = select_measurements(configuration, slot, slot + timedelta(hours=1), NOW)
    assert [row.energy_mwh for row in left] == [1]
