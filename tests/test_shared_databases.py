import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import psycopg
import pytest
from django.apps import apps
from django.conf import settings as django_settings
from django.db import DEFAULT_DB_ALIAS, connections
from django.db.models.signals import post_migrate
from psycopg import sql

from tests import conftest
from tests.support import shared_databases

SAMPLE_SERVER: dict[str, object] = {
    "server_version_num": "180006",
    "base_template": "template1",
    "template_attributes": [6, "c", "en_US.utf8", "en_US.utf8", None, None],
}


def test_reuse_migrated_template_is_disabled_in_ci_and_enabled_locally() -> None:
    assert shared_databases.reuse_migrated_template({}) is True
    assert shared_databases.reuse_migrated_template({"CI": ""}) is True
    assert shared_databases.reuse_migrated_template({"CI": "true"}) is False
    assert shared_databases.reuse_migrated_template({"CI": "1"}) is False
    assert shared_databases.reuse_migrated_template({"GITHUB_ACTIONS": "true"}) is False


def test_template_and_staging_database_names_stay_within_postgresql_limit() -> None:
    key_a = "a" * 64
    key_b = "b" * 64
    for own_name in ("pyracast", "pyracast_" + "x" * 80):
        prefix = shared_databases.template_database_prefix(own_name)
        name_a = shared_databases.template_database_name(own_name, key_a)
        name_b = shared_databases.template_database_name(own_name, key_b)
        staging = shared_databases.staging_database_name(name_a, pid=4_194_304)

        assert name_a.startswith(prefix)
        assert name_b.startswith(prefix)
        assert name_a != name_b
        assert len(name_a.encode("utf-8")) <= 63
        assert len(staging.encode("utf-8")) <= 63
        assert staging.startswith(f"{name_a}_tmp_")


def test_kept_shared_database_is_built_once_and_skipped_by_drop_shared_databases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dropped: list[str] = []
    monkeypatch.setattr(shared_databases, "drop_database", dropped.append)
    built: list[str] = []

    def build_kept() -> str:
        built.append("kept")
        return "test_pyracast_migrated_0123456789abcdef"

    def build_ephemeral() -> str:
        built.append("ephemeral")
        return "test_pyracast_migrated"

    assert [
        shared_databases.shared_database(tmp_path, "migrated", build_kept, keep=True)
        for _ in range(2)
    ] == ["test_pyracast_migrated_0123456789abcdef"] * 2
    assert (
        shared_databases.shared_database(tmp_path, "ephemeral", build_ephemeral)
        == "test_pyracast_migrated"
    )
    assert built == ["kept", "ephemeral"]

    shared_databases.drop_shared_databases(tmp_path)

    assert dropped == ["test_pyracast_migrated"]


def test_migrated_schema_key_is_deterministic_and_ignores_worker_test_db_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = shared_databases.migrated_schema_key(SAMPLE_SERVER)
    second = shared_databases.migrated_schema_key(SAMPLE_SERVER)
    assert first == second
    assert len(first) == 64

    test_settings = connections[DEFAULT_DB_ALIAS].settings_dict["TEST"]
    monkeypatch.setitem(test_settings, "NAME", "test_pyracast_gw9")
    assert shared_databases.migrated_schema_key(SAMPLE_SERVER) == first


def test_migrated_schema_key_changes_when_server_or_settings_inputs_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    baseline = shared_databases.migrated_schema_key(SAMPLE_SERVER)

    assert (
        shared_databases.migrated_schema_key({**SAMPLE_SERVER, "server_version_num": "180007"})
        != baseline
    )
    assert (
        shared_databases.migrated_schema_key(
            {
                **SAMPLE_SERVER,
                "template_attributes": [6, "c", "C.UTF-8", "C.UTF-8", None, None],
            }
        )
        != baseline
    )

    test_settings = connections[DEFAULT_DB_ALIAS].settings_dict["TEST"]
    with monkeypatch.context() as patch:
        patch.setitem(test_settings, "CHARSET", "SQL_ASCII")
        assert shared_databases.migrated_schema_key(SAMPLE_SERVER) != baseline

    with monkeypatch.context() as patch:
        patch.setattr(django_settings, "MIGRATION_MODULES", {"plants": None})
        assert shared_databases.migrated_schema_key(SAMPLE_SERVER) != baseline

    with monkeypatch.context() as patch:
        patch.setattr(
            django_settings,
            "CACHES",
            {
                **django_settings.CACHES,
                "extra": {"BACKEND": "django.core.cache.backends.dummy.DummyCache"},
            },
        )
        assert shared_databases.migrated_schema_key(SAMPLE_SERVER) != baseline


def test_migrated_schema_key_changes_on_migration_data_helper_model_and_signal_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    baseline = shared_databases.migrated_schema_key(SAMPLE_SERVER)

    # 1. A migration data file (TR.json) changes.
    rates_json = (
        shared_databases.ROOT / "src" / "pyracast" / "market_rules" / "migrations" / "TR.json"
    ).resolve()
    original_read_bytes = Path.read_bytes

    def altered_read_bytes(path: Path) -> bytes:
        data = original_read_bytes(path)
        if path.resolve() == rates_json:
            return data + b"\n"
        return data

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", altered_read_bytes)
        assert shared_databases.migrated_schema_key(SAMPLE_SERVER) != baseline

    # 2. A helper module imported by migrations (pyracast/db.py) changes.
    db_module = (shared_databases.ROOT / "src" / "pyracast" / "db.py").resolve()

    def altered_db_bytes(path: Path) -> bytes:
        data = original_read_bytes(path)
        if path.resolve() == db_module:
            return data + b"\n# changed\n"
        return data

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", altered_db_bytes)
        assert shared_databases.migrated_schema_key(SAMPLE_SERVER) != baseline

    # 3. A model's permission metadata changes (affects post_migrate).
    tenant_model = apps.get_model("accounts", "Tenant")
    with monkeypatch.context() as patch:
        patch.setattr(tenant_model._meta, "permissions", [("custom_perm", "Custom permission")])
        assert shared_databases.migrated_schema_key(SAMPLE_SERVER) != baseline

    # 4. A post_migrate receiver is connected.
    def extra_receiver(**kwargs: Any) -> None:
        return None

    post_migrate.connect(extra_receiver, weak=False)
    try:
        assert shared_databases.migrated_schema_key(SAMPLE_SERVER) != baseline
    finally:
        post_migrate.disconnect(extra_receiver)

    # 5. SyntaxError in a migration file still produces a changed key instead of crashing.
    mig_file = (
        shared_databases.ROOT
        / "src"
        / "pyracast"
        / "plants"
        / "migrations"
        / "0003_plant_stop_judgement_dispatched_at.py"
    ).resolve()

    def broken_mig_bytes(path: Path) -> bytes:
        if path.resolve() == mig_file:
            return b"def broken(:\n"
        return original_read_bytes(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", broken_mig_bytes)
        assert shared_databases.migrated_schema_key(SAMPLE_SERVER) != baseline

    # 6. An unrelated file outside schema inputs does not change the key.
    unrelated = tmp_path / "unrelated.py"
    unrelated.write_text("x = 1\n", encoding="utf-8")
    assert shared_databases.migrated_schema_key(SAMPLE_SERVER) == baseline


class _FakeResult:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self._rows = rows

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._rows)


class _FakeServerSession:
    def __init__(
        self,
        databases: dict[str, int] | None = None,
        *,
        in_use: set[str] | None = None,
        has_template1: bool = True,
    ) -> None:
        self.databases: dict[str, int] = dict(databases or {})
        self.in_use: set[str] = set(in_use or ())
        self.has_template1 = has_template1
        self.locked: list[tuple[int, int]] = []
        self.unlocked: list[tuple[int, int]] = []
        self.closed = False
        self._next_oid = max(self.databases.values(), default=100) + 1

    def add_database(self, name: str) -> None:
        self.databases[name] = self._next_oid
        self._next_oid += 1

    def execute(self, query: Any, params: Any = None) -> _FakeResult:
        rendered = query.as_string(None) if isinstance(query, sql.Composable) else str(query)
        if "server_version_num" in rendered:
            return _FakeResult([("180006",)])
        if "datlocprovider" in rendered:
            if not self.has_template1:
                return _FakeResult([])
            return _FakeResult([(6, "c", "en_US.utf8", "en_US.utf8", None, None)])
        if "pg_advisory_lock" in rendered:
            self.locked.append((int(params[0]), int(params[1])))
            return _FakeResult([()])
        if "pg_advisory_unlock" in rendered:
            self.unlocked.append((int(params[0]), int(params[1])))
            return _FakeResult([(True,)])
        if "SELECT 1 FROM pg_database WHERE datname" in rendered:
            return _FakeResult([(1,)]) if params[0] in self.databases else _FakeResult([])
        if "starts_with(datname" in rendered:
            prefix = str(params[0])
            matched = sorted(
                ((oid, name) for name, oid in self.databases.items() if name.startswith(prefix)),
                reverse=True,
            )
            return _FakeResult([(name,) for _oid, name in matched])
        if rendered.startswith("ALTER DATABASE "):
            parts = rendered.split('"')
            source, target = parts[1], parts[3]
            self.databases[target] = self.databases.pop(source)
            return _FakeResult([])
        if rendered.startswith("DROP DATABASE IF EXISTS "):
            target = rendered.split('"')[1]
            forced = "WITH (FORCE)" in rendered
            if not forced and target in self.in_use:
                raise psycopg.errors.ObjectInUse("database is being accessed by other users")
            self.databases.pop(target, None)
            return _FakeResult([])
        raise AssertionError(f"Unexpected SQL: {rendered}")


def test_cached_migrated_database_builds_reuses_rebuilds_prunes_and_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prefix = shared_databases.template_database_prefix("pyracast")
    in_use_old = f"{prefix}0000000000000001"
    droppable_old = f"{prefix}0000000000000002"
    orphan_staging = f"{prefix}0000000000000003_tmp_99999"
    session = _FakeServerSession(
        {in_use_old: 10, droppable_old: 11, orphan_staging: 12},
        in_use={in_use_old},
    )

    @contextmanager
    def fake_session() -> Iterator[_FakeServerSession]:
        yield session

    monkeypatch.setattr(shared_databases, "server_session", fake_session)
    built: list[str] = []

    def fake_build(staging: str) -> str:
        built.append(staging)
        session.add_database(staging)
        return staging

    # 1. Cache miss builds staging, renames atomically, and prunes old/orphan templates.
    name = shared_databases.cached_migrated_database(max_cached=1, build=fake_build)
    assert len(built) == 1
    assert built[0].startswith(f"{name}_tmp_")
    assert name in session.databases
    assert built[0] not in session.databases
    assert droppable_old not in session.databases
    assert orphan_staging not in session.databases
    assert in_use_old in session.databases
    assert session.locked == session.unlocked

    # 2. Cache hit reuses existing template without invoking builder.
    reused = shared_databases.cached_migrated_database(max_cached=1, build=fake_build)
    assert reused == name
    assert len(built) == 1

    # 3. rebuild=True (--create-db) drops and rebuilds.
    rebuilt = shared_databases.cached_migrated_database(
        rebuild=True, max_cached=1, build=fake_build
    )
    assert rebuilt == name
    assert len(built) == 2

    # 4. Failed build drops staging and never publishes the final template.
    session.databases.pop(name)

    def failing_build(staging: str) -> str:
        session.add_database(staging)
        raise RuntimeError("migration failed")

    with pytest.raises(RuntimeError, match="migration failed"):
        shared_databases.cached_migrated_database(max_cached=1, build=failing_build)
    assert name not in session.databases
    assert not any("_tmp_" in db for db in session.databases)
    assert session.locked == session.unlocked

    # 5. Missing base template fails closed.
    session.has_template1 = False
    with pytest.raises(RuntimeError, match="template1"):
        shared_databases.cached_migrated_database(build=fake_build)


@pytest.mark.parametrize(
    ("env", "xdist", "keepdb", "use_migrations", "expect_template"),
    [
        ({"CI": "true"}, False, False, True, False),
        ({"CI": "true"}, True, False, True, True),
        ({"GITHUB_ACTIONS": "true"}, False, False, True, False),
        ({}, False, False, True, True),
        ({}, True, False, True, True),
        ({}, False, True, True, False),
        ({}, False, False, False, False),
    ],
)
def test_conftest_template_selection_respects_ci_and_pytest_django_flags(
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, str],
    xdist: bool,
    keepdb: bool,
    use_migrations: bool,
    expect_template: bool,
) -> None:
    for var in ("CI", "GITHUB_ACTIONS"):
        monkeypatch.delenv(var, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    config = SimpleNamespace(workerinput={"workerid": "gw0"}) if xdist else SimpleNamespace()

    assert (
        conftest.use_migrated_template(
            config,  # type: ignore[arg-type]
            keepdb=keepdb,
            use_migrations=use_migrations,
        )
        is expect_template
    )


def test_migrated_template_database_fixture_keeps_locally_and_drops_in_ci(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, bool]] = []

    def fake_shared(run_directory: Path, label: str, build: Any, *, keep: bool = False) -> str:
        result = str(build())
        calls.append((label, keep))
        return result

    rebuilds: list[bool] = []

    def fake_cached(*, rebuild: bool = False) -> str:
        rebuilds.append(rebuild)
        return "cached_db"

    monkeypatch.setattr(shared_databases, "shared_database", fake_shared)
    monkeypatch.setattr(shared_databases, "cached_migrated_database", fake_cached)
    monkeypatch.setattr(shared_databases, "migrated_database", lambda: "ephemeral_db")

    for var in ("CI", "GITHUB_ACTIONS"):
        monkeypatch.delenv(var, raising=False)
    assert conftest.prepare_migrated_template(tmp_path, createdb=True) == "cached_db"
    assert calls[-1] == ("migrated", True)
    assert rebuilds == [True]

    monkeypatch.setenv("CI", "true")
    assert conftest.prepare_migrated_template(tmp_path, createdb=False) == "ephemeral_db"
    assert calls[-1] == ("migrated", False)
    assert os.environ.get("CI") == "true"
