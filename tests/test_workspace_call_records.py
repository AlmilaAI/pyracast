from __future__ import annotations

import logging
import threading
from datetime import timedelta
from typing import Any, cast

import pytest
from allauth.account.models import EmailAddress
from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import User
from django.db import connections
from django.utils import timezone

from pyracast.accounts.authorization import Member, Platform, Support, VisitAct
from pyracast.accounts.models import Membership, SupportVisit, Tenant, WorkspaceRole
from pyracast.erasure import erase_account
from pyracast.errors import ConflictError, DomainError, ErrorCode, ForbiddenError
from pyracast.outreach.call_records import (
    CallRecordChange,
    change_workspace_call_record,
    workspace_call_record,
)
from pyracast.outreach.models import WorkspaceCallRecord
from tests.support.domain import NOW, make_system

pytestmark = pytest.mark.django_db(transaction=True)


def _platform_admin(username: str = "crm-operator") -> User:
    return User.objects.create_superuser(
        username=username, email=f"{username}@example.test", password=None
    )


def _open_support_visit(operator: User, tenant: Tenant) -> SupportVisit:
    now = timezone.now()
    return SupportVisit.objects.create(
        user=operator,
        tenant_id=tenant.pk,
        workspace=tenant.name,
        reason="Checking workspace",
        session_digest="b" * 64,
        started_at=now,
        ends_at=now + timedelta(minutes=20),
    )


def test_call_record_is_strictly_platform_admin_only() -> None:
    system = make_system()
    viewer = User.objects.create_user(username="crm-viewer", email="v@example.test")
    Membership.objects.create(tenant=system.tenant, user=viewer, role=WorkspaceRole.VIEWER)
    operator = _platform_admin()
    plain = User.objects.create_user(username="plain-op", email="p@example.test")
    visit = _open_support_visit(operator, system.tenant)

    denied_identities: list[Any] = [
        Member(system.member),
        Member(viewer),
        Support(visit, VisitAct("GET", "call-record", None)),
        Platform(plain),
    ]
    for identity in denied_identities:
        with pytest.raises(ForbiddenError) as read_err:
            workspace_call_record(identity, system.tenant.pk)
        assert read_err.value.code == ErrorCode.PLATFORM_ADMIN_REQUIRED

        with pytest.raises(ForbiddenError) as write_err:
            change_workspace_call_record(
                identity,
                system.tenant.pk,
                change=CallRecordChange(do_not_call=True),
                expected_revision=0,
            )
        assert write_err.value.code == ErrorCode.PLATFORM_ADMIN_REQUIRED

    # Active support visit blocks Platform admin from reading or writing CRM records.
    with pytest.raises(ForbiddenError) as sup_read:
        workspace_call_record(Platform(operator), system.tenant.pk)
    assert sup_read.value.code == ErrorCode.SUPPORT_READ_ONLY

    with pytest.raises(DomainError) as sup_write:
        change_workspace_call_record(
            Platform(operator),
            system.tenant.pk,
            change=CallRecordChange(call_note="Do not disturb"),
            expected_revision=0,
        )
    assert (sup_write.value.code, sup_write.value.status) == (ErrorCode.SUPPORT_READ_ONLY, 403)


def test_default_read_partial_update_noop_and_no_note_logging(
    caplog: pytest.LogCaptureFixture,
) -> None:
    system = make_system()
    operator = _platform_admin()
    access = Platform(operator)
    caplog.set_level(logging.INFO, logger="pyracast.outreach.call_records")

    initial = workspace_call_record(access, system.tenant.pk)
    assert initial.revision == 0
    assert initial.call_note == ""
    assert initial.do_not_call is False
    assert initial.updated_at is None
    assert not WorkspaceCallRecord.objects.filter(tenant=system.tenant).exists()

    internal_note = "Management will review trial results next week."
    created = change_workspace_call_record(
        access,
        system.tenant.pk,
        change=CallRecordChange(call_note=f"  {internal_note}\r\n", do_not_call=True),
        expected_revision=0,
    )
    assert created.revision == 1
    assert created.call_note == internal_note
    assert created.do_not_call is True
    assert str(WorkspaceCallRecord.objects.get(tenant=system.tenant)) == (
        f"Call record {system.tenant.pk}"
    )
    entries = list(LogEntry.objects.filter(user=operator, object_id=str(system.tenant.pk)))
    assert len(entries) == 1
    assert entries[0].change_message == "Updated call record."
    assert internal_note not in entries[0].change_message

    # Calendar dates in call notes are allowed (M5), while partial update preserves do_not_call.
    updated_note = change_workspace_call_record(
        access,
        system.tenant.pk,
        change=CallRecordChange(
            call_note="Call again on 2026-12-29 or 29.12.2026 after settlement."
        ),
        expected_revision=1,
    )
    assert updated_note.revision == 2
    assert updated_note.do_not_call is True
    assert updated_note.call_note == "Call again on 2026-12-29 or 29.12.2026 after settlement."

    # Partial update of do_not_call preserves call_note; whitespace clears call_note.
    toggled = change_workspace_call_record(
        access,
        system.tenant.pk,
        change=CallRecordChange(do_not_call=False),
        expected_revision=2,
    )
    assert toggled.revision == 3
    assert toggled.do_not_call is False
    assert toggled.call_note == "Call again on 2026-12-29 or 29.12.2026 after settlement."

    # No-op does not bump revision or add LogEntry.
    entry_count_before = LogEntry.objects.filter(
        user=operator, object_id=str(system.tenant.pk)
    ).count()
    same = change_workspace_call_record(
        access,
        system.tenant.pk,
        change=CallRecordChange(do_not_call=False),
        expected_revision=3,
    )
    assert same == toggled
    assert (
        LogEntry.objects.filter(user=operator, object_id=str(system.tenant.pk)).count()
        == entry_count_before
    )

    cleared = change_workspace_call_record(
        access,
        system.tenant.pk,
        change=CallRecordChange(call_note="   "),
        expected_revision=3,
    )
    assert cleared.revision == 4
    assert cleared.call_note == ""

    assert any(f"tenant_id={system.tenant.pk}" in rec.message for rec in caplog.records)
    assert all(internal_note not in rec.message for rec in caplog.records)
    assert all("29.12.2026" not in rec.message for rec in caplog.records)


def test_internal_and_missing_tenants_return_identical_404() -> None:
    system = make_system()
    Tenant.objects.filter(pk=system.tenant.pk).update(is_internal=True)
    operator = _platform_admin()

    for tenant_id in (system.tenant.pk, 888_888_888):
        with pytest.raises(DomainError) as read_err:
            workspace_call_record(Platform(operator), tenant_id)
        assert (read_err.value.code, read_err.value.status) == (ErrorCode.NOT_FOUND, 404)

        with pytest.raises(DomainError) as write_err:
            change_workspace_call_record(
                Platform(operator),
                tenant_id,
                change=CallRecordChange(do_not_call=True),
                expected_revision=0,
            )
        assert (write_err.value.code, write_err.value.status) == (ErrorCode.NOT_FOUND, 404)


def test_call_record_validation_and_concurrent_conflict() -> None:
    system = make_system()
    operator = _platform_admin()
    access = Platform(operator)

    bad_cases: list[tuple[CallRecordChange, Any, str]] = [
        (CallRecordChange(call_note=cast(Any, 42)), 0, "call_note"),
        (CallRecordChange(call_note="bad\x00note"), 0, "call_note"),
        (CallRecordChange(call_note="x" * 1001), 0, "call_note"),
        (CallRecordChange(call_note="Mail: trader@hidden.tr"), 0, "call_note"),
        (CallRecordChange(call_note="Tel: 0532 444 55 66"), 0, "call_note"),
        (CallRecordChange(call_note="Tel: 0532\u00a0444\u00a055\u00a066"), 0, "call_note"),
        (CallRecordChange(call_note="Call on 2026-12-29 at 0532 444 55 66"), 0, "call_note"),
        (CallRecordChange(do_not_call=cast(Any, "false")), 0, "do_not_call"),
        (CallRecordChange(do_not_call=True), False, "expected_revision"),
        (CallRecordChange(do_not_call=True), -2, "expected_revision"),
    ]
    for change, rev, expected_field in bad_cases:
        with pytest.raises(DomainError) as err:
            change_workspace_call_record(
                access, system.tenant.pk, change=change, expected_revision=rev
            )
        assert err.value.code == ErrorCode.INVALID_REQUEST
        assert err.value.field == expected_field
        assert "trader@hidden.tr" not in str(err.value)
        assert "444 55 66" not in str(err.value)

    barrier = threading.Barrier(2)
    results: list[object] = []

    def worker(note: str) -> None:
        connections.close_all()
        try:
            barrier.wait(timeout=5)
            saved = change_workspace_call_record(
                Platform(operator),
                system.tenant.pk,
                change=CallRecordChange(call_note=note),
                expected_revision=0,
            )
            results.append(saved)
        except ConflictError as conflict:
            results.append(conflict)
        finally:
            connections.close_all()

    t1 = threading.Thread(target=worker, args=("Not A",))
    t2 = threading.Thread(target=worker, args=("Not B",))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert len(results) == 2
    assert sum(isinstance(item, ConflictError) for item in results) == 1
    assert WorkspaceCallRecord.objects.get(tenant=system.tenant).revision == 1


def test_account_erasure_scrubs_matching_call_note_and_preserves_do_not_call() -> None:
    system = make_system()
    departing = User.objects.create_user(username="gone-crm", email="gone-crm@example.test")
    WorkspaceCallRecord.objects.create(
        tenant=system.tenant,
        call_note="Legacy reference gone-crm@example.test",
        do_not_call=True,
        revision=1,
        updated_at=NOW,
    )

    result = erase_account(departing.pk, execute=True)
    assert result.changes["outreach.WorkspaceCallRecord"] == 1
    row = WorkspaceCallRecord.objects.get(tenant=system.tenant)
    assert row.call_note == ""
    assert row.do_not_call is True
    assert row.revision == 2

    # Substring email (ann@ vs joann@) must NOT scrub joann's call note or bump revision.
    ann = User.objects.create_user(username="ann-crm", email="ann@example.test")
    WorkspaceCallRecord.objects.filter(tenant=system.tenant).update(
        call_note="Legacy reference joann@example.test"
    )
    res_sub = erase_account(ann.pk, execute=True)
    assert "outreach.WorkspaceCallRecord" not in res_sub.changes
    row.refresh_from_db()
    assert row.call_note == "Legacy reference joann@example.test"
    assert row.revision == 2

    # Concurrent verification race (C4): another account verifies the address while erasure waits
    # on a row lock -> re-evaluation after lock acquisition keeps the call note intact.
    from django.db import transaction

    from tests.support.concurrency import behind_open_transaction

    leaver = User.objects.create_user(username="race-leaver", email="race@example.test")
    other = User.objects.create_user(username="race-holder", email="race@example.test")
    WorkspaceCallRecord.objects.filter(tenant=system.tenant).update(
        call_note="Legacy race@example.test"
    )

    def holder() -> None:
        with transaction.atomic():
            WorkspaceCallRecord.objects.select_for_update().get(tenant=system.tenant)
            EmailAddress.objects.create(
                user=other, email="race@example.test", verified=True, primary=True
            )

    def waiter() -> object:
        return erase_account(leaver.pk, execute=True)

    behind_open_transaction(holder, waiter)
    row.refresh_from_db()
    assert row.call_note == "Legacy race@example.test"
