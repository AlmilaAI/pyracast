from datetime import timedelta
from typing import Any

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from pyracast.notifications.models import NotificationDelivery
from pyracast.plants.models import MethodIssue, Plant, PlantMethodFacts
from tests.support.domain import NOW, System
from tests.support.method_email import method_email as method_email
from tests.support.method_issues import capacity_of
from tests.support.migrations import checks, forward, migrate, row_values

pytestmark = pytest.mark.django_db(transaction=True)

PREVIOUS = (
    ("plants", "0019_declaration"),
    ("notifications", "0017_drop_reminder_departure_mark"),
)
UPGRADE = (("plants", "0020_method_issue_stages"), ("notifications", "0018_delivery_today_issue"))


def test_the_upgrade_keeps_issued_and_failed_rows_and_accepts_old_writers(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
) -> None:
    _, plant, template, facts = method_email
    capacity = capacity_of(plant)
    migrate(*PREVIOUS)
    try:
        apps = MigrationExecutor(connection).loader.project_state(list(PREVIOUS)).apps
        old_issues = apps.get_model("plants", "MethodIssue")._default_manager
        old_deliveries = apps.get_model("notifications", "NotificationDelivery")._default_manager
        common: dict[str, Any] = {
            "plant_id": plant.pk,
            "facts_id": facts.pk,
            "configuration_id": plant.current_configuration_id,
            "capacity_id": capacity.pk,
            "version": "open-blend-v2",
            "slot_at": NOW,
            "reference_at": NOW,
            "cutoff_at": NOW + timedelta(days=1),
            "issued_at": NOW,
            "mode": "paid",
            "inputs": {"digest": "stored"},
        }
        issued = old_issues.create(
            **common,
            target_date=NOW.date() + timedelta(days=1),
            status="issued",
            payloads={"60": {"energy_mwh": 24}},
            steps=[],
            outage_scenarios={},
        )
        failed = old_issues.create(
            **common, target_date=NOW.date() + timedelta(days=2), status="too_few_members"
        )
        delivery_values = {
            "schedule_id": template.schedule_id,
            "region_revision": template.region_revision,
            "available_at": template.available_at,
            "preparation_deadline": template.preparation_deadline,
            "method_issue_id": issued.pk,
        }
        delivery = old_deliveries.create(
            **delivery_values, scheduled_for=template.scheduled_for + timedelta(days=1)
        )
        before = {row.pk: row_values(old_issues.filter(pk=row.pk)) for row in (issued, failed)}
        delivery_before = row_values(old_deliveries.filter(pk=delivery.pk))

        migrate(*UPGRADE)
        for pk, original in before.items():
            after = row_values(MethodIssue.objects.filter(pk=pk))
            assert after.pop("stages") is None
            assert after == original
        after = row_values(NotificationDelivery.objects.filter(pk=delivery.pk))
        assert after.pop("today_issue_id") is None
        assert after == delivery_before
        assert "methodissue_stages_chk" in checks("plants_methodissue")

        fresh_issue = old_issues.create(
            **common, target_date=NOW.date() + timedelta(days=3), status="too_few_members"
        )
        fresh_delivery = old_deliveries.create(
            **delivery_values, scheduled_for=template.scheduled_for + timedelta(days=2)
        )
        assert MethodIssue.objects.get(pk=fresh_issue.pk).stages is None
        assert NotificationDelivery.objects.get(pk=fresh_delivery.pk).today_issue_id is None
    finally:
        forward()
