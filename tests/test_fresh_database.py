import datetime
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from django.core.management import call_command
from django.db import connections, models
from django.test.utils import CaptureQueriesContext
from psycopg import sql

from pyracast.hosted_weather.models import (
    WeatherArchiveFloor,
    WeatherHistorySettings,
    WeatherService,
    WeatherTerms,
)
from pyracast.market_rules.models import MarketDecision, MarketRuleValue
from pyracast.market_rules.publication import public_decision
from pyracast.market_rules.register import Entry
from pyracast.metering.directory_models import DirectoryHead
from pyracast.metering.models import MarketAccount
from pyracast.schema_catalog import SNAPSHOT, differences, read_catalog, recorded, serialized
from tests.support.disposable_database import disposable_database

pytestmark = pytest.mark.django_db(transaction=True)

SEED_MODELS: tuple[type[models.Model], ...] = (
    WeatherHistorySettings,
    WeatherArchiveFloor,
    WeatherService,
    WeatherTerms,
    MarketAccount,
    DirectoryHead,
    MarketDecision,
    MarketRuleValue,
)
FINAL_SEED_TABLES = frozenset(model._meta.db_table for model in SEED_MODELS)
DJANGO_METADATA_TABLES = frozenset({"django_migrations", "django_content_type", "auth_permission"})


def _seed_snapshot(alias: str) -> dict[str, list[dict[str, Any]]]:
    return {
        model._meta.db_table: list(model._default_manager.using(alias).order_by("pk").values())
        for model in SEED_MODELS
    }


def test_the_weather_tables_build_alone_in_a_database_without_extensions() -> None:
    with disposable_database("weather") as alias:
        call_command("migrate", "hosted_weather", database=alias, interactive=False, verbosity=0)
        assert WeatherService.objects.using(alias).count() == 4


def test_fresh_build_on_secondary_alias_matches_catalog_and_seeds_without_touching_default() -> (
    None
):
    WeatherArchiveFloor.objects.using("default").all().delete()
    DirectoryHead.objects.using("default").all().delete()
    default_before = _seed_snapshot("default")

    with disposable_database("fresh") as alias:
        db = connections[alias]
        with CaptureQueriesContext(connections["default"]) as on_default:
            call_command("migrate", database=alias, interactive=False, verbosity=0)
        assert [query["sql"] for query in on_default] == []

        catalog = read_catalog(db)
        assert differences(catalog, recorded()) == []
        assert serialized(catalog).encode("utf-8") == SNAPSHOT.read_bytes()

        settings_rows = list(
            WeatherHistorySettings.objects.using(alias).values(
                "key",
                "calls_per_point_entry",
                "calls_per_point_repair_month",
                "calls_per_month",
                "monthly_guard_review",
            )
        )
        assert settings_rows == [
            {
                "key": 1,
                "calls_per_point_entry": 2500,
                "calls_per_point_repair_month": 500,
                "calls_per_month": 10000,
                "monthly_guard_review": "seeded_default",
            }
        ]

        floors = list(
            WeatherArchiveFloor.objects.using(alias)
            .order_by("model", "kind")
            .values(
                "mode",
                "model",
                "kind",
                "status",
                "floor_utc",
                "verified_at",
                "evidence_kind",
                "evidence_reference",
                "revision",
            )
        )
        assert len(floors) == 10
        expected_start = datetime.datetime(2026, 4, 2, tzinfo=datetime.UTC)
        expected_floors = sorted(
            [
                {
                    "mode": "paid",
                    "model": model,
                    "kind": "fixed_24h",
                    "status": "verified",
                    "floor_utc": datetime.date(2025, 10, 31),
                    "verified_at": datetime.datetime(2027, 1, 1, tzinfo=datetime.UTC),
                    "evidence_kind": "archive_audit",
                    "evidence_reference": "open-meteo-previous-runs-read-2027-01-01",
                    "revision": 2,
                }
                for model in ("icon_global", "ecmwf_ifs025", "ecmwf_aifs025_single", "gfs_global")
            ]
            + [
                {
                    "mode": "paid",
                    "model": model,
                    "kind": "single_run",
                    "status": "verified",
                    "floor_utc": expected_start.date(),
                    "verified_at": expected_start,
                    "evidence_kind": "provider_specification",
                    "evidence_reference": "open-meteo-single-runs-2026-04-02",
                    "revision": 1,
                }
                for model in ("icon_global", "ecmwf_ifs025", "ecmwf_aifs025_single", "gfs_global")
            ]
            + [
                {
                    "mode": "paid",
                    "model": model,
                    "kind": "fixed_48h",
                    "status": "verified",
                    "floor_utc": datetime.date(2026, 1, 1),
                    "verified_at": datetime.datetime(2027, 1, 1, tzinfo=datetime.UTC),
                    "evidence_kind": "archive_audit",
                    "evidence_reference": "open-meteo-previous-runs-read-2027-01-01",
                    "revision": 1,
                }
                for model in ("icon_global", "gfs_global")
            ],
            key=lambda row: (str(row["model"]), str(row["kind"])),
        )
        assert floors == expected_floors

        services = {
            service.mode: service
            for service in WeatherService.objects.using(alias).select_related("active_terms")
        }
        assert set(services) == {"paid", "dwd", "store", "free"}
        assert WeatherTerms.objects.using(alias).count() == 4
        paid, free, store = services["paid"], services["free"], services["store"]
        assert store.active_terms is not None
        assert (store.active_terms.service_id, store.active_terms.verified) == (store.pk, True)
        assert paid.unverified_opening_weight == 100000
        assert free.unverified_opening_weight is None
        assert paid.active_terms is not None
        assert free.active_terms is not None
        assert paid.active_terms.service_id == paid.pk
        assert free.active_terms.service_id == free.pk
        assert (
            paid.active_terms.version,
            paid.active_terms.verified,
            paid.active_terms.reset_kind,
            paid.active_terms.monthly_allowance,
            paid.active_terms.max_processing_slots,
            paid.active_terms.max_pending_queue,
            paid.active_terms.free_per_minute,
            paid.active_terms.free_per_hour,
            paid.active_terms.free_per_day,
            paid.active_terms.weight_rules,
        ) == (
            1,
            False,
            "unverified",
            Decimal(5000000),
            2,
            256,
            None,
            None,
            None,
            {"base_variables": 10, "base_hours": 336},
        )
        assert (
            free.active_terms.version,
            free.active_terms.verified,
            free.active_terms.reset_kind,
            free.active_terms.monthly_allowance,
            free.active_terms.max_processing_slots,
            free.active_terms.max_pending_queue,
            free.active_terms.free_per_minute,
            free.active_terms.free_per_hour,
            free.active_terms.free_per_day,
            free.active_terms.weight_rules,
        ) == (
            1,
            True,
            "rolling_free",
            None,
            1,
            5,
            600,
            5000,
            10000,
            {"base_variables": 10, "base_hours": 336},
        )
        assert paid.active_terms.recorded_at == paid.active_terms.effective_from
        assert free.active_terms.recorded_at == free.active_terms.effective_from
        assert paid.active_terms.recorded_at == free.active_terms.recorded_at

        assert list(MarketAccount.objects.using(alias).values()) == [
            {
                "id": 1,
                "kind": "",
                "work_id": None,
                "reserved_until": None,
                "lease_token": None,
                "lease_expires_at": None,
                "provider_pause_until": None,
                "history_paused_until": None,
                "last_call": "",
                "last_call_status": "",
            }
        ]

        heads = list(DirectoryHead.objects.using(alias).order_by("scope"))
        assert [(head.scope, head.current_edition_id) for head in heads] == [
            ("realtime", None),
            ("settlement", None),
        ]
        assert heads[0].updated_at == heads[1].updated_at

        seeds = Path("src/pyracast/market_rules/migrations")
        assert [
            public_decision(
                Entry(row, {v.code: v.choice or v.number for v in row.rates.order_by("pk")})
            )
            for row in MarketDecision.objects.using(alias).order_by("pk")
        ] == [
            *json.loads((seeds / "TR.json").read_text())["decisions"],
            *json.loads((seeds / "price_limits.json").read_text()),
            *json.loads((seeds / "grid_fees.json").read_text()),
        ]

        with db.cursor() as cursor:
            for table in db.introspection.table_names():
                if table in FINAL_SEED_TABLES or table in DJANGO_METADATA_TABLES:
                    continue
                cursor.execute(
                    sql.SQL("SELECT EXISTS (SELECT 1 FROM {} )").format(sql.Identifier(table))
                )
                assert cursor.fetchone() == (False,), table

        assert _seed_snapshot("default") == default_before
