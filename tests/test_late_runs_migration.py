import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.state import StateApps

from pyracast.weather_centres.models import CentreRun
from pyracast.weather_centres.runs import evening_run, morning_run
from tests.support.centre_weather import stored_run
from tests.support.morning_history import DAY, TODAY
from tests.support.shared_correction import SITE

pytestmark = pytest.mark.django_db(transaction=True)

BEFORE = [("weather_centres", "0003_icon_run")]
AFTER = [("weather_centres", "0004_keep_late_runs")]


def _migrate(target: list[tuple[str, str]]) -> StateApps:
    MigrationExecutor(connection).migrate(target)
    return MigrationExecutor(connection).loader.project_state(target).apps


def test_only_the_empty_rows_of_late_runs_go() -> None:
    kept = stored_run(SITE, evening_run(TODAY), 1)
    kept.save()
    leaves = MigrationExecutor(connection).loader.graph.leaf_nodes()
    try:
        rows = _migrate(BEFORE).get_model("weather_centres", "CentreRun").objects
        gaps = [
            rows.create(
                source=run.source,
                starts_at=run.starts_at,
                day=run.day,
                gap=gap,
                published_at=kept.published_at if gap == "late" else None,
                read_at=kept.read_at,
            )
            for run, gap in (
                (morning_run(TODAY), "late"),
                (morning_run(TODAY - DAY), "missing"),
                (morning_run(TODAY - 2 * DAY), "unreadable"),
            )
        ]
        _migrate(AFTER)
    finally:
        _migrate(leaves)

    left = {run.pk: (run.gap, run.sha256) for run in CentreRun.objects.all()}
    assert left == {
        kept.pk: ("", kept.sha256),
        gaps[1].pk: ("missing", ""),
        gaps[2].pk: ("unreadable", ""),
    }
