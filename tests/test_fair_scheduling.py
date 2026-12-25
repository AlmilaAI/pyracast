from collections.abc import Callable
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db.models import QuerySet
from django.test import Client
from django.utils import timezone
from dramatiq import Message
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member
from pyracast.accounts.invitations import invite_workspace_member
from pyracast.accounts.mail_intents import enqueue_mail
from pyracast.accounts.models import Membership, OutboundMail, OutboundMailKind
from pyracast.hosted_weather.models import WeatherFeed
from pyracast.metering import official_schedules
from pyracast.metering.market_admission import finish_permit, reserve
from pyracast.metering.market_priority import PLAN
from pyracast.metering.models import OfficialScheduleJob
from pyracast.metering.official_schedule_runtime import claim_official_schedule
from pyracast.method_forecasts import weather_history_reconcile as reconcile
from pyracast.method_forecasts.scheduler import pending_method_job_ids
from pyracast.notifications import runtime
from pyracast.orchestration.kinds import (
    METHOD_ISSUE,
    OFFICIAL_SCHEDULE,
    OUTBOUND_MAIL,
    PRODUCTION_IMPORT,
    REMINDER,
)
from pyracast.plants.layout import served_plant_ids
from pyracast.plants.models import Plant, ProductionImportJob
from pyracast.plants.production_import_runtime import claim_import
from tests.support.concurrency import behind_open_transaction
from tests.support.domain import NOW
from tests.support.method_issues import pending_slot
from tests.support.notifications import SLOT, ready
from tests.support.official_schedule_jobs import (
    MOVED_UNIT,
    TODAY,
    UNIT,
    JobProvider,
    manual_mapping,
)
from tests.support.plant_operations import make_plant
from tests.support.trash_operations import sibling_plant
from tests.support.weather_loads import WeatherScenario
from tests.support.weather_loads import weather as weather

pytestmark = pytest.mark.django_db(transaction=True)


def test_morning_window_rotates_by_workspace_then_plant_under_equal_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    a, plant = make_plant(monkeypatch, label="large")
    many = [plant, *(sibling_plant(a) for _ in range(49))]
    _, other = make_plant(monkeypatch, label="small")
    jobs = [pending_slot(p) for p in reversed(many)]
    peer = pending_slot(other)
    assert pending_method_job_ids(peer.slot_at)[:3] == [jobs[-1].pk, peer.pk, jobs[-2].pk]


def test_imminent_market_deadline_preempts_rotation_and_equal_tiers_rotate_with_morning_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    a, plant = make_plant(monkeypatch, label="a")
    b, other = make_plant(monkeypatch, label="b")
    provider = JobProvider()
    provider.known_units = (UNIT, MOVED_UNIT)
    monkeypatch.setattr(official_schedules, "get_epias_client", lambda: provider)
    first_map = manual_mapping(a, plant)
    peer_map = manual_mapping(b, other, MOVED_UNIT)
    first, sibling, peer = [
        OfficialScheduleJob.objects.create(
            mapping=mapping,
            target_date=TODAY - timedelta(days=offset),
            available_at=NOW,
            retry_until=NOW + timedelta(minutes=20),
        )
        for mapping, offset in [(first_map, 0), (first_map, 1), (peer_map, 0)]
    ]
    OfficialScheduleJob.objects.filter(pk=first.pk).update(retry_until=NOW + timedelta(minutes=10))
    assert reserve(NOW) == (PLAN, first.pk)
    lease = claim_official_schedule(first.pk, NOW)
    assert lease
    assert finish_permit(lease.token, NOW)
    assert reserve(NOW) == (PLAN, peer.pk)
    assert sibling.pk < peer.pk
    broker = StubBroker()
    assert [
        kind.make_actor(broker).priority
        for kind in (METHOD_ISSUE, OFFICIAL_SCHEDULE, PRODUCTION_IMPORT)
    ] == [10, 10, 80]


def test_background_and_reconcile_discovery_bound_queries_and_skip_locked_weather_feed(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    weather.plant()
    weather.plant("Other", longitude=37)
    weather.reconcile()
    first, second = WeatherFeed.objects.order_by("pk")
    _, messages = behind_open_transaction(
        lambda: WeatherFeed.objects.select_for_update().get(pk=first.pk),
        weather.publish,
        expect_waiter="returns",
    )
    assert [m.args[0] for m in messages] == [second.pk]
    WeatherFeed.objects.filter(pk=second.pk).update(dispatched_at=None)
    assert [m.args[0] for m in weather.publish()] == [first.pk]
    WeatherFeed.objects.filter(pk=first.pk).update(dispatched_at=None)
    monkeypatch.setattr(reconcile, "BATCH", 1)
    plants = [weather.plant(str(i), longitude=38 + i, mounting="fixed") for i in range(3)]
    seen: list[int] = []

    def served(batch: QuerySet[Plant]) -> list[int]:
        assert len(batch) <= 1
        seen.extend(p.pk for p in batch)
        return served_plant_ids(batch)

    monkeypatch.setattr(reconcile, "served_plant_ids", served)
    for _ in plants:
        reconcile.reconcile_weather_feeds(weather.clock.now)
    assert seen == [p.pk for p in plants]


def test_one_cycle_reads_the_progress_of_five_filling_feeds_and_the_next_goes_on(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    for number in range(7):
        weather.plant(str(number), longitude=30 + number)
    weather.reconcile()
    feeds = list(WeatherFeed.objects.order_by("pk").values_list("pk", flat=True))
    assert len(feeds) == 7
    seen: list[int] = []
    monkeypatch.setattr(reconcile, "_progress", lambda pk, _now: seen.append(pk))

    reconcile.reconcile_weather_feeds(weather.clock.now)
    first = seen.copy()
    reconcile.reconcile_weather_feeds(weather.clock.now)

    assert len(first) == 5
    assert set(seen[:7]) == set(feeds)


def test_shared_point_subscribers_and_publication_leave_turns_unchanged(
    weather: WeatherScenario,
) -> None:
    weather.plant()
    weather.plant("Peer")
    weather.plant("Second point", longitude=37)
    weather.reconcile()
    first, second = WeatherFeed.objects.order_by("pk")
    assert [m.args[0] for m in weather.publish()] == [first.pk]
    assert weather.publish() == []
    assert not WeatherFeed.objects.filter(last_served_at__isnull=False).exists()
    weather.deliver(first.pk)
    assert [m.args[0] for m in weather.publish()] == [second.pk]


def test_duplicate_broker_publication_does_not_earn_extra_turns_or_skew_counters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.accounts.models import ServiceCursor

    system, plant = make_plant(monkeypatch)
    job = pending_slot(plant)
    assert pending_method_job_ids(job.slot_at) == pending_method_job_ids(job.slot_at) == [job.pk]
    assert not ServiceCursor.objects.exists()
    client = Client()
    client.force_login(system.member)
    path = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/"
    path += f"{plant.pk}/production/imports/"
    assert (
        client.post(
            path,
            {
                "file": SimpleUploadedFile(
                    "meter.csv", b"Start,End,MW\n2026-10-01 12:00,2026-10-01 13:00,20\n"
                )
            },
        ).status_code
        == 201
    )
    upload = ProductionImportJob.objects.get()
    assert claim_import(upload.pk, lambda *_: True)
    assert claim_import(upload.pk, lambda *_: True) is None
    plant.refresh_from_db()
    assert plant.last_background_served_at == NOW
    assert ServiceCursor.objects.get(workspace_id=0).ordinary_claims == 1
    assert ServiceCursor.objects.get(workspace_id=system.tenant.pk).last_item_id == plant.pk


def test_waiting_account_codes_precede_forecasts_and_invitations_follow_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delivery = ready()
    monkeypatch.setattr(runtime, "datetime", SimpleNamespace(now=lambda _: SLOT))
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    broker = StubBroker()
    actor = REMINDER.make_actor(broker)
    for _ in range(50):
        actor.send(delivery.pk)
    member = Membership.objects.get(role="admin")
    invite_workspace_member(Member(member.user), member.tenant_id, "guest@example.com")
    enqueue_mail(
        OutboundMailKind.LOGIN_CODE,
        "login@example.com",
        language="en",
        code="123456",
        now=SLOT,
        expires_at=SLOT + timedelta(minutes=5),
    )
    mail_actor = OUTBOUND_MAIL.make_actor(broker)
    runtime.dispatch_notifications(actor, mail_actor, SLOT)
    names = [Message.decode(raw).actor_name for raw in broker.queues[actor.queue_name].queue]
    assert names[50:] == [REMINDER.actor, OUTBOUND_MAIL.actor]
    runtime.deliver_notification(delivery.pk)
    assert [message.to for message in mail.outbox] == [["login@example.com"]]
    delivery.refresh_from_db()
    assert (delivery.status, delivery.attempts) == ("pending", 0)
    runtime.deliver_notification(delivery.pk)
    assert len(mail.outbox) == 2
    delivery.refresh_from_db()
    assert delivery.status == "sent"
    assert runtime.publish_outbound_mail(mail_actor) == 1
    invitation_mail = OutboundMail.objects.get(kind=OutboundMailKind.WORKSPACE_INVITATION)
    runtime.deliver_outbound_mail(invitation_mail.pk)
    assert mail.outbox[-1].to == ["guest@example.com"]
    broker.close()


def test_a_reminder_batch_rotates_plants_before_repeating_one() -> None:
    from pyracast.notifications.jobs import pending_notification_ids
    from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
    from tests.support.notifications import configured
    from tests.support.trash_operations import sibling

    system, first = configured()
    region = sibling(system)
    second = ReminderSchedule.objects.create(region=region, enabled=True, effective_from=NOW)

    def queued(schedule: ReminderSchedule, day: int) -> int:
        at = SLOT + timedelta(days=day)
        return NotificationDelivery.objects.create(
            schedule=schedule,
            scheduled_for=at,
            available_at=at,
            preparation_deadline=at + timedelta(minutes=10),
            region_revision=schedule.region.revision,
        ).pk

    a, b, c = queued(first, 0), queued(first, 1), queued(second, 1)
    assert pending_notification_ids(SLOT + timedelta(days=1)) == [a, c, b]


def test_a_busy_urgent_intent_leaves_the_exchange_for_the_reminder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.support.concurrency import row_locked_elsewhere

    delivery = ready()
    monkeypatch.setattr(runtime, "datetime", SimpleNamespace(now=lambda _: SLOT))
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    enqueue_mail(
        OutboundMailKind.LOGIN_CODE,
        "login@example.com",
        language="en",
        code="123456",
        now=SLOT,
        expires_at=SLOT + timedelta(minutes=5),
    )
    urgent = OutboundMail.objects.get()
    with row_locked_elsewhere(OutboundMail, urgent.pk):
        runtime.deliver_notification(delivery.pk)
    delivery.refresh_from_db()
    urgent.refresh_from_db()
    assert (delivery.status, urgent.attempts) == ("sent", 0)
    assert [message.recipients() for message in mail.outbox] == [["default@example.com"]]


def test_an_expired_daily_plan_advances_only_the_history_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.accounts.models import ServiceCursor

    system, plant = make_plant(monkeypatch)
    monkeypatch.setattr(official_schedules, "get_epias_client", JobProvider)
    job = OfficialScheduleJob.objects.create(
        mapping=manual_mapping(system, plant), target_date=TODAY, available_at=NOW, retry_until=NOW
    )
    assert reserve(NOW) == (PLAN, job.pk)
    assert claim_official_schedule(job.pk, NOW)
    root = ServiceCursor.objects.get(workspace_id=0)
    assert (root.scope, root.ordinary_claims) == ("market:t4:ordinary", 1)


def test_an_uncertain_urgent_exchange_never_starts_a_second_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.core.mail import EmailMultiAlternatives

    from pyracast.mail.errors import DeliveryUncertainError
    from pyracast.notifications import outbox

    delivery = ready()
    monkeypatch.setattr(runtime, "datetime", SimpleNamespace(now=lambda _: SLOT))
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    enqueue_mail(
        OutboundMailKind.LOGIN_CODE,
        "login@example.com",
        language="en",
        code="123456",
        now=SLOT,
        expires_at=SLOT + timedelta(minutes=5),
    )

    def interrupted(message: EmailMultiAlternatives, *, before_send: Callable[[], bool]) -> None:
        assert before_send()
        assert message.to == ["login@example.com"]
        raise DeliveryUncertainError

    monkeypatch.setattr(outbox, "send", interrupted)
    runtime.deliver_notification(delivery.pk)
    delivery.refresh_from_db()
    assert OutboundMail.objects.get().status == "uncertain"
    assert (delivery.status, delivery.attempts) == ("pending", 0)
    assert not mail.outbox


def test_a_due_forecast_leaves_before_queued_signup_codes_and_invitations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.background.deadlines import PUBLISH_BATCH, QUEUE_DEPTH_LIMIT

    delivery = ready()
    monkeypatch.setattr(runtime, "datetime", SimpleNamespace(now=lambda _: SLOT))
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    assert REMINDER.priority < OUTBOUND_MAIL.priority
    member = Membership.objects.get(role="admin")
    invite_workspace_member(Member(member.user), member.tenant_id, "guest@example.com")
    for index in range(10):
        enqueue_mail(
            OutboundMailKind.EMAIL_CONFIRMATION_SIGNUP,
            f"person-{index}@example.com",
            language="en",
            code="ABCD-1234",
            now=SLOT,
            expires_at=SLOT + timedelta(minutes=10),
        )
    OutboundMail.objects.update(available_at=SLOT, expires_at=SLOT + timedelta(days=1))

    # A queued invitation or sign-up code yields when a customer forecast is due.
    invitation_mail = OutboundMail.objects.get(kind=OutboundMailKind.WORKSPACE_INVITATION)
    signup_mail = OutboundMail.objects.filter(
        kind=OutboundMailKind.EMAIL_CONFIRMATION_SIGNUP
    ).first()
    assert signup_mail is not None
    runtime.deliver_outbound_mail(invitation_mail.pk)
    runtime.deliver_outbound_mail(signup_mail.pk)
    assert not mail.outbox

    # The due forecast leaves on the very first turn, ahead of every sign-up code and invitation.
    runtime.deliver_notification(delivery.pk)
    delivery.refresh_from_db()
    assert delivery.status == "sent"
    assert [message.recipients() for message in mail.outbox] == [["default@example.com"]]

    # A waiting account-holder code preempts a deferred outbound mail turn too.
    enqueue_mail(
        OutboundMailKind.LOGIN_CODE,
        "holder@example.com",
        language="en",
        code="123456",
        now=SLOT,
        expires_at=SLOT + timedelta(minutes=5),
    )
    runtime.deliver_outbound_mail(signup_mail.pk)
    assert mail.outbox[-1].to == ["holder@example.com"]
    signup_mail.refresh_from_db()
    assert signup_mail.status == "pending"

    # Once no forecast or waiting account code is due, sign-up codes and invitations leave normally.
    runtime.deliver_outbound_mail(signup_mail.pk)
    runtime.deliver_outbound_mail(invitation_mail.pk)
    assert len(mail.outbox) == 4

    # Repeated publications of non-urgent mail stop below the queue ceiling so forecasts keep room.
    broker = StubBroker()
    try:
        reminder_actor = REMINDER.make_actor(broker)
        mail_actor = OUTBOUND_MAIL.make_actor(broker)
        for index in range(PUBLISH_BATCH + 20):
            enqueue_mail(
                OutboundMailKind.EMAIL_CONFIRMATION_SIGNUP,
                f"batch-{index}@example.com",
                language="en",
                code="ABCD-1234",
                now=SLOT,
                expires_at=SLOT + timedelta(hours=1),
            )
        for step in range(15):
            runtime.publish_outbound_mail(mail_actor)
            OutboundMail.objects.update(published_at=None)
            assert broker.queues[reminder_actor.queue_name].qsize() < QUEUE_DEPTH_LIMIT, step
        # With a new forecast due, the dispatcher still publishes it and holds back deferred mail.
        from pyracast.notifications.models import NotificationDelivery

        second = NotificationDelivery.objects.create(
            schedule=delivery.schedule,
            scheduled_for=SLOT + timedelta(days=1),
            available_at=SLOT,
            preparation_deadline=SLOT + timedelta(minutes=10),
            region_revision=delivery.region_revision,
        )
        published = runtime.dispatch_notifications(reminder_actor, mail_actor, SLOT)
        assert published == 1
        tail = Message.decode(broker.queues[reminder_actor.queue_name].queue[-1])
        assert (tail.actor_name, tail.args) == (REMINDER.actor, (second.pk,))
    finally:
        broker.close()


def test_at_most_one_waiting_account_code_goes_before_a_due_forecast_or_other_mail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delivery = ready()
    monkeypatch.setattr(runtime, "datetime", SimpleNamespace(now=lambda _: SLOT))
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    for index in range(3):
        enqueue_mail(
            OutboundMailKind.LOGIN_CODE,
            f"code-{index}@example.com",
            language="en",
            code="123456",
            now=SLOT,
            expires_at=SLOT + timedelta(minutes=5),
        )
    # Turn 1: one waiting account code may go ahead of the due forecast.
    runtime.deliver_notification(delivery.pk)
    assert [message.to for message in mail.outbox] == [["code-0@example.com"]]
    delivery.refresh_from_db()
    assert delivery.status == "pending"

    # A second code cannot go ahead of the due forecast on either actor turn.
    second_code = OutboundMail.objects.get(recipient="code-1@example.com")
    runtime.deliver_outbound_mail(second_code.pk)
    assert len(mail.outbox) == 1

    # Turn 2: the due forecast goes next, even while more codes are waiting.
    runtime.deliver_notification(delivery.pk)
    delivery.refresh_from_db()
    assert delivery.status == "sent"
    assert len(mail.outbox) == 2

    # Without a due forecast, waiting other mail is never put back twice in a row by codes.
    mail.outbox.clear()
    enqueue_mail(
        OutboundMailKind.EMAIL_CONFIRMATION_SIGNUP,
        "signup@example.com",
        language="en",
        code="ABCD-1234",
        now=SLOT,
        expires_at=SLOT + timedelta(minutes=10),
    )
    signup_mail = OutboundMail.objects.get(recipient="signup@example.com")
    runtime.deliver_outbound_mail(signup_mail.pk)
    assert [message.to for message in mail.outbox] == [["code-1@example.com"]]
    signup_mail.refresh_from_db()
    assert signup_mail.status == "pending"

    # On the next turn, publish_due_mail places waiting other mail ahead of codes.
    from pyracast.notifications.outbox import claim_and_send_one_other_mail, publish_due_mail

    third_code = OutboundMail.objects.get(recipient="code-2@example.com")
    published: list[int] = []
    assert publish_due_mail(published.append, SLOT, limit=1) == 1
    assert published == [signup_mail.pk]
    OutboundMail.objects.update(published_at=None)
    published.clear()
    assert publish_due_mail(published.append, SLOT, limit=5) == 2
    assert published == [signup_mail.pk, third_code.pk]

    # On the next turn, even with code-2 waiting, signup leaves before code-2.
    runtime.deliver_outbound_mail(third_code.pk)
    assert [message.to for message in mail.outbox] == [
        ["code-1@example.com"],
        ["signup@example.com"],
    ]
    assert not claim_and_send_one_other_mail(SLOT)
    # Next turn sends the remaining code; publish_due_mail respects limit=1 on waiting codes.
    OutboundMail.objects.update(published_at=None)
    published.clear()
    assert publish_due_mail(published.append, SLOT, limit=1) == 1
    assert published == [third_code.pk]
    runtime.deliver_outbound_mail(third_code.pk)
    assert [message.to for message in mail.outbox] == [
        ["code-1@example.com"],
        ["signup@example.com"],
        ["code-2@example.com"],
    ]
    # Once customer mail is empty, internal notices are published.
    from pyracast.accounts.models import Tenant

    member = Membership.objects.get(role="admin")
    internal_invite = invite_workspace_member(
        Member(member.user), member.tenant_id, "internal-guest@example.com"
    )
    internal_mail = OutboundMail.objects.get(invitation=internal_invite)
    Tenant.objects.filter(pk=member.tenant_id).update(is_internal=True)
    OutboundMail.objects.filter(pk=internal_mail.pk).update(available_at=SLOT, published_at=None)
    published.clear()
    assert publish_due_mail(published.append, SLOT) == 1
    assert published == [internal_mail.pk]


def test_a_code_that_expires_during_the_restore_check_is_never_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC
    from datetime import datetime as real_datetime
    from threading import Event, Thread

    from django.db import close_old_connections, connection, connections

    now = real_datetime.now(UTC)
    enqueue_mail(
        OutboundMailKind.LOGIN_CODE,
        "expiring@example.com",
        language="en",
        code="123456",
        now=now - timedelta(seconds=1),
        expires_at=now + timedelta(milliseconds=300),
    )
    code_mail = OutboundMail.objects.get(recipient="expiring@example.com")
    locked, release = Event(), Event()

    def hold_restore_table() -> None:
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("BEGIN")
                cursor.execute("LOCK TABLE orchestration_restorehold IN ACCESS EXCLUSIVE MODE")
                locked.set()
                release.wait(timeout=5)
                cursor.execute("ROLLBACK")
        finally:
            connections.close_all()

    holder = Thread(target=hold_restore_table)
    holder.start()
    assert locked.wait(timeout=5)

    def release_after_expiry() -> None:
        import time

        time.sleep(0.5)
        release.set()

    releaser = Thread(target=release_after_expiry)
    releaser.start()
    try:
        runtime.deliver_outbound_mail(code_mail.pk)
    finally:
        release.set()
        holder.join(timeout=5)
        releaser.join(timeout=5)

    code_mail.refresh_from_db()
    assert (code_mail.status, code_mail.last_error) == ("skipped", "expired")
    assert not mail.outbox
