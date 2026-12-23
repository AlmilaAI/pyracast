from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta
from typing import ClassVar, cast

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.mail import EmailMessage, EmailMultiAlternatives
from django.core.mail.backends.base import BaseEmailBackend
from django.test import override_settings
from django.utils import timezone

from pyracast.accounts.authorization import Member, Platform, Support, VisitAct
from pyracast.accounts.models import (
    Membership,
    OutboundMail,
    Tenant,
    UserLanguagePreference,
    WorkspaceRole,
)
from pyracast.background.failures import ItemsFailedError
from pyracast.mail.errors import MailFailure, NotSentError, PermanentlyNotSentError
from pyracast.notifications import outbox
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.plants.models import Plant
from pyracast.regions.models import Region
from pyracast.regions.operations import submit_region
from pyracast.trash import RETENTION, purge_expired, restore_region, trash_region
from tests.support.outbox import deliver_mail
from tests.support.support_visits import editing_on, operator_in_visit

pytestmark = pytest.mark.django_db(transaction=True)

ORIGIN = "https://pyracast.example"
NOW = datetime(2026, 11, 20, 9, tzinfo=UTC)
LEAD = timedelta(days=7)


class Recorder(BaseEmailBackend):
    sent: ClassVar[list[EmailMessage]] = []
    failure: ClassVar[BaseException | None] = None

    def send_messages(self, email_messages: Sequence[EmailMessage] | None) -> int:
        assert email_messages is not None
        if self.failure is not None:
            raise self.failure
        self.sent.extend(email_messages)
        return len(email_messages)


@pytest.fixture(autouse=True)
def recorder() -> Iterator[type[Recorder]]:
    Recorder.sent = []
    Recorder.failure = None
    with override_settings(
        MAILERS={"default": {"BACKEND": "tests.test_purge_warning.Recorder"}},
        PYRACAST_PUBLIC_ORIGIN=ORIGIN,
    ):
        yield Recorder


def administrator(tenant: Tenant, address: str, language: str | None = None) -> User:
    user = User.objects.create_user(username=address, email=address)
    EmailAddress.objects.create(user=user, email=address, verified=True, primary=True)
    if language is not None:
        UserLanguagePreference.objects.create(user=user, language=language)
    Membership.objects.create(tenant=tenant, user=user, role=WorkspaceRole.ADMIN)
    return user


def trashed(name: str, deleted_at: datetime, *, language: str | None = None) -> tuple[Region, User]:
    tenant = Tenant.objects.create(name=f"{name} workspace")
    admin = administrator(tenant, f"{name.lower()}@example.com", language)
    region = submit_region(
        Member(admin),
        tenant.pk,
        name=name,
        latitude=40,
        longitude=29,
    )
    Plant.objects.create(region=region, name=f"{name} solar park")
    trash_region(Member(admin), tenant.pk, region.pk)
    Region.objects.filter(pk=region.pk).update(deleted_at=deleted_at)
    return Region.objects.get(pk=region.pk), admin


def warn(now: datetime = NOW) -> int:
    from pyracast.purge_warning import warn_before_purge

    return warn_before_purge(now)


def warnings() -> list[tuple[str, str]]:
    return list(OutboundMail.objects.order_by("pk").values_list("kind", "recipient"))


def test_a_purge_run_deletes_an_expired_trashed_plant_and_keeps_a_younger_one() -> None:
    expired, _ = trashed("Expired", NOW - RETENTION)
    younger, _ = trashed("Younger", NOW - RETENTION + timedelta(seconds=1))

    purge_expired(NOW)

    assert not Region.objects.filter(pk=expired.pk).exists()
    assert not Plant.objects.filter(region_id=expired.pk).exists()
    assert Region.objects.get(pk=younger.pk).deleted_at == NOW - RETENTION + timedelta(seconds=1)
    assert Plant.objects.filter(region=younger).exists()


def test_the_warning_is_written_once_a_week_before_the_purge() -> None:
    due, _ = trashed("Due", NOW - RETENTION + LEAD)
    early, _ = trashed("Early", NOW - RETENTION + LEAD + timedelta(seconds=1))

    assert warn() == 1
    assert warn(NOW + timedelta(hours=1)) == 1
    assert warn(NOW + timedelta(hours=2)) == 0

    assert warnings() == [
        ("plant_purge_warning", "due@example.com"),
        ("plant_purge_warning", "early@example.com"),
    ]
    assert Region.objects.get(pk=due.pk).purge_warning_sent_at == NOW
    assert Region.objects.get(pk=early.pk).purge_warning_sent_at == NOW + timedelta(hours=1)


def test_no_warning_is_written_once_the_purge_is_due() -> None:
    trashed("Overdue", NOW - RETENTION)

    assert warn() == 0
    assert warnings() == []


def test_a_restore_clears_the_warning_and_a_new_trashing_is_warned_again(
    recorder: type[Recorder],
) -> None:
    now = timezone.now()
    region, admin = trashed("Again", now - RETENTION + LEAD)
    warn(now)

    restore_region(Member(admin), region.tenant_id, region.pk)
    assert Region.objects.get(pk=region.pk).purge_warning_sent_at is None
    assert deliver_mail() == 0
    assert OutboundMail.objects.values_list("status", "last_error").get() == (
        "skipped",
        "subject_unavailable",
    )
    trash_region(Member(admin), region.tenant_id, region.pk)
    Region.objects.filter(pk=region.pk).update(deleted_at=now - RETENTION + LEAD)

    assert warn(now) == 1
    assert len(warnings()) == 2
    assert recorder.sent == []


def test_only_the_administrators_of_the_plant_workspace_are_warned() -> None:
    region, _ = trashed("Scoped", NOW - RETENTION + LEAD)
    viewer = User.objects.create_user(username="viewer", email="viewer@example.com")
    EmailAddress.objects.create(user=viewer, email="viewer@example.com", verified=True)
    Membership.objects.create(tenant_id=region.tenant_id, user=viewer, role=WorkspaceRole.VIEWER)
    other = Tenant.objects.create(name="Other")
    administrator(other, "other@example.com")

    warn()

    assert warnings() == [("plant_purge_warning", "scoped@example.com")]


@pytest.mark.parametrize(
    ("language", "subject", "phrase"),
    [
        (
            "en",
            "Lake solar park will be deleted permanently",
            "Deleted permanently at: 27 Nov 2026, 12:00 (UTC+3)\n",
        ),
        (
            "tr",
            "Lake solar park kal\u0131c\u0131 olarak silinecek",
            "Kal\u0131c\u0131 olarak silineceği zaman: 27 Kas\u0131m 2026, 12:00 (UTC+3)\n",
        ),
    ],
)
def test_the_warning_mail_names_the_plant_its_deletion_time_and_the_deleted_plants(
    recorder: type[Recorder], language: str, subject: str, phrase: str
) -> None:
    region, _ = trashed("Lake", NOW - RETENTION + LEAD, language=language)
    warn()

    assert deliver_mail(NOW) == 1

    (message,) = recorder.sent
    assert message.to == ["lake@example.com"]
    assert message.subject == subject
    assert phrase in message.body
    link = {"en": "Open deleted plants", "tr": "Silinen santralleri aç"}[language]
    assert message.body.endswith(f"{link}: {ORIGIN}/app/w/{region.tenant_id}/trash/")
    assert "recycle bin" not in message.body
    assert f"{ORIGIN}/app/w/{region.tenant_id}/trash/" in str(
        cast(EmailMultiAlternatives, message).alternatives[0][0]
    )


def test_the_purge_happens_on_time_when_the_warning_mail_cannot_be_sent(
    recorder: type[Recorder],
) -> None:
    region, _ = trashed("Unsent", NOW - RETENTION + LEAD)
    warn()
    recorder.failure = NotSentError("connection refused")

    deliver_mail(NOW)
    assert OutboundMail.objects.get().status == "retry"
    purge_expired(NOW + LEAD)

    assert not Region.objects.filter(pk=region.pk).exists()
    assert OutboundMail.objects.values_list("status", "recipient", "context").get() == (
        "skipped",
        "",
        {},
    )


def test_a_warning_that_cannot_be_written_never_holds_back_the_purge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.orchestration import dispatcher

    now = timezone.now()
    expired, _ = trashed("Gone", now - RETENTION - timedelta(minutes=1))
    waiting, _ = trashed("Waiting", now - RETENTION + LEAD - timedelta(minutes=1))

    def refuse(*args: object, **kwargs: object) -> None:
        raise RuntimeError("The outbox is unavailable.")

    monkeypatch.setattr("pyracast.purge_warning.enqueue_mail", refuse)

    with pytest.raises(ItemsFailedError):
        dispatcher._retention()

    assert not Region.objects.filter(pk=expired.pk).exists()
    assert Region.objects.get(pk=waiting.pk).purge_warning_sent_at is None
    assert warnings() == []


def test_a_region_restored_after_it_was_listed_is_not_warned() -> None:
    from pyracast import purge_warning

    region, _ = trashed("Listed", NOW - RETENTION + LEAD)
    Region.objects.filter(pk=region.pk).update(deleted_at=None)

    assert purge_warning._warn(region.pk, NOW) is False
    assert warnings() == []


def test_a_plant_whose_last_administrator_left_after_it_was_listed_can_still_be_warned() -> None:
    from pyracast import purge_warning

    region, admin = trashed("Abandoned", NOW - RETENTION + LEAD)
    Membership.objects.filter(user=admin).delete()

    assert purge_warning._warn(region.pk, NOW) is False
    assert Region.objects.get(pk=region.pk).purge_warning_sent_at is None

    administrator(region.tenant, "successor@example.com")
    assert warn(NOW + timedelta(hours=1)) == 1
    assert warnings() == [("plant_purge_warning", "successor@example.com")]


def test_a_warning_needs_an_aware_time() -> None:
    with pytest.raises(ValidationError):
        warn(NOW.replace(tzinfo=None))


def test_demoted_administrator_does_not_receive_purge_warning(recorder: type[Recorder]) -> None:
    region, admin = trashed("Due", NOW - RETENTION + LEAD)
    assert warn() == 1
    Membership.objects.filter(tenant_id=region.tenant_id, user=admin).update(
        role=WorkspaceRole.VIEWER
    )
    assert deliver_mail(NOW) == 0
    assert recorder.sent == []
    notice = OutboundMail.objects.get()
    assert (notice.status, notice.last_error, notice.transmit_started_at) == (
        "skipped",
        "recipient_unavailable",
        None,
    )


@pytest.mark.parametrize("change", ["unverified", "reused"])
def test_purge_warning_requires_original_verified_active_administrator(
    recorder: type[Recorder], change: str
) -> None:
    region, admin = trashed("Due", NOW - RETENTION + LEAD)
    assert warn() == 1
    EmailAddress.objects.filter(user=admin).update(verified=False)
    if change == "reused":
        User.objects.filter(pk=admin.pk).update(username="former", email="former@example.com")
        Membership.objects.filter(user=admin).delete()
        administrator(region.tenant, admin.email)
    assert deliver_mail(NOW) == 0
    assert recorder.sent == []
    notice = OutboundMail.objects.get()
    assert (notice.recipient_user_id, notice.recipient, notice.status, notice.last_error) == (
        admin.pk,
        admin.email,
        "skipped",
        "recipient_unavailable",
    )


@pytest.mark.parametrize("change", ["deadline", "repeated", "restore"])
def test_purge_warning_checks_current_bin_event_deadline_and_cancels_across_restore(
    monkeypatch: pytest.MonkeyPatch, recorder: type[Recorder], change: str
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    region, admin = trashed("Due", NOW - RETENTION + LEAD)
    assert warn() == 1
    original = OutboundMail.objects.get()
    if change == "deadline":
        Region.objects.filter(pk=region.pk).update(purge_not_before=NOW + LEAD + timedelta(days=1))
    else:
        restore_region(Member(admin), region.tenant_id, region.pk)
        if change == "repeated":
            trash_region(Member(admin), region.tenant_id, region.pk)
            Region.objects.filter(pk=region.pk).update(deleted_at=region.deleted_at)
            assert warn() == 1
        else:
            original.refresh_from_db()
            assert original.status == "skipped"
    assert deliver_mail(NOW) == int(change == "repeated")
    original.refresh_from_db()
    assert (original.status, original.last_error, original.transmit_started_at) == (
        "skipped",
        "subject_unavailable",
        None,
    )
    assert len(recorder.sent) == int(change == "repeated")


@pytest.mark.parametrize(
    "change", ["removed", "inactive", "new_address", "older_marker", "started", "missing_event"]
)
def test_warning_checks_the_person_and_deletion_evidence_at_send(
    recorder: type[Recorder],
    change: str,
) -> None:
    from pyracast.regions.models import AuditAction, AuditEvent

    region, admin = trashed("Waiting", NOW - RETENTION + LEAD)
    if change == "missing_event":
        AuditEvent.objects.filter(region=region, action=AuditAction.REGION_TRASHED).delete()
        assert warn() == 0
        assert not OutboundMail.objects.exists()
        return
    assert warn() == 1
    reason = "recipient_unavailable"
    if change == "removed":
        Membership.objects.filter(user=admin).delete()
    elif change == "inactive":
        User.objects.filter(pk=admin.pk).update(is_active=False)
    elif change == "new_address":
        User.objects.filter(pk=admin.pk).update(email="new@example.com")
    elif change == "started":
        Region.objects.filter(pk=region.pk).update(
            purge_started_at=NOW, purge_plant_ids=[], purge_bindings=[]
        )
        reason = "subject_unavailable"
    else:
        Region.objects.filter(pk=region.pk).update(purge_warning_sent_at=NOW - timedelta(minutes=1))
        reason = "subject_unavailable"
    assert deliver_mail(NOW) == 0
    assert recorder.sent == []
    assert OutboundMail.objects.values_list("status", "last_error").get() == ("skipped", reason)


@pytest.mark.parametrize("result", ["sent", "failed", "uncertain", "before"])
def test_restoring_during_a_warning_preserves_only_the_original_attempt(
    recorder: type[Recorder], monkeypatch: pytest.MonkeyPatch, result: str
) -> None:
    from pyracast.mail.errors import DeliveryUncertainError

    now = timezone.now()
    region, admin = trashed("Restored", now - RETENTION + LEAD)
    assert warn(now) == 1
    observed = []

    def restore(_backend: Recorder, messages: Sequence[EmailMessage] | None = None) -> int:
        mail = OutboundMail.objects.get()
        token = mail.lease_token
        restore_region(Member(admin), region.tenant_id, region.pk)
        mail.refresh_from_db()
        observed.append(
            (mail.status, mail.lease_token == token, mail.transmit_started_at is not None)
        )
        if result == "failed":
            raise NotSentError()
        if result == "uncertain":
            raise DeliveryUncertainError()
        if messages:
            recorder.sent.extend(messages)
        return 1

    monkeypatch.setattr(recorder, "open" if result == "before" else "send_messages", restore)
    assert deliver_mail(now) == int(result == "sent")
    assert observed == [
        ("skipped", False, False) if result == "before" else ("uncertain", True, True)
    ]
    assert OutboundMail.objects.get().status == ("skipped" if result == "before" else result)
    assert deliver_mail(now + timedelta(hours=1)) == 0
    assert len(recorder.sent) == int(result == "sent")


@pytest.mark.parametrize("when", ["before", "after"])
def test_purge_while_the_sender_is_finding_the_region_cancels_the_warning(
    monkeypatch: pytest.MonkeyPatch, recorder: type[Recorder], when: str
) -> None:
    from pyracast.accounts.processes import lock_account

    region, _ = trashed("Removed", NOW - RETENTION + LEAD)
    assert warn() == 1

    def purge(_backend: object) -> None:
        assert purge_expired(NOW + LEAD)["regions"] == 1

    def lock(user_id: int) -> None:
        purge(user_id)
        lock_account(user_id)

    if when == "before":
        monkeypatch.setattr(recorder, "open", purge)
    else:
        monkeypatch.setattr(outbox, "lock_account", lock)
    assert deliver_mail(NOW) == 0
    assert not Region.objects.filter(pk=region.pk).exists()
    assert recorder.sent == []
    warning = OutboundMail.objects.get()
    assert (warning.status, warning.recipient, warning.lease_token) == ("skipped", "", None)


def test_a_newer_bin_event_prevents_an_old_warning_even_with_identical_dates(
    recorder: type[Recorder],
) -> None:
    from pyracast.regions.models import AuditAction, AuditEvent

    region, admin = trashed("Again", NOW - RETENTION + LEAD)
    assert warn() == 1
    AuditEvent.objects.create(
        actor=admin, region=region, action=AuditAction.REGION_TRASHED, revision=region.revision
    )
    assert deliver_mail(NOW) == 0
    assert recorder.sent == []
    assert OutboundMail.objects.get().last_error == "subject_unavailable"


def test_an_administrator_who_joins_after_the_week_began_is_still_warned(
    recorder: type[Recorder],
) -> None:
    tenant = Tenant.objects.create(name="Handed over later")
    client, visit = operator_in_visit(tenant)
    region = submit_region(
        Platform(visit.user), tenant.pk, name="Joined", latitude=40, longitude=29
    )
    Plant.objects.create(region=region, name="Joined solar park")
    editing_on(client, visit)
    trash_region(Support(visit, VisitAct("DELETE", "regions", region.pk)), tenant.pk, region.pk)
    Region.objects.filter(pk=region.pk).update(deleted_at=NOW - RETENTION + LEAD)

    warn(NOW)
    assert warnings() == []
    administrator(tenant, "joined@example.com")
    for day in range(1, 7):
        warn(NOW + timedelta(days=day))
        deliver_mail(NOW + timedelta(days=day))

    told = [message.to for message in recorder.sent]
    purge_expired(NOW + LEAD)
    assert not Region.objects.filter(pk=region.pk).exists()
    assert told == [["joined@example.com"]]


@pytest.mark.parametrize("trouble", ["revoked", "long_refusal"])
def test_a_warning_proven_unsent_is_tried_until_the_purge(
    recorder: type[Recorder], trouble: str
) -> None:
    trashed("Unwarned", NOW - RETENTION + LEAD)
    recorder.failure = (
        PermanentlyNotSentError(code=MailFailure.AUTHORIZATION_REVOKED)
        if trouble == "revoked"
        else NotSentError("connection refused")
    )
    warn(NOW)
    back = NOW + timedelta(hours=3)
    at = NOW
    while at < back:
        deliver_mail(at)
        at += timedelta(minutes=5)
    assert OutboundMail.objects.get().status == "retry"
    assert delivery_health(at).counts["failed_outbound_mail"] == 1
    recorder.failure = None

    assert deliver_mail(back + timedelta(minutes=31)) == 1
    assert delivery_health(at).counts["failed_outbound_mail"] == 0


def test_a_warning_whose_worker_dies_waits_before_the_next_try(
    recorder: type[Recorder], monkeypatch: pytest.MonkeyPatch
) -> None:
    class WorkerDiedError(BaseException):
        pass

    def die(_backend: Recorder) -> None:
        raise WorkerDiedError

    trashed("Interrupted", NOW - RETENTION + LEAD)
    warn(NOW)
    OutboundMail.objects.update(attempts=20)
    with monkeypatch.context() as dying:
        dying.setattr(recorder, "open", die)
        with pytest.raises(WorkerDiedError):
            deliver_mail(NOW)
    ended = NOW + outbox.LEASE_DURATION + timedelta(seconds=1)
    assert deliver_mail(ended) == 0
    warning = OutboundMail.objects.get()
    assert (warning.status, warning.last_error) == ("retry", "interrupted_connection")
    assert warning.available_at >= ended + timedelta(minutes=30)

    assert deliver_mail(warning.available_at) == 1


def test_a_warning_the_mail_server_refuses_ends_at_once(recorder: type[Recorder]) -> None:
    trashed("Refused", NOW - RETENTION + LEAD)
    recorder.failure = PermanentlyNotSentError("mailbox unknown")
    warn(NOW)
    deliver_mail(NOW)
    assert OutboundMail.objects.get().status == "failed"


def test_plants_nobody_can_be_warned_about_hold_back_no_other_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("pyracast.purge_warning.WARNING_BATCH_SIZE", 1)
    _, admin = trashed("Unreachable", NOW - RETENTION + LEAD - timedelta(hours=1))
    EmailAddress.objects.filter(user=admin).update(verified=False)
    trashed("Reachable", NOW - RETENTION + LEAD)

    assert warn() == 1
    assert warnings() == [("plant_purge_warning", "reachable@example.com")]


def test_a_warning_refused_after_its_lease_ended_is_tried_again(
    recorder: type[Recorder], monkeypatch: pytest.MonkeyPatch
) -> None:
    trashed("Late", NOW - RETENTION + LEAD)
    warn(NOW)
    later = NOW + outbox.LEASE_DURATION + timedelta(seconds=1)

    def refuse_late(_backend: Recorder, _messages: Sequence[EmailMessage] | None) -> int:
        warning = OutboundMail.objects.get()
        assert not outbox.send_outbound_mail(warning.pk, later)
        warning.refresh_from_db()
        assert (warning.status, warning.last_error) == ("uncertain", "interrupted_send")
        raise NotSentError("try later")

    with monkeypatch.context() as slow:
        slow.setattr(recorder, "send_messages", refuse_late)
        assert deliver_mail(NOW) == 0
    warning = OutboundMail.objects.get()
    assert (warning.status, warning.transmit_started_at, warning.finished_at) == (
        "retry",
        None,
        None,
    )

    assert deliver_mail(NOW + timedelta(hours=1)) == 1
    assert len(recorder.sent) == 1
