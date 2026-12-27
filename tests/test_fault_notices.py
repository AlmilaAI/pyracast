"""What the operator would have been mailed, through the command the host watchdog runs."""

import contextlib
import json
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.core.management import CommandError, call_command

from pyracast.background.broker import QueueState
from pyracast.epias import kgup_day_bounds
from pyracast.hosted_weather.models import WeatherFeed
from pyracast.metering.market_price_models import MarketPrice, MarketPriceFeed, PriceSeries
from pyracast.metering.models import EpiasCollectionJob, MarketAccount
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.orchestration.delivery_health import (
    CHECKS,
    BrokerState,
    HealthReport,
    delivery_health,
)
from pyracast.orchestration.fault_observation import MACHINERY as OBSERVED_MACHINERY
from pyracast.orchestration.models import HealthFault
from pyracast.orchestration.standing_faults import Notice, standing_since
from pyracast.plants.models import Plant
from pyracast.platform_admin.health import MACHINERY, PRESENTATION, notice_texts
from tests.support.api import verified_admin
from tests.support.command_output import process_streams
from tests.support.customer_ranks import mail_to
from tests.support.delivery_health import answering_broker, dispatched
from tests.support.domain import make_system
from tests.support.meter_periods import job_for
from tests.support.metering import connected, unconnected
from tests.support.restore_hold import hold
from tests.support.weather_loads import weather_feed

pytestmark = pytest.mark.django_db(transaction=True)

FIVE = timedelta(minutes=5)

# When it was sent, whether the fault began or is over, and its text.
type Mail = tuple[datetime, str, str]


class Watchdog:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch = monkeypatch
        self.mails: list[Mail] = []
        self.seen: set[str] = set()
        answering_broker(monkeypatch)

    def run(self, now: datetime, *, dispatcher: bool = True) -> None:
        if dispatcher:
            dispatched(now)
        self.monkeypatch.setattr("django.utils.timezone.now", lambda: now)
        with process_streams() as (output, _), contextlib.suppress(CommandError):
            call_command("check_delivery_health", "--record")
        for notice in json.loads(output.getvalue())["notices"]:
            what = "over" if notice["ended"] else "began"
            self.mails.append((now, what, notice["faults"]))
            call_command("fault_notice_sent", notice["number"], ended=notice["ended"])
        self.seen |= standing_since().keys()

    def mailed(self, key: str) -> bool:
        return any(words(key) in text for _, _, text in self.mails)


def words(key: str, plants: int = 0) -> str:
    return notice_texts(Notice(1, False, {key: plants}))[0]


@pytest.fixture
def watchdog(monkeypatch: pytest.MonkeyPatch) -> Watchdog:
    return Watchdog(monkeypatch)


def runs(first: datetime, last: datetime, every: timedelta = FIVE) -> Iterator[datetime]:
    while first <= last:
        yield first
        first += every


def test_22_december_prices_missing_for_hours_stood_on_the_page_alone(
    watchdog: Watchdog, monkeypatch: pytest.MonkeyPatch
) -> None:
    connected(monkeypatch)
    began, over = (
        datetime(2026, 12, 22, hour, minute, tzinfo=UTC) for hour, minute in ((6, 30), (10, 4))
    )
    feed = MarketPriceFeed.objects.create(
        series=PriceSeries.values[0], available_at=began, created_at=began - timedelta(days=9)
    )
    for now in runs(began, over):
        watchdog.run(now)
    assert "missing_market_prices" in watchdog.seen
    MarketPrice.objects.create(
        series=feed.series,
        starts_at=kgup_day_bounds(date(2026, 12, 22))[0],
        publication=1,
        price=Decimal(2500),
        first_seen_at=over,
    )
    for now in runs(over + FIVE, over + timedelta(minutes=30)):
        watchdog.run(now)

    assert not watchdog.mailed("missing_market_prices")
    assert "missing_market_prices" not in standing_since()


def test_22_december_weather_refused_overnight_was_two_mails(
    watchdog: Watchdog, monkeypatch: pytest.MonkeyPatch
) -> None:
    began = datetime(2026, 12, 22, 21, 48, tzinfo=UTC)
    over = datetime(2026, 12, 23, 15, 26, tzinfo=UTC)
    _, plant = unconnected(monkeypatch)
    feed = weather_feed(plant, "stopped")
    for now in runs(began, over, timedelta(minutes=10)):
        watchdog.run(now)
    WeatherFeed.objects.filter(pk=feed.pk).delete()
    for now in runs(over + FIVE, over + timedelta(minutes=60)):
        watchdog.run(now)

    assert watchdog.mails == [
        (began + timedelta(minutes=20), "began", words("weather_history_stopped")),
        (over + timedelta(minutes=25), "over", words("weather_history_stopped")),
    ]


def test_24_december_a_mail_twelve_minutes_late_was_no_mail_to_the_operator(
    watchdog: Watchdog,
) -> None:
    due = datetime(2026, 12, 24, 6, 30, tzinfo=UTC)
    system = make_system(approved=True)
    schedule = ReminderSchedule.objects.create(region=system.region, effective_from=due)
    delivery = NotificationDelivery.objects.create(
        schedule=schedule,
        region_revision=system.region.revision,
        scheduled_for=due,
        preparation_deadline=due + timedelta(hours=1),
        available_at=due,
        status="retry",
        attempts=1,
    )
    for now in runs(due, due + timedelta(minutes=10)):
        # Each attempt puts the next one off.
        NotificationDelivery.objects.update(available_at=now + timedelta(minutes=2))
        watchdog.run(now)
    assert "overdue_notifications" in watchdog.seen
    left = due + timedelta(minutes=12)
    NotificationDelivery.objects.filter(pk=delivery.pk).update(
        status="sent", sent_at=left, transmit_started_at=left
    )
    for now in runs(due + timedelta(minutes=15), due + timedelta(minutes=60)):
        watchdog.run(now)

    assert watchdog.mails == []


def test_a_mail_that_never_leaves_is_told_after_twenty_minutes_and_again_when_given_up(
    watchdog: Watchdog,
) -> None:
    due = datetime(2026, 12, 24, 6, 30, tzinfo=UTC)
    system = make_system(approved=True)
    schedule = ReminderSchedule.objects.create(region=system.region, effective_from=due)
    delivery = NotificationDelivery.objects.create(
        schedule=schedule,
        region_revision=system.region.revision,
        scheduled_for=due,
        preparation_deadline=due + timedelta(hours=1),
        available_at=due,
        status="retry",
        attempts=1,
    )
    for now in runs(due, due + timedelta(minutes=60)):
        NotificationDelivery.objects.update(available_at=now + timedelta(minutes=2))
        watchdog.run(now)
    NotificationDelivery.objects.filter(pk=delivery.pk).update(
        status="skipped", last_error="delivery_deadline_exceeded"
    )
    for now in runs(due + timedelta(minutes=65), due + timedelta(minutes=120)):
        watchdog.run(now)

    assert watchdog.mails == [
        (due + timedelta(minutes=30), "began", words("overdue_notifications", 1)),
        (
            due + timedelta(minutes=65),
            "began",
            words("missed_notifications", 1),
        ),
        (
            due + timedelta(minutes=85),
            "over",
            words("overdue_notifications", 1),
        ),
    ]


def test_27_december_readings_late_in_one_report_were_no_mail(
    watchdog: Watchdog, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = datetime(2026, 12, 27, 1, 13, tzinfo=UTC)
    _, plant, linked = connected(monkeypatch)
    EpiasCollectionJob.objects.all().delete()
    configuration = plant.current_configuration
    assert configuration is not None
    job = job_for(
        linked,
        configuration,
        "realtime_generation",
        date(2026, 12, 26),
        seen - timedelta(minutes=6),
    )
    watchdog.run(seen)
    assert "overdue_metering" in watchdog.seen
    EpiasCollectionJob.objects.filter(pk=job.pk).update(status="succeeded", attempt_ended_at=seen)
    for now in runs(seen + FIVE, seen + timedelta(minutes=60)):
        watchdog.run(now)

    assert not watchdog.mailed("overdue_metering")
    assert "overdue_metering" not in standing_since()


def test_a_stopped_dispatcher_is_told_and_its_end_too(watchdog: Watchdog) -> None:
    start = datetime(2026, 12, 24, 6, tzinfo=UTC)
    watchdog.run(start)
    for now in runs(start + FIVE, start + timedelta(minutes=40)):
        watchdog.run(now, dispatcher=False)
    for now in runs(start + timedelta(minutes=45), start + timedelta(minutes=80)):
        watchdog.run(now)

    assert watchdog.mails == [
        (start + timedelta(minutes=30), "began", words("dispatch")),
        (start + timedelta(minutes=65), "over", words("dispatch")),
    ]


class _NobodyConsumes:
    def queue_declare(self, queue: str, passive: bool = False) -> SimpleNamespace:
        return SimpleNamespace(method=SimpleNamespace(message_count=1, consumer_count=0))


class BusyBroker:
    channel = _NobodyConsumes()

    def close(self) -> None:
        pass


def test_queues_nobody_could_look_at_are_not_over(
    watchdog: Watchdog, monkeypatch: pytest.MonkeyPatch
) -> None:
    start = datetime(2026, 12, 24, 6, tzinfo=UTC)

    def unreachable() -> None:
        raise ImproperlyConfigured

    monkeypatch.setattr("pyracast.background.broker.make_broker", BusyBroker)
    watchdog.run(start)
    monkeypatch.setattr("pyracast.background.broker.make_broker", unreachable)
    watchdog.run(start + FIVE)
    assert standing_since()["unconsumed_queues"] == start

    answering_broker(monkeypatch)
    watchdog.run(start + 2 * FIVE)
    assert "unconsumed_queues" not in standing_since()


def test_a_mail_not_planned_before_a_restore_hold_is_not_over_under_it(
    watchdog: Watchdog,
) -> None:
    start = datetime(2026, 12, 24, 6, tzinfo=UTC)
    system = make_system(approved=True)
    HealthFault.objects.create(key="regular_mail_not_planned", region=system.region, began_at=start)
    hold()

    watchdog.run(start + FIVE)

    assert {"regular_mail_not_planned", "restore_hold"} <= standing_since().keys()


def test_each_step_a_plant_waits_for_is_a_fault_of_its_own(watchdog: Watchdog) -> None:
    system = make_system()
    Plant.objects.create(region=system.region, name="New solar park")

    watchdog.run(datetime(2026, 12, 24, 6, tzinfo=UTC))

    steps = HealthFault.objects.filter(key="steps_waiting_for_platform_admin")
    assert [(row.region, bool(row.detail)) for row in steps] == [(system.region, True)]


@pytest.mark.parametrize(
    ("paused_for", "last_call", "refused"),
    [
        (timedelta(hours=1), ("sign_in", "503"), True),
        (-FIVE, ("sign_in", "503"), True),
        # An answered call empties the status, and an account without work has not failed.
        (-FIVE, ("", ""), False),
        (-2 * FIVE, ("sign_in", "503"), False),
    ],
)
def test_the_market_refuses_us_until_it_answers_again(
    watchdog: Watchdog,
    monkeypatch: pytest.MonkeyPatch,
    paused_for: timedelta,
    last_call: tuple[str, str],
    refused: bool,
) -> None:
    now = datetime(2026, 12, 24, 6, tzinfo=UTC)
    connected(monkeypatch)
    call, status = last_call
    MarketAccount.objects.update_or_create(
        pk=1,
        defaults={
            "provider_pause_until": now + paused_for,
            "last_call": call,
            "last_call_status": status,
        },
    )

    watchdog.run(now)

    assert ("market_refused" in watchdog.seen) is refused


def test_the_overview_says_since_when_a_fault_has_stood(
    watchdog: Watchdog, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 12, 24, 6, tzinfo=UTC)
    HealthFault.objects.create(key="dispatch", began_at=now)
    answering_broker(monkeypatch)

    page = verified_admin()[0].get("/admin/").content.decode()

    assert "Since 24 Dec 2026, 09:00" in page


def test_every_fault_the_report_can_tell_has_its_words() -> None:
    assert MACHINERY.keys() == OBSERVED_MACHINERY.keys()
    for key in (*PRESENTATION, *MACHINERY):
        faults, advice = notice_texts(Notice(1, False, {key: 2}))
        assert faults.endswith(" (2 santral)")
        assert 0 < len(faults) <= 200
        assert 0 < len(advice) <= 1000


def test_a_mail_of_every_fault_at_once_keeps_to_the_clouds_limits() -> None:
    faults, advice = notice_texts(Notice(1, False, dict.fromkeys((*PRESENTATION, *MACHINERY), 3)))

    assert len(faults) == 200
    assert len(advice) == 1000


def test_an_unread_answer_of_a_customers_plant_is_told_at_both_ends(
    watchdog: Watchdog, monkeypatch: pytest.MonkeyPatch
) -> None:
    start = datetime(2026, 11, 9, 6, tzinfo=UTC)
    _, plant, linked = connected(monkeypatch)
    mail_to(plant)
    EpiasCollectionJob.objects.all().delete()
    day = start.date() - timedelta(days=1)
    assert plant.current_configuration
    job = job_for(linked, plant.current_configuration, "realtime_generation", day, start)
    EpiasCollectionJob.objects.filter(pk=job.pk).update(
        status="failed", last_error="epias_response_changed", attempt_ended_at=start
    )
    for now in runs(start, start + timedelta(minutes=25)):
        watchdog.run(now)
    job.delete()
    for now in runs(start + timedelta(minutes=30), start + timedelta(minutes=55)):
        watchdog.run(now)

    told = words("market_response_changed", 1)
    assert [(what, text) for _, what, text in watchdog.mails if text == told] == [
        ("began", told),
        ("over", told),
    ]


def test_an_email_that_went_wrong_days_ago_is_listed_and_not_news(watchdog: Watchdog) -> None:
    now = datetime(2026, 12, 24, 6, tzinfo=UTC)
    system = make_system(approved=True)
    due = now - timedelta(days=3)
    schedule = ReminderSchedule.objects.create(region=system.region, effective_from=due)
    NotificationDelivery.objects.create(
        schedule=schedule,
        region_revision=system.region.revision,
        scheduled_for=due,
        preparation_deadline=due + timedelta(hours=1),
        available_at=due,
        status="skipped",
        last_error="missed_schedule",
    )

    watchdog.run(now)

    assert delivery_health(now, FIVE).counts["missed_notifications"] == 1
    assert not HealthFault.objects.filter(key="missed_notifications").exists()


@pytest.mark.parametrize(("minutes", "healthy"), [(19, True), (20, False)])
def test_work_that_failed_for_good_counts_after_twenty_minutes(minutes: int, healthy: bool) -> None:
    now = datetime(2026, 12, 24, 6, tzinfo=UTC)
    report = HealthReport(
        checked_at=now,
        phases=(),
        counts={item.key: 0 for item in CHECKS},
        broker=BrokerState(True, (QueueState("notifications", 0, 1, 1),)),
        since={"dead_letters": now - timedelta(minutes=minutes)},
    )

    assert report.healthy is healthy
