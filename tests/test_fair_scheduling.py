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
from tests.support.plant_operations import make_plant, make_provider_plant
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


def test_urgent_security_and_operational_mail_preempt_forecast_backlog_within_single_exchange(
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
    runtime.dispatch_notifications(actor, OUTBOUND_MAIL.make_actor(broker), SLOT)
    names = [Message.decode(raw).actor_name for raw in broker.queues[actor.queue_name].queue]
    assert names[50:53] == [OUTBOUND_MAIL.actor, OUTBOUND_MAIL.actor, REMINDER.actor]
    for index, address in enumerate(["login@example.com", "guest@example.com"], 1):
        runtime.deliver_notification(delivery.pk)
        assert len(mail.outbox) == index
        assert mail.outbox[-1].to == [address]
        delivery.refresh_from_db()
        assert (delivery.status, delivery.attempts) == ("pending", 0)
    runtime.deliver_notification(delivery.pk)
    assert len(mail.outbox) == 3
    broker.close()


def test_held_ordinary_collection_does_not_publish_an_unclaimable_internal_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.accounts.models import Tenant
    from pyracast.forecasts.jobs.ready import pending_job_ids
    from pyracast.forecasts.models import CollectionJob
    from pyracast.method_forecasts.scheduler import awaiting_method_issue
    from tests.support.method_issues import enroll
    from tests.support.morning import REFERENCE

    ordinary, plant = make_provider_plant(monkeypatch, label="ordinary")
    internal, _ = make_provider_plant(monkeypatch, label="internal")
    Tenant.objects.filter(pk=internal.tenant.pk).update(is_internal=True)
    enroll(ordinary, plant, monkeypatch)
    pending_slot(plant, REFERENCE)
    CollectionJob.objects.update(status="succeeded")
    jobs = [
        CollectionJob.objects.create(
            binding=system.binding,
            scheduled_for=REFERENCE,
            available_at=REFERENCE,
            target_date=REFERENCE.date() + timedelta(days=1),
        )
        for system in (ordinary, internal)
    ]
    held = awaiting_method_issue(REFERENCE)
    assert pending_job_ids(REFERENCE) == [jobs[0].pk]
    assert pending_job_ids(REFERENCE, held_back=held) == []
    CollectionJob.objects.filter(pk=jobs[0].pk).update(status="succeeded")
    assert pending_job_ids(REFERENCE, held_back=held) == [jobs[1].pk]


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
