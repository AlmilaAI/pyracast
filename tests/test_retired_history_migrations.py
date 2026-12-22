import datetime
import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from decimal import Decimal
from io import StringIO
from pathlib import Path
from typing import Any, ClassVar, cast

import psycopg
import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connections, models
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.migration import Migration
from django.db.models.signals import pre_migrate
from psycopg import sql

from pyracast.accounts.management.commands.migrate import MIGRATION_LOCK
from pyracast.accounts.models import Tenant
from pyracast.hosted_weather.models import (
    WeatherArchiveFloor,
    WeatherHistorySettings,
    WeatherService,
    WeatherTerms,
)
from pyracast.metering.directory_models import DirectoryHead
from pyracast.metering.models import MarketAccount
from pyracast.schema_catalog import differences, read_catalog, serialized

pytestmark = pytest.mark.django_db(transaction=True)

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT = ROOT / "src" / "pyracast" / "schema_catalog.json"
SEED_MODELS: tuple[type[models.Model], ...] = (
    WeatherHistorySettings,
    WeatherArchiveFloor,
    WeatherService,
    WeatherTerms,
    MarketAccount,
    DirectoryHead,
)
FINAL_SEED_TABLES = frozenset(model._meta.db_table for model in SEED_MODELS)
DJANGO_METADATA_TABLES = frozenset({"django_migrations", "django_content_type", "auth_permission"})


def _db_prefix() -> str:
    source = str(connections["default"].settings_dict["NAME"])
    prefix = source.removeprefix("test_")[:24]
    assert prefix
    return prefix


def _new_db_name(label: str) -> str:
    return f"{_db_prefix()}_{label}_{uuid.uuid4().hex[:10]}"


def _admin_params() -> dict[str, Any]:
    params = dict(connections["default"].get_connection_params())
    params["dbname"] = "postgres"
    return params


def _create_database(name: str, *, template: str | None = None) -> None:
    with psycopg.connect(**_admin_params(), autocommit=True) as admin:
        admin.execute("SET statement_timeout = '300s'")
        if template is None:
            admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        else:
            admin.execute(
                sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                    sql.Identifier(name), sql.Identifier(template)
                )
            )


def _drop_database(name: str) -> None:
    with psycopg.connect(**_admin_params(), autocommit=True) as admin:
        admin.execute("SET statement_timeout = '300s'")
        admin.execute(
            sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
        )


def _register_alias(db_name: str) -> str:
    alias = f"disposable_{uuid.uuid4().hex[:12]}"
    base = connections.databases["default"]
    connections.databases[alias] = {
        **base,
        "NAME": db_name,
        "OPTIONS": dict(cast(dict[str, object], base.get("OPTIONS", {}))),
    }
    connections[alias].connect()
    return alias


def _release_alias(alias: str) -> None:
    try:
        connections[alias].close()
    finally:
        with suppress(AttributeError):
            del connections[alias]
        connections.databases.pop(alias, None)


@contextmanager
def _disposable_alias(label: str, *, template: str | None = None) -> Iterator[tuple[str, str]]:
    db_name = _new_db_name(label)
    _create_database(db_name, template=template)
    alias = _register_alias(db_name)
    try:
        yield alias, db_name
    finally:
        _release_alias(alias)
        _drop_database(db_name)


@contextmanager
def _connected_alias(db_name: str) -> Iterator[str]:
    alias = _register_alias(db_name)
    try:
        yield alias
    finally:
        _release_alias(alias)


def _assert_migration_lock_released(db: BaseDatabaseWrapper) -> None:
    with psycopg.connect(**db.get_connection_params(), autocommit=True) as contender:
        contender.execute("SET lock_timeout = '5s'")
        assert contender.execute(
            "SELECT pg_try_advisory_lock(%s, %s)", MIGRATION_LOCK
        ).fetchone() == (True,)
        assert contender.execute(
            "SELECT pg_advisory_unlock(%s, %s)", MIGRATION_LOCK
        ).fetchone() == (True,)


def _ledger_keys(db: BaseDatabaseWrapper) -> list[tuple[str, str]]:
    with db.cursor() as cursor:
        cursor.execute("SELECT app, name FROM django_migrations ORDER BY app, name")
        return [(str(app), str(name)) for app, name in cursor.fetchall()]


def _public_tables(db: BaseDatabaseWrapper) -> list[str]:
    with db.cursor() as cursor:
        cursor.execute(
            "SELECT c.relname FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p') "
            "ORDER BY c.relname"
        )
        return [str(name) for (name,) in cursor.fetchall()]


def _truncate_non_seed_tables(db: BaseDatabaseWrapper) -> None:
    tables = [
        table
        for table in _public_tables(db)
        if table not in FINAL_SEED_TABLES and table != "django_migrations"
    ]
    if tables:
        with db.cursor() as cursor:
            cursor.execute(
                sql.SQL("TRUNCATE TABLE {} CASCADE").format(
                    sql.SQL(", ").join(sql.Identifier(table) for table in tables)
                )
            )


def _seed_snapshot(alias: str) -> dict[str, list[dict[str, Any]]]:
    return {
        model._meta.db_table: list(model._default_manager.using(alias).order_by("pk").values())
        for model in SEED_MODELS
    }


def _recorded_catalog() -> dict[str, Any]:
    import json

    return cast(dict[str, Any], json.loads(SNAPSHOT.read_text(encoding="utf-8")))


def _run_bootstrap_kill(db_name: str, app: str, migration: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 -- This interpreter on the repository's own script.
        [sys.executable, "-m", "tests.support.interrupt_migrate", "bootstrap", app, migration],
        cwd=ROOT,
        env={
            **os.environ,
            "DJANGO_SETTINGS_MODULE": "tests.settings",
            "LEDGER_DATABASE": db_name,
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )


@pytest.fixture(scope="module")
def migrated_template_db() -> Iterator[str]:
    db_name = _new_db_name("tpl")
    _create_database(db_name)
    try:
        result = subprocess.run(
            [sys.executable, "-m", "django", "migrate", "--noinput", "--verbosity", "0"],
            cwd=ROOT,
            env={
                **os.environ,
                "DJANGO_SETTINGS_MODULE": "tests.settings",
                "PGDATABASE": db_name,
            },
            capture_output=True,
            text=True,
            check=False,
            timeout=300,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        yield db_name
    finally:
        _drop_database(db_name)


@pytest.fixture(scope="module")
def killed_after_0012_template_db() -> Iterator[str]:
    db_name = _new_db_name("k12")
    _create_database(db_name)
    try:
        killed = _run_bootstrap_kill(db_name, "hosted_weather", "0012_weather_extensions")
        assert killed.returncode == 137, killed.stdout + killed.stderr
        yield db_name
    finally:
        _drop_database(db_name)


@contextmanager
def _capture_pre_migrate() -> Iterator[list[object]]:
    started: list[object] = []
    uid = f"retired-guard-{uuid.uuid4().hex}"

    def record(**kwargs: object) -> None:
        started.append(kwargs)

    pre_migrate.connect(record, dispatch_uid=uid)
    try:
        yield started
    finally:
        pre_migrate.disconnect(dispatch_uid=uid)


@pytest.mark.parametrize(
    ("removed", "expected_named", "forbidden_named"),
    [
        pytest.param(
            [
                ("metering", "0025_meter_collection"),
                ("metering", "0026_market_dispatch_cleanup"),
                ("metering", "0027_independent_connections"),
            ],
            "metering.0025_meter_collection",
            (
                "metering.0026_market_dispatch_cleanup",
                "metering.0027_independent_connections",
            ),
            id="missing-metering-0025",
        ),
        pytest.param(
            [("plants", "0035_site_facts_validity_and_withdrawal_impacts")],
            "plants.0035_site_facts_validity_and_withdrawal_impacts",
            (),
            id="missing-plants-0035",
        ),
    ],
)
def test_old_populated_copy_is_refused_across_all_migrate_modes(
    migrated_template_db: str,
    removed: list[tuple[str, str]],
    expected_named: str,
    forbidden_named: tuple[str, ...],
) -> None:
    with _disposable_alias("p1", template=migrated_template_db) as (alias, _):
        db = connections[alias]
        Tenant.objects.using(alias).create(name="Secret Tenant Co")
        with db.cursor() as cursor:
            cursor.executemany(
                "DELETE FROM django_migrations WHERE app = %s AND name = %s",
                removed,
            )
        before_ledger = _ledger_keys(db)
        before_tenants = list(Tenant.objects.using(alias).order_by("pk").values_list("pk", "name"))
        before_catalog = read_catalog(db)

        invocations: list[tuple[tuple[str, ...], dict[str, Any]]] = [
            ((), {"plan": True}),
            ((), {"check_unapplied": True}),
            ((), {"interactive": False}),
            (("accounts",), {"interactive": False}),
            ((), {"fake": True, "interactive": False}),
        ]
        for args, kwargs in invocations:
            with _capture_pre_migrate() as started, pytest.raises(CommandError) as refusal:
                call_command("migrate", *args, database=alias, verbosity=0, **kwargs)
            message = str(refusal.value)
            assert expected_named in message
            assert "Secret Tenant Co" not in message
            for forbidden in forbidden_named:
                assert forbidden not in message
            assert started == []
            _assert_migration_lock_released(db)

        assert _ledger_keys(db) == before_ledger
        assert (
            list(Tenant.objects.using(alias).order_by("pk").values_list("pk", "name"))
            == before_tenants
        )
        assert read_catalog(db) == before_catalog


@pytest.mark.parametrize(
    "case",
    [
        "unledgered_no_table",
        "unledgered_empty_ledger",
        "broken_prefix_missing_parent",
        "broken_prefix_unknown_key",
        "missing_active_seed_table",
        "empty_search_path",
    ],
)
def test_uncertain_or_corrupt_partial_state_is_refused(
    migrated_template_db: str, case: str
) -> None:
    template = (
        migrated_template_db
        if case
        in {
            "broken_prefix_missing_parent",
            "missing_active_seed_table",
            "empty_search_path",
        }
        else None
    )
    with _disposable_alias("p2", template=template) as (alias, _):
        db = connections[alias]
        expected_key = "metering.0025_meter_collection"
        reset_search_path = False
        if case == "unledgered_no_table":
            with db.cursor() as cursor:
                cursor.execute("CREATE TABLE accounts_tenant (id bigint PRIMARY KEY)")
        elif case == "unledgered_empty_ledger":
            with db.cursor() as cursor:
                cursor.execute(
                    "CREATE TABLE django_migrations ("
                    "id bigint PRIMARY KEY, app varchar(255) NOT NULL, "
                    "name varchar(255) NOT NULL, applied timestamptz NOT NULL)"
                )
                cursor.execute("CREATE TABLE accounts_tenant (id bigint PRIMARY KEY)")
        elif case == "broken_prefix_missing_parent":
            _truncate_non_seed_tables(db)
            with db.cursor() as cursor:
                cursor.executemany(
                    "DELETE FROM django_migrations WHERE app = %s AND name = %s",
                    [
                        ("hosted_weather", "0002_hostedrun_version"),
                        ("metering", "0025_meter_collection"),
                        ("metering", "0026_market_dispatch_cleanup"),
                        ("metering", "0027_independent_connections"),
                    ],
                )
        elif case == "broken_prefix_unknown_key":
            with db.cursor() as cursor:
                cursor.execute(
                    "CREATE TABLE django_migrations ("
                    "id bigint PRIMARY KEY, app varchar(255) NOT NULL, "
                    "name varchar(255) NOT NULL, applied timestamptz NOT NULL)"
                )
                cursor.execute(
                    "INSERT INTO django_migrations (id, app, name, applied) "
                    "VALUES (1, 'unknown_app', '0001_mystery', now())"
                )
        elif case == "missing_active_seed_table":
            _truncate_non_seed_tables(db)
            with db.cursor() as cursor:
                cursor.executemany(
                    "DELETE FROM django_migrations WHERE app = %s AND name = %s",
                    [
                        ("metering", "0025_meter_collection"),
                        ("metering", "0026_market_dispatch_cleanup"),
                        ("metering", "0027_independent_connections"),
                    ],
                )
                cursor.execute("DROP TABLE hosted_weather_weatherhistorysettings CASCADE")
        else:
            expected_key = "plants.0035_site_facts_validity_and_withdrawal_impacts"
            with db.cursor() as cursor:
                cursor.execute(
                    "DELETE FROM django_migrations WHERE app = %s AND name = %s",
                    ["plants", "0035_site_facts_validity_and_withdrawal_impacts"],
                )
                cursor.execute("SET search_path = ''")
            reset_search_path = True

        try:
            with _capture_pre_migrate() as started, pytest.raises(CommandError) as refusal:
                call_command("migrate", database=alias, plan=True, verbosity=0)
            assert expected_key in str(refusal.value)
            assert started == []
        finally:
            if reset_search_path:
                with db.cursor() as cursor:
                    cursor.execute("SET search_path = public")
        _assert_migration_lock_released(db)


def test_targeted_migrate_partial_build_is_refused() -> None:
    db_name = _new_db_name("p3t")
    _create_database(db_name)
    try:
        partial = subprocess.run(
            [
                sys.executable,
                "-m",
                "django",
                "migrate",
                "hosted_weather",
                "0012",
                "--noinput",
                "--verbosity",
                "0",
            ],
            cwd=ROOT,
            env={
                **os.environ,
                "DJANGO_SETTINGS_MODULE": "tests.settings",
                "PGDATABASE": db_name,
            },
            capture_output=True,
            text=True,
            check=False,
            timeout=300,
        )
        assert partial.returncode == 0, partial.stdout + partial.stderr
        with _connected_alias(db_name) as alias:
            db = connections[alias]
            with db.cursor() as cursor:
                cursor.execute("SELECT count(*) FROM django_content_type")
                assert cursor.fetchone()[0] > 0
                cursor.execute("SELECT count(*) FROM auth_permission")
                assert cursor.fetchone()[0] > 0
            for kwargs in (
                {"plan": True},
                {"check_unapplied": True},
                {"interactive": False},
            ):
                with _capture_pre_migrate() as started, pytest.raises(CommandError) as refusal:
                    call_command("migrate", database=alias, verbosity=0, **kwargs)
                message = str(refusal.value)
                assert "hosted_weather.0014_weather_accounts" in message
                assert "targeted" in message.lower()
                assert started == []
                _assert_migration_lock_released(db)
    finally:
        _drop_database(db_name)


@pytest.mark.parametrize(
    "mutation",
    [
        "non_seed_tenant",
        "non_seed_content_type",
        "non_seed_auth_permission",
        "non_seed_history_allowance",
        "over_limit_archive_floor",
    ],
)
def test_interrupted_bootstrap_with_non_seed_or_over_limit_seed_rows_is_refused(
    killed_after_0012_template_db: str, mutation: str
) -> None:
    with _disposable_alias("p3m", template=killed_after_0012_template_db) as (alias, _):
        db = connections[alias]
        with db.cursor() as cursor:
            if mutation == "non_seed_tenant":
                cursor.execute("INSERT INTO accounts_tenant (name) VALUES ('Injected')")
            elif mutation == "non_seed_content_type":
                cursor.execute(
                    "INSERT INTO django_content_type (app_label, model) "
                    "VALUES ('accounts', 'probe')"
                )
            elif mutation == "non_seed_auth_permission":
                cursor.execute(
                    "INSERT INTO django_content_type (app_label, model) "
                    "VALUES ('accounts', 'probe') RETURNING id"
                )
                (ct_id,) = cursor.fetchone()
                cursor.execute(
                    "INSERT INTO auth_permission (name, content_type_id, codename) "
                    "VALUES ('Can probe', %s, 'probe_item')",
                    [ct_id],
                )
            elif mutation == "non_seed_history_allowance":
                cursor.execute(
                    "INSERT INTO hosted_weather_weatherhistoryallowance (month, calls) "
                    "VALUES ('2026-12-01', 1)"
                )
            else:
                # Ninth WeatherArchiveFloor exceeds the 8-row ceiling seeded by hosted_weather.0012.
                cursor.execute(
                    "INSERT INTO hosted_weather_weatherarchivefloor "
                    "(mode, model, kind, status, evidence_kind, evidence_reference, revision) "
                    "VALUES ('free', 'icon_global', 'fixed_24h', 'unverified', '', '', 1)"
                )

        for kwargs in ({"plan": True}, {"check_unapplied": True}, {"interactive": False}):
            with _capture_pre_migrate() as started, pytest.raises(CommandError) as refusal:
                call_command("migrate", database=alias, verbosity=0, **kwargs)
            assert "hosted_weather.0014_weather_accounts" in str(refusal.value)
            assert started == []
            _assert_migration_lock_released(db)


def test_fresh_build_on_secondary_alias_matches_catalog_and_seeds_without_touching_default() -> (
    None
):
    WeatherArchiveFloor.objects.using("default").all().delete()
    DirectoryHead.objects.using("default").all().delete()
    default_before = _seed_snapshot("default")

    with _disposable_alias("p4") as (alias, _):
        db = connections[alias]
        call_command("migrate", database=alias, interactive=False, verbosity=0)

        catalog = read_catalog(db)
        assert differences(catalog, _recorded_catalog()) == []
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
        assert len(floors) == 8
        expected_start = datetime.datetime(2026, 4, 2, tzinfo=datetime.UTC)
        expected_floors = sorted(
            [
                {
                    "mode": "paid",
                    "model": model,
                    "kind": "fixed_24h",
                    "status": "unverified",
                    "floor_utc": None,
                    "verified_at": None,
                    "evidence_kind": "",
                    "evidence_reference": "",
                    "revision": 1,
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
            ],
            key=lambda row: (str(row["model"]), str(row["kind"])),
        )
        assert floors == expected_floors

        services = {
            service.mode: service
            for service in WeatherService.objects.using(alias).select_related("active_terms")
        }
        assert set(services) == {"paid", "free"}
        assert WeatherTerms.objects.using(alias).count() == 2
        paid, free = services["paid"], services["free"]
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

        with db.cursor() as cursor:
            for table in _public_tables(db):
                if table in FINAL_SEED_TABLES or table in DJANGO_METADATA_TABLES:
                    continue
                cursor.execute(
                    sql.SQL("SELECT EXISTS (SELECT 1 FROM {} )").format(sql.Identifier(table))
                )
                assert cursor.fetchone() == (False,), table

        assert _seed_snapshot("default") == default_before


def test_backward_plans_unapplying_retired_data_migrations_are_refused(
    migrated_template_db: str,
) -> None:
    with _disposable_alias("p6r", template=migrated_template_db) as (alias, _):
        db = connections[alias]
        before_ledger = _ledger_keys(db)
        before_catalog = read_catalog(db)

        cases: list[tuple[tuple[str, str], dict[str, Any], str]] = [
            (
                ("method_forecasts", "0009"),
                {"plan": True},
                "method_forecasts.0010_retrospective_replacements",
            ),
            (
                ("plants", "zero"),
                {"plan": True},
                "plants.0035_site_facts_validity_and_withdrawal_impacts",
            ),
            (
                ("auth", "zero"),
                {"plan": True},
                "accounts.0004_invitation_and_administrator_change_checks",
            ),
            (
                ("plants", "0034"),
                {"check_unapplied": True},
                "plants.0035_site_facts_validity_and_withdrawal_impacts",
            ),
            (
                ("plants", "0034"),
                {"fake": True, "interactive": False},
                "plants.0035_site_facts_validity_and_withdrawal_impacts",
            ),
            (
                ("plants", "0034"),
                {"interactive": False},
                "plants.0035_site_facts_validity_and_withdrawal_impacts",
            ),
            (
                ("method_forecasts", "0009"),
                {"fake": True, "interactive": False},
                "method_forecasts.0010_retrospective_replacements",
            ),
        ]
        for args, kwargs, expected_named in cases:
            with _capture_pre_migrate() as started, pytest.raises(CommandError) as refusal:
                call_command("migrate", *args, database=alias, verbosity=0, **kwargs)
            assert expected_named in str(refusal.value)
            assert started == []
            _assert_migration_lock_released(db)

        assert _ledger_keys(db) == before_ledger
        assert read_catalog(db) == before_catalog


def test_non_retired_backward_migrations_stay_reversible(migrated_template_db: str) -> None:
    with _disposable_alias("p6g", template=migrated_template_db) as (alias, _):
        db = connections[alias]
        before_ledger = _ledger_keys(db)
        before_catalog = read_catalog(db)

        method_plan = StringIO()
        call_command(
            "migrate",
            "method_forecasts",
            "0010",
            database=alias,
            plan=True,
            verbosity=1,
            stdout=method_plan,
        )
        assert "0011_retrospective_withdrawal_authority" in method_plan.getvalue()

        metering_plan = StringIO()
        call_command(
            "migrate",
            "metering",
            "0026",
            database=alias,
            plan=True,
            verbosity=1,
            stdout=metering_plan,
        )
        assert "0027_independent_connections" in metering_plan.getvalue()

        call_command("migrate", "metering", "0026", database=alias, interactive=False, verbosity=0)
        assert ("metering", "0027_independent_connections") not in _ledger_keys(db)
        with db.cursor() as cursor:
            cursor.execute("SELECT to_regclass('epiasconnection_held_code_uniq')")
            assert cursor.fetchone() != (None,)

        call_command("migrate", "metering", "0027", database=alias, interactive=False, verbosity=0)
        assert _ledger_keys(db) == before_ledger
        assert read_catalog(db) == before_catalog

        call_command("migrate", "incidents", "0010", database=alias, interactive=False, verbosity=0)
        assert ("incidents", "0011_outage_reference_state") not in _ledger_keys(db)
        assert ("incidents", "0012_open_loss_answer") not in _ledger_keys(db)
        assert ("incidents", "0013_expected_return_on") not in _ledger_keys(db)
        assert ("incidents", "0014_stop_ended_from_production") not in _ledger_keys(db)
        call_command("migrate", "incidents", "0014", database=alias, interactive=False, verbosity=0)
        assert _ledger_keys(db) == before_ledger
        assert read_catalog(db) == before_catalog

        call_command(
            "migrate", "change_requests", "0006", database=alias, interactive=False, verbosity=0
        )
        assert ("change_requests", "0007_incident_change_expected_return_on") not in _ledger_keys(
            db
        )
        call_command(
            "migrate", "change_requests", "0007", database=alias, interactive=False, verbosity=0
        )
        assert _ledger_keys(db) == before_ledger
        assert read_catalog(db) == before_catalog

        call_command(
            "migrate", "hosted_weather", "0016", database=alias, interactive=False, verbosity=0
        )
        assert ("hosted_weather", "0017_satellite_backfill_usage") not in _ledger_keys(db)
        call_command(
            "migrate", "hosted_weather", "0017", database=alias, interactive=False, verbosity=0
        )
        assert _ledger_keys(db) == before_ledger
        assert read_catalog(db) == before_catalog


def test_empty_disposable_database_plans_targeted_forward_migration() -> None:
    with _disposable_alias("empty") as (alias, _):
        output = StringIO()
        call_command(
            "migrate", "accounts", "0001", database=alias, plan=True, verbosity=1, stdout=output
        )
        assert "accounts.0001_initial" in output.getvalue()


def test_complete_ledger_populated_database_plans_future_schema_migration_without_probing_tables(
    migrated_template_db: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FutureSchemaMigration(Migration):
        dependencies: ClassVar[list[tuple[str, str]]] = [
            ("accounts", "0015_workspace_designation_and_service_cursors")
        ]
        operations: ClassVar[list[Any]] = []

    original_load_disk = MigrationLoader.load_disk

    def load_with_future(self: MigrationLoader) -> None:
        original_load_disk(self)
        self.disk_migrations[("accounts", "0016_future_schema")] = FutureSchemaMigration(
            "0016_future_schema", "accounts"
        )

    with _disposable_alias("future", template=migrated_template_db) as (alias, _):
        db = connections[alias]
        Tenant.objects.using(alias).create(name="Populated Workspace")
        monkeypatch.setattr(MigrationLoader, "load_disk", load_with_future)

        executed: list[str] = []

        def record(execute: Any, statement: str, params: Any, many: bool, context: Any) -> Any:
            executed.append(statement)
            return execute(statement, params, many, context)

        output = StringIO()
        with db.execute_wrapper(record):
            call_command("migrate", database=alias, plan=True, verbosity=1, stdout=output)

        assert "accounts.0016_future_schema" in output.getvalue()
        assert not any(
            "current_schema" in statement
            or "accounts_tenant" in statement
            or "relkind IN ('r', 'p')" in statement
            for statement in executed
        )


def test_empty_disposable_database_migrates_from_zero() -> None:
    with _disposable_alias("zero") as (alias, _):
        db = connections[alias]
        call_command("migrate", database=alias, interactive=False, verbosity=0)
        catalog = read_catalog(db)
        assert differences(catalog, _recorded_catalog()) == []
        assert serialized(catalog).encode("utf-8") == SNAPSHOT.read_bytes()


@pytest.mark.parametrize(
    ("app", "migration", "expected_counts", "hold_present"),
    [
        pytest.param(
            "hosted_weather",
            "0003_weather_history",
            {
                "hosted_weather_weatherhistorysettings": 1,
                "hosted_weather_weatherhistoryhold": 1,
            },
            True,
            id="hosted_weather-0003",
        ),
        pytest.param(
            "hosted_weather",
            "0012_weather_extensions",
            {
                "hosted_weather_weatherhistorysettings": 1,
                "hosted_weather_weatherhistoryhold": 1,
                "hosted_weather_weatherarchivefloor": 8,
            },
            True,
            id="hosted_weather-0012",
        ),
        pytest.param(
            "hosted_weather",
            "0014_weather_accounts",
            {
                "hosted_weather_weatherhistorysettings": 1,
                "hosted_weather_weatherarchivefloor": 8,
                "hosted_weather_weatherservice": 2,
                "hosted_weather_weatherterms": 2,
            },
            False,
            id="hosted_weather-0014",
        ),
        pytest.param(
            "metering",
            "0012_production_admission",
            {"metering_marketaccount": 1},
            None,
            id="metering-0012",
        ),
        pytest.param(
            "metering",
            "0023_shared_market_directory",
            {"metering_marketaccount": 1, "metering_directoryhead": 2},
            None,
            id="metering-0023",
        ),
    ],
)
def test_interrupted_fresh_bootstrap_after_each_seed_resumes_cleanly(
    app: str,
    migration: str,
    expected_counts: dict[str, int],
    hold_present: bool | None,
) -> None:
    db_name = _new_db_name("resume")
    _create_database(db_name)
    try:
        killed = _run_bootstrap_kill(db_name, app, migration)
        assert killed.returncode == 137, killed.stdout + killed.stderr

        with _connected_alias(db_name) as alias:
            db = connections[alias]
            applied = set(_ledger_keys(db))
            assert (app, migration) in applied
            tables = set(_public_tables(db))
            if hold_present is True:
                assert "hosted_weather_weatherhistoryhold" in tables
            elif hold_present is False:
                assert "hosted_weather_weatherhistoryhold" not in tables
            with db.cursor() as cursor:
                if "django_content_type" in tables:
                    cursor.execute("SELECT count(*) FROM django_content_type")
                    assert cursor.fetchone() == (0,)
                for table, expected in expected_counts.items():
                    cursor.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table)))
                    assert cursor.fetchone() == (expected,), table

            call_command("migrate", database=alias, interactive=False, verbosity=0)
            catalog = read_catalog(db)
            assert differences(catalog, _recorded_catalog()) == []
            assert serialized(catalog).encode("utf-8") == SNAPSHOT.read_bytes()
    finally:
        _drop_database(db_name)
