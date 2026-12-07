import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from tests.support.domain import NOW, make_system
from tests.support.migrations import checks, forward, migrate

pytestmark = pytest.mark.django_db(transaction=True)

UNCHECKED = ("forecasts", "0004_schema_naming_convention")
CHECKED = ("forecasts", "0005_collection_times_shape_check")


@pytest.mark.parametrize(
    ("stored", "expected", "repaired"),
    [
        (["07:00", "7:00", 5, "07:00", "25:00", "06:30"], ["06:30", "07:00"], True),
        ({"07:00": True}, [], True),
        (["18:00", "06:00"], ["18:00", "06:00"], False),
    ],
)
def test_legacy_collection_times_can_upgrade_to_the_removed_schedule(
    stored: list[str | int] | dict[str, bool],
    expected: list[str],
    repaired: bool,
    capsys: pytest.CaptureFixture[str],
) -> None:
    system = make_system(approved=True)
    migrate(UNCHECKED)
    try:
        apps = MigrationExecutor(connection).loader.project_state([UNCHECKED]).apps
        schedules = apps.get_model("forecasts", "CollectionSchedule")._default_manager
        record = schedules.create(region_id=system.region.pk, times=stored, effective_from=NOW)
        capsys.readouterr()

        migrate(CHECKED)

        assert schedules.filter(pk=record.pk).values_list("times", flat=True).get() == expected
        assert "collectionschedule_times_chk" in checks("forecasts_collectionschedule")
        assert ("1 collection schedule(s) held times outside HH:MM" in capsys.readouterr().out) is (
            repaired
        )
    finally:
        forward()

    assert "forecasts_collectionschedule" not in connection.introspection.table_names()
