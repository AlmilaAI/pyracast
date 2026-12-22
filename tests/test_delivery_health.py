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

from pyracast.forecasts.models import (
    CollectionJob,
    DispatcherPhase,
    DispatcherStatus,
    ForecastSnapshot,
)
from pyracast.forecasts.validation import validate_binding
from pyracast.metering.models import EpiasCollectionJob
from pyracast.method_forecasts.models import MethodSlotJob
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.orchestration.dispatcher import record_dispatch_phase
from pyracast.plants.models import MethodIssueOrigin, Plant
from pyracast.regions.models import Region
from tests.support.command_output import process_streams
from tests.support.delivery_health import (
    NOW,
    answering_broker,
    dispatched,
    recent_forecast,
    weather_issue,
)
from tests.support.domain import FakeAdapter, System, make_system
from tests.support.invariants import stored_again
from tests.support.metering import connected
from tests.support.method_issues import enroll, neutral_plant
from tests.support.notifications import store
from tests.support.providers import replace_key
from tests.support.restore_hold import hold, lift
from tests.support.retrospective import held_issue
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
    recent_forecast(system)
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
            region_revision=system.binding.region_revision,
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
    assert len(queries) <= 12


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "case", ["refused", "cleared", "past-window", "after-report-time", "trashed", "pending"]
)
def test_weather_key_alarm_counts_only_plants_refused_at_the_latest_live_slot(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch, at=NOW - timedelta(days=4))
    reference = NOW.replace(hour=5, minute=40)
    held_issue(
        facts,
        day=reference.date() + timedelta(days=1),
        slot=reference,
        issued_at=reference,
        origin=MethodIssueOrigin.LIVE,
    )
    recent_forecast(system)
    for phase in DispatcherPhase.values:
        record_dispatch_phase(phase, NOW)
    at = NOW - (timedelta(days=1, seconds=1) if case == "past-window" else timedelta(hours=2))
    for offset in range(3):
        weather_issue(plant, facts, at, refused=case != "after-report-time", offset=offset)
    weather_issue(plant, facts, NOW, refused=False, retrospective=True)
    if case == "cleared":
        weather_issue(plant, facts, NOW - timedelta(hours=1), refused=False)
    if case == "after-report-time":
        weather_issue(plant, facts, NOW + timedelta(seconds=1), refused=True)
    if case == "trashed":
        Region.objects.filter(pk=system.region.pk).update(deleted_at=NOW)
    if case == "pending":
        Region.objects.filter(pk=system.region.pk).update(status="pending")

    report = delivery_health(NOW, timedelta(minutes=5))

    alarm = case in ("refused", "after-report-time")
    assert report.counts["weather_key_refused"] == int(alarm)
    assert ("weather_key_refused" in report.alarms) is alarm
    assert report.counts["steps_waiting_for_platform_admin"] == int(case == "pending")
    assert report.healthy is (not alarm and case != "pending")


@pytest.mark.django_db
def test_missing_failed_and_stale_dispatch_phases_are_reported() -> None:
    assert delivery_health(NOW, timedelta(minutes=5)).unhealthy_phases == list(
        DispatcherPhase.values
    )
    for name in DispatcherPhase.values:
        record_dispatch_phase(name, NOW - timedelta(minutes=1))
    record_dispatch_phase("collection", NOW, "ConnectionError")
    record_dispatch_phase("metering", NOW - timedelta(minutes=6))
    report = delivery_health(NOW, timedelta(minutes=5))
    assert report.healthy is False
    assert report.unhealthy_phases == ["collection", "metering"]
    assert DispatcherStatus.objects.get(phase="collection").succeeded_at == NOW - timedelta(
        minutes=1
    )
    for name in ("collection", "metering"):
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
def test_delivery_health_reports_waiting_work_and_blocked_credentials_without_secrets() -> None:
    system = make_system(approved=True)
    job = CollectionJob.objects.get()
    job.available_at = NOW - timedelta(minutes=10)
    job.save(update_fields=("available_at",))
    account = system.account
    account.encrypted_api_key = "encrypted:v1:private-health-test-key"
    account.authentication_failed_revision = account.credential_revision
    account.request_blocked_until = NOW + timedelta(minutes=2)
    account.save(
        update_fields=(
            "encrypted_api_key",
            "authentication_failed_revision",
            "request_blocked_until",
        )
    )
    report = delivery_health(NOW, timedelta(minutes=5))
    assert report.counts["overdue_collections"] == 1
    assert report.counts["blocked_provider_credentials"] == 1
    assert report.counts["provider_cooldowns"] == 1
    assert account.encrypted_api_key not in json.dumps(report.as_json())
    Region.objects.filter(pk=system.region.pk).update(deleted_at=NOW)
    report = delivery_health(NOW, timedelta(minutes=5))
    assert report.counts["blocked_provider_credentials"] == report.counts["provider_cooldowns"] == 0


@pytest.mark.django_db(transaction=True)
def test_incomplete_and_interrupted_deliveries_remain_visible_to_monitoring() -> None:
    system = make_system(approved=True)
    for name in DispatcherPhase.values:
        record_dispatch_phase(name, NOW)
    recent_forecast(system)
    schedule = ReminderSchedule.objects.create(
        configured_by=system.member,
        region=system.region,
        enabled=True,
        effective_from=NOW,
    )
    delivery = NotificationDelivery.objects.create(
        schedule=schedule,
        region_revision=system.binding.region_revision,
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
    assert delivery_health(NOW, timedelta(minutes=5)).counts["interrupted_notifications"] == 1
    delivery.status = "sent"
    delivery.lease_token = delivery.lease_expires_at = None
    delivery.forecast_kind, delivery.forecast_complete = "saved_partial", False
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
def test_long_cooldown_stale_forecasts_and_missed_delivery_are_not_healthy() -> None:
    system = make_system(approved=True)
    for name in DispatcherPhase.values:
        record_dispatch_phase(name, NOW)
    snapshot = recent_forecast(system)
    system.account.request_blocked_until = NOW + timedelta(days=2)
    system.account.save(update_fields=("request_blocked_until",))
    report = delivery_health(NOW, timedelta(minutes=5))
    assert report.counts["provider_cooldowns"] == 1
    assert report.healthy is False
    system.account.request_blocked_until = None
    system.account.save(update_fields=("request_blocked_until",))
    stored_again(
        ForecastSnapshot.objects.get(pk=snapshot.pk), collected_at=NOW - timedelta(hours=27)
    )
    report = delivery_health(NOW, timedelta(minutes=5))
    assert report.counts["regions_without_recent_forecasts"] == 1
    assert report.healthy is False
    system.account.daily_quota = 1
    system.account.save(update_fields=("daily_quota",))
    assert (
        delivery_health(NOW, timedelta(minutes=5)).counts["regions_without_recent_forecasts"] == 1
    )
    schedule = ReminderSchedule.objects.create(
        configured_by=system.member, region=system.region, enabled=True, effective_from=NOW
    )
    NotificationDelivery.objects.create(
        schedule=schedule,
        region_revision=system.binding.region_revision,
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
            region_revision=system.binding.region_revision,
            scheduled_for=scheduled_for - timedelta(minutes=index),
            preparation_deadline=scheduled_for,
            available_at=NOW,
            status="skipped",
            last_error=code,
        )


@pytest.mark.django_db(transaction=True)
def test_paused_notifications_are_reported_without_turning_health_red() -> None:
    system = make_system(approved=True)
    recent_forecast(system)
    for phase in DispatcherPhase.values:
        record_dispatch_phase(phase, NOW)
    paused_deliveries(system)
    paused_deliveries(system, NOW - timedelta(days=2))
    report = delivery_health(NOW, timedelta(minutes=5))
    assert report.counts["paused_notifications"] == len(PAUSE_CODES)
    assert report.healthy is True


@pytest.mark.django_db(transaction=True)
def test_missed_count_ignores_pause_codes() -> None:
    paused_deliveries(make_system(approved=True))
    assert delivery_health(NOW, timedelta(minutes=5)).counts["missed_notifications"] == 0


@pytest.mark.django_db
def test_health_command_emits_json_and_nonzero_for_degraded_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "pyracast.orchestration.management.commands.check_delivery_health.timezone.now", lambda: NOW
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
    assert "Next attempt: 10 Dec 2026, 11:00 UTC" in weather.page(plant)
    rows.update(next_attempt_at=weather.clock.now + 2 * HOUR)
    delayed = weather.page(plant)
    assert "Next attempt: 10 Dec 2026, 12:00 UTC" in delayed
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


@pytest.mark.django_db
def test_health_command_bounds_every_statement_to_ten_seconds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def report(_now: datetime, _lag: timedelta, **_options: object) -> SimpleNamespace:
        with connection.cursor() as cursor:
            cursor.execute("SHOW statement_timeout")
            row = cursor.fetchone()
        assert row is not None
        return SimpleNamespace(
            healthy=True, as_json=lambda: {"healthy": True, "statement_timeout": row[0]}
        )

    monkeypatch.setattr(
        "pyracast.orchestration.management.commands.check_delivery_health.delivery_health", report
    )
    with process_streams() as (output, _):
        call_command("check_delivery_health")
    assert json.loads(output.getvalue())["statement_timeout"] == "10s"


@pytest.mark.parametrize("expired", [False, True])
@pytest.mark.django_db(transaction=True)
def test_interrupted_metering_is_unhealthy_even_with_recent_forecasts_and_healthy_dispatch(
    monkeypatch: pytest.MonkeyPatch, expired: bool
) -> None:
    system, plant, _ = connected(monkeypatch)
    recent_forecast(system)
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
def test_credential_rotation_requires_validation_before_health_recovers() -> None:
    system = make_system(approved=True)
    recent_forecast(system)
    for phase in DispatcherPhase.values:
        record_dispatch_phase(phase, NOW)
    assert delivery_health(NOW, timedelta(minutes=5)).healthy is True
    replace_key(system.admin, system.account.pk, "test-only-rotated-health-key")
    report = delivery_health(NOW, timedelta(minutes=5))
    assert report.counts["regions_without_recent_forecasts"] == 0
    assert report.counts["unvalidated_provider_credentials"] == 1
    assert report.healthy is False
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), NOW)
    report = delivery_health(NOW, timedelta(minutes=5))
    assert report.counts["unvalidated_provider_credentials"] == 0
    assert report.healthy is True


@pytest.mark.django_db(transaction=True)
def test_invalid_saved_recipient_is_an_explicit_health_failure_without_disclosure() -> None:
    system = make_system(approved=True)
    recent_forecast(system)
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
    record_dispatch_phase("collection", NOW, duration_ms=1250, published=4)
    record_dispatch_phase("retention", NOW, "OperationalError", duration_ms=8)
    rows = {row.phase: row for row in DispatcherStatus.objects.all()}
    assert (rows["collection"].duration_ms, rows["collection"].published) == (1250, 4)
    assert rows["collection"].succeeded_at == NOW
    assert (rows["retention"].duration_ms, rows["retention"].published) == (8, None)
    assert rows["retention"].succeeded_at is None


METHOD_CHECKS = ("overdue_method_jobs", "interrupted_method_jobs", "failed_method_jobs")
LAG = timedelta(minutes=5)


def method_job(plant: Plant, slot_at: datetime, **fields: object) -> MethodSlotJob:
    return MethodSlotJob.objects.create(
        plant=plant, slot_at=slot_at, **{"available_at": slot_at, **fields}
    )


def method_jobs(plant: Plant) -> None:
    """Two counted rows of each method check and one at each check's edge, all in one region."""
    cutoff = NOW - LAG
    slots = iter(NOW - timedelta(hours=hours) for hours in range(1, 20))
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
    for slot_at in (NOW - timedelta(hours=23), NOW - timedelta(hours=2, minutes=30)):
        method_job(plant, slot_at, status="failed", finished_at=slot_at)
    old = NOW - timedelta(days=1, seconds=1)
    method_job(plant, old, status="failed", finished_at=NOW)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "region", ["issuable", "pending", "suspended", "outside_update_zones", "trashed"]
)
def test_morning_update_jobs_are_counted_like_collection_jobs_once_per_issuable_region(
    monkeypatch: pytest.MonkeyPatch, region: str
) -> None:
    system, plant = neutral_plant(monkeypatch)
    recent_forecast(system)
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
    ("key", "age", "fields"),
    [
        ("overdue_method_jobs", timedelta(hours=1), {"available_at": NOW - LAG}),
        (
            "overdue_method_jobs",
            timedelta(hours=1),
            {"status": "retry", "available_at": NOW + timedelta(minutes=1)},
        ),
        (
            "interrupted_method_jobs",
            timedelta(hours=1),
            {
                "status": "running",
                "lease_token": uuid.uuid4(),
                "lease_expires_at": NOW + timedelta(seconds=1),
            },
        ),
        ("failed_method_jobs", timedelta(days=1, seconds=1), {"status": "failed"}),
    ],
)
def test_a_morning_update_on_time_running_or_failed_long_ago_raises_no_method_check(
    monkeypatch: pytest.MonkeyPatch, key: str, age: timedelta, fields: dict[str, object]
) -> None:
    system, plant = neutral_plant(monkeypatch)
    recent_forecast(system)
    for phase in DispatcherPhase.values:
        record_dispatch_phase(phase, NOW)
    method_job(plant, NOW - age, **fields)

    report = delivery_health(NOW, LAG)

    assert report.counts[key] == 0
    assert report.healthy is True


@pytest.mark.django_db(transaction=True)
def test_a_standing_restore_hold_fails_the_health_command_until_a_person_lifts_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    answering_broker(monkeypatch)
    system = make_system(approved=True)
    recent_forecast(system)
    dispatched()
    schedule = ReminderSchedule.objects.create(
        region=system.region, enabled=True, effective_from=NOW - timedelta(days=1)
    )
    NotificationDelivery.objects.create(
        schedule=schedule,
        region_revision=system.binding.region_revision,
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


@pytest.mark.django_db(transaction=True)
def test_outage_reference_unresolved_keeps_internal_workspaces_separate_and_advisory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.incidents.detection_state import (
        DetectionDataStatus,
        OutageDetectionScan,
        OutageReferenceUnresolvedReason,
    )
    from tests.support.outage_scan import reference_models_of
    from tests.support.plant_operations import make_plant

    monkeypatch.setattr(timezone, "now", lambda: NOW)
    answering_broker(monkeypatch)
    system, plant = make_plant(monkeypatch)
    recent_forecast(system)
    for phase in DispatcherPhase.values:
        record_dispatch_phase(phase, NOW)
    system.tenant.is_internal = True
    system.tenant.save(update_fields=("is_internal",))
    configuration = plant.current_configuration
    assert configuration is not None
    OutageDetectionScan.objects.create(
        plant=plant,
        configuration=configuration,
        next_scan_at=NOW,
        data_status=DetectionDataStatus.REFERENCE_UNVERIFIED,
        reference_unresolved_reason=OutageReferenceUnresolvedReason.SINGLE_SOURCE_SEASONAL_REFUSED,
        reference_unresolved_configuration=configuration,
        reference_unresolved_models=reference_models_of(configuration),
        reference_unresolved_at=NOW,
    )

    report = delivery_health(NOW, LAG)
    assert report.healthy is True
    assert report.alarms == {}
    assert report.counts["outage_reference_unresolved"] == 0
    assert report.internal_counts["outage_reference_unresolved"] == 1
    assert report.counts["steps_waiting_for_platform_admin"] == 0
    assert report.internal_counts["steps_waiting_for_platform_admin"] == 0


@pytest.mark.django_db(transaction=True)
def test_health_report_keeps_query_budget_with_unresolved_outage_plants_and_skips_ghi_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.incidents.detection_state import (
        DetectionDataStatus,
        OutageDetectionScan,
        OutageReferenceUnresolvedReason,
    )
    from pyracast.metering.models import EpiasConnectionRevision
    from tests.support.meter_periods import meter_source
    from tests.support.outage_reference import make_unbound_plant
    from tests.support.outage_scan import reference_models_of
    from tests.support.plant_operations import make_plant

    monkeypatch.setattr(timezone, "now", lambda: NOW)
    answering_broker(monkeypatch)
    for phase in DispatcherPhase.values:
        record_dispatch_phase(phase, NOW)

    # 2 customer plants (1 metered net-export actionable + 1 unbound advisory with cached GHI)
    sys1, plant1 = make_plant(monkeypatch)
    recent_forecast(sys1)
    meter1 = EpiasConnectionRevision.objects.get(connection=meter_source(plant1, sys1.admin))
    cfg1 = plant1.current_configuration
    assert cfg1 is not None
    OutageDetectionScan.objects.create(
        plant=plant1,
        configuration=cfg1,
        next_scan_at=NOW,
        data_status=DetectionDataStatus.REFERENCE_UNVERIFIED,
        reference_unresolved_reason=OutageReferenceUnresolvedReason.PAIRED_REFERENCE_UNAVAILABLE,
        reference_unresolved_configuration=cfg1,
        reference_unresolved_meter=meter1,
        reference_unresolved_models=reference_models_of(cfg1),
        reference_unresolved_at=NOW,
    )

    h2 = make_unbound_plant(
        monkeypatch, approved_at=NOW - timedelta(days=10), first_day=NOW.date() - timedelta(days=10)
    )
    OutageDetectionScan.objects.create(
        plant=h2.plant,
        configuration=h2.configuration,
        next_scan_at=NOW,
        data_status=DetectionDataStatus.REFERENCE_UNVERIFIED,
        reference_unresolved_reason=OutageReferenceUnresolvedReason.SINGLE_SOURCE_ACCURACY_REFUSED,
        reference_unresolved_configuration=h2.configuration,
        reference_unresolved_models=reference_models_of(h2.configuration),
        reference_unresolved_at=NOW,
        reference_work={"batches": [{"start_hour": NOW.isoformat(), "values": [500.0] * 24}]},
    )

    # 2 internal plants (1 metered advisory + 1 unbound actionable)
    sys3, plant3 = make_plant(monkeypatch, label="internal-metered")
    sys3.tenant.is_internal = True
    sys3.tenant.save(update_fields=("is_internal",))
    meter3 = EpiasConnectionRevision.objects.get(connection=meter_source(plant3, sys3.admin))
    cfg3 = plant3.current_configuration
    assert cfg3 is not None
    OutageDetectionScan.objects.create(
        plant=plant3,
        configuration=cfg3,
        next_scan_at=NOW,
        data_status=DetectionDataStatus.REFERENCE_UNVERIFIED,
        reference_unresolved_reason=OutageReferenceUnresolvedReason.FIT_NOT_ESTABLISHED,
        reference_unresolved_configuration=cfg3,
        reference_unresolved_meter=meter3,
        reference_unresolved_models=reference_models_of(cfg3),
        reference_unresolved_at=NOW,
    )

    h4 = make_unbound_plant(
        monkeypatch,
        approved_at=NOW - timedelta(days=10),
        first_day=NOW.date() - timedelta(days=10),
        admin=h2.admin,
    )
    h4.tenant.is_internal = True
    h4.tenant.save(update_fields=("is_internal",))
    OutageDetectionScan.objects.create(
        plant=h4.plant,
        configuration=h4.configuration,
        next_scan_at=NOW,
        data_status=DetectionDataStatus.REFERENCE_UNVERIFIED,
        reference_unresolved_reason=OutageReferenceUnresolvedReason.SATELLITE_ACCESS_UNAVAILABLE,
        reference_unresolved_configuration=h4.configuration,
        reference_unresolved_models=reference_models_of(h4.configuration),
        reference_unresolved_at=NOW,
    )

    # Warm compiled query cache once, then measure the complete delivery_health call.
    delivery_health(NOW, timedelta(minutes=5))
    with CaptureQueriesContext(connection) as queries:
        report = delivery_health(NOW, timedelta(minutes=5))

    assert report.counts["outage_reference_unresolved"] == 2
    assert report.counts["steps_waiting_for_platform_admin"] == 1
    assert report.internal_counts["outage_reference_unresolved"] == 2
    assert report.internal_counts["steps_waiting_for_platform_admin"] == 1
    assert len(queries) <= 12
    assert not any("reference_work" in q["sql"] for q in queries)
