from datetime import UTC, date, datetime

import pytest
from django.db import connections
from django.db.migrations.executor import MigrationExecutor

from pyracast.hosted_weather.models import WeatherArchiveFloor, WeatherExtensionDay
from tests.support.disposable_database import disposable_database

pytestmark = pytest.mark.django_db(transaction=True)
BEFORE = [("hosted_weather", "0003_weatherservice_in_use")]
AFTER = [("hosted_weather", "0004_two_days_lead")]


def _floors(alias: str) -> dict[tuple[str, str], tuple[str, date | None]]:
    rows = WeatherArchiveFloor.objects.using(alias)
    return {(row.model, row.kind): (row.status, row.floor_utc) for row in rows}


def test_two_days_lead_has_floors_and_goes_back_only_while_nothing_rests_on_it() -> None:
    with disposable_database("lead") as alias:
        db = connections[alias]
        MigrationExecutor(db).migrate(BEFORE)
        before = _floors(alias)
        MigrationExecutor(db).migrate(AFTER)
        lead = {
            (model, "fixed_48h"): ("verified", date(2026, 1, 1))
            for model in ("icon_global", "gfs_global")
        }
        assert _floors(alias) == before | lead

        now = datetime(2027, 1, 1, tzinfo=UTC)
        day = WeatherExtensionDay.objects.using(alias).create(
            latitude=38,
            longitude=33,
            mode="paid",
            model="icon_global",
            kind="fixed_48h",
            first_hour=now,
            day=now.date(),
            status="transient_failure",
            recorded_at=now,
        )
        with pytest.raises(RuntimeError, match=r"1 rows .* two days' lead"):
            MigrationExecutor(db).migrate(BEFORE)
        assert _floors(alias) == before | lead

        day.delete(using=alias)
        MigrationExecutor(db).migrate(BEFORE)
        assert _floors(alias) == before
        MigrationExecutor(db).migrate(AFTER)
        assert _floors(alias) == before | lead
