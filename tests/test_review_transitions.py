import itertools
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from queue import Queue

import pytest
from allauth.account.models import EmailAddress
from django.core.exceptions import ValidationError
from django.db import connection, connections, transaction
from django.db.models import Field
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import OutboundMail
from pyracast.connections.models import BindingHealth, ProviderAccount, SiteBinding
from pyracast.errors import ConflictError, ErrorCode
from pyracast.forecasts.models import CollectionJob
from pyracast.forecasts.validation import validate_binding
from pyracast.method_forecasts.capacity_save import UNSET, revise_plant_declaration, save_capacity
from pyracast.plants.approval import (
    DECLARED_FIELDS,
    UNDECLARED_FIELDS,
    ReviewDecision,
    ReviewSnapshot,
    decide_review,
    declaration_fingerprint,
)
from pyracast.plants.capacity import Correct, Row
from pyracast.plants.models import PlantConfiguration, PlantSubmission
from pyracast.plants.parameters import declared_parameters
from pyracast.regions.models import AuditAction, AuditEvent, Region, RegionStatus
from pyracast.regions.review import TRANSITIONS, set_review_status
from tests.support.admin_setup import review_snapshot, submitted_plant
from tests.support.approvals import approve_region
from tests.support.domain import NOW, FakeAdapter, make_system
from tests.support.method_issues import capacity_of

pytestmark = pytest.mark.django_db(transaction=True)

S = RegionStatus
REASON = "The declared capacity does not match the grid licence."
ALLOWED = {
    (S.PENDING, S.APPROVED),
    (S.PENDING, S.REJECTED),
    (S.APPROVED, S.SUSPENDED),
    (S.SUSPENDED, S.APPROVED),
    (S.APPROVED, S.PENDING),
    (S.SUSPENDED, S.PENDING),
    (S.REJECTED, S.PENDING),
}
KEEP_BINDING = {S.APPROVED, S.SUSPENDED}
CHANGED_VALUES: dict[str, object] = {
    "measurement_basis": "ac_generation",
    "production_start": date(2025, 10, 23),
}


def test_the_transition_table_holds_exactly_the_review_rules() -> None:
    assert set(TRANSITIONS) == ALLOWED


@pytest.mark.parametrize(("source", "target"), list(itertools.product(S, S)))
def test_a_review_status_moves_only_along_the_transition_table(
    source: RegionStatus, target: RegionStatus, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system = make_system()
    Region.objects.filter(pk=system.region.pk).update(
        status=source,
        approved_binding=system.binding if source in KEEP_BINDING else None,
        approved_revision=1 if source in KEEP_BINDING else None,
        approved_at=NOW if source in KEEP_BINDING else None,
    )
    region = Region.objects.get(pk=system.region.pk)

    if (source, target) in ALLOWED:
        set_review_status(region, target, binding=system.binding)
        region.refresh_from_db()
        assert region.status == target
        assert (region.approved_binding_id is not None) == (target in KEEP_BINDING)
        assert (region.approved_revision, region.approved_at) == (
            (1, NOW) if target in KEEP_BINDING else (None, None)
        )
    else:
        with pytest.raises(ConflictError):
            set_review_status(region, target, binding=system.binding)
        assert Region.objects.get(pk=region.pk).status == source


def test_every_submission_field_is_classified_for_the_declaration() -> None:
    fields = {
        field.name for field in PlantSubmission._meta.concrete_fields if isinstance(field, Field)
    }

    assert fields == DECLARED_FIELDS | UNDECLARED_FIELDS
    assert not DECLARED_FIELDS & UNDECLARED_FIELDS


@pytest.mark.parametrize("field", sorted(CHANGED_VALUES))
def test_a_change_of_any_declared_field_changes_the_declaration(field: str) -> None:
    system = make_system()
    plant = submitted_plant(system)
    before = declaration_fingerprint(system.region.pk)
    changes = {field: CHANGED_VALUES[field]}

    PlantSubmission.objects.filter(plant=plant).update(**changes)

    assert field in DECLARED_FIELDS
    assert declaration_fingerprint(system.region.pk) != before


@pytest.mark.parametrize(
    ("export_limit_mw", "dc_capacity_mw"),
    [pytest.param(3.8, 4.3, id="panel_capacity"), pytest.param(3.7, 4.2, id="export_limit")],
)
def test_a_change_of_either_dated_capacity_changes_the_declaration(
    export_limit_mw: float, dc_capacity_mw: float
) -> None:
    system = make_system()
    plant = submitted_plant(system)
    capacity = capacity_of(plant)
    row = capacity.rows.get()
    before = declaration_fingerprint(system.region.pk)

    save_capacity(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        capacity.revision,
        Correct(Row(row.entry, row.first_day, export_limit_mw, dc_capacity_mw)),
    )

    assert declaration_fingerprint(system.region.pk) != before


@pytest.mark.parametrize(
    ("inverter_capacity_mw", "mounting_type"),
    [
        pytest.param(3.9, UNSET, id="inverter_capacity_mw"),
        pytest.param(UNSET, "tracking", id="mounting_type"),
    ],
)
def test_a_change_of_layout_ac_or_mounting_changes_the_declaration(
    inverter_capacity_mw: float | object,
    mounting_type: str | object,
) -> None:
    system = make_system()
    plant = submitted_plant(system)
    before = declaration_fingerprint(system.region.pk)
    parameters = declared_parameters(plant)
    assert parameters is not None

    revise_plant_declaration(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        parameters,
        inverter_capacity_mw=inverter_capacity_mw,
        mounting_type=mounting_type,
    )

    assert declaration_fingerprint(system.region.pk) != before


def test_a_decision_to_the_current_status_writes_no_second_audit_row() -> None:
    system = make_system()
    seen = review_snapshot(system.region.pk)

    first = decide_review(
        system.admin, system.region.pk, ReviewDecision.REJECT, reason=REASON, seen=seen
    )
    second = decide_review(
        system.admin, system.region.pk, ReviewDecision.REJECT, reason=REASON, seen=seen
    )

    assert (first, second) == (True, False)
    assert AuditEvent.objects.filter(action=AuditAction.REGION_REJECTED).count() == 1


def test_a_repeated_approval_reports_that_nothing_changed() -> None:
    system = make_system()
    submitted_plant(system)
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), NOW)

    first = approve_region(
        system.admin, system.region.pk, system.binding.pk, NOW, verified_market_code=False
    )
    second = approve_region(
        system.admin, system.region.pk, system.binding.pk, NOW, verified_market_code=False
    )

    assert (first.changed, second.changed) == (True, False)
    assert first.job is not None
    assert second.job is not None
    assert first.job.pk == second.job.pk


def test_a_rejected_plant_is_not_approved_by_a_program_caller() -> None:
    system = make_system()
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), NOW)
    decide_review(system.admin, system.region.pk, ReviewDecision.REJECT, reason=REASON)

    with pytest.raises(ConflictError):
        approve_region(
            system.admin, system.region.pk, system.binding.pk, NOW, verified_market_code=False
        )

    assert Region.objects.get(pk=system.region.pk).status == S.REJECTED


def test_suspending_a_plant_that_is_not_approved_is_refused() -> None:
    system = make_system()
    seen = review_snapshot(system.region.pk)

    with pytest.raises(ConflictError):
        decide_review(
            system.admin, system.region.pk, ReviewDecision.SUSPEND, reason=REASON, seen=seen
        )

    assert Region.objects.get(pk=system.region.pk).status == S.PENDING
    assert not AuditEvent.objects.filter(action=AuditAction.REGION_SUSPENDED).exists()


def test_an_edit_committed_while_approval_waits_for_the_plant_lock_refuses_the_approval() -> None:
    system = make_system()
    plant = submitted_plant(system)
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), NOW)
    seen = review_snapshot(system.region.pk)
    approver_pid: list[int] = []

    def approve() -> object:
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                approver_pid.extend(cursor.fetchone() or ())
            return approve_region(
                system.admin,
                system.region.pk,
                system.binding.pk,
                NOW,
                seen=seen,
                verified_market_code=False,
            )
        except ConflictError as error:
            return error
        finally:
            connections.close_all()

    pool = ThreadPoolExecutor(1)
    try:
        with transaction.atomic():
            Region.objects.select_for_update().get(pk=system.region.pk)
            PlantSubmission.objects.filter(plant=plant).update(measurement_basis="ac_generation")
            outcome = pool.submit(approve)
            for _ in range(1000):
                if approver_pid and _blocked(approver_pid[0]):
                    break
                time.sleep(0.01)
            assert approver_pid
            assert _blocked(approver_pid[0])
        result = outcome.result(timeout=10)
    finally:
        pool.shutdown()

    assert isinstance(result, ConflictError)
    assert Region.objects.get(pk=system.region.pk).status == S.PENDING
    assert not PlantConfiguration.objects.filter(plant=plant).exists()


def _blocked(pid: int) -> bool:
    with connections["default"].cursor() as cursor:
        cursor.execute(
            "SELECT count(*) FROM pg_stat_activity WHERE pid = %s AND wait_event_type = 'Lock'",
            [pid],
        )
        row = cursor.fetchone()
    return bool(row and row[0])


def test_approval_observes_a_validation_refusal_committed_while_it_waits() -> None:
    system = make_system()
    system.member.email = "admin@example.com"
    system.member.save(update_fields=("email",))
    EmailAddress.objects.create(
        user=system.member, email=system.member.email, primary=True, verified=True
    )
    submitted_plant(system)
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), NOW)
    seen = review_snapshot(system.region.pk)
    worker_pid: Queue[int] = Queue()
    before_audit = AuditEvent.objects.count()

    def approve() -> None:
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                row = cursor.fetchone()
                assert row is not None
                worker_pid.put(int(row[0]))
            approve_region(
                system.admin,
                system.region.pk,
                system.binding.pk,
                NOW,
                seen=seen,
                verified_market_code=False,
            )
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as executor:
        with transaction.atomic():
            ProviderAccount.objects.select_for_update().get(pk=system.account.pk)
            SiteBinding.objects.filter(pk=system.binding.pk).update(health=BindingHealth.ERROR)
            outcome = executor.submit(approve)
            pid = worker_pid.get(timeout=10)
            deadline = time.monotonic() + 10
            with connection.cursor() as cursor:
                while True:
                    cursor.execute("SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", [pid])
                    waiting = cursor.fetchone()
                    if waiting and waiting[0]:
                        break
                    assert time.monotonic() < deadline, "Approval never waited for the account lock"

        with pytest.raises(ConflictError) as refusal:
            outcome.result(timeout=10)

    assert refusal.value.code == ErrorCode.CONFLICT
    assert refusal.value.messages == [
        "The last validation failed. Validate the connection again before approval."
    ]
    assert Region.objects.get(pk=system.region.pk).status == S.PENDING
    assert not CollectionJob.objects.exists()
    assert AuditEvent.objects.count() == before_audit
    assert not OutboundMail.objects.exists()


def test_a_snapshot_names_the_status_and_declaration_it_saw() -> None:
    system = make_system()
    submitted_plant(system)

    assert review_snapshot(system.region.pk) == ReviewSnapshot(
        status=S.PENDING,
        revision=system.region.revision,
        declaration=declaration_fingerprint(system.region.pk),
    )


def test_a_decision_from_a_page_of_an_earlier_revision_is_refused() -> None:
    system = make_system()
    seen = review_snapshot(system.region.pk)
    Region.objects.filter(pk=system.region.pk).update(revision=seen.revision + 1)

    with pytest.raises(ConflictError):
        decide_review(
            system.admin, system.region.pk, ReviewDecision.REJECT, reason=REASON, seen=seen
        )

    assert Region.objects.get(pk=system.region.pk).status == S.PENDING


def test_an_unknown_review_decision_is_refused() -> None:
    system = make_system()

    with pytest.raises(ValidationError, match=r"Choose a review decision\."):
        decide_review(system.admin, system.region.pk, "approve", reason=REASON)


def test_regime_and_site_changes_alter_declaration_fingerprint_and_refuse_approval() -> None:
    from datetime import timedelta

    from django.test import Client

    from pyracast.plants.approval import DECLARATION_CHANGED
    from tests.support.domain import plant_today

    system = make_system()
    plant = submitted_plant(system)
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), NOW)
    client = Client()
    client.force_login(system.member)
    url = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/regime/"
    day1 = (plant_today() - timedelta(days=20)).isoformat()
    day2 = (plant_today() - timedelta(days=15)).isoformat()

    base_payload: dict[str, object] = {
        "operation": "add",
        "revision": None,
        "first_day": day1,
        "licence_kind": "unlicensed",
        "seller": "incumbent_supplier",
        "connection_power_mw": None,
        "scheme": "unlicensed_purchase",
        "has_scheme_addition": None,
        "feeds_consumer_at_connection_point": None,
        "consumption_sites": [],
    }
    created = client.post(url, base_payload, content_type="application/json")
    assert created.status_code == 200, created.content
    baseline = declaration_fingerprint(system.region.pk)
    seen = review_snapshot(system.region.pk)

    # Cover null -> 0.0, null -> False, first_day, feeds_consumer, and site same_metering_point.
    mutations: list[dict[str, object]] = [
        {"connection_power_mw": 0.0},
        {"has_scheme_addition": False},
        {"first_day": day2},
        {"feeds_consumer_at_connection_point": False},
        {
            "feeds_consumer_at_connection_point": True,
            "consumption_sites": [{"name": "Factory", "same_metering_point": None}],
        },
        {
            "feeds_consumer_at_connection_point": True,
            "consumption_sites": [{"name": "Factory", "same_metering_point": False}],
        },
    ]
    revision = 1
    previous_hash = baseline
    for mutation in mutations:
        updated = client.post(
            url,
            {
                **base_payload,
                "operation": "correct",
                "revision": revision,
                "entry": 1,
                **mutation,
            },
            content_type="application/json",
        )
        assert updated.status_code == 200, updated.content
        revision = updated.json()["regime"]["revision"]
        changed_hash = declaration_fingerprint(system.region.pk)
        assert changed_hash != previous_hash, mutation
        assert changed_hash != baseline, mutation
        with pytest.raises(ConflictError) as raised:
            approve_region(
                system.admin,
                system.region.pk,
                system.binding.pk,
                NOW,
                seen=seen,
                verified_market_code=False,
            )
        assert raised.value.message == DECLARATION_CHANGED
        previous_hash = changed_hash

    # Console grid_level correction also changes fingerprint and refuses approval.
    from pyracast.plants.regime import correct_unlicensed_grid_level

    changed_grid = correct_unlicensed_grid_level(
        system.admin,
        plant.pk,
        expected_revision=revision,
        entry=1,
        grid_level="transmission",
    )
    assert changed_grid is True
    revision += 1
    assert declaration_fingerprint(system.region.pk) != previous_hash
    with pytest.raises(ConflictError) as raised:
        approve_region(
            system.admin,
            system.region.pk,
            system.binding.pk,
            NOW,
            seen=seen,
            verified_market_code=False,
        )
    assert raised.value.message == DECLARATION_CHANGED

    # Re-snapshot after grid_level correction; editing seller away and back restores the hash.
    mid_seen = review_snapshot(system.region.pk)
    away = client.post(
        url,
        {
            **base_payload,
            "operation": "correct",
            "revision": revision,
            "entry": 1,
            "seller": "none",
            "scheme": None,
            "feeds_consumer_at_connection_point": True,
            "consumption_sites": [{"name": "Factory", "same_metering_point": False}],
        },
        content_type="application/json",
    )
    assert away.status_code == 200, away.content
    revision = away.json()["regime"]["revision"]
    assert declaration_fingerprint(system.region.pk) != mid_seen.declaration

    back = client.post(
        url,
        {
            **base_payload,
            "operation": "correct",
            "revision": revision,
            "entry": 1,
            "feeds_consumer_at_connection_point": True,
            "consumption_sites": [{"name": "Factory", "same_metering_point": False}],
        },
        content_type="application/json",
    )
    assert back.status_code == 200, back.content
    assert declaration_fingerprint(system.region.pk) == mid_seen.declaration
    from pyracast.plants.models import PlantRegimeEvidence

    PlantRegimeEvidence.objects.create(
        plant=plant,
        checked_by=system.admin,
        checked_at=NOW,
        kind="epdk_licence",
        reference="Regime",
    )
    approval = approve_region(
        system.admin,
        system.region.pk,
        system.binding.pk,
        NOW,
        seen=mid_seen,
        verified_market_code=False,
    )
    assert approval.changed is True


def test_concurrent_regime_edit_behind_region_lock_refuses_approval() -> None:
    from datetime import timedelta

    from django.test import Client

    from pyracast.plants.approval import DECLARATION_CHANGED
    from tests.support.domain import plant_today

    system = make_system()
    plant = submitted_plant(system)
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), NOW)
    client = Client()
    client.force_login(system.member)
    url = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/regime/"
    day = (plant_today() - timedelta(days=10)).isoformat()
    created = client.post(
        url,
        {
            "operation": "add",
            "revision": None,
            "first_day": day,
            "licence_kind": "licensed",
            "seller": "self",
        },
        content_type="application/json",
    )
    assert created.status_code == 200, created.content
    seen = review_snapshot(system.region.pk)
    approver_pid: list[int] = []

    def approve() -> object:
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                approver_pid.extend(cursor.fetchone() or ())
            return approve_region(
                system.admin,
                system.region.pk,
                system.binding.pk,
                NOW,
                seen=seen,
                verified_market_code=False,
            )
        except ConflictError as error:
            return error
        finally:
            connections.close_all()

    pool = ThreadPoolExecutor(1)
    try:
        with transaction.atomic():
            Region.objects.select_for_update().get(pk=system.region.pk)
            outcome = pool.submit(approve)
            for _ in range(1000):
                if approver_pid and _blocked(approver_pid[0]):
                    break
                time.sleep(0.01)
            assert approver_pid
            assert _blocked(approver_pid[0])
            from pyracast.plants.models import PlantRegime, PlantRegimeRow, RegimeOrigin

            rev2 = PlantRegime.objects.create(
                plant=plant,
                revision=2,
                recorded_at=NOW,
                actor=system.member,
                origin=RegimeOrigin.WORKSPACE,
            )
            PlantRegimeRow.objects.create(
                regime=rev2,
                plant=plant,
                entry=1,
                first_day=date.fromisoformat(day),
                licence_kind="licensed",
                seller="aggregator",
                field_sources={"licence_kind": "declared", "seller": "declared"},
            )
        result = outcome.result(timeout=10)
    finally:
        pool.shutdown()

    assert isinstance(result, ConflictError)
    assert result.message == DECLARATION_CHANGED
    assert Region.objects.get(pk=system.region.pk).status == S.PENDING
