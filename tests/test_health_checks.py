import uuid
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.background.deadlines import LEASE
from pyracast.hosted_weather.models import MorningOpportunityStatus
from pyracast.method_forecasts.background_admission import ready_production_imports
from pyracast.method_forecasts.models import MethodCheck, MethodSlotJob, SlotPhase, SlotStatus
from pyracast.method_forecasts.morning_schedule import opportunity
from pyracast.method_forecasts.scheduler import pending_method_job_ids
from pyracast.notifications.jobs import pending_notification_ids
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.notifications.send_window import PREPARATION_GRACE
from pyracast.openmeteo.access import Mode
from pyracast.openmeteo.series import Point
from pyracast.orchestration.delivery_health import (
    CHECKS,
    HealthReport,
    Window,
    check,
    delivery_health,
    listed,
)
from pyracast.plants import production_import_jobs as import_jobs
from pyracast.plants import production_import_runtime as import_runtime
from pyracast.plants.capacity import StorageSpec, capacity_rows
from pyracast.plants.layout import LAYOUT_REFUSALS
from pyracast.plants.models import Plant
from pyracast.platform_admin.health import PRESENTATION, summarize_health
from pyracast.regions.models import Region
from pyracast.update_clock import QUIET_AFTER, QUIET_BEFORE
from tests.support.customer_ranks import mail_to, only_pyracast_looks
from tests.support.delivery_health import NOW, dispatched
from tests.support.domain import make_system
from tests.support.method_email import issue
from tests.support.method_issues import (
    capacity_of,
    enrol_capacity,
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
    MethodSlotJob.objects.create(plant=plant, slot_at=late, available_at=late)
    MethodSlotJob.objects.create(
        plant=plant,
        slot_at=late - timedelta(hours=1),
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


@pytest.mark.django_db(transaction=True)
def test_delayed_shadow_updates_respects_grace_terminal_states_compiled_parity_and_morning_alarms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.method_forecasts.scheduler import SHADOW_DUE_AFTER

    due_after = SHADOW_DUE_AFTER
    assert due_after == timedelta(minutes=60)
    morning_ref = datetime(2026, 12, 20, 5, 40, tzinfo=UTC)
    shadow_slot = datetime(2026, 12, 20, 10, 15, tzinfo=UTC)
    system, plant = neutral_plant(monkeypatch)
    Region.objects.filter(pk=system.region.pk).update(approved_at=morning_ref - timedelta(days=4))
    facts = enroll(system, plant, monkeypatch, at=morning_ref - timedelta(days=4))
    mail_to(plant, effective_from=morning_ref + timedelta(days=7))
    issue(facts, date(2026, 12, 20), morning_ref, 10.0)
    issue(facts, date(2026, 12, 21), morning_ref, 10.0)
    MethodSlotJob.objects.create(
        plant=plant,
        slot_at=morning_ref,
        phase=SlotPhase.WINDOW,
        available_at=morning_ref,
        status=SlotStatus.SUCCEEDED,
        finished_at=morning_ref + timedelta(minutes=5),
    )

    def report_at(at: datetime) -> HealthReport:
        dispatched(at)
        return delivery_health(at, LAG)

    # (a) Before 10:15 + SHADOW_DUE_AFTER (11:14:59 UTC): not delayed.
    before_grace = shadow_slot + SHADOW_DUE_AFTER - timedelta(seconds=1)
    before = report_at(before_grace)
    assert before.counts["delayed_shadow_updates"] == 0
    assert listed(check("delayed_shadow_updates"), Window(before_grace, LAG)).count() == 0

    # (b) At and after 11:15:00 UTC: missing job surfaces delayed_shadow_updates = 1, no alarm.
    for due_at in (
        shadow_slot + SHADOW_DUE_AFTER,
        shadow_slot + SHADOW_DUE_AFTER + timedelta(minutes=5),
    ):
        missing = report_at(due_at)
        assert missing.counts["delayed_shadow_updates"] == 1
        assert missing.alarms == {}
        assert missing.healthy is True
        assert list(
            listed(check("delayed_shadow_updates"), Window(due_at, LAG)).values_list(
                "pk", flat=True
            )
        ) == [system.region.pk]
        summary = summarize_health(missing)
        assert [(c.key, c.category, c.count) for c in summary.checks] == [
            ("delayed_shadow_updates", "delay", 1)
        ]

    rows = capacity_rows(capacity_of(plant))
    battery = replace(rows[-1], entry=3, storage=StorageSpec(present=True))
    for days_before, delayed in ((1, 1), (0, 0)):
        first_day = shadow_slot.date() + timedelta(days=days_before)
        held = (*rows, replace(battery, first_day=first_day))
        enrol_capacity(plant, system.admin, morning_ref, held)
        assert report_at(due_at).counts["delayed_shadow_updates"] == delayed
    enrol_capacity(plant, system.admin, morning_ref, rows)

    # Every open, retryable, failed-retryable, and post-midnight stale/superseded pair the
    # shadow runtime writes surfaces delayed_shadow_updates without tripping morning method alarms.
    at_check = shadow_slot + SHADOW_DUE_AFTER + timedelta(minutes=5)
    for case_at, job_fields in (
        (
            at_check,
            {"status": SlotStatus.PENDING, "available_at": shadow_slot, "last_error": ""},
        ),
        (
            at_check,
            {
                "status": SlotStatus.RUNNING,
                "available_at": shadow_slot,
                "lease_token": uuid.uuid4(),
                "lease_expires_at": at_check - timedelta(minutes=1),
                "last_error": "",
            },
        ),
        *(
            (
                at_check,
                {
                    "status": SlotStatus.RETRY,
                    "available_at": shadow_slot + timedelta(minutes=10),
                    "last_error": code,
                },
            )
            for code in ("method_error", "compute_budget", "access_missing", "weather_withdrawn")
        ),
        *(
            (
                at_check,
                {
                    "status": SlotStatus.FAILED,
                    "available_at": shadow_slot,
                    "last_error": code,
                    "finished_at": at_check - timedelta(minutes=1),
                },
            )
            for code in ("attempts_exhausted", "method_error", "compute_budget", "access_missing")
        ),
        (
            datetime(2026, 12, 20, 21, 5, tzinfo=UTC),
            {
                "status": SlotStatus.STALE,
                "available_at": shadow_slot,
                "last_error": "superseded",
                "finished_at": datetime(2026, 12, 20, 21, 0, tzinfo=UTC),
            },
        ),
    ):
        MethodSlotJob.objects.filter(plant=plant, phase=SlotPhase.SHADOW).delete()
        MethodSlotJob.objects.create(
            plant=plant, slot_at=shadow_slot, phase=SlotPhase.SHADOW, **job_fields
        )
        rep = report_at(case_at)
        assert rep.counts["delayed_shadow_updates"] == 1, job_fields
        assert rep.alarms == {}, job_fields
        assert rep.counts["overdue_method_jobs"] == 0, job_fields
        assert rep.counts["interrupted_method_jobs"] == 0, job_fields
        assert rep.counts["failed_method_jobs"] == 0, job_fields
        # Compiled counts match listed() across every check including delayed_shadow_updates.
        window = Window(case_at, LAG)
        for item in CHECKS:
            assert rep.counts[item.key] == listed(item, window).count(), (item.key, job_fields)

    # (c) Every clean terminal pair the shadow runtime writes clears delayed_shadow_updates.
    for clean_status, clean_error in (
        (SlotStatus.SUCCEEDED, ""),
        (SlotStatus.NO_NEW_RUN, ""),
        (SlotStatus.NO_NEW_RUN, "no_baseline"),
        *((SlotStatus.FAILED, code) for code in LAYOUT_REFUSALS),
        (SlotStatus.FAILED, "no_configuration"),
        (SlotStatus.FAILED, "facts_incomplete"),
        (SlotStatus.STALE, "region_changed"),
        (SlotStatus.STALE, "schedule_changed"),
        (SlotStatus.STALE, "waiting_for_weather"),
    ):
        MethodSlotJob.objects.filter(plant=plant, phase=SlotPhase.SHADOW).delete()
        MethodSlotJob.objects.create(
            plant=plant,
            slot_at=shadow_slot,
            phase=SlotPhase.SHADOW,
            available_at=shadow_slot,
            finished_at=shadow_slot + timedelta(minutes=5),
            status=clean_status,
            last_error=clean_error,
        )
        rep = report_at(at_check)
        assert rep.counts["delayed_shadow_updates"] == 0, (clean_status, clean_error)
        assert listed(check("delayed_shadow_updates"), Window(at_check, LAG)).count() == 0
# Run once beside this change.
