import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.background.deadlines import LEASE
from pyracast.hosted_weather.models import MorningOpportunityStatus
from pyracast.method_forecasts.background_admission import ready_production_imports
from pyracast.method_forecasts.models import MethodCheck, MethodSlotJob, SlotStatus
from pyracast.method_forecasts.morning_schedule import opportunity
from pyracast.method_forecasts.scheduler import pending_method_job_ids
from pyracast.notifications.jobs import pending_notification_ids
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.notifications.send_window import PREPARATION_GRACE
from pyracast.openmeteo.access import Mode
from pyracast.openmeteo.series import Point
from pyracast.orchestration.delivery_health import (
    CHECKS,
    Window,
    check,
    delivery_health,
    listed,
)
from pyracast.plants import production_import_jobs as import_jobs
from pyracast.plants import production_import_runtime as import_runtime
from pyracast.plants.models import Plant
from pyracast.platform_admin.health import PRESENTATION
from pyracast.regions.models import Region
from pyracast.update_clock import QUIET_AFTER, QUIET_BEFORE, morning_of
from tests.support.customer_ranks import only_pyracast_looks
from tests.support.delivery_health import NOW
from tests.support.domain import make_system
from tests.support.method_email import issue
from tests.support.method_issues import (
    enroll,
    neutral_plant,
    pending_slot,
)
from tests.support.notifications import freeze
from tests.support.plant_operations import make_plant

LAG = timedelta(minutes=5)


def test_the_console_presents_every_check_that_can_turn_the_report_unhealthy() -> None:
    keys = {item.key for item in CHECKS}

    assert len(keys) == len(CHECKS)
    assert {item.key for item in CHECKS if item.alarm} <= set(PRESENTATION) <= keys


def test_an_unknown_check_is_refused() -> None:
    with pytest.raises(KeyError):
        check("not_a_check")


@pytest.mark.django_db(transaction=True)
def test_overdue_and_interrupted_jobs_are_jobs_their_owners_publish() -> None:
    system = make_system(approved=True)
    late = NOW - LAG - timedelta(seconds=1)
    schedule = ReminderSchedule.objects.create(region=system.region, effective_from=NOW)
    for index, (status, lease) in enumerate((("pending", None), ("sending", NOW))):
        delivery = NotificationDelivery.objects.create(
            schedule=schedule,
            region_revision=system.region.revision,
            scheduled_for=late - timedelta(minutes=index),
            preparation_deadline=late + PREPARATION_GRACE,
            available_at=late,
            status=status,
            lease_token=None if lease is None else uuid.uuid4(),
            lease_expires_at=lease,
            prepared_message={"format": "plain", "subject": "Forecast", "body": "Forecast"},
            forecast_kind="current",
            forecast_complete=True,
            prepared_at=late,
        )
        freeze(delivery, ["recipient@example.com"])
    window = Window(NOW, LAG)
    report = delivery_health(NOW, LAG)

    for key, ready in (
        ("overdue_notifications", pending_notification_ids(NOW)),
        ("interrupted_notifications", pending_notification_ids(NOW)),
    ):
        rows = set(listed(check(key), window).values_list("pk", flat=True))
        assert len(rows) == report.counts[key] == 1, key
        assert rows <= set(ready), key


@pytest.mark.django_db(transaction=True)
def test_listed_morning_updates_are_jobs_the_dispatcher_publishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, plant = neutral_plant(monkeypatch)
    late = NOW - LAG - timedelta(seconds=1)
    morning = morning_of(NOW)
    MethodSlotJob.objects.create(plant=plant, slot_at=morning, available_at=late)
    MethodSlotJob.objects.create(
        plant=plant,
        slot_at=morning - timedelta(days=1),
        available_at=late,
        status="running",
        lease_token=uuid.uuid4(),
        lease_expires_at=NOW,
    )
    published = set(
        MethodSlotJob.objects.filter(pk__in=pending_method_job_ids(NOW)).values_list(
            "plant__region_id", flat=True
        )
    )
    window = Window(NOW, LAG)
    report = delivery_health(NOW, LAG)

    for key in ("overdue_method_jobs", "interrupted_method_jobs"):
        regions = set(listed(check(key), window).values_list("pk", flat=True))
        assert len(regions) == report.counts[key] == 1, key
        assert regions <= published, key


def _forecast_ended(plant: Plant, morning: datetime, at: datetime) -> None:
    MethodSlotJob.objects.create(
        plant=plant,
        slot_at=morning,
        available_at=morning,
        status=SlotStatus.SUCCEEDED,
        finished_at=at,
    )


def _check_ended_before_the_next(plant: Plant, morning: datetime, at: datetime) -> None:
    job = MethodSlotJob.objects.create(
        plant=plant, slot_at=morning, available_at=at + timedelta(hours=1), status=SlotStatus.RETRY
    )
    MethodCheck.objects.create(
        job=job,
        check_at=morning,
        started_at=morning,
        finished_at=at,
        runs=[],
        issued=[],
        late_days=[],
        meter_day_complete=True,
    )


def _weather_look_ended(plant: Plant, morning: datetime, at: datetime) -> None:
    region = plant.region
    look = opportunity(
        Point(region.latitude, region.longitude), Mode.PAID, region.timezone, morning, morning
    )
    look.status = MorningOpportunityStatus.SEALED
    look.started_at = look.snapshot_at = morning
    look.sealed_at = at
    look.weather_ids, look.runs, look.outcomes = [], [], {}
    look.all_gates_settled = True
    look.save()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "work_ended", [_forecast_ended, _check_ended_before_the_next, _weather_look_ended]
)
def test_a_forecast_nobody_looks_at_is_late_only_once_the_morning_stands_still(
    monkeypatch: pytest.MonkeyPatch, work_ended: Callable[[Plant, datetime, datetime], None]
) -> None:
    morning = datetime(2026, 11, 12, 5, 40, tzinfo=UTC)
    served, silent, visible = plants = [
        neutral_plant(monkeypatch, label=label) for label in ("served", "silent", "visible")
    ]
    only_pyracast_looks(silent[0])
    for system, plant in plants:
        facts = enroll(system, plant, monkeypatch, at=morning - timedelta(days=4))
        issue(facts, morning.date(), morning - timedelta(days=1), 10.0)
        if plant == served[1]:
            issue(facts, morning.date() + timedelta(days=1), morning, 10.0)
    Region.objects.update(approved_at=morning - timedelta(days=5))
    late = morning + timedelta(minutes=40)
    pending_slot(silent[1], morning)
    pending_slot(visible[1], morning)
    work_ended(served[1], morning, late)

    def counts(at: datetime) -> tuple[int, int, int]:
        found = delivery_health(at, LAG)
        return (
            found.counts["overdue_method_jobs"],
            found.counts["tomorrow_missing"],
            found.silent_counts["tomorrow_missing"],
        )

    assert counts(late) == (1, 1, 0)
    assert counts(late + LAG + timedelta(seconds=1)) == (2, 1, 1)


@pytest.mark.django_db(transaction=True)
def test_listed_production_imports_are_jobs_the_dispatcher_publishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = b"Start,End,MW\n2026-11-01 12:00,2026-11-01 13:00,10\n"
    sys_over, plant_over = make_plant(monkeypatch, label="imp-over")
    sys_int, plant_int = make_plant(monkeypatch, label="imp-int")
    upload_at = NOW - QUIET_BEFORE - QUIET_AFTER - LEASE - LAG - timedelta(seconds=1)
    monkeypatch.setattr(timezone, "now", lambda: upload_at)
    import_jobs.upload(
        Member(sys_over.member),
        sys_over.tenant.pk,
        sys_over.region.pk,
        plant_over.pk,
        SimpleUploadedFile("overdue.csv", payload),
    )
    claim_at = NOW - LEASE
    monkeypatch.setattr(timezone, "now", lambda: claim_at)
    interrupted, _ = import_jobs.upload(
        Member(sys_int.member),
        sys_int.tenant.pk,
        sys_int.region.pk,
        plant_int.pk,
        SimpleUploadedFile("interrupted.csv", payload),
    )
    assert (
        import_runtime.claim_import(
            interrupted.pk,
            admit_background=lambda *_: True,
            mark_served=lambda *_: None,
        )
        is not None
    )
    published = set(ready_production_imports(NOW).values_list("pk", flat=True))
    window = Window(NOW, LAG)
    report = delivery_health(NOW, LAG)

    for key in ("overdue_production_imports", "interrupted_production_imports"):
        rows = set(listed(check(key), window).values_list("pk", flat=True))
        assert len(rows) == report.counts[key] == 1, key
        assert rows <= published, key
