import json
from datetime import datetime, timedelta

import pytest
from django.core.management import CommandError, call_command
from django.utils import timezone

from pyracast.forecasts.models import CollectionJob, DispatcherPhase, DispatcherStatus
from pyracast.metering.models import EpiasJobError, EpiasJobStatus, OfficialScheduleJob
from pyracast.notifications.models import ReminderSchedule
from pyracast.orchestration.delivery_health import CHECKS, delivery_health
from pyracast.plants.models import Plant
from tests.support.command_output import process_streams
from tests.support.delivery_health import NOW, answering_broker, dispatched, recent_forecast
from tests.support.domain import System, make_system
from tests.support.notifications import store
from tests.support.official_schedule_jobs import TODAY, JobProvider, manual_mapping
from tests.support.official_schedule_jobs import setup as setup
from tests.support.restore_hold import hold

# Operators and scripts read these keys of the printed report: keys may be added, but none of
# these is removed, renamed or retyped.
COUNTERS = (
    "invalid_reminder_recipients",
    "meter_identity_contradictions",
    "tomorrow_missing",
    "forecasts_stopped",
    "regular_mail_not_planned",
    "full_stops_not_checked",
    "meter_days_missing",
    "forecast_version_worse",
    "morning_weather_late",
    "weather_unreadable",
    "weather_history_stopped",
    "weather_history_no_data",
    "weather_history_load_limit",
    "weather_grid_cell_changed",
    "unvalidated_provider_credentials",
    "regions_without_recent_forecasts",
    "provider_cooldowns",
    "blocked_provider_credentials",
    "weather_key_refused",
    "market_response_changed",
    "open_market_incidents",
    "paused_market_incidents",
    "overdue_market_acquisitions",
    "interrupted_market_acquisitions",
    "missing_market_prices",
    "official_schedule_incidents",
    "stopped_official_schedule_incidents",
    "official_schedule_capacity_refused",
    "overdue_method_jobs",
    "interrupted_method_jobs",
    "failed_method_jobs",
    "overdue_collections",
    "interrupted_collections",
    "failed_collections",
    "overdue_notifications",
    "interrupted_notifications",
    "failed_notifications",
    "missed_notifications",
    "unavailable_forecasts",
    "partial_forecasts",
    "unchecked_outage_notifications",
    "mail_authentication_failures",
    "overdue_outbound_mail",
    "failed_outbound_mail",
    "uncertain_outbound_mail",
    "overdue_metering",
    "interrupted_metering",
    "failed_metering",
    "overdue_production_imports",
    "interrupted_production_imports",
    "failed_production_imports",
    "saved_forecast_notifications",
    "paused_notifications",
    "delayed_shadow_updates",
    "failed_forecast_updates",
)


def printed_report(monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, object], bool]:
    monkeypatch.setattr(
        "pyracast.orchestration.management.commands.check_delivery_health.timezone.now", lambda: NOW
    )
    answering_broker(monkeypatch)
    with process_streams() as (output, _):
        try:
            call_command("check_delivery_health")
        except CommandError:
            failed = True
        else:
            failed = False
    printed = output.getvalue()
    assert printed.endswith("\n")
    assert printed.count("\n") == 1
    report = json.loads(printed)
    assert list(report) == sorted(report)
    return report, failed


def assert_contract(report: dict[str, object], failed: bool) -> None:
    assert type(report["healthy"]) is bool
    assert report["healthy"] is not failed
    assert isinstance(report["checked_at"], str)
    assert datetime.fromisoformat(report["checked_at"]) == NOW
    phases = report["unhealthy_dispatch_phases"]
    assert isinstance(phases, list)
    assert set(phases) <= set(DispatcherPhase.values)
    assert all(type(phase) is str for phase in phases)
    for key in ("missing_queues", "unconsumed_queues"):
        queues = report[key]
        assert isinstance(queues, list), key
        assert all(type(queue) is str for queue in queues), key
    for key in COUNTERS:
        value = report[key]
        assert type(value) is int, key
        assert value >= 0, key
    # The host watchdog names these in its alert; the counts of the other checks stay here.
    held = {"restore_hold": 1} if report["restore_hold"] is not None else {}
    assert (
        report["alarms"]
        == {item.key: report[item.key] for item in CHECKS if item.alarm and report[item.key]} | held
    )


@pytest.mark.django_db(transaction=True)
def test_the_printed_report_keeps_every_key_with_its_type_on_an_empty_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report, failed = printed_report(monkeypatch)

    assert_contract(report, failed)
    assert failed is True
    assert report["unhealthy_dispatch_phases"] == list(DispatcherPhase.values)
    assert all(report[key] == 0 for key in COUNTERS)


@pytest.mark.django_db(transaction=True)
def test_the_printed_report_keeps_every_key_with_its_type_on_degraded_and_healthy_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = make_system(approved=True)
    recent_forecast(system)
    for phase in DispatcherPhase.values:
        DispatcherStatus.objects.update_or_create(
            phase=phase, defaults={"attempted_at": NOW, "succeeded_at": NOW, "last_error": ""}
        )
    report, failed = printed_report(monkeypatch)
    assert_contract(report, failed)
    assert failed is False
    assert report["unhealthy_dispatch_phases"] == []

    store(
        ReminderSchedule.objects.create(region=system.region, enabled=True, effective_from=NOW),
        ["not-an-address"],
    )
    CollectionJob.objects.create(
        binding=system.binding,
        target_date=NOW.date(),
        scheduled_for=NOW - timedelta(hours=3),
        available_at=NOW - timedelta(hours=3),
    )
    system.account.request_blocked_until = NOW + timedelta(minutes=1)
    system.account.save(update_fields=("request_blocked_until",))
    report, failed = printed_report(monkeypatch)

    assert_contract(report, failed)
    assert failed is True
    assert report["invalid_reminder_recipients"] == 1
    assert report["overdue_collections"] == 1
    assert report["provider_cooldowns"] == 1


@pytest.mark.django_db(transaction=True)
def test_a_final_plan_job_does_not_change_delivery_health(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, _ = setup
    mapping = manual_mapping(system, plant)
    recent_forecast(system)
    for phase in DispatcherPhase.values:
        DispatcherStatus.objects.update_or_create(
            phase=phase, defaults={"attempted_at": NOW, "succeeded_at": NOW, "last_error": ""}
        )
    before = delivery_health(NOW)
    assert before.healthy
    OfficialScheduleJob.objects.create(
        mapping=mapping,
        target_date=TODAY,
        available_at=NOW,
        status=EpiasJobStatus.FAILED,
        last_error=EpiasJobError.PROVIDER_FAILURE,
        attempts=3,
        automatic_returns=3,
    )
    after = delivery_health(NOW)
    assert after.healthy
    assert after == before
    assert set(COUNTERS) <= after.counts.keys()


@pytest.mark.django_db(transaction=True)
def test_the_printed_report_names_a_standing_restore_hold_beside_every_other_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = make_system(approved=True)
    recent_forecast(system)
    dispatched()
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    recovery = hold()

    report, failed = printed_report(monkeypatch)

    assert failed is True
    assert_contract(report, failed)
    assert report["alarms"] == {"restore_hold": 1}
    assert report["restore_hold"] == {
        "recovery": recovery,
        "held_since": NOW.isoformat(),
        "restored_at": NOW.isoformat(),
    }
