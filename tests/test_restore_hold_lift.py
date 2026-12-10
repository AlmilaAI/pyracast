import uuid
from collections.abc import Callable
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core.management import CommandError, call_command
from django.db import IntegrityError, transaction
from django.utils import timezone
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member
from pyracast.accounts.invitations import invite_workspace_member
from pyracast.accounts.mail_intents import enqueue_mail
from pyracast.accounts.models import Membership, OutboundMail, OutboundMailKind, WorkspaceRole
from pyracast.background.deadlines import DISPATCH_POLL_SECONDS
from pyracast.connections.operations import create_account
from pyracast.erasure import erase_account
from pyracast.forecasts.models import DispatcherStatus, RestoreHold
from pyracast.notifications import runtime
from pyracast.notifications.models import (
    NotificationDelivery,
    PreparedMessageKind,
    ReminderSchedule,
)
from pyracast.notifications.operations import configure_reminders
from pyracast.notifications.scheduler import enqueue_due
from pyracast.orchestration import dispatcher, restore_hold
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.regions.models import Region
from pyracast.regions.operations import submit_region
from pyracast.trash import RETENTION, trash_region
from tests.support.concurrency import behind_open_transaction
from tests.support.domain import NOW, System, seed_binding
from tests.support.notifications import LOCAL_MAIL, configured, member_set
from tests.support.restore_hold import Ticks, dispatch, hold, lift, preview, run

pytestmark = pytest.mark.django_db(transaction=True)

RESTORED_AT = NOW + timedelta(hours=1)
INTERVAL = DISPATCH_POLL_SECONDS
LIFTED_AT = NOW + timedelta(hours=2)


class Clock:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, at: datetime) -> None:
        self.at = at
        monkeypatch.setattr(timezone, "now", lambda: self.at)
        monkeypatch.setattr(runtime, "datetime", SimpleNamespace(now=lambda _zone: self.at))


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch, settings: object) -> Clock:
    settings.MAILERS = LOCAL_MAIL  # type: ignore[attr-defined]
    return Clock(monkeypatch, NOW)


def operator(username: str = "operator") -> User:
    return User.objects.create(username=username, is_staff=True, is_superuser=True)


def archive(clock: Clock) -> System:
    """A reminder slot and an account mail still open, and a pending invitation."""
    system, schedule = configured()
    zone = ZoneInfo(system.region.timezone)
    due = (NOW + timedelta(minutes=30)).astimezone(zone).strftime("%H:%M")
    ReminderSchedule.objects.filter(pk=schedule.pk).update(times=[due])
    enqueue_due(NOW + timedelta(hours=1))
    enqueue_mail(
        OutboundMailKind.PASSWORD_CHANGED,
        system.member.email,
        language="en",
        expires_at=NOW + timedelta(days=1),
        now=NOW,
    )
    invite_workspace_member(Member(system.member), system.tenant.pk, "invitee@example.com")
    clock.at = RESTORED_AT
    return system


def state() -> tuple[object, ...]:
    return (
        list(NotificationDelivery.objects.order_by("pk").values_list("status", "last_error")),
        list(
            OutboundMail.objects.order_by("pk").values_list("status", "last_error", "sealed_code")
        ),
        list(RestoreHold.objects.order_by("pk").values_list("recovery", "lifted_at")),
        list(
            Region.objects.order_by("pk").values_list("purge_not_before", "purge_warning_sent_at")
        ),
    )


def refused(*arguments: str) -> CommandError:
    with pytest.raises(CommandError) as error:
        run("lift_restore_hold", *arguments)
    assert error.value.returncode == 2
    return error.value


def test_each_refusal_exits_two_and_changes_nothing(clock: Clock) -> None:
    archive(clock)
    operator()
    User.objects.create(username="member-only")
    refused(
        "--username",
        "operator",
        "--recovery",
        str(uuid.uuid4()),
        "--suppress-through",
        RESTORED_AT.isoformat(),
    )
    assert "No restore hold stands" in str(refused("--username", "operator", "--dry-run"))
    recovery = hold()
    clock.at = LIFTED_AT
    before = state()
    cutoff = RESTORED_AT.isoformat()

    refused("--username", "member-only", "--recovery", recovery, "--suppress-through", cutoff)
    refused("--username", "operator", "--recovery", str(uuid.uuid4()), "--suppress-through", cutoff)
    refused("--username", "operator", "--dry-run", "--recovery", recovery)
    refused("--username", "operator", "--recovery", recovery)
    refused("--username", "operator", "--suppress-through", cutoff)
    refused(
        "--username",
        "operator",
        "--recovery",
        recovery,
        "--suppress-through",
        "2026-11-12T13:00:00",
    )
    refused(
        "--username",
        "operator",
        "--recovery",
        recovery,
        "--suppress-through",
        (RESTORED_AT + timedelta(seconds=1)).isoformat(),
    )
    refused("--username", "operator", "--recovery", "not-an-id", "--suppress-through", cutoff)
    refused("--username", "operator", "--dry-run", "--suppress-through", "not-a-time")

    assert state() == before


def test_a_lift_is_bound_to_the_restore_it_previewed(clock: Clock) -> None:
    archive(clock)
    operator()
    first = hold()
    previewed = preview("operator")
    clock.at = RESTORED_AT + timedelta(minutes=5)
    second = hold()
    clock.at = LIFTED_AT
    before = state()

    refused(
        "--username", "operator", "--recovery", first, "--suppress-through", RESTORED_AT.isoformat()
    )

    assert first in previewed
    assert first != second
    assert state() == before
    assert RestoreHold.objects.count() == 1


def test_a_backup_taken_during_a_hold_keeps_the_earliest_boundary(clock: Clock) -> None:
    archive(clock)
    operator()
    hold()
    clock.at = RESTORED_AT + timedelta(hours=1)
    hold()

    standing = RestoreHold.objects.get()
    assert (standing.held_since, standing.restored_at) == (RESTORED_AT, clock.at)
    assert "(inherited from the archive)" in preview("operator")

    clock.at = RESTORED_AT - timedelta(hours=1)
    hold()
    standing = RestoreHold.objects.get()
    assert standing.held_since == standing.restored_at == clock.at


def test_the_preview_names_what_the_lift_ends_and_writes_nothing(clock: Clock) -> None:
    system = archive(clock)
    operator()
    recovery = hold()
    deleted = Region.objects.create(
        tenant=system.tenant, name="Old", latitude=38.5, longitude=27.5, timezone="Europe/Istanbul"
    )
    Region.objects.filter(pk=deleted.pk).update(deleted_at=LIFTED_AT - RETENTION)
    recent = Region.objects.create(
        tenant=system.tenant,
        name="Recent",
        latitude=38.6,
        longitude=27.6,
        timezone="Europe/Istanbul",
    )
    Region.objects.filter(pk=recent.pk).update(deleted_at=RESTORED_AT)
    archived = list(OutboundMail.objects.all())
    enqueue_mail(
        OutboundMailKind.PASSWORD_CHANGED,
        system.member.email,
        language="en",
        expires_at=RESTORED_AT + timedelta(days=1),
        now=RESTORED_AT,
    )
    written = OutboundMail.objects.latest("pk")
    clock.at = LIFTED_AT
    before = state()

    previewed = preview("operator")

    assert state() == before
    assert f"Recovery id: {recovery}" in previewed
    assert f"Proposed cutoff: {RESTORED_AT.isoformat()}" in previewed
    assert list(NotificationDelivery.objects.values_list("status", "last_error")) == [
        ("skipped", "restored")
    ]
    for mail in archived:
        assert f"  {mail.pk} {mail.kind} {mail.created_at.isoformat()}" in previewed
    during = previewed.split("Mail written during the hold")[1]
    assert f"  {written.pk} {written.kind}\n" in during
    assert f"  {deleted.pk} {LIFTED_AT.isoformat()} -> " in previewed
    assert f"  {recent.pk} " not in previewed.split("Trashed plants")[1].split("Mail written")[0]
    assert f"  {system.account.pk} {system.account.provider}" in previewed
    assert "Dispatcher phases that resume: " in previewed


def test_the_preview_names_only_provider_accounts_an_approved_plant_collects_with(
    clock: Clock,
) -> None:
    system = archive(clock)
    operator()
    create_account(system.admin, provider="fixture", external_account_id="unbound")
    unapproved = create_account(system.admin, provider="fixture", external_account_id="pending")
    pending = submit_region(
        Member(system.member), system.tenant.pk, name="Pending", latitude=41, longitude=30
    )
    seed_binding(
        system.admin,
        pending.pk,
        provider_account_id=unapproved.pk,
        site_id="pending",
        capacity_kw=1,
    )
    hold()

    previewed = preview("operator")

    accounts = previewed.split("Provider accounts in use")[1].splitlines()[1:]
    assert accounts == [f"  {system.account.pk} {system.account.provider}"]


@pytest.mark.parametrize(
    "prepared",
    [
        {"forecast_kind": PreparedMessageKind.CURRENT, "forecast_complete": False},
        {"forecast_kind": PreparedMessageKind.UNAVAILABLE},
    ],
    ids=["partial", "unavailable"],
)
def test_a_restored_delivery_with_a_prepared_forecast_raises_no_alarm(
    clock: Clock, prepared: dict[str, object]
) -> None:
    archive(clock)
    operator()
    NotificationDelivery.objects.update(
        status="retry", prepared_at=NOW, prepared_message={"format": "plain"}, **prepared
    )
    recovery = hold()
    clock.at = LIFTED_AT
    lift("operator", recovery, RESTORED_AT)

    report = delivery_health(LIFTED_AT)

    assert NotificationDelivery.objects.get().last_error == "restored"
    assert (report.counts["partial_forecasts"], report.counts["unavailable_forecasts"]) == (0, 0)


def test_a_restore_holds_an_archive_whose_object_name_is_long(clock: Clock) -> None:
    archive(clock)
    name = "postgres/" + "copied/" * 40 + "hourly.dump"

    hold(name)

    assert RestoreHold.objects.get().archive == name


def test_a_failure_inside_the_lift_leaves_the_hold_standing_and_every_row_as_it_was(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive(clock)
    operator()
    recovery = hold()
    clock.at = LIFTED_AT
    before = state()

    def broken(_mark: int, _now: datetime) -> int:
        raise RuntimeError("mail settlement failed")

    monkeypatch.setattr(restore_hold, "settle_archive_mail", broken)
    with pytest.raises(RuntimeError, match="mail settlement failed"):
        lift("operator", recovery, RESTORED_AT)

    assert state() == before
    assert RestoreHold.objects.get().lifted_at is None


def test_of_two_concurrent_lifts_one_lifts_and_one_refuses(clock: Clock) -> None:
    archive(clock)
    operator()
    recovery = hold()
    clock.at = LIFTED_AT

    def second() -> str:
        with pytest.raises(CommandError, match="No restore hold stands") as error:
            lift("operator", recovery, RESTORED_AT)
        return str(error.value)

    behind_open_transaction(lambda: lift("operator", recovery, RESTORED_AT), second)

    assert RestoreHold.objects.get().lifted_at == LIFTED_AT


def test_an_operator_demoted_before_the_lift_takes_its_lock_is_refused(clock: Clock) -> None:
    archive(clock)
    user = operator()
    recovery = hold()
    clock.at = LIFTED_AT
    before = state()

    def demote() -> None:
        User.objects.filter(pk=user.pk).update(is_superuser=False)

    def lifting() -> None:
        with pytest.raises(CommandError, match="active platform administrator"):
            restore_hold.lift(user, uuid.UUID(recovery), RESTORED_AT, LIFTED_AT)

    behind_open_transaction(demote, lifting)

    assert state() == before


def test_an_account_erased_while_the_lift_waits_keeps_its_mail_erased(clock: Clock) -> None:
    system = archive(clock)
    operator()
    viewer = User.objects.create(username="viewer", email="viewer@example.com")
    EmailAddress.objects.create(user=viewer, email=viewer.email, verified=True, primary=True)
    Membership.objects.create(user=viewer, tenant=system.tenant, role=WorkspaceRole.VIEWER)
    enqueue_mail(
        OutboundMailKind.PASSWORD_CHANGED,
        viewer.email,
        language="en",
        expires_at=NOW + timedelta(days=1),
        now=NOW,
    )
    erased = OutboundMail.objects.get(recipient=viewer.email).pk
    recovery = hold()
    clock.at = LIFTED_AT

    behind_open_transaction(
        lambda: erase_account(viewer.pk, execute=True),
        lambda: lift("operator", recovery, RESTORED_AT),
    )

    assert not OutboundMail.objects.filter(pk=erased).exists()
    assert RestoreHold.objects.get().lifted_at == LIFTED_AT


def save_reminders(system: System) -> None:
    configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language="en",
        enabled=True,
        recipients=["default@example.com"],
        times=["23:00"],
        now=LIFTED_AT,
    )


def reminders_saved(system: System) -> bool:
    return ReminderSchedule.objects.filter(region=system.region, times=["23:00"]).exists()


def trash_plant(system: System) -> None:
    trash_region(Member(system.member), system.tenant.pk, system.region.pk)


def plant_trashed(system: System) -> bool:
    return Region.objects.get(pk=system.region.pk).deleted_at == LIFTED_AT


@pytest.mark.parametrize(
    ("writer", "written"),
    [(save_reminders, reminders_saved), (trash_plant, plant_trashed)],
    ids=["schedule save", "trash"],
)
def test_a_writer_racing_the_lift_commits_with_it(
    clock: Clock, writer: Callable[[System], None], written: Callable[[System], bool]
) -> None:
    system = archive(clock)
    operator()
    recovery = hold()
    clock.at = LIFTED_AT

    behind_open_transaction(lambda: writer(system), lambda: lift("operator", recovery, RESTORED_AT))

    assert RestoreHold.objects.get().lifted_at == LIFTED_AT
    assert written(system)
    delivery = NotificationDelivery.objects.get()
    assert (delivery.status, delivery.last_error) == ("skipped", "restored")


def test_a_held_dispatch_fails_on_a_mail_publication_failure_and_its_loop_retries(
    clock: Clock, monkeypatch: pytest.MonkeyPatch, pyracast_logs: pytest.LogCaptureFixture
) -> None:
    archive(clock)
    hold()
    attempts: list[object] = []

    def failing(*arguments: object) -> None:
        attempts.append(arguments)
        raise RuntimeError("broker refused")

    monkeypatch.setattr(dispatcher, "publish_outbound_mail", failing)
    monkeypatch.setattr(dispatcher, "make_broker", StubBroker)
    with pytest.raises(CommandError, match="Mail publication failed"):
        call_command("dispatch")
    assert dispatch(monkeypatch, Ticks(2)) == {}

    assert len(attempts) == 4
    assert pyracast_logs.text.count("mail_publication_failed") == 4


def test_each_constraint_of_the_hold_refuses_a_direct_insert(clock: Clock) -> None:
    system = archive(clock)
    user = operator()
    standing = {
        "archive": "postgres/x.dump",
        "held_since": NOW,
        "restored_at": NOW,
        "archive_last_mail_id": 0,
    }
    lifted = standing | {"lifted_at": NOW, "lifted_by": user, "suppress_through": NOW}
    RestoreHold.objects.create(recovery=uuid.uuid4(), **standing)
    for values in (
        standing,
        standing | {"lifted_at": NOW},
        lifted | {"suppress_through": None},
        lifted | {"suppress_through": NOW + timedelta(seconds=1)},
        lifted | {"held_since": NOW + timedelta(seconds=1)},
        lifted | {"archive": " "},
    ):
        with pytest.raises(IntegrityError), transaction.atomic():
            RestoreHold.objects.create(recovery=uuid.uuid4(), **values)
    RestoreHold.objects.create(recovery=uuid.uuid4(), **lifted)
    with pytest.raises(IntegrityError), transaction.atomic():
        Region.objects.filter(pk=system.region.pk).update(purge_not_before=NOW)


def test_a_dispatcher_that_cannot_read_the_hold_runs_and_publishes_nothing(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive(clock)

    def unreadable() -> None:
        raise RuntimeError("hold table unreadable")

    monkeypatch.setattr(dispatcher, "standing_hold", unreadable)
    waits: list[float | None] = []

    class Counted(Ticks):
        def wait(self, timeout: float | None = None) -> bool:
            waits.append(timeout)
            return super().wait(timeout)

    monkeypatch.setattr(dispatcher, "make_broker", StubBroker)
    with pytest.raises(CommandError, match="restore hold cannot be read"):
        call_command("dispatch")
    assert dispatch(monkeypatch, Counted(3)) == {}

    assert waits == [INTERVAL] * 4
    assert not DispatcherStatus.objects.exists()
    assert list(NotificationDelivery.objects.values_list("status", flat=True)) == ["pending"]
