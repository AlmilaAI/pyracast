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
        # An operator recorded one himself, as in production all four.
        recorded = WeatherArchiveFloor.objects.using(alias).filter(
            model="gfs_global", kind="fixed_24h"
        )
        recorded.update(
            status="verified",
            floor_utc=date(2025, 12, 1),
            verified_at=datetime(2026, 12, 31, tzinfo=UTC),
            evidence_kind="archive_audit",
            evidence_reference="read by hand",
            revision=2,
        )
        own = recorded.values().get()
        before = _floors(alias)
        assert before["icon_global", "fixed_24h"] == ("unverified", None)
        MigrationExecutor(db).migrate(AFTER)
        # Since when the archive was read without a gap.
        before |= {
            (model, "fixed_24h"): ("verified", date(2025, 10, 31))
            for model in ("icon_global", "ecmwf_ifs025", "ecmwf_aifs025_single")
        }
        lead = {
            (model, "fixed_48h"): ("verified", date(2026, 1, 1))
            for model in ("icon_global", "gfs_global")
        }
        assert _floors(alias) == before | lead
        assert recorded.values().get() == own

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
