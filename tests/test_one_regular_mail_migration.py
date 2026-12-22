from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from pyracast.notifications.models import NotificationDelivery as Delivery
from tests.support.method_email import MORNING, TODAY

pytestmark = pytest.mark.django_db(transaction=True)
MINUTE = timedelta(minutes=1)
YESTERDAY = TODAY - timedelta(days=1)
ZONE = ZoneInfo("Europe/Istanbul")
SENT = {"status": "sent", "forecast_kind": "unavailable", "prepared_at": MORNING}
TRANSMITTING = {
    **SENT,
    "status": "sending",
    "transmit_started_at": MORNING,
    "prepared_message": {"kind": "unavailable"},
    "lease_token": uuid4(),
    "lease_expires_at": MORNING,
}
CLAIMED = {"status": "sending", "lease_token": uuid4(), "lease_expires_at": MORNING}
ENDED = ("cancelled", "cancelled_by_settings_change")
# By plant: each regular email's day, send time, stored state and state after the release.
REGULAR: dict[str, list[tuple[date, str, dict[str, Any], tuple[str, str]]]] = {
    "sent": [(TODAY, "09:00", SENT, ("sent", "")), (TODAY, "09:30", {}, ENDED)],
    "transmitting": [
        (TODAY, "09:00", TRANSMITTING, ("sending", "")),
        (TODAY, "09:30", {}, ENDED),
    ],
    "restored": [
        (TODAY, "09:00", {"status": "skipped", "last_error": "restored"}, ("skipped", "restored")),
        (TODAY, "09:30", {}, ENDED),
    ],
    "both open": [
        (TODAY, "09:00", CLAIMED, ENDED),
        (TODAY, "09:30", {"status": "retry"}, ("retry", "")),
    ],
    "one open": [(TODAY, "09:00", {"status": "retry"}, ("retry", ""))],
    "failed": [
        (TODAY, "09:00", {"status": "failed"}, ("failed", "")),
        (TODAY, "09:30", {}, ("pending", "")),
    ],
    "sent yesterday": [
        (YESTERDAY, "23:30", SENT, ("sent", "")),
        (TODAY, "00:30", {}, ("pending", "")),
    ],
}
UPDATES = (
    ("10:00", "12:25", "skipped", "sale", "covered_by_regular_slot", "covered_by_regular_slot"),
    ("12:30", "15:25", "pending", "plan", "covered_by_regular_slot", "no_longer_material"),
    ("12:31", "15:25", "pending", "plan", "deferred_for_regular_slot", ""),
    ("12:32", "15:25", "pending", "plan", "deferred_for_regular_handoff", "deferred_for_handoff"),
)


def local(day: date, clock: str) -> datetime:
    return datetime.combine(day, time.fromisoformat(clock), ZONE).astimezone(UTC)


def test_the_release_keeps_one_regular_email_a_day_and_the_history() -> None:
    leaf = MigrationExecutor(connection).loader.graph.leaf_nodes("notifications")
    before = [("notifications", "0026_updated_forecast_mail")]
    expected: dict[int, tuple[str, str, str]] = {}
    MigrationExecutor(connection).migrate(before)
    try:
        apps = MigrationExecutor(connection).loader.project_state(before).apps
        deliveries = apps.get_model("notifications", "NotificationDelivery").objects

        def schedule_of(name: str) -> Any:
            region = apps.get_model("regions", "Region").objects.create(
                tenant=apps.get_model("accounts", "Tenant").objects.create(name=name),
                name=name,
                latitude=39,
                longitude=32,
                timezone=ZONE.key,
                status="approved",
                revision=1,
                approved_revision=1,
                approved_at=MORNING - timedelta(days=30),
            )
            return apps.get_model("notifications", "ReminderSchedule").objects.create(
                region=region, enabled=True, times=["09:00", "09:30"], effective_from=MORNING
            )

        def add(schedule: Any, at: datetime, **values: object) -> int:
            row = deliveries.create(
                schedule=schedule,
                scheduled_for=at,
                available_at=at,
                preparation_deadline=at + 15 * MINUTE,
                region_revision=1,
                **values,
            )
            return int(row.pk)

        for name, rows in REGULAR.items():
            schedule = schedule_of(name)
            for day, clock, values, state in rows:
                expected[add(schedule, local(day, clock), **values)] = (*state, "")
        for index, (clock, cutoff, status, gate, reason, kept) in enumerate(UPDATES):
            schedule = schedule_of(f"update {index}")
            sent = add(schedule, local(TODAY, "08:00"), **SENT)
            update = add(
                schedule,
                local(TODAY, clock),
                status=status,
                gate=gate,
                target_date=TODAY + timedelta(days=1),
                cutoff_at=local(TODAY, cutoff),
                predecessor_id=sent,
                source_changed_at=local(TODAY, "09:00"),
                update_decision_reason=reason,
            )
            expected |= {sent: ("sent", "", ""), update: (status, "", kept)}
    finally:
        MigrationExecutor(connection).migrate(leaf)
    rows_after = {
        pk: (status, error, reason)
        for pk, status, error, reason in Delivery.objects.values_list(
            "pk", "status", "last_error", "update_decision_reason"
        )
    }
    assert rows_after == expected
