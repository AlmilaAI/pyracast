import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from allauth.account.models import EmailAddress
from allauth.core.internal import ratelimit
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.contrib.sessions.models import Session
from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.test import Client
from django.utils import timezone

from pyracast.accounts import login_limits
from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.invitations import invite_workspace_member
from pyracast.accounts.mail_intents import enqueue_mail
from pyracast.accounts.models import (
    Membership,
    OutboundMail,
    OutboundMailKind,
    SupportVisit,
    WorkspaceInvitation,
    WorkspaceRole,
)
from pyracast.notifications import outbox, runtime
from pyracast.notifications.models import (
    DeliveryRecipient,
    NotificationDelivery,
    ReminderSchedule,
)
from pyracast.notifications.operations import configure_reminders
from pyracast.notifications.scheduler import enqueue_due
from pyracast.notifications.transmitting import TransmittingMail, transmitting_mail
from pyracast.orchestration.models import DispatcherStatus
from pyracast.plants.approval import decide_review
from pyracast.regions.models import Region, RegionStatus
from pyracast.regions.operations import correct_location, submit_region
from pyracast.regions.review import set_review_status
from pyracast.trash import trash_region
from tests.support.api import verified_admin
from tests.support.auth_lifecycle import PASSWORD, Clock, submit
from tests.support.delivery_health import answering_broker, health_count
from tests.support.domain import System, make_system
from tests.support.notifications import LOCAL_MAIL, configured, delivery_at, member_set
from tests.support.restore_hold import (
    MAIL,
    REMINDERS,
    Ticks,
    dispatch,
    hold,
    lift,
    preview,
    proposed_cutoff,
)

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])

ISTANBUL = ZoneInfo("Europe/Istanbul")
RESTORE_DAY = date(2026, 11, 10)
WEEK = timedelta(days=7)
RETENTION = timedelta(days=30)
INVITEE = "invitee@example.com"
MEMBER = "default@example.com"
ARCHIVE_TIMES = ("07:00", "07:30", "08:00", "08:30", "09:00")


def local(clock: str, *, day: int = 0) -> datetime:
    moment = datetime.combine(
        RESTORE_DAY + timedelta(days=day), time.fromisoformat(clock), ISTANBUL
    )
    return moment.astimezone(UTC)


@dataclass
class Now:
    at: datetime


@pytest.fixture
def now(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> Now:
    settings.MAILERS = LOCAL_MAIL
    frozen = Now(datetime(2026, 11, 9, 13, tzinfo=UTC))
    monkeypatch.setattr(timezone, "now", lambda: frozen.at)
    monkeypatch.setattr(runtime, "datetime", SimpleNamespace(now=lambda _zone: frozen.at))
    return frozen


@dataclass(frozen=True)
class Plant:
    system: System
    schedule: ReminderSchedule

    @property
    def operator(self) -> str:
        return self.system.admin.username


def mailing_plant() -> Plant:
    system, schedule = configured([MEMBER])
    EmailAddress.objects.create(user=system.member, email=MEMBER, verified=True, primary=True)
    return Plant(system, schedule)


def mailing_plant_in(zone: str, label: str, now: Now) -> Plant:
    """Another workspace's plant, whose 09:00 comes later than in Istanbul."""
    system = make_system(approved=True, label=label)
    Region.objects.filter(pk=system.region.pk).update(timezone=zone)
    schedule = configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language="en",
        enabled=True,
        recipients=[MEMBER],
        now=now.at,
    )
    return Plant(system, schedule)


def slot(plant: Plant, at: datetime) -> NotificationDelivery:
    return NotificationDelivery.objects.get(schedule=plant.schedule, scheduled_for=at)


def leased(expires_at: datetime) -> dict[str, object]:
    return {"attempts": 1, "lease_token": uuid.uuid4(), "lease_expires_at": expires_at}


def account_mail(kind: OutboundMailKind, at: datetime, **state: object) -> OutboundMail:
    enqueue_mail(kind, MEMBER, language="en", expires_at=at + timedelta(hours=1), now=at)
    row = OutboundMail.objects.latest("pk")
    OutboundMail.objects.filter(pk=row.pk).update(**state)
    return OutboundMail.objects.get(pk=row.pk)


def operator(username: str) -> User:
    return User.objects.create(username=username, is_staff=True, is_superuser=True)


def support_visit(user: User, plant: Plant, started_at: datetime) -> SupportVisit:
    return SupportVisit.objects.create(
        user=user,
        tenant_id=plant.system.tenant.pk,
        workspace=plant.system.tenant.name,
        reason="Ticket 12",
        session_digest="0" * 64,
        started_at=started_at,
        ends_at=started_at + timedelta(minutes=30),
    )


@dataclass(frozen=True)
class Archive:
    plant: Plant
    before_the_restore: Plant
    after_the_restore: Plant
    marked: NotificationDelivery
    unmarked: NotificationDelivery
    uncertain: NotificationDelivery
    marked_mail: OutboundMail
    unmarked_mail: OutboundMail
    code: OutboundMail
    invitation: WorkspaceInvitation
    signed_in: Client
    expired_visit: SupportVisit
    open_visit: SupportVisit
    recovery: str


def restored_archive(now: Now) -> Archive:
    """What a pre-release dump held when the new code had already sent its replay, restored at
    10:40 and held before any process started. Two more plants reach 09:00 after the dump: one
    before the restore, at 10:00, and one after it, at 11:00."""
    before_the_restore = mailing_plant_in("Europe/Helsinki", "helsinki", now)
    after_the_restore = mailing_plant_in("Europe/Berlin", "berlin", now)
    plant = mailing_plant()
    now.at = local("09:00")
    for clock in ARCHIVE_TIMES:
        delivery_at(plant.schedule, local(clock))
    prepared = {"prepared_message": {"format": "plain"}}
    NotificationDelivery.objects.filter(scheduled_for=local("07:00")).update(
        status="retry", attempts=1, last_error="mail_not_sent", available_at=local("07:05")
    )
    NotificationDelivery.objects.filter(scheduled_for=local("07:30")).update(
        status="sending", transmit_started_at=local("07:30"), **prepared, **leased(local("09:59"))
    )
    NotificationDelivery.objects.filter(scheduled_for=local("08:00")).update(
        status="sending", **leased(local("09:59"))
    )
    NotificationDelivery.objects.filter(scheduled_for=local("08:30")).update(
        status="uncertain",
        last_error="mail_outcome_uncertain",
        transmit_started_at=local("08:30"),
        **prepared,
        **leased(local("09:59")),
    )
    now.at = local("09:35")
    expired_visit = support_visit(operator("first-operator"), plant, now.at)
    now.at = local("09:45")
    code = account_mail(OutboundMailKind.LOGIN_CODE, now.at)
    OutboundMail.objects.filter(pk=code.pk).update(expires_at=local("09:55"))
    now.at = local("09:50")
    invitation = invite_workspace_member(
        Member(plant.system.member), plant.system.tenant.pk, INVITEE
    )
    marked_mail = account_mail(
        OutboundMailKind.PASSWORD_CHANGED,
        local("09:56"),
        status="sending",
        transmit_started_at=local("09:57"),
        **leased(local("09:59")),
    )
    unmarked_mail = account_mail(
        OutboundMailKind.EMAIL_CHANGED, local("09:56"), status="sending", **leased(local("09:59"))
    )
    signed_in = Client()
    signed_in.force_login(plant.system.member)
    now.at = local("10:30")
    open_visit = support_visit(operator("second-operator"), plant, now.at)
    now.at = local("10:40")
    return Archive(
        plant=plant,
        before_the_restore=before_the_restore,
        after_the_restore=after_the_restore,
        marked=slot(plant, local("07:30")),
        unmarked=slot(plant, local("08:00")),
        uncertain=slot(plant, local("08:30")),
        marked_mail=marked_mail,
        unmarked_mail=unmarked_mail,
        code=OutboundMail.objects.get(pk=code.pk),
        invitation=invitation,
        signed_in=signed_in,
        expired_visit=expired_visit,
        open_visit=open_visit,
        recovery=hold(),
    )


def recipients() -> list[str]:
    return sorted(address for message in mail.outbox for address in message.recipients())


def outcome(row: NotificationDelivery | OutboundMail) -> tuple[str, str]:
    row.refresh_from_db()
    return row.status, row.last_error


def test_nothing_the_archive_held_open_reaches_the_transport_while_held(
    now: Now, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = restored_archive(now)
    now.at = local("10:45")

    published = dispatch(monkeypatch)
    assert mail.outbox == []
    assert published == Counter()
    assert dispatch(monkeypatch, Ticks(2)) == Counter()
    assert mail.outbox == []

    assert not DispatcherStatus.objects.exists()
    assert not NotificationDelivery.objects.filter(scheduled_for__gte=local("10:00")).exists()
    archive.code.refresh_from_db()
    assert (archive.code.status, bool(archive.code.sealed_code)) == ("pending", True)
    assert outcome(archive.marked) == ("uncertain", "interrupted_send")
    assert outcome(archive.unmarked) == ("skipped", "restored")
    assert outcome(slot(archive.plant, local("09:00"))) == ("skipped", "restored")
    assert outcome(archive.uncertain) == ("uncertain", "mail_outcome_uncertain")
    assert outcome(archive.marked_mail) == ("uncertain", "interrupted_send")
    assert outcome(archive.unmarked_mail) == ("retry", "interrupted_connection")
    assert archive.marked_mail.sealed_code == ""
    assert transmitting_mail() == TransmittingMail(0, 0)
    assert NotificationDelivery.objects.filter(lease_token__isnull=False).count() == 0
    assert OutboundMail.objects.filter(lease_token__isnull=False).count() == 0


def test_the_hold_leaves_no_claim_that_may_begin_and_takes_no_sender_lock(now: Now) -> None:
    plant = mailing_plant()
    now.at = local("09:00")
    enqueue_due(now.at)
    live_lease = leased(local("10:50"))
    NotificationDelivery.objects.filter(schedule=plant.schedule).update(
        status="sending", **live_lease
    )
    account_mail(OutboundMailKind.EMAIL_CHANGED, local("10:30"), status="sending", **live_lease)
    now.at = local("10:40")
    assert transmitting_mail() == TransmittingMail(2, 0)

    hold()

    assert transmitting_mail() == TransmittingMail(0, 0)


def senders_at_marker(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The senders at work each account mail sender sees as its transmit marker commits."""
    seen: list[int] = []
    authorize = outbox._authorize

    def observed(
        mail_id: int,
        token: uuid.UUID,
        clock: Callable[[], datetime],
        message: EmailMultiAlternatives,
    ) -> bool:
        marked = authorize(mail_id, token, clock, message)
        if marked:
            seen.append(transmitting_mail().count)
        return marked

    monkeypatch.setattr(outbox, "_authorize", observed)
    return seen


def test_mail_a_person_requests_during_the_hold_goes_out_once(
    now: Now, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = restored_archive(now)
    at_marker = senders_at_marker(monkeypatch)
    now.at = local("10:50")
    client = Client(enforce_csrf_checks=True)
    assert submit(client, "auth/password/request", {"email": MEMBER}).status_code == 401
    account_mail(OutboundMailKind.LOGIN_CODE, local("10:40"))
    member = archive.plant.system.member
    invite_workspace_member(Member(member), archive.plant.system.tenant.pk, "newcomer@example.com")

    assert dispatch(monkeypatch) == Counter({MAIL: 3})
    assert recipients() == [MEMBER, MEMBER, "newcomer@example.com"]

    mail.outbox.clear()
    now.at = local("10:51")
    ticked = Ticks(2, lambda: account_mail(OutboundMailKind.LOGIN_CODE, now.at))
    assert dispatch(monkeypatch, ticked) == Counter({MAIL: 2})
    assert recipients() == [MEMBER, MEMBER]
    assert at_marker == [1] * 5
    assert transmitting_mail() == TransmittingMail(0, 0)
    archive.invitation.refresh_from_db()
    assert archive.invitation.delivery_status == "pending"


def fail_every_sign_in_of_the_day(client: Client, clock: Clock) -> None:
    for _window in range(20):
        for _ in range(5):
            submit(client, "auth/login", {"email": MEMBER, "password": "wrong-" + PASSWORD})
        clock.advance(601)


def test_a_lock_notice_waits_for_the_lift_while_a_fresh_challenge_is_sent(
    now: Now, monkeypatch: pytest.MonkeyPatch
) -> None:
    restored_archive(now)
    clock = Clock(now.at.timestamp())
    monkeypatch.setattr(ratelimit, "time", clock.reading())
    monkeypatch.setattr(login_limits, "time", clock.reading())
    client = Client(enforce_csrf_checks=True)
    fail_every_sign_in_of_the_day(client, clock)
    assert (
        OutboundMail.objects.using("auth_cache").filter(kind="account/email/login_locked").exists()
    )
    assert submit(client, "auth/password/request", {"email": MEMBER}).status_code == 401
    now.at = local("10:45")

    assert dispatch(monkeypatch) == Counter({MAIL: 1})

    assert [message.subject for message in mail.outbox] != []
    notice = OutboundMail.objects.get(kind="account/email/login_locked")
    assert notice.status == "pending"
    reset = OutboundMail.objects.get(kind="account/email/password_reset_code")
    assert reset.status == "sent"


def test_a_restore_ends_every_session_and_support_visit(
    now: Now, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = restored_archive(now)

    tenant = archive.plant.system.tenant.pk
    assert archive.signed_in.get(f"/api/tenants/{tenant}/sites/").status_code in (401, 403)
    assert not Session.objects.exists()
    archive.expired_visit.refresh_from_db()
    archive.open_visit.refresh_from_db()
    assert (archive.expired_visit.closing, archive.expired_visit.closed_at) == (
        "expired",
        local("10:05"),
    )
    assert (archive.open_visit.closing, archive.open_visit.closed_at) == (
        "signed_out",
        local("10:40"),
    )


def operations_row(page: str, scheduled_for: datetime) -> str:
    shown = timezone.localtime(scheduled_for, ZoneInfo("Europe/Istanbul")).isoformat()
    (row,) = [row for row in page.split("<tr>") if f'datetime="{shown}"' in row]
    return row


def history(plant: Plant) -> list[dict[str, Any]]:
    client = Client()
    client.force_login(plant.system.member)
    path = f"/api/tenants/{plant.system.tenant.pk}/regions/{plant.system.region.pk}/reminders/"
    return list(client.get(path).json()["deliveries"])


def test_the_lift_ends_what_may_have_gone_out_and_sends_the_rest_once(
    now: Now, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = restored_archive(now)
    system = archive.plant.system
    now.at = local("10:45")
    dispatch(monkeypatch)
    joiner = User.objects.create(username="joiner", email="joiner@example.com")
    Membership.objects.create(user=joiner, tenant=system.tenant, role=WorkspaceRole.VIEWER)
    now.at = local("11:50")
    previewed = preview(archive.plant.operator)
    lift(archive.plant.operator, archive.recovery, local("10:40"))

    assert outcome(slot(archive.plant, local("09:00"))) == ("skipped", "restored")
    assert slot(archive.plant, local("09:00")).recipient_rows.count() == 1
    assert outcome(archive.code) == ("skipped", "restored")
    assert archive.code.sealed_code == ""
    assert outcome(OutboundMail.objects.get(invitation=archive.invitation)) == (
        "skipped",
        "restored",
    )
    assert proposed_cutoff(previewed) == local("10:40")
    administrator = Client()
    administrator.force_login(system.member)
    listed = administrator.get(f"/api/tenants/{system.tenant.pk}/invitations/").json()[
        "invitations"
    ]
    assert [row["delivery_status"] for row in listed if row["email"] == INVITEE] == ["uncertain"]
    resent = administrator.post(
        f"/api/tenants/{system.tenant.pk}/invitations/{archive.invitation.pk}/resend/"
    )
    assert resent.status_code < 300, resent.content

    mail.outbox.clear()
    assert dispatch(monkeypatch)[REMINDERS] == 1
    suppressed, due = local("10:00"), local("11:00")
    assert outcome(slot(archive.before_the_restore, suppressed)) == ("skipped", "restored")
    assert slot(archive.after_the_restore, due).status == "sent"
    assert recipients().count(MEMBER) == 1
    (unknown,) = history(archive.before_the_restore)
    assert (unknown["recipient_count"], unknown["recipients"]) == (None, None)
    (late,) = history(archive.after_the_restore)
    assert late["late"] is True
    answering_broker(monkeypatch)
    console, _ = verified_admin()
    page = console.get("/admin/operations/").content.decode()
    assert "Not confirmed" in operations_row(page, suppressed)
    assert not DeliveryRecipient.objects.filter(
        delivery__last_error="restored", address=joiner.email
    ).exists()

    now.at = local("11:55")
    assert dispatch(monkeypatch)[REMINDERS] == 0
    assert NotificationDelivery.objects.count() == len(ARCHIVE_TIMES) + 2


def test_a_lift_after_midnight_records_the_previous_days_slots(
    now: Now, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = restored_archive(now)
    now.at = local("03:00", day=1)
    lift(archive.plant.operator, archive.recovery, local("10:40"))

    dispatch(monkeypatch)

    assert outcome(slot(archive.plant, local("09:00"))) == ("skipped", "restored")
    assert outcome(slot(archive.before_the_restore, local("10:00"))) == ("skipped", "restored")
    assert outcome(slot(archive.after_the_restore, local("11:00"))) == (
        "skipped",
        "missed_schedule",
    )
    assert mail.outbox == []


def test_a_restored_hourly_backup_records_the_slots_since_it_was_taken(
    now: Now, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    later = mailing_plant_in("America/New_York", "new-york", now)
    plant = mailing_plant()
    now.at = local("09:00")
    enqueue_due(now.at)
    NotificationDelivery.objects.filter(scheduled_for=local("09:00")).update(
        status="sent", sent_at=local("09:00")
    )
    now.at = local("10:00", day=1)
    recovery = hold()
    now.at = local("10:30", day=1)
    lift(
        plant.operator, recovery, proposed_cutoff(preview(plant.operator)) or local("10:00", day=1)
    )

    dispatch(monkeypatch)

    assert outcome(slot(later, local("17:00"))) == ("skipped", "restored")
    assert outcome(slot(plant, local("09:00", day=1))) == ("skipped", "restored")
    assert mail.outbox == []
    assert "notification_slot_skipped" not in caplog.text
    # Only New York's slot of the day before the backup was missed; a restored one is not.
    assert health_count("missed_notifications", now.at) == 1


def test_an_earlier_cutoff_sends_the_later_slots_once_and_late(
    now: Now, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = restored_archive(now)
    now.at = local("11:50")
    lift(archive.plant.operator, archive.recovery, local("09:30"))

    dispatch(monkeypatch)

    assert outcome(slot(archive.plant, local("09:00"))) == ("skipped", "restored")
    later = slot(archive.before_the_restore, local("10:00"))
    assert (later.status, later.sent_at) == ("sent", local("11:50"))
    now.at = local("11:55")
    dispatch(monkeypatch)
    assert recipients().count(MEMBER) == 2


def test_a_later_hold_keeps_the_cutoff_of_an_earlier_one(
    now: Now, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = restored_archive(now)
    now.at = local("10:50")
    lift(archive.plant.operator, archive.recovery, local("10:40"))
    now.at = local("10:55")
    second = hold()
    now.at = local("11:50")
    lift(archive.plant.operator, second, local("09:30"))

    dispatch(monkeypatch)

    assert outcome(slot(archive.before_the_restore, local("10:00"))) == ("skipped", "restored")
    assert slot(archive.after_the_restore, local("11:00")).status == "sent"


def test_a_preview_lists_the_slots_an_earlier_lifts_greater_cutoff_still_suppresses(
    now: Now,
) -> None:
    archive = restored_archive(now)
    now.at = local("10:50")
    lift(archive.plant.operator, archive.recovery, local("10:40"))
    now.at = local("10:55")
    hold()
    now.at = local("11:20")

    previewed = preview(archive.plant.operator, local("09:30"))

    assert f"Effective cutoff, from an earlier lift: {local('10:40').isoformat()}" in previewed
    assert (
        f"  {archive.before_the_restore.system.region.pk} {local('10:00').isoformat()}" in previewed
    )


def test_a_preview_leaves_out_a_day_already_answered_at_an_earlier_send_time(now: Now) -> None:
    answered = mailing_plant()
    delivery = delivery_at(answered.schedule, local("09:30"))
    NotificationDelivery.objects.filter(pk=delivery.pk).update(status="sent")
    now.at = local("10:40")
    hold()

    assert f"  {answered.system.region.pk} {local('09:00').isoformat()}" not in preview(
        answered.operator
    )


def test_a_reminder_settings_save_during_the_hold_never_calls_an_archive_slot_unsent(
    now: Now,
) -> None:
    archive = restored_archive(now)
    system = archive.plant.system
    now.at = local("10:45")

    configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language="en",
        enabled=False,
        recipients=[MEMBER],
        now=now.at,
    )

    client = Client()
    client.force_login(system.member)
    (site,) = client.get(f"/api/tenants/{system.tenant.pk}/sites/").json()["results"]
    assert site["reminder"]["last_delivery"] == {
        "scheduled_for": local("09:00").isoformat().replace("+00:00", "Z"),
        "status": "skipped",
        "last_error": "restored",
    }


def test_a_plant_suspended_and_reinstated_around_the_lift_never_sends_a_suppressed_slot(
    now: Now, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = restored_archive(now)
    system = archive.before_the_restore.system
    now.at = local("10:45")
    decide_review(system.admin, system.region.pk, "suspend", reason="Meter check")
    now.at = local("10:50")
    lift(archive.plant.operator, archive.recovery, local("10:40"))
    now.at = local("10:55")
    system.region.refresh_from_db()
    set_review_status(system.region, RegionStatus.APPROVED, now=now.at)

    published = dispatch(monkeypatch)

    assert outcome(slot(archive.before_the_restore, local("10:00"))) == ("skipped", "restored")
    assert published[REMINDERS] == 0


def trashed(plant: Plant, name: str, longitude: float, deleted_at: datetime) -> Region:
    access = Member(plant.system.member)
    tenant = plant.system.tenant.pk
    region = submit_region(access, tenant, name=name, latitude=41, longitude=longitude)
    trash_region(access, tenant, region.pk)
    Region.objects.filter(pk=region.pk).update(deleted_at=deleted_at)
    return region


def test_a_lift_gives_every_trashed_plant_its_warning_time_again(
    now: Now, monkeypatch: pytest.MonkeyPatch
) -> None:
    plant = mailing_plant()
    lifted = local("11:20")
    due = trashed(plant, "Due", 28.1, lifted - timedelta(hours=1) - RETENTION)
    warned = trashed(plant, "Warned", 28.2, lifted + timedelta(days=3) - RETENTION)
    Region.objects.filter(pk=warned.pk).update(purge_warning_sent_at=lifted - timedelta(days=2))
    later_due = lifted + timedelta(days=20)
    later = trashed(plant, "Later", 28.3, later_due - RETENTION)
    now.at = local("10:40")
    recovery = hold()
    now.at = local("10:45")

    dispatch(monkeypatch)

    assert Region.objects.filter(pk=due.pk).exists()
    now.at = lifted
    lift(plant.operator, recovery, local("10:40"))
    now.at = local("11:25")
    dispatch(monkeypatch)
    now.at = local("11:26")
    dispatch(monkeypatch)
    kept_until = lifted + WEEK
    assert dict(
        Region.objects.filter(pk__in=(due.pk, warned.pk, later.pk)).values_list(
            "pk", "purge_not_before"
        )
    ) == {due.pk: kept_until, warned.pk: kept_until, later.pk: None}
    warnings = OutboundMail.objects.filter(kind=OutboundMailKind.PURGE_WARNING)
    assert sorted(warnings.values_list("audit_event__region_id", "expires_at", "status")) == [
        (due.pk, kept_until, "sent"),
        (warned.pk, kept_until, "sent"),
    ]
    client = Client()
    client.force_login(plant.system.member)
    bin_rows = client.get(f"/api/tenants/{plant.system.tenant.pk}/trash/regions/").json()["results"]
    shown = {row["id"]: (row["purge_after"], row["restore_blocker"]) for row in bin_rows}
    assert shown[due.pk] == (kept_until.isoformat().replace("+00:00", "Z"), None)
    assert shown[later.pk][0] == later_due.isoformat().replace("+00:00", "Z")


def test_restore_preview_omits_slots_for_suspended_and_pending_location_plants(
    now: Now,
) -> None:
    def make_plant_with_slot(label: str) -> Plant:
        system = make_system(approved=True, label=label)
        email = f"{label}@example.com"
        system.member.email = email
        system.member.save(update_fields=("email",))
        EmailAddress.objects.create(user=system.member, email=email, verified=True, primary=True)
        schedule = configure_reminders(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            expected_member_set=member_set(system.tenant.pk),
            language="en",
            enabled=True,
            recipients=[email],
            now=now.at,
        )
        return Plant(system, schedule)

    approved = make_plant_with_slot("approved")
    suspended = make_plant_with_slot("suspended")
    pending_edit = make_plant_with_slot("pending-edit")

    now.at = local("10:15")
    decide_review(
        suspended.system.admin, suspended.system.region.pk, "suspend", reason="Meter check"
    )
    correct_location(
        Platform(pending_edit.system.admin),
        pending_edit.system.region.pk,
        expected_revision=pending_edit.system.region.revision,
        latitude=41.25,
        longitude=29.25,
        reason="Moved",
    )

    now.at = local("10:40")
    hold()
    previewed = preview(approved.operator)

    slot = local("09:00").isoformat()
    assert f"  {approved.system.region.pk} {slot}" in previewed
    assert f"  {suspended.system.region.pk} {slot}" not in previewed
    assert f"  {pending_edit.system.region.pk} {slot}" not in previewed
