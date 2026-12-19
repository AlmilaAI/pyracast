import uuid
from datetime import timedelta

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.background.deadlines import LEASE
from pyracast.forecasts.jobs.ready import pending_job_ids
from pyracast.forecasts.models import CollectionJob
from pyracast.method_forecasts.background_admission import ready_production_imports
from pyracast.method_forecasts.models import MethodSlotJob
from pyracast.method_forecasts.scheduler import pending_method_job_ids
from pyracast.notifications.jobs import pending_notification_ids
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.notifications.send_window import PREPARATION_GRACE
from pyracast.orchestration.delivery_health import CHECKS, Window, check, delivery_health, listed
from pyracast.plants import production_import_jobs as import_jobs
from pyracast.plants import production_import_runtime as import_runtime
from pyracast.platform_admin.health import PRESENTATION
from pyracast.update_clock import QUIET_AFTER, QUIET_BEFORE
from tests.support.delivery_health import NOW
from tests.support.domain import make_system
from tests.support.method_issues import neutral_plant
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
    CollectionJob.objects.filter(binding=system.binding).update(available_at=late)
    CollectionJob.objects.create(
        binding=system.binding,
        target_date=NOW.date(),
        scheduled_for=NOW - timedelta(hours=1),
        available_at=late,
        status="running",
        lease_token=uuid.uuid4(),
        lease_expires_at=NOW,
    )
    schedule = ReminderSchedule.objects.create(region=system.region, effective_from=NOW)
    for index, (status, lease) in enumerate((("pending", None), ("sending", NOW))):
        delivery = NotificationDelivery.objects.create(
            schedule=schedule,
            region_revision=system.binding.region_revision,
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
        ("overdue_collections", pending_job_ids(NOW)),
        ("interrupted_collections", pending_job_ids(NOW)),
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
