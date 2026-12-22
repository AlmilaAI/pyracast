from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from pyracast.notifications.models import NotificationDelivery as Delivery
from tests.support.method_email import MORNING, TODAY

pytestmark = pytest.mark.django_db(transaction=True)
MINUTE = timedelta(minutes=1)


def test_the_release_keeps_history_and_ends_open_earlier_send_times() -> None:
    zone = ZoneInfo("Europe/Istanbul")

    def local(day: date, clock: str) -> datetime:
        return datetime.combine(day, time.fromisoformat(clock), zone).astimezone(UTC)

    leaf = [("notifications", "0027_one_regular_forecast_mail")]
    before = [("notifications", "0026_updated_forecast_mail")]
    MigrationExecutor(connection).migrate(before)
    try:
        apps = MigrationExecutor(connection).loader.project_state(before).apps
        region = apps.get_model("regions", "Region").objects.create(
            tenant=apps.get_model("accounts", "Tenant").objects.create(name="W"),
            name="Plant",
            latitude=39,
            longitude=32,
            timezone=zone.key,
            status="approved",
            revision=1,
            approved_revision=1,
            approved_at=MORNING - timedelta(days=30),
        )
        schedule = apps.get_model("notifications", "ReminderSchedule").objects.create(
            region=region, enabled=True, times=["09:00", "09:30"], effective_from=MORNING
        )
        deliveries = apps.get_model("notifications", "NotificationDelivery").objects

        def add(at: datetime, status: str, **values: object) -> int:
            row = deliveries.create(
                schedule=schedule,
                scheduled_for=at,
                available_at=at,
                preparation_deadline=at + 15 * MINUTE,
                region_revision=1,
                status=status,
                **values,
            )
            return int(row.pk)

        sent = add(local(TODAY, "08:00"), "sent", forecast_kind="unavailable", prepared_at=MORNING)
        waiting = add(local(TODAY, "09:00"), "retry")
        regular = add(local(TODAY, "09:30"), "pending")
        updates = [
            add(
                local(TODAY, clock),
                status,
                gate=gate,
                target_date=TODAY + timedelta(days=1),
                cutoff_at=local(TODAY, cutoff),
                predecessor_id=sent,
                source_changed_at=local(TODAY, "09:00"),
                update_decision_reason=reason,
            )
            for clock, cutoff, status, gate, reason in (
                ("10:00", "12:25", "skipped", "sale", "covered_by_regular_slot"),
                ("12:30", "15:25", "pending", "plan", "deferred_for_regular_slot"),
            )
        ]
    finally:
        MigrationExecutor(connection).migrate(leaf)
    rows = {
        pk: (status, error, reason)
        for pk, status, error, reason in Delivery.objects.values_list(
            "pk", "status", "last_error", "update_decision_reason"
        )
    }
    assert rows == {
        sent: ("sent", "", ""),
        waiting: ("cancelled", "cancelled_by_settings_change", ""),
        regular: ("pending", "", ""),
        updates[0]: ("skipped", "", "no_longer_material"),
        updates[1]: ("pending", "", ""),
    }
