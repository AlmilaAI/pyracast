import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from django.db.models import F, QuerySet

from pyracast.metering.models import EpiasCollectionJob
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.notifications.send_window import PREPARATION_GRACE
from pyracast.orchestration.delivery_health import TABLES, Window, check, delivery_health, listed
from pyracast.regions.models import Region, RegionStatus
from pyracast.regions.review import set_review_status
from tests.support.domain import System, make_system
from tests.support.metering import connected
from tests.support.notifications import store

pytestmark = pytest.mark.django_db(transaction=True)
NOW = datetime(2026, 11, 15, 12, tzinfo=UTC)
LAG = timedelta(minutes=5)
RECENT = NOW - timedelta(days=1)
BEFORE = timedelta(microseconds=1)
RENDERED = {"format": "plain", "subject": "Forecast", "body": "Forecast"}


def listed_for(issue: str, lag: timedelta = LAG) -> QuerySet[Any]:
    return listed(check(issue), Window(NOW, lag))


def another_region(system: System, name: str) -> Region:
    region = Region.objects.create(
        tenant=system.tenant,
        name=name,
        latitude=40 + Region.objects.count() / 100,
        longitude=29,
        timezone="Europe/Istanbul",
    )
    set_review_status(region, RegionStatus.APPROVED, now=NOW)
    return region


def delivery(
    schedule: ReminderSchedule,
    status: str,
    *,
    scheduled: datetime = NOW,
    available: datetime = NOW,
    lease: datetime | None = None,
    error: str = "",
    kind: str = "",
    complete: bool | None = None,
    attempts: int = 0,
) -> NotificationDelivery:
    count = NotificationDelivery.objects.count()
    region = Region.objects.create(
        tenant_id=schedule.region.tenant_id,
        name=f"Delivery {count}",
        latitude=-40 - count / 100,
        longitude=29,
        timezone="Europe/Istanbul",
        deleted_at=schedule.region.deleted_at,
    )
    return NotificationDelivery.objects.create(
        schedule=ReminderSchedule.objects.create(region=region, effective_from=NOW),
        region_revision=region.revision,
        scheduled_for=scheduled,
        preparation_deadline=scheduled + PREPARATION_GRACE,
        available_at=available,
        status=status,
        attempts=attempts,
        lease_token=None if lease is None else uuid.uuid4(),
        lease_expires_at=lease,
        last_error=error,
        prepared_message=RENDERED if kind else None,
        forecast_kind=kind,
        forecast_complete=complete,
        prepared_at=scheduled if kind else None,
    )


@pytest.mark.parametrize(
    "issue",
    [
        "overdue_notifications",
        "interrupted_notifications",
        "failed_notifications",
        "missed_notifications",
        "unavailable_forecasts",
        "partial_forecasts",
        "mail_authentication_failures",
        "paused_notifications",
    ],
)
def test_notification_filters_match_counter_boundaries_across_schedules(
    issue: str,
) -> None:
    system = make_system(approved=True)
    schedule = ReminderSchedule.objects.create(region=system.region, effective_from=NOW)
    rows = {
        "pending": delivery(schedule, "pending", available=NOW - LAG - BEFORE),
        "retry": delivery(schedule, "retry", available=NOW - LAG - BEFORE),
        "cutoff": delivery(schedule, "pending", available=NOW - LAG),
        "expired_lease": delivery(schedule, "sending", lease=NOW, kind="current", complete=True),
        "live_lease": delivery(
            schedule, "sending", lease=NOW + BEFORE, kind="current", complete=True
        ),
        "failed": delivery(schedule, "failed", scheduled=RECENT),
        "uncertain": delivery(schedule, "uncertain"),
        "refused_often": delivery(schedule, "retry", error="mail_not_sent", attempts=8),
        "refused": delivery(schedule, "retry", error="mail_not_sent", attempts=7),
        "forbidden": delivery(schedule, "retry", error="mail_sender_forbidden"),
        "old_failed": delivery(schedule, "failed", scheduled=RECENT - BEFORE),
        "missed": delivery(schedule, "skipped", error="missed_schedule"),
        "deadline": delivery(schedule, "failed", error="delivery_deadline_exceeded"),
        "ignored_error": delivery(schedule, "sent", error="missed_schedule"),
        "old_missed": delivery(
            schedule, "skipped", scheduled=RECENT - BEFORE, error="missed_schedule"
        ),
        "partial": delivery(schedule, "sent", scheduled=RECENT, kind="current", complete=False),
        "complete": delivery(schedule, "sent", kind="current", complete=True),
        "missing": delivery(schedule, "sent", kind="unavailable"),
        "auth": delivery(schedule, "retry", error="mail_credentials_rejected"),
        "revoked": delivery(schedule, "failed", error="mail_authorization_revoked"),
        "old_auth": delivery(
            schedule, "retry", scheduled=RECENT - BEFORE, error="mail_credentials_rejected"
        ),
        "old_missing": delivery(
            schedule,
            "sent",
            scheduled=RECENT - BEFORE,
            kind="unavailable",
        ),
        "over_limit": delivery(schedule, "skipped", error="recipient_limit_exceeded"),
        "no_recipients": delivery(schedule, "skipped", scheduled=RECENT, error="no_recipients"),
        "invalid": delivery(schedule, "skipped", error="invalid_recipient"),
        "old_paused": delivery(
            schedule, "skipped", scheduled=RECENT - BEFORE, error="no_recipients"
        ),
    }
    for _ in range(25):
        delivery(schedule, "sent")
    deleted = another_region(system, "Deleted")
    deleted.deleted_at = NOW
    deleted.save(update_fields=["deleted_at"])
    deleted_schedule = ReminderSchedule.objects.create(region=deleted, effective_from=NOW)
    delivery(deleted_schedule, "failed")
    names = {
        "overdue_notifications": ("pending", "retry"),
        "interrupted_notifications": ("expired_lease",),
        "failed_notifications": (
            "failed",
            "uncertain",
            "refused_often",
            "deadline",
            "revoked",
        ),
        "missed_notifications": ("missed", "deadline"),
        "unavailable_forecasts": ("missing",),
        "partial_forecasts": ("partial",),
        "mail_authentication_failures": ("auth", "revoked", "forbidden"),
        "paused_notifications": ("over_limit", "no_recipients", "invalid"),
    }[issue]
    assert set(listed_for(issue).order_by("-id")[:20].values_list("pk", flat=True)) == {
        rows[name].pk for name in names
    }
    assert listed_for(issue).count() == delivery_health(NOW, LAG).counts[issue]
    assert TABLES["deliveries"]().count() == len(rows) + 25
    assert listed_for("overdue_notifications", timedelta(minutes=6)).count() == 0


@pytest.mark.parametrize("issue", ["overdue_metering", "interrupted_metering", "failed_metering"])
def test_metering_filters_match_counter_boundaries_and_find_failures_behind_new_successes(
    monkeypatch: pytest.MonkeyPatch, issue: str
) -> None:
    _, plant, epias = connected(monkeypatch)
    template = EpiasCollectionJob.objects.first()
    assert template is not None
    EpiasCollectionJob.objects.all().delete()

    def metering(
        status: str,
        *,
        scheduled: datetime = NOW,
        available: datetime = NOW,
        lease: datetime | None = None,
    ) -> EpiasCollectionJob:
        return EpiasCollectionJob.objects.create(
            connection=epias,
            plant=plant,
            configuration=template.configuration,
            connection_revision=epias.revision,
            provider_plant={},
            target_date=NOW.date() - timedelta(days=EpiasCollectionJob.objects.count()),
            scheduled_for=scheduled,
            available_at=available,
            status=status,
            lease_token=None if lease is None else uuid.uuid4(),
            lease_expires_at=lease,
        )

    rows = {
        "pending": metering("pending", available=NOW - LAG - BEFORE),
        "cutoff": metering("pending", available=NOW - LAG),
        "expired_lease": metering("running", lease=NOW),
        "live_lease": metering("running", lease=NOW + BEFORE),
        "failed": metering("failed", scheduled=RECENT),
        "old_failed": metering("failed", scheduled=RECENT - BEFORE),
        "future_failed": metering("failed", scheduled=NOW + timedelta(hours=1)),
    }
    for _ in range(25):
        metering("succeeded")
    names = {
        "overdue_metering": ("pending",),
        "interrupted_metering": ("expired_lease",),
        "failed_metering": ("failed", "future_failed"),
    }[issue]
    assert set(listed_for(issue).order_by("-id")[:20].values_list("pk", flat=True)) == {
        rows[name].pk for name in names
    }
    assert listed_for(issue).count() == delivery_health(NOW, LAG).counts[issue]
    assert TABLES["metering"]().count() == len(rows) + 25
    assert listed_for("overdue_metering", timedelta(minutes=6)).count() == 0
    Region.objects.filter(pk=plant.region_id).update(deleted_at=NOW)
    assert not listed_for(issue).exists()
    assert not TABLES["metering"]().exists()


@pytest.mark.parametrize("recipients", [["invalid"], ["recipient@example.com", "invalid"]])
def test_invalid_recipient_filter_requires_current_approval_and_an_enabled_schedule(
    recipients: list[str],
) -> None:
    system = make_system(approved=True)
    target = ReminderSchedule.objects.create(region=system.region, effective_from=NOW, enabled=True)
    store(target, recipients)
    disabled = another_region(system, "Disabled schedule")
    store(
        ReminderSchedule.objects.create(region=disabled, effective_from=NOW, enabled=False),
        ["invalid"],
    )
    another_plant = another_region(system, "Another plant")
    store(
        ReminderSchedule.objects.create(region=another_plant, effective_from=NOW, enabled=True),
        ["invalid"],
    )
    valid = another_region(system, "Valid")
    store(
        ReminderSchedule.objects.create(region=valid, effective_from=NOW, enabled=True),
        ["recipient@example.com"],
    )
    matches = listed_for("invalid_reminder_recipients")
    assert set(matches.values_list("pk", flat=True)) == {system.region.pk, another_plant.pk}
    assert matches.count() == delivery_health(NOW, LAG).counts["invalid_reminder_recipients"]
    store(target, [])
    assert set(listed_for("invalid_reminder_recipients").values_list("pk", flat=True)) == {
        another_plant.pk
    }
    assert delivery_health(NOW, LAG).counts["invalid_reminder_recipients"] == 1

    Region.objects.filter(pk=another_plant.pk).update(revision=F("revision") + 1)
    assert not listed_for("invalid_reminder_recipients").exists()
# Run once beside this change.
