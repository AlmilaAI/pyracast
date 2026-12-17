from datetime import timedelta
from uuid import uuid4

import pytest
from django.db import IntegrityError, transaction
from psycopg.errors import CheckViolation

from pyracast.accounts.models import OutboundMail, OutboundMailKind
from pyracast.notifications.outbox import send_outbound_mail
from tests.support.domain import NOW, make_system
from tests.support.migrations import constraints, forward, historical_rows, migrate_schema

pytestmark = pytest.mark.django_db(transaction=True)


def test_migration_constrains_plant_notices_scrubs_legacy_rows_and_refuses_unbound_sends() -> None:
    system = make_system()
    apps = migrate_schema(("notifications", "0022_restored_delivery_and_mail"))
    try:
        rows = historical_rows(apps, OutboundMail)
        for kind, status, marked in (
            ("plant_approved", "pending", False),
            ("plant_rejected", "sending", False),
            ("plant_suspended", "sending", True),
            ("plant_purge_warning", "sent", True),
            ("plant_approved", "uncertain", True),
            ("plant_rejected", "retry", False),
            (OutboundMailKind.PASSWORD_CHANGED, "pending", False),
        ):
            leased = status in ("sending", "uncertain")
            rows.create(
                kind=kind,
                status=status,
                recipient="recipient@example.com",
                language="en",
                context={"subject_id": "1"} if kind.startswith("plant_") else {},
                created_at=NOW,
                available_at=NOW,
                expires_at=NOW + timedelta(days=1),
                lease_token=uuid4() if leased else None,
                lease_expires_at=NOW + timedelta(minutes=1) if leased else None,
                transmit_started_at=NOW if marked else None,
                finished_at=NOW if status == "sent" else None,
                last_error="interrupted_send" if status == "uncertain" else "",
            )
    finally:
        forward()

    assert "outboundmail_plant_notice_chk" in constraints(OutboundMail._meta.db_table)
    *notices, account = OutboundMail.objects.order_by("pk")
    assert [(row.status, row.last_error) for row in notices] == [
        ("skipped", "subject_unavailable"),
        ("skipped", "subject_unavailable"),
        ("uncertain", "interrupted_send"),
        ("sent", ""),
        ("uncertain", "interrupted_send"),
        ("skipped", "subject_unavailable"),
    ]
    assert notices[3].finished_at == NOW
    for row in notices:
        assert row.finished_at is not None
        assert (row.lease_token, row.lease_expires_at, row.recipient, row.context) == (
            None,
            None,
            "",
            {},
        )
        assert (row.recipient_user_id, row.audit_event_id, row.plant_id, row.tenant_id) == (
            None,
        ) * 4
        assert not send_outbound_mail(row.pk, NOW)
    assert (account.status, account.recipient, account.kind) == (
        "pending",
        "recipient@example.com",
        OutboundMailKind.PASSWORD_CHANGED,
    )
    for target, values in (
        (notices[0], {"status": "pending"}),
        (notices[0], {"tenant_id": system.tenant.pk}),
        (notices[0], {"context": {"subject_id": "1"}}),
        (notices[0], {"finished_at": None}),
        (account, {"recipient_user_id": system.member.pk}),
    ):
        with pytest.raises(IntegrityError) as error, transaction.atomic():
            OutboundMail.objects.filter(pk=target.pk).update(**values)
        assert isinstance(error.value.__cause__, CheckViolation)
        assert error.value.__cause__.diag.constraint_name == "outboundmail_plant_notice_chk"
