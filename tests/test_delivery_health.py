import json
import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from django.contrib.auth.models import User
from django.core.management import CommandError, call_command
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast.accounts.models import OutboundMail
from pyracast.background.deadlines import LEASE
from pyracast.background.lease import release, take
from pyracast.metering.models import EpiasCollectionJob
from pyracast.method_forecasts.models import MethodSlotJob, SlotStatus
from pyracast.notifications import jobs as notification_jobs
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.notifications.scheduler import enqueue_due
from pyracast.orchestration.delivery_health import Window, check, delivery_health, listed
from pyracast.orchestration.dispatcher import record_dispatch_phase
from pyracast.orchestration.fault_observation import observation
from pyracast.orchestration.models import DispatcherPhase, DispatcherStatus
from pyracast.orchestration.standing_faults import record, standing_since
from pyracast.plants.models import Plant
from pyracast.platform_admin.plant_reasons import failed_morning_reasons
from pyracast.regions.models import Region
from pyracast.update_clock import QUIET_AFTER, morning_of
from tests.support.command_output import process_streams
from tests.support.delivery_health import (
    NOW,
    answering_broker,
    dispatched,
    health_count,
)
from tests.support.domain import System, make_system
from tests.support.metering import connected
from tests.support.method_email import TOMORROW
from tests.support.method_issues import neutral_plant
from tests.support.notification_transmission import replying
from tests.support.notifications import SLOT, store
from tests.support.restore_hold import hold, lift
from tests.support.updated_forecast_mail import CHANGE, DUE, MINUTE, SECOND, mail_plant
from tests.support.weather_loads import (
    ANNUAL_FLOOR,
    AS_OF,
    HOUR,
    TODAY,
    WeatherScenario,
    complete_horizon,
    missing_weather,
    request_key,
    seed_held,
    weather_answer,
)
from tests.support.weather_loads import weather as weather


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("delivery_count", [0, 4])
def test_health_report_keeps_a_bounded_query_budget(delivery_count: int) -> None:
    system = make_system(approved=True)
    for phase in DispatcherPhase.values:
        record_dispatch_phase(phase, NOW)
    schedule = ReminderSchedule.objects.create(
        region=system.region,
        enabled=True,
        effective_from=NOW,
    )
    store(schedule, ["recipient@example.test"])
    for index in range(delivery_count):
        NotificationDelivery.objects.create(
            schedule=schedule,
            region_revision=system.region.revision,
            scheduled_for=NOW - timedelta(minutes=index),
            preparation_deadline=NOW,
            available_at=NOW,
            status="sent",
            forecast_kind="saved_complete",
            forecast_complete=True,
            prepared_at=NOW,
        )
    with CaptureQueriesContext(connection) as queries:
        report = delivery_health(NOW, timedelta(minutes=5))
    assert report.healthy is True
    assert report.counts["saved_forecast_notifications"] == delivery_count
    assert len(queries) <= 16


@pytest.mark.django_db
def test_missing_failed_and_stale_dispatch_phases_are_reported() -> None:
    assert delivery_health(NOW, timedelta(minutes=5)).unhealthy_phases == list(
        DispatcherPhase.values
    )
    for name in DispatcherPhase.values:
        record_dispatch_phase(name, NOW - timedelta(minutes=1))
    record_dispatch_phase("notifications", NOW, "ConnectionError")
    record_dispatch_phase("metering", NOW - timedelta(minutes=6))
    report = delivery_health(NOW, timedelta(minutes=5))
    assert report.healthy is False
    assert report.unhealthy_phases == ["notifications", "metering"]
    assert DispatcherStatus.objects.get(phase="notifications").succeeded_at == NOW - timedelta(
        minutes=1
    )
    for name in ("notifications", "metering"):
        record_dispatch_phase(name, NOW)
    assert delivery_health(NOW, timedelta(minutes=5)).healthy is True
    record_dispatch_phase("retention", NOW, "OperationalError")
    assert delivery_health(NOW, timedelta(minutes=5)).unhealthy_phases == ["retention"]


@pytest.mark.django_db
def test_first_dispatch_failure_has_no_success_timestamp_and_invalid_phase_is_rejected() -> None:
    record_dispatch_phase("notifications", NOW, "OperationalError")
    assert DispatcherStatus.objects.get().succeeded_at is None
    assert delivery_health(NOW, timedelta(minutes=5)).healthy is False
    with pytest.raises(IntegrityError), transaction.atomic():
        record_dispatch_phase("not-a-phase", NOW)


@pytest.mark.django_db(transaction=True)
def test_incomplete_and_interrupted_deliveries_remain_visible_to_monitoring() -> None:
    system = make_system(approved=True)
    for name in DispatcherPhase.values:
        record_dispatch_phase(name, NOW)
    schedule = ReminderSchedule.objects.create(
        configured_by=system.member,
        region=system.region,
        enabled=True,
        effective_from=NOW,
    )
    delivery = NotificationDelivery.objects.create(
        schedule=schedule,
        region_revision=system.region.revision,
        scheduled_for=NOW,
        preparation_deadline=NOW,
        available_at=NOW,
        status="sending",
        prepared_message={},
        forecast_kind="current",
        forecast_complete=True,
        prepared_at=NOW,
        lease_token=uuid.uuid4(),
        lease_expires_at=NOW,
    )
    assert delivery_health(NOW, timedelta(minutes=5)).counts["overdue_notifications"] == 0
    delivery.status, delivery.transmit_started_at = "sent", NOW
    delivery.lease_token = delivery.lease_expires_at = None
    delivery.forecast_kind, delivery.forecast_complete = "saved_complete", False
    delivery.save()
    report = delivery_health(NOW, timedelta(minutes=5))
    assert report.healthy is False
    assert report.counts["partial_forecasts"] == report.counts["saved_forecast_notifications"] == 1
    delivery.forecast_kind, delivery.forecast_complete = "saved_complete", True
    delivery.save()
    assert delivery_health(NOW, timedelta(minutes=5)).healthy is True
    delivery.status = "retry"
    delivery.last_error = "mail_credentials_rejected"
    delivery.save()
    report = delivery_health(NOW, timedelta(minutes=5))
    assert report.counts["mail_authentication_failures"] == 1
    assert report.healthy is False


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("refused", "sent", "stands"),
    [
        (timedelta(hours=1), None, True),
        # Sent after the email's own time but before the account refused.
        (timedelta(hours=1), timedelta(hours=2), True),
        (timedelta(hours=1), timedelta(minutes=30), False),
        # The email that proved the account sound is purged after seven days.
        (timedelta(days=7), None, False),
    ],
)
def test_the_mail_account_refuses_until_any_email_leaves_after_the_refusal(
    refused: timedelta, sent: timedelta | None, stands: bool
) -> None:
    system = make_system(approved=True)
    schedule = ReminderSchedule.objects.create(region=system.region, effective_from=NOW)
    due = NOW - refused - timedelta(hours=3)
    NotificationDelivery.objects.create(
        schedule=schedule,
        region_revision=system.region.revision,
        scheduled_for=due,
        preparation_deadline=due,
        available_at=NOW - refused,
        status="failed",
        last_error="mail_credentials_rejected",
    )
    if sent is not None:
        OutboundMail.objects.create(
            kind="account/email/password_changed",
            recipient="someone@example.test",
            language="en",
            status="sent",
            created_at=NOW - sent,
            available_at=NOW - sent,
            expires_at=NOW,
            finished_at=NOW - sent,
            context={},
        )

    assert health_count("mail_authentication_failures", NOW) == stands


@pytest.mark.django_db(transaction=True)
def test_a_missed_delivery_is_not_healthy() -> None:
    system = make_system(approved=True)
    for name in DispatcherPhase.values:
        record_dispatch_phase(name, NOW)
    schedule = ReminderSchedule.objects.create(
        configured_by=system.member, region=system.region, enabled=True, effective_from=NOW
    )
    NotificationDelivery.objects.create(
        schedule=schedule,
        region_revision=system.region.revision,
        scheduled_for=NOW,
        preparation_deadline=NOW,
        available_at=NOW,
        status="skipped",
        last_error="missed_schedule",
    )
    report = delivery_health(NOW, timedelta(minutes=5))
    assert report.counts["missed_notifications"] == 1
    assert report.healthy is False


PAUSE_CODES = ("recipient_limit_exceeded", "no_recipients", "invalid_recipient")


def paused_deliveries(system: System, scheduled_for: datetime = NOW) -> None:
    schedule, _ = ReminderSchedule.objects.get_or_create(
        region=system.region, defaults={"enabled": True, "effective_from": NOW}
    )
    for index, code in enumerate(PAUSE_CODES):
        NotificationDelivery.objects.create(
            schedule=schedule,
            region_revision=system.region.revision,
            scheduled_for=scheduled_for - timedelta(minutes=index),
            preparation_deadline=scheduled_for,
            available_at=NOW,
            status="skipped",
            last_error=code,
        )


@pytest.mark.django_db(transaction=True)
def test_paused_notifications_are_reported_without_turning_health_red() -> None:
    system = make_system(approved=True)
    for phase in DispatcherPhase.values:
        record_dispatch_phase(phase, NOW)
    paused_deliveries(system)
    paused_deliveries(system, NOW - timedelta(days=8))
    report = delivery_health(NOW, timedelta(minutes=5))
    assert report.counts["paused_notifications"] == len(PAUSE_CODES)
    assert report.healthy is True


@pytest.mark.django_db(transaction=True)
def test_missed_count_ignores_pause_codes() -> None:
    paused_deliveries(make_system(approved=True))
    assert delivery_health(NOW, timedelta(minutes=5)).counts["missed_notifications"] == 0


@pytest.mark.django_db(transaction=True)
def test_health_command_emits_json_and_nonzero_for_degraded_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "pyracast.platform_admin.management.commands.check_delivery_health.timezone.now",
        lambda: NOW,
    )
    answering_broker(monkeypatch)
    with process_streams() as (output, _), pytest.raises(CommandError, match="needs attention"):
        call_command("check_delivery_health")
    assert json.loads(output.getvalue())["healthy"] is False
    for name in DispatcherPhase.values:
        record_dispatch_phase(name, NOW)
    with process_streams() as (output, _):
        call_command("check_delivery_health")
    assert json.loads(output.getvalue())["healthy"] is True
    with pytest.raises(CommandError, match="must be positive"):
        call_command("check_delivery_health", max_lag_minutes=0)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("acquired_during_request", [False, True], ids=["stored", "held"])
def test_twenty_history_misses_alone_fail_the_health_command_until_a_validated_trial(
    weather: WeatherScenario, acquired_during_request: bool
) -> None:
    key = "weather_history_no_data"
    first = TODAY - timedelta(days=7)
    plant = weather.plant(first=first)
    weather.connect(plant)
    horizon = complete_horizon(first)
    misses = set(sorted(horizon, key=lambda item: (item.first_hour, item.model))[:21])
    seed_held(plant, complete_horizon(ANNUAL_FLOOR) - misses, fetched_at=AS_OF - HOUR)
    weather.reconcile()
    load = weather.feeds(plant).get()
    from pyracast.method_forecasts.weather_feed_planning import feed_plan

    assert len(feed_plan(load, AS_OF).outstanding) == 21
    answering_broker(weather.monkeypatch)

    def healthy_dispatch() -> None:
        for phase in DispatcherPhase.values:
            record_dispatch_phase(phase, weather.clock.now)

    issue = f"/admin/settings/?issue={key}"
    filtered_before_trip: list[list[int]] = []

    def refuse(request: httpx.Request) -> httpx.Response:
        if len(weather.requests) == 20:
            report = delivery_health(weather.clock.now)
            assert report.healthy
            assert report.counts.get(key, 0) == 0
            filtered = weather.client.get(issue)
            filtered_before_trip.append([item.id for item in filtered.context["weather_points"]])
        return missing_weather(request)

    weather.answer = refuse
    healthy_dispatch()
    weather.slice(load.pk)
    report = delivery_health(weather.clock.now)
    assert report.alarms == {key: 1}
    assert report.counts[key] == 1
    assert report.healthy is False
    assert len(weather.requests) == 20
    assert filtered_before_trip == [[]]
    filtered = weather.client.get(issue)
    assert [item.id for item in filtered.context["weather_points"]] == [load.pk]

    rows = weather.feeds(plant).filter(pk=load.pk)
    load.refresh_from_db()
    help_text = "At least 20 requests yielded no weather data. Check the point in Settings."
    assert "Next attempt: 10 Dec 2026, 14:00" in weather.page(plant)
    rows.update(next_attempt_at=weather.clock.now + 2 * HOUR)
    delayed = weather.page(plant)
    assert "Next attempt: 10 Dec 2026, 15:00" in delayed
    assert help_text in delayed
    rows.update(
        status="collecting", lease_token=uuid.uuid4(), lease_expires_at=weather.clock.now + HOUR
    )
    loading = weather.page(plant)
    assert "Collecting" in loading
    assert "Next attempt:" not in loading
    assert help_text in loading
    rows.update(status="active", entry_limit_reached=True, lease_token=None, lease_expires_at=None)
    weather.limits(20, 10_000)
    limited = weather.page(plant)
    assert "Initial limit reached" in limited
    assert help_text in limited
    assert 'value="retry_weather_feed"' not in limited
    weather.limits(2500, 10_000)
    rows.update(status="active", entry_limit_reached=False, next_attempt_at=load.next_attempt_at)

    weather.clock.advance(HOUR)
    healthy_dispatch()
    with process_streams() as (output, _), pytest.raises(CommandError, match="needs attention"):
        call_command("check_delivery_health")
    warning = json.loads(output.getvalue())
    assert warning["healthy"] is False
    assert warning["alarms"] == {key: 1}
    assert warning[key] == 1
    assert [item.id for item in weather.client.get(issue).context["weather_points"]] == [load.pk]
    assert len(weather.requests) == 20

    def positive_trial(request: httpx.Request) -> httpx.Response:
        item = request_key(request)
        assert item in misses
        if acquired_during_request:
            seed_held(plant, {item}, fetched_at=weather.clock.now)
        return weather_answer(request)

    weather.answer = positive_trial
    weather.slice(load.pk)
    assert len(weather.requests) == 21
    with process_streams() as (output, _):
        call_command("check_delivery_health")
    recovered = json.loads(output.getvalue())
    assert recovered["healthy"] is True
    assert recovered["alarms"] == {}
    assert recovered[key] == 0
    assert not weather.client.get(issue).context["weather_points"]


@pytest.mark.django_db(transaction=True)
def test_health_command_bounds_every_statement_to_ten_seconds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def report(_now: datetime, **_options: object) -> SimpleNamespace:
        with connection.cursor() as cursor:
            cursor.execute("SHOW statement_timeout")
            row = cursor.fetchone()
        assert row is not None
        return SimpleNamespace(
            healthy=True, as_json=lambda: {"healthy": True, "statement_timeout": row[0]}
        )

    monkeypatch.setattr(
        "pyracast.platform_admin.management.commands.check_delivery_health.delivery_health", report
    )
    with process_streams() as (output, _):
        call_command("check_delivery_health")
    assert json.loads(output.getvalue())["statement_timeout"] == "10s"


@pytest.mark.parametrize("expired", [False, True])
@pytest.mark.django_db(transaction=True)
def test_interrupted_metering_is_unhealthy_even_with_recent_forecasts_and_healthy_dispatch(
    monkeypatch: pytest.MonkeyPatch, expired: bool
) -> None:
    _system, plant, _ = connected(monkeypatch)
    for phase in DispatcherPhase.values:
        record_dispatch_phase(phase, NOW)
    EpiasCollectionJob.objects.update(available_at=NOW + timedelta(hours=1))
    assert delivery_health(NOW, timedelta(minutes=5)).healthy is True
    job = EpiasCollectionJob.objects.first()
    assert job is not None
    job.status = "running"
    job.lease_token = uuid.uuid4()
    job.lease_expires_at = NOW - timedelta(minutes=1) if expired else NOW
    job.save(update_fields=("status", "lease_token", "lease_expires_at"))
    report = delivery_health(NOW, timedelta(minutes=5))
    assert report.counts["interrupted_metering"] == 1
    assert report.healthy is False
    job.lease_expires_at = NOW + timedelta(minutes=1)
    job.save(update_fields=("lease_expires_at",))
    assert delivery_health(NOW, timedelta(minutes=5)).healthy is True
    job.lease_expires_at = NOW
    job.save(update_fields=("lease_expires_at",))
    Region.objects.filter(pk=plant.region_id).update(deleted_at=NOW)
    assert delivery_health(NOW, timedelta(minutes=5)).counts["interrupted_metering"] == 0


@pytest.mark.django_db(transaction=True)
def test_invalid_saved_recipient_is_an_explicit_health_failure_without_disclosure() -> None:
    system = make_system(approved=True)
    for phase in DispatcherPhase.values:
        record_dispatch_phase(phase, NOW)
    schedule = ReminderSchedule.objects.create(
        configured_by=system.member,
        region=system.region,
        enabled=True,
        effective_from=NOW,
    )
    store(schedule, ["private-invalid-recipient"])
    report = delivery_health(NOW, timedelta(minutes=5))
    assert report.counts["invalid_reminder_recipients"] == 1
    assert report.healthy is False
    assert "private-invalid-recipient" not in json.dumps(report.as_json())
    store(schedule, ["valid@example.test"])
    assert delivery_health(NOW, timedelta(minutes=5)).healthy is True


@pytest.mark.django_db
def test_dispatch_phase_stores_duration_and_published_count() -> None:
    record_dispatch_phase("method", NOW, duration_ms=1250, published=4)
    record_dispatch_phase("retention", NOW, "OperationalError", duration_ms=8)
    rows = {row.phase: row for row in DispatcherStatus.objects.all()}
    assert (rows["method"].duration_ms, rows["method"].published) == (1250, 4)
    assert rows["method"].succeeded_at == NOW
    assert (rows["retention"].duration_ms, rows["retention"].published) == (8, None)
    assert rows["retention"].succeeded_at is None


METHOD_CHECKS = ("overdue_method_jobs", "interrupted_method_jobs", "failed_method_jobs")
LAG = timedelta(minutes=5)


def method_job(plant: Plant, slot_at: datetime, **fields: object) -> MethodSlotJob:
    return MethodSlotJob.objects.create(
        plant=plant, slot_at=slot_at, **{"available_at": slot_at, **fields}
    )


def method_jobs(plant: Plant) -> None:
    """Counted rows of each morning method check and one at each check's edge, all in one region."""
    cutoff = NOW - LAG
    morning = morning_of(NOW)
    slots = iter(morning - timedelta(days=days) for days in range(2, 20))
    method_job(plant, next(slots), available_at=cutoff - timedelta(seconds=1))
    method_job(plant, next(slots), status="retry", available_at=cutoff - timedelta(hours=1))
    method_job(plant, next(slots), available_at=cutoff)
    method_job(plant, next(slots), status="retry", available_at=NOW + timedelta(minutes=10))
    for lease in (NOW, NOW - timedelta(minutes=1), NOW + timedelta(seconds=1)):
        method_job(
            plant,
            next(slots),
            status="running",
            available_at=cutoff - timedelta(hours=1),
            lease_token=uuid.uuid4(),
            lease_expires_at=lease,
        )
    method_job(plant, morning, status="failed", finished_at=morning)
    old = morning - timedelta(days=1)
    method_job(plant, old, status="failed", finished_at=NOW)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "region", ["issuable", "pending", "suspended", "outside_update_zones", "trashed"]
)
def test_morning_update_jobs_are_counted_like_collection_jobs_once_per_issuable_region(
    monkeypatch: pytest.MonkeyPatch, region: str
) -> None:
    system, plant = neutral_plant(monkeypatch)
    for phase in DispatcherPhase.values:
        record_dispatch_phase(phase, NOW)
    method_jobs(plant)
    changes: dict[str, dict[str, object]] = {
        "issuable": {},
        "pending": {"status": "pending"},
        "suspended": {"status": "suspended"},
        "outside_update_zones": {"timezone": "Europe/Berlin"},
        "trashed": {"deleted_at": NOW},
    }
    Region.objects.filter(pk=system.region.pk).update(**changes[region])

    report = delivery_health(NOW, LAG)

    counted = int(region == "issuable")
    assert {key: report.counts[key] for key in METHOD_CHECKS} == dict.fromkeys(
        METHOD_CHECKS, counted
    )
    assert {key: report.alarms.get(key, 0) for key in METHOD_CHECKS} == dict.fromkeys(
        METHOD_CHECKS, counted
    )
    assert report.healthy is not counted


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("key", "days_ago", "fields"),
    [
        ("overdue_method_jobs", 0, {"available_at": NOW - LAG}),
        (
            "overdue_method_jobs",
            0,
            {"status": "retry", "available_at": NOW + timedelta(minutes=1)},
        ),
        (
            "interrupted_method_jobs",
            0,
            {
                "status": "running",
                "lease_token": uuid.uuid4(),
                "lease_expires_at": NOW + timedelta(seconds=1),
            },
        ),
    ],
)
def test_a_morning_update_on_time_or_running_raises_no_method_check(
    monkeypatch: pytest.MonkeyPatch, key: str, days_ago: int, fields: dict[str, object]
) -> None:
    _system, plant = neutral_plant(monkeypatch)
    for phase in DispatcherPhase.values:
        record_dispatch_phase(phase, NOW)
    method_job(plant, morning_of(NOW) - timedelta(days=days_ago), **fields)

    report = delivery_health(NOW, LAG)

    assert report.counts[key] == 0
    assert report.healthy is True


@pytest.mark.django_db(transaction=True)
def test_a_retrying_morning_update_stays_overdue_while_its_retry_is_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alpha, alpha_plant = neutral_plant(monkeypatch, label="alpha")
    _beta, beta_plant = neutral_plant(monkeypatch, label="beta")
    internal, internal_plant = neutral_plant(monkeypatch, label="internal")
    internal.tenant.is_internal = True
    internal.tenant.save(update_fields=("is_internal",))
    morning = morning_of(NOW)
    before_edge = morning + QUIET_AFTER - timedelta(seconds=1)
    at_edge = morning + QUIET_AFTER
    at_retry = at_edge + timedelta(minutes=10)
    alpha_job = method_job(
        alpha_plant,
        morning,
        phase="catch_up",
        status="retry",
        attempts=1,
        last_error="method_error",
        available_at=at_retry,
    )
    internal_job = method_job(
        internal_plant,
        morning,
        phase="catch_up",
        status="retry",
        attempts=1,
        last_error="method_error",
        available_at=at_retry,
    )
    # A normal first catch-up run (attempts=1, no error) must not trigger overdue_method_jobs.
    method_job(
        beta_plant,
        morning,
        phase="catch_up",
        status="running",
        attempts=1,
        available_at=at_retry,
        lease_token=uuid.uuid4(),
        lease_expires_at=at_retry + LEASE,
    )

    assert delivery_health(before_edge, LAG).counts["overdue_method_jobs"] == 0
    edge_window = Window(at_edge, LAG)
    edge = delivery_health(at_edge, LAG, window=edge_window)
    assert edge.counts["overdue_method_jobs"] == 1
    assert edge.internal_counts["overdue_method_jobs"] == 1
    record(observation(edge, edge_window), at_edge)
    assert standing_since()["overdue_method_jobs"] == at_edge

    take(alpha_job, SlotStatus.RUNNING, at_retry, LEASE)
    alpha_job.save()
    take(internal_job, SlotStatus.RUNNING, at_retry, LEASE)
    internal_job.save()
    assert (alpha_job.status, alpha_job.attempts, alpha_job.last_error) == (
        SlotStatus.RUNNING,
        2,
        "method_error",
    )

    running_window = Window(at_retry, LAG)
    running = delivery_health(at_retry, LAG, window=running_window)
    assert running.counts["overdue_method_jobs"] == 1
    assert running.internal_counts["overdue_method_jobs"] == 1
    assert list(
        listed(check("overdue_method_jobs"), running_window).values_list("pk", flat=True)
    ) == [alpha.region.pk]
    record(observation(running, running_window), at_retry)
    assert standing_since()["overdue_method_jobs"] == at_edge

    # After a retry succeeds and schedules the next catch-up check, `last_error` clears even though
    # `attempts` stays 1, so neither waiting nor the next on-time check triggers an overdue alarm.
    next_check = at_retry + timedelta(minutes=30)
    release(alpha_job)
    alpha_job.status = SlotStatus.RETRY
    alpha_job.attempts = 1
    alpha_job.last_error = ""
    alpha_job.available_at = next_check
    alpha_job.save()
    recovered_window = Window(at_retry + timedelta(minutes=1), LAG)
    recovered = delivery_health(at_retry + timedelta(minutes=1), LAG, window=recovered_window)
    assert recovered.counts["overdue_method_jobs"] == 0
    record(observation(recovered, recovered_window), at_retry + timedelta(minutes=1))
    assert "overdue_method_jobs" not in standing_since()

    take(alpha_job, SlotStatus.RUNNING, next_check, LEASE)
    alpha_job.save()
    assert (alpha_job.status, alpha_job.attempts, alpha_job.last_error) == (
        SlotStatus.RUNNING,
        2,
        "",
    )
    assert delivery_health(next_check, LAG).counts["overdue_method_jobs"] == 0

    release(alpha_job)
    alpha_job.status = SlotStatus.FAILED
    alpha_job.last_error = "method_error"
    alpha_job.finished_at = next_check
    alpha_job.save()

    ended_window = Window(next_check, LAG)
    ended = delivery_health(next_check, LAG, window=ended_window)
    assert ended.counts["overdue_method_jobs"] == 0
    assert ended.counts["failed_method_jobs"] == 1
    assert list(listed(check("failed_method_jobs"), ended_window).values_list("pk", flat=True)) == [
        alpha.region.pk
    ]
    assert list(failed_morning_reasons(ended_window)) == [alpha.region.pk]


@pytest.mark.django_db(transaction=True)
def test_postponed_update_notifications_respect_tenant_and_internal_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with replying(lambda _: None):
        alpha = mail_plant(monkeypatch, label="alpha")
        beta = mail_plant(monkeypatch, label="beta")
        parked = mail_plant(monkeypatch, label="parked")
        internal = mail_plant(monkeypatch, label="internal")
        scenarios = (alpha, beta, parked, internal)

        for scenario in scenarios:
            scenario.publish(SLOT - timedelta(hours=1))
        alpha.at(SLOT)
        for delivery_id in enqueue_due(SLOT):
            assert process_notification(delivery_id, SLOT)

        for scenario in scenarios:
            scenario.publish(CHANGE, 45)
        alpha.at(CHANGE)
        enqueue_due(CHANGE)
        alpha_update, beta_update, parked_update, internal_update = (
            NotificationDelivery.objects.get(
                schedule=scenario.schedule, gate="sale", target_date=TOMORROW
            )
            for scenario in scenarios
        )
        internal.system.tenant.is_internal = True
        internal.system.tenant.save(update_fields=("is_internal",))

        late = DUE + 6 * MINUTE
        with monkeypatch.context() as fault:
            fault.setattr(notification_jobs._unread_outages, "met_by", lambda *_a, **_k: True)
            for scenario, delivery in (
                (alpha, alpha_update),
                (beta, beta_update),
                (parked, parked_update),
                (internal, internal_update),
            ):
                scenario.at(late)
                assert not process_notification(delivery.pk, late)

        for delivery in (alpha_update, beta_update, parked_update, internal_update):
            delivery.refresh_from_db()
            assert (delivery.status, delivery.attempts, delivery.last_error) == (
                "retry",
                0,
                "mail_preparation_failed",
            )
            assert timedelta(seconds=30) <= delivery.available_at - late <= timedelta(seconds=60)

        t_park = parked_update.available_at + MINUTE
        parked.publish(t_park - SECOND, 50)
        parked.at(t_park)
        enqueue_due(t_park)
        parked_update.refresh_from_db()
        assert (
            parked_update.status,
            parked_update.attempts,
            parked_update.update_decision_reason,
        ) == ("retry", 0, "no_longer_material")

        with monkeypatch.context() as fault:
            fault.setattr(notification_jobs._unread_outages, "met_by", lambda *_a, **_k: True)
            for scenario, delivery in (
                (alpha, alpha_update),
                (beta, beta_update),
                (internal, internal_update),
            ):
                scenario.at(t_park)
                assert not process_notification(delivery.pk, t_park)
                delivery.refresh_from_db()
                assert (delivery.status, delivery.attempts) == ("retry", 0)
                assert (
                    timedelta(seconds=30) <= delivery.available_at - t_park <= timedelta(seconds=60)
                )

        first_window = Window(t_park, LAG)
        report = delivery_health(t_park, LAG, window=first_window)
        assert report.counts["overdue_notifications"] == 2
        assert report.internal_counts["overdue_notifications"] == 1
        assert report.counts["failed_notifications"] == 0
        assert set(
            listed(check("overdue_notifications"), first_window).values_list("pk", flat=True)
        ) == {alpha_update.pk, beta_update.pk}
        record(observation(report, first_window), t_park)
        assert standing_since()["overdue_notifications"] == t_park

        sent_at = alpha_update.available_at
        alpha.at(sent_at)
        assert process_notification(alpha_update.pk, sent_at)
        alpha_update.refresh_from_db()
        assert alpha_update.status == "sent"

        with monkeypatch.context() as fault:
            fault.setattr(notification_jobs._unread_outages, "met_by", lambda *_a, **_k: True)
            beta.at(sent_at)
            assert not process_notification(beta_update.pk, sent_at)
            beta_update.refresh_from_db()
            assert beta_update.available_at > sent_at

        second_window = Window(sent_at, LAG)
        after = delivery_health(sent_at, LAG, window=second_window)
        assert after.counts["overdue_notifications"] == 1
        assert list(
            listed(check("overdue_notifications"), second_window).values_list("pk", flat=True)
        ) == [beta_update.pk]
        record(observation(after, second_window), sent_at)
        assert standing_since()["overdue_notifications"] == t_park


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("status", "error", "counted"),
    [("succeeded", "", 0), ("no_new_run", "", 0), ("failed", "facts_incomplete", 1)],
)
def test_a_failed_morning_stays_until_a_later_one_of_the_plant_ends_well(
    monkeypatch: pytest.MonkeyPatch, status: str, error: str, counted: int
) -> None:
    _system, plant = neutral_plant(monkeypatch)
    failed = morning_of(NOW) - timedelta(days=3)
    method_job(plant, failed, status="failed", finished_at=failed)
    assert delivery_health(NOW, LAG).counts["failed_method_jobs"] == 1

    later = failed + timedelta(days=1)
    method_job(plant, later, status=status, last_error=error, finished_at=later)

    assert delivery_health(NOW, LAG).counts["failed_method_jobs"] == counted


@pytest.mark.django_db(transaction=True)
def test_a_standing_restore_hold_fails_the_health_command_until_a_person_lifts_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    answering_broker(monkeypatch)
    system = make_system(approved=True)
    dispatched()
    schedule = ReminderSchedule.objects.create(
        region=system.region, enabled=True, effective_from=NOW - timedelta(days=1)
    )
    NotificationDelivery.objects.create(
        schedule=schedule,
        region_revision=system.region.revision,
        scheduled_for=NOW,
        preparation_deadline=NOW,
        available_at=NOW,
    )
    User.objects.create(username="operator", is_staff=True, is_superuser=True)
    recovery = hold()

    with process_streams() as (output, _), pytest.raises(CommandError, match="needs attention"):
        call_command("check_delivery_health")
    held = json.loads(output.getvalue())
    assert held["alarms"]["restore_hold"] == 1
    assert held["restore_hold"] == {
        "recovery": recovery,
        "held_since": NOW.isoformat(),
        "restored_at": NOW.isoformat(),
    }

    lift("operator", recovery, NOW)
    dispatched()
    with process_streams() as (output, _):
        call_command("check_delivery_health")
    lifted = json.loads(output.getvalue())
    assert (lifted["restore_hold"], lifted["alarms"]) == (None, {})
    assert lifted["missed_notifications"] == 0
    assert NotificationDelivery.objects.get().last_error == "restored"
