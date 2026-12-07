import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from pyracast.regions.models import Region
from tests.support.domain import NOW, make_system
from tests.support.migrations import constraints, forward, migrate

pytestmark = pytest.mark.django_db(transaction=True)

PREVIOUS = ("notifications", "0016_delivery_region_revision")
CURRENT = ("notifications", "0017_drop_reminder_departure_mark")
TABLE = "notifications_reminderschedule"
MARK = "hidden_by_departure"
CONSTRAINT = "reminderschedule_hidden_by_departure_chk"


def columns() -> set[str]:
    with connection.cursor() as cursor:
        return {
            column.name for column in connection.introspection.get_table_description(cursor, TABLE)
        }


def settings() -> list[tuple[bool, int]]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT hide_recipients, revision FROM notifications_reminderschedule ORDER BY id"
        )
        return [(hidden, revision) for hidden, revision in cursor.fetchall()]


def test_removing_the_departure_marker_keeps_visibility_and_revisions_in_both_directions() -> None:
    system = make_system(approved=True)
    regions = [system.region]
    for name, latitude in (("Hidden", 39), ("Visible", 38)):
        regions.append(
            Region.objects.create(
                tenant=system.tenant,
                name=name,
                latitude=latitude,
                longitude=27,
                timezone="Europe/Istanbul",
            )
        )
    migrate(PREVIOUS)
    try:
        apps = MigrationExecutor(connection).loader.project_state([PREVIOUS]).apps
        schedules = apps.get_model("notifications", "ReminderSchedule")._default_manager
        for revision, (region, hidden) in enumerate(
            zip(regions, (True, True, False), strict=True), 5
        ):
            schedules.create(
                region_id=region.pk,
                effective_from=NOW,
                hide_recipients=hidden,
                hidden_by_departure=revision == 5,
                revision=revision,
            )

        migrate(CURRENT)

        assert MARK not in columns()
        assert CONSTRAINT not in constraints(TABLE)
        assert settings() == [(True, 5), (True, 6), (False, 7)]

        migrate(PREVIOUS)

        assert MARK in columns()
        assert CONSTRAINT in constraints(TABLE)
        assert list(schedules.order_by("pk").values_list(MARK, flat=True)) == [False, False, False]
        assert settings() == [(True, 5), (True, 6), (False, 7)]
    finally:
        forward()
