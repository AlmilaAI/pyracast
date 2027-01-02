from collections.abc import Callable
from datetime import datetime, timedelta
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from django.utils import timezone
from pytest_django.fixtures import DjangoAssertNumQueries

from pyracast.accounts.models import (
    InvitationDeliveryStatus,
    InvitationRevocation,
    OutboundMail,
    OutboundMailKind,
    OutboundMailStatus,
    WorkspaceInvitation,
)
from pyracast.accounts.retention import purge_closed_invitations
from pyracast.background.failures import ItemsFailedError
from pyracast.notifications import outbox
from pyracast.notifications.models import (
    DeliveryRecipient,
    NotificationDelivery,
    NotificationDeliveryStatus,
    PreparedMessageKind,
)
from pyracast.notifications.outbox import (
    FINISHED_MAIL_KEPT,
    purge_finished_mail,
    send_outbound_mail,
)
from pyracast.notifications.overview import reminder_overview
from pyracast.notifications.recipients import delivery_recipient_count
from pyracast.notifications.retention import trim_rendered_mail
from pyracast.orchestration import dispatcher
from pyracast.orchestration.models import DispatcherStatus
from pyracast.retention import RETENTION, SWEEP_BATCH, Retention
from tests.support.concurrency import paused_in
from tests.support.domain import NOW, make_system
from tests.support.method_email import TODAY, TOMORROW, enroll_reminder, issue
from tests.support.notifications import ready

pytestmark = pytest.mark.django_db(transaction=True)

CUTOFF = NOW - timedelta(days=90)
RENDERED = {"format": "plain", "subject": "Forecast unavailable", "body": "Not prepared."}


def test_the_retention_table_names_each_kind_of_row_with_its_period() -> None:
    assert {entry.rows: entry.period for entry in RETENTION} == {
        "installer_links": timedelta(0),
        "station_lists": timedelta(0),
        "source_replies": timedelta(days=35),
        "sessions": timedelta(0),
        "abandoned_signups": timedelta(days=7),
        "abandoned_production_imports": timedelta(0),
        "deleted_workspace_notes": timedelta(0),
        "unused_comparisons": timedelta(0),
        "expired_proof_links": timedelta(0),
        "expired_proof_payloads": timedelta(days=30),
        "closed_proof_requests": timedelta(days=90),
        "finished_mail": FINISHED_MAIL_KEPT,
        "closed_invitations": timedelta(days=90),
        "ended_support_visits": timedelta(days=730),
        "rendered_reminder_mail": timedelta(days=90),
        "satellite_light": timedelta(days=150),
        "closed_unreachable_addresses": timedelta(days=90),
        "unlisted_unreachable_addresses": timedelta(0),
    }
    assert SWEEP_BATCH == 500


@pytest.mark.parametrize(
    "rows", ["expired_proof_links", "expired_proof_payloads", "closed_proof_requests"]
)
def test_idle_proof_sweep_takes_one_statement(
    rows: str, django_assert_num_queries: DjangoAssertNumQueries
) -> None:
    entry = next(entry for entry in RETENTION if entry.rows == rows)
    with django_assert_num_queries(1):
        assert entry.run(NOW) == 0


def test_the_retention_phase_runs_every_sweep_with_its_cutoff_and_batch_despite_failed_items(
    monkeypatch: pytest.MonkeyPatch, pyracast_logs: pytest.LogCaptureFixture
) -> None:
    calls: list[tuple[str, datetime, int]] = []

    def sweep(rows: str, outcome: int | ItemsFailedError) -> Callable[[datetime, int], int]:
        def run(cutoff: datetime, limit: int) -> int:
            calls.append((rows, cutoff, limit))
            if isinstance(outcome, ItemsFailedError):
                raise outcome
            return outcome

        return run

    monkeypatch.setattr(timezone, "now", lambda: NOW)
    monkeypatch.setattr(dispatcher, "purge_bin", MagicMock())
    monkeypatch.setattr(dispatcher, "warn_before_purge", MagicMock())
    monkeypatch.setattr(
        dispatcher,
        "RETENTION",
        (
            Retention("failing", timedelta(days=2), sweep("failing", ItemsFailedError(2))),
            Retention("idle", timedelta(0), sweep("idle", 0)),
            Retention("busy", timedelta(days=90), sweep("busy", 3)),
        ),
    )

    with pytest.raises(ItemsFailedError) as failed:
        dispatcher._retention()

    assert failed.value.count == 2
    assert calls == [
        ("failing", NOW - timedelta(days=2), SWEEP_BATCH),
        ("idle", NOW, SWEEP_BATCH),
        ("busy", CUTOFF, SWEEP_BATCH),
    ]
    swept = [record.getMessage() for record in pyracast_logs.records]
    assert [line for line in swept if line.startswith("retention_swept")] == [
        "retention_swept rows=busy count=3"
    ]


def test_a_failed_trash_purge_leaves_the_later_retention_steps_running(
    monkeypatch: pytest.MonkeyPatch, pyracast_logs: pytest.LogCaptureFixture
) -> None:
    warn = MagicMock()
    failed_sweep = MagicMock(side_effect=ValueError("private sweep detail"))
    later_sweep = MagicMock(return_value=0)
    monkeypatch.setattr(dispatcher, "purge_bin", MagicMock(side_effect=RuntimeError("trash")))
    monkeypatch.setattr(dispatcher, "warn_before_purge", warn)
    monkeypatch.setattr(
        dispatcher,
        "RETENTION",
        (
            Retention("failing", timedelta(0), failed_sweep),
            Retention("later", timedelta(0), later_sweep),
        ),
    )

    assert dispatcher._run_phase("retention", dispatcher._retention) == ["retention"]

    warn.assert_called_once()
    later_sweep.assert_called_once()
    assert DispatcherStatus.objects.get(phase="retention").last_error == "RuntimeError"
    step_failures = {
        (record.msg.get("step"), record.msg.get("error_type"))
        for record in pyracast_logs.records
        if isinstance(record.msg, dict) and record.msg.get("event") == "retention_step_failed"
    }
    assert ("trash", "RuntimeError") in step_failures
    assert ("failing", "ValueError") in step_failures
    assert "private sweep detail" not in pyracast_logs.text


def test_closed_invitations_leave_oldest_first_in_bounded_runs_once_their_period_ends() -> None:
    system = make_system()

    def invitation(name: str, **values: object) -> int:
        values.setdefault("expires_at", NOW + timedelta(days=7))
        return WorkspaceInvitation.objects.create(
            tenant=system.tenant, email=f"{name}@example.com", created_by=system.member, **values
        ).pk

    expired = invitation("expired", expires_at=CUTOFF - timedelta(seconds=3))
    revoked = invitation(
        "revoked",
        revoked_at=CUTOFF - timedelta(seconds=2),
        revoked_reason=InvitationRevocation.CANCELLED,
    )
    accepted = invitation(
        "accepted", accepted_at=CUTOFF - timedelta(seconds=1), accepted_by=system.admin
    )
    kept = {
        invitation("pending"),
        invitation("expired-at-cutoff", expires_at=CUTOFF),
        invitation("recent", accepted_at=CUTOFF + timedelta(seconds=1), accepted_by=system.admin),
    }
    OutboundMail.objects.create(
        kind=OutboundMailKind.WORKSPACE_INVITATION,
        recipient="expired@example.com",
        invitation_id=expired,
        language="en",
        created_at=CUTOFF,
        available_at=CUTOFF,
        expires_at=CUTOFF,
        status=OutboundMailStatus.SKIPPED,
        finished_at=NOW,
    )
    remaining = WorkspaceInvitation.objects.values_list("pk", flat=True)

    assert purge_closed_invitations(CUTOFF, 2) == 2
    assert set(remaining.all()) == kept | {accepted}
    assert not OutboundMail.objects.exists()
    assert purge_closed_invitations(CUTOFF, 2) == 1
    assert purge_closed_invitations(CUTOFF, 2) == 0
    assert set(remaining.all()) == kept
    assert not WorkspaceInvitation.objects.filter(pk__in=(expired, revoked)).exists()


def test_the_invitation_sweep_passes_an_invitation_whose_mail_a_mail_worker_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = make_system()

    def closed(name: str) -> WorkspaceInvitation:
        return WorkspaceInvitation.objects.create(
            tenant=system.tenant,
            email=f"{name}@example.com",
            created_by=system.member,
            expires_at=CUTOFF - timedelta(days=2),
            revoked_at=CUTOFF - timedelta(days=1),
            revoked_reason=InvitationRevocation.CANCELLED,
        )

    invitation, unmailed = closed("held"), closed("unmailed")
    # Its worker vanished after the transmit marker: the next claim records it as uncertain,
    # which also marks the invitation.
    held = OutboundMail.objects.create(
        kind=OutboundMailKind.WORKSPACE_INVITATION,
        recipient="held@example.com",
        invitation=invitation,
        language="en",
        created_at=CUTOFF - timedelta(days=2),
        available_at=CUTOFF - timedelta(days=2),
        expires_at=CUTOFF - timedelta(days=2),
        status=OutboundMailStatus.SENDING,
        attempts=1,
        lease_token=uuid4(),
        lease_expires_at=NOW - timedelta(minutes=1),
        transmit_started_at=NOW - timedelta(minutes=2),
    )

    recovered, swept = paused_in(
        monkeypatch,
        outbox,
        "_recover",
        lambda: send_outbound_mail(held.pk, NOW),
        lambda: purge_closed_invitations(CUTOFF, 10),
    )

    assert (recovered, swept) == (False, 1)
    assert not WorkspaceInvitation.objects.filter(pk=unmailed.pk).exists()
    held.refresh_from_db()
    invitation.refresh_from_db()
    assert (held.status, invitation.delivery_status) == (
        OutboundMailStatus.UNCERTAIN,
        InvitationDeliveryStatus.UNCERTAIN,
    )
    assert purge_closed_invitations(CUTOFF, 10) == 1
    assert not WorkspaceInvitation.objects.exists()
    assert not OutboundMail.objects.exists()


def delivery_at(
    template: NotificationDelivery, scheduled_for: datetime, status: str, **values: object
) -> NotificationDelivery:
    delivery = NotificationDelivery.objects.create(
        schedule=template.schedule,
        region_revision=template.region_revision,
        scheduled_for=scheduled_for,
        preparation_deadline=scheduled_for,
        available_at=scheduled_for,
        status=status,
        prepared_message=RENDERED,
        forecast_kind=PreparedMessageKind.CURRENT,
        forecast_complete=False,
        prepared_at=scheduled_for,
        **values,
    )
    DeliveryRecipient.objects.create(
        delivery=delivery, address="a@example.com", key="a@example.com"
    )
    return delivery


def test_old_forecast_mail_loses_addresses_and_body_but_keeps_the_count() -> None:
    template = ready()
    sent = delivery_at(template, CUTOFF - timedelta(hours=2), NotificationDeliveryStatus.SENT)
    failed = delivery_at(
        template,
        CUTOFF - timedelta(hours=1),
        NotificationDeliveryStatus.FAILED,
        last_error="mail_rejected",
    )
    uncertain = delivery_at(
        template, CUTOFF - timedelta(hours=3), NotificationDeliveryStatus.UNCERTAIN
    )
    recent = delivery_at(
        template, CUTOFF + timedelta(hours=1), NotificationDeliveryStatus.SENT, recipient_count=1
    )
    # Earlier versions trimmed only the body.
    NotificationDelivery.objects.filter(pk=failed.pk).update(prepared_message=None)
    rendered = NotificationDelivery.objects.filter(prepared_message__isnull=False)
    count = delivery_recipient_count(sent)

    assert trim_rendered_mail(CUTOFF, 1) == 1
    assert not uncertain.recipient_rows.exists()
    assert set(rendered.values_list("pk", flat=True)) == {sent.pk, recent.pk}
    assert trim_rendered_mail(CUTOFF, 1) == 1
    assert trim_rendered_mail(CUTOFF, 1) == 1
    assert trim_rendered_mail(CUTOFF, 1) == 0
    assert set(rendered.values_list("pk", flat=True)) == {recent.pk}
    trimmed = NotificationDelivery.objects.get(pk=sent.pk)
    assert (
        trimmed.status,
        trimmed.forecast_kind,
        trimmed.forecast_complete,
        trimmed.prepared_at,
        trimmed.prepared_message,
    ) == ("sent", "current", False, sent.prepared_at, None)
    assert not trimmed.recipient_rows.exists()
    assert not failed.recipient_rows.exists()
    assert recent.recipient_rows.count() == 1
    assert trimmed.recipient_count == delivery_recipient_count(trimmed) == count == 1
    history = reminder_overview(template.schedule, NOW, administrator=True).deliveries
    shown = next(row for row in history if row.id == trimmed.pk)
    assert (shown.recipient_count, shown.recipients, shown.recipient_roles) == (1, None, None)
    visible = next(row for row in history if row.id == recent.pk)
    assert (visible.recipient_count, visible.recipients) == (1, ["a@example.com"])


def test_trimming_a_sent_forecast_keeps_both_issues_and_the_forecast_kind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.notifications.scheduler import enqueue_due
    from tests.support.notifications import SLOT, configured

    system, _ = configured()
    facts = enroll_reminder(system, monkeypatch)
    today = issue(facts, TODAY, SLOT - timedelta(days=1), 40)
    tomorrow = issue(facts, TOMORROW, SLOT - timedelta(hours=1), 50)
    (delivery_id,) = enqueue_due(SLOT)
    template = NotificationDelivery.objects.get(pk=delivery_id)
    sent = delivery_at(
        template,
        SLOT + timedelta(minutes=1),
        NotificationDeliveryStatus.SENT,
        today_issue=today,
        method_issue=tomorrow,
    )

    assert trim_rendered_mail(SLOT + timedelta(hours=1), 1) == 1
    sent.refresh_from_db()
    assert sent.prepared_message is None
    assert sent.today_issue_id == today.pk
    assert sent.method_issue_id == tomorrow.pk
    assert sent.forecast_kind == "current"


def test_finished_mail_leaves_oldest_first_in_bounded_runs() -> None:
    def mail(finished_at: datetime | None, status: str) -> int:
        return OutboundMail.objects.create(
            kind=OutboundMailKind.PASSWORD_CHANGED,
            recipient="owner@example.com",
            language="en",
            created_at=NOW,
            available_at=NOW,
            expires_at=NOW,
            status=status,
            finished_at=finished_at,
        ).pk

    cutoff = NOW - timedelta(days=7)
    older = mail(cutoff - timedelta(seconds=2), OutboundMailStatus.SENT)
    old = mail(cutoff - timedelta(seconds=1), OutboundMailStatus.FAILED)
    kept = {mail(cutoff, OutboundMailStatus.SENT), mail(None, OutboundMailStatus.PENDING)}
    remaining = OutboundMail.objects.values_list("pk", flat=True)

    assert purge_finished_mail(cutoff, 1) == 1
    assert set(remaining.all()) == kept | {old}
    assert purge_finished_mail(cutoff, 1) == 1
    assert purge_finished_mail(cutoff, 1) == 0
    assert set(remaining.all()) == kept
    assert not OutboundMail.objects.filter(pk=older).exists()
