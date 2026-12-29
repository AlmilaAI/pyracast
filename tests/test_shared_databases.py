from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from django.apps import apps
from django.conf import settings as django_settings
from django.db import DEFAULT_DB_ALIAS, connections
from django.db.models.signals import post_migrate

from tests import conftest
from tests.support import shared_databases

SAMPLE_SERVER: dict[str, object] = {
    "server_version_num": "190000",
    "current_user": "pyracast",
    "base_template": "template1",
    "template_attributes": [
        "1",
        "6",
        "c",
        "en_US.utf8",
        "en_US.utf8",
        None,
        None,
        "2.39",
        "postgres",
        "1663",
        None,
        "-1",
    ],
    "db_role_settings": [],
}


class _DisableMigrations:
    """Matches pytest-django's DisableMigrations interface (no .items())."""

    def __contains__(self, item: object) -> bool:
        return True

    def __getitem__(self, item: object) -> None:
        return None


def test_reuse_migrated_template_is_disabled_in_ci_and_enabled_locally() -> None:
    assert shared_databases.reuse_migrated_template({}) is True
    assert shared_databases.reuse_migrated_template({"CI": ""}) is True
    assert shared_databases.reuse_migrated_template({"CI": "true"}) is False
    assert shared_databases.reuse_migrated_template({"CI": "1"}) is False
    assert shared_databases.reuse_migrated_template({"GITHUB_ACTIONS": "true"}) is False


def test_template_names_do_not_collide_for_long_owners_and_stay_within_63_bytes() -> None:
    key_a = "a" * 64
    key_b = "b" * 64
    prefix_a = shared_databases.template_database_prefix("pyracast_worktree_a")
    prefix_b = shared_databases.template_database_prefix("pyracast_worktree_b")
    assert prefix_a != prefix_b

    for own_name in ("pyracast", "pyracast_worktree_a", "pyracast_" + "x" * 80):
        prefix = shared_databases.template_database_prefix(own_name)
        name_a = shared_databases.template_database_name(own_name, key_a)
        name_b = shared_databases.template_database_name(own_name, key_b)
        staging = shared_databases.staging_database_name(name_a, pid=4_194_304, nonce="a1b2c3")

        assert name_a.startswith(prefix)
        assert name_b.startswith(prefix)
        assert name_a != name_b
        assert len(name_a.encode("utf-8")) <= 63
        assert len(staging.encode("utf-8")) <= 63
        assert shared_databases.is_managed_template_name(prefix, name_a)
        assert shared_databases.is_managed_staging_name(prefix, staging)
        assert not shared_databases.is_managed_template_name(prefix, staging)
        assert not shared_databases.is_managed_staging_name(prefix, name_a)
        assert not shared_databases.is_managed_template_name(prefix, f"{prefix}manual_backup")
        assert not shared_databases.is_managed_staging_name(prefix, f"{prefix}manual_backup")


def test_classify_database_row_distinguishes_valid_invalid_and_foreign_databases() -> None:
    assert shared_databases._classify_database_row(None) is None
    assert shared_databases._classify_database_row((-1, True)) == "valid"
    assert shared_databases._classify_database_row((-2, True)) == "invalid"
    assert shared_databases._classify_database_row((-1, False)) == "foreign"
    assert shared_databases._classify_database_row((-2, False)) == "foreign"


def test_kept_shared_database_is_built_once_and_skipped_by_drop_shared_databases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dropped: list[str] = []
    monkeypatch.setattr(shared_databases, "drop_database", dropped.append)
    built: list[str] = []

    def build_kept() -> str:
        built.append("kept")
        return "test_tpl_0123456789ab_0123456789abcdef"

    def build_ephemeral() -> str:
        built.append("ephemeral")
        return "test_pyracast_migrated"

    assert [
        shared_databases.shared_database(tmp_path, "migrated", build_kept, keep=True)
        for _ in range(2)
    ] == ["test_tpl_0123456789ab_0123456789abcdef"] * 2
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

    for variant in (
        {**SAMPLE_SERVER, "server_version_num": "190001"},
        {**SAMPLE_SERVER, "current_user": "other_role"},
        {**SAMPLE_SERVER, "db_role_settings": [["pyracast", ["search_path=custom"]]]},
        {
            **SAMPLE_SERVER,
            "template_attributes": [
                "1",
                "6",
                "i",
                "en_US.utf8",
                "en_US.utf8",
                "en-x-icu",
                None,
                "2.39",
                "postgres",
                "1663",
                None,
                "-1",
            ],
        },
    ):
        assert shared_databases.migrated_schema_key(variant) != baseline

    settings_dict = connections[DEFAULT_DB_ALIAS].settings_dict
    with monkeypatch.context() as patch:
        patch.setitem(settings_dict["TEST"], "CHARSET", "SQL_ASCII")
        assert shared_databases.migrated_schema_key(SAMPLE_SERVER) != baseline

    with monkeypatch.context() as patch:
        patch.setitem(settings_dict, "USER", "other_user")
        assert shared_databases.migrated_schema_key(SAMPLE_SERVER) != baseline

    with monkeypatch.context() as patch:
        patch.setitem(settings_dict["OPTIONS"], "options", "-c search_path=alt")
        assert shared_databases.migrated_schema_key(SAMPLE_SERVER) != baseline

    with monkeypatch.context() as patch:
        patch.setattr(django_settings, "MIGRATION_MODULES", {"plants": None})
        assert shared_databases.migrated_schema_key(SAMPLE_SERVER) != baseline

    # pytest-django's DisableMigrations lacks .items() and must still hash cleanly.
    with monkeypatch.context() as patch:
        patch.setattr(django_settings, "MIGRATION_MODULES", _DisableMigrations())
        disabled = shared_databases.migrated_schema_key(SAMPLE_SERVER)
        assert disabled != baseline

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


def test_migrated_schema_key_changes_on_migration_data_schema_files_models_and_signal_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    baseline = shared_databases.migrated_schema_key(SAMPLE_SERVER)
    original_read_bytes = Path.read_bytes

    def altered_for(target: Path) -> Any:
        resolved = target.resolve()

        def read_bytes(path: Path) -> bytes:
            data = original_read_bytes(path)
            return data + b"\n" if path.resolve() == resolved else data

        return read_bytes

    for watched in (
        shared_databases.ROOT / "src" / "pyracast" / "market_rules" / "migrations" / "TR.json",
        shared_databases.ROOT / "src" / "pyracast" / "db.py",
        shared_databases.ROOT / "src" / "pyracast" / "schema_objects.py",
    ):
        with monkeypatch.context() as patch:
            patch.setattr(Path, "read_bytes", altered_for(watched))
            assert shared_databases.migrated_schema_key(SAMPLE_SERVER) != baseline

    tenant_model = apps.get_model("accounts", "Tenant")
    with monkeypatch.context() as patch:
        patch.setattr(tenant_model._meta, "permissions", [("custom_perm", "Custom permission")])
        assert shared_databases.migrated_schema_key(SAMPLE_SERVER) != baseline

    def receiver_a(**kwargs: Any) -> None:
        return None

    def receiver_b(**kwargs: Any) -> None:
        return None

    accounts_cfg = apps.get_app_config("accounts")
    plants_cfg = apps.get_app_config("plants")

    # Distinct sender bindings must produce distinct keys.
    post_migrate.connect(receiver_a, sender=accounts_cfg, weak=False)
    try:
        key_accounts = shared_databases.migrated_schema_key(SAMPLE_SERVER)
    finally:
        post_migrate.disconnect(receiver_a, sender=accounts_cfg)

    post_migrate.connect(receiver_a, sender=plants_cfg, weak=False)
    try:
        key_plants = shared_databases.migrated_schema_key(SAMPLE_SERVER)
    finally:
        post_migrate.disconnect(receiver_a, sender=plants_cfg)
    assert key_accounts != baseline
    assert key_plants != baseline
    assert key_accounts != key_plants

    # Distinct receiver dispatch orders must produce distinct keys.
    post_migrate.connect(receiver_a, weak=False)
    post_migrate.connect(receiver_b, weak=False)
    try:
        key_ab = shared_databases.migrated_schema_key(SAMPLE_SERVER)
    finally:
        post_migrate.disconnect(receiver_b)
        post_migrate.disconnect(receiver_a)

    post_migrate.connect(receiver_b, weak=False)
    post_migrate.connect(receiver_a, weak=False)
    try:
        key_ba = shared_databases.migrated_schema_key(SAMPLE_SERVER)
    finally:
        post_migrate.disconnect(receiver_a)
        post_migrate.disconnect(receiver_b)
    assert key_ab != key_ba

    # An unrelated file outside schema inputs does not change the key.
    (tmp_path / "unrelated.py").write_text("x = 1\n", encoding="utf-8")
    assert shared_databases.migrated_schema_key(SAMPLE_SERVER) == baseline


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


def test_prepare_migrated_template_leases_locally_pins_second_worker_and_stays_ephemeral_in_ci(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _FakeLease:
        def __init__(self, name: str) -> None:
            self.name = name
            self.released = False

        def release(self) -> None:
            self.released = True

    acquired_calls: list[bool] = []
    pinned_calls: list[str] = []

    def fake_acquire(*, rebuild: bool = False) -> Any:
        acquired_calls.append(rebuild)
        return _FakeLease("test_tpl_0123456789ab_0123456789abcdef")

    def fake_pin(name: str) -> Any:
        pinned_calls.append(name)
        return _FakeLease(name)

    monkeypatch.setattr(shared_databases, "acquire_cached_migrated_database", fake_acquire)
    monkeypatch.setattr(shared_databases, "pin_cached_migrated_database", fake_pin)
    monkeypatch.setattr(shared_databases, "migrated_database", lambda: "ephemeral_db")

    for var in ("CI", "GITHUB_ACTIONS"):
        monkeypatch.delenv(var, raising=False)

    # First local worker builds/acquires a lease and writes migrated.kept.
    first_name, first_lease = conftest.prepare_migrated_template(tmp_path, createdb=True)
    assert first_name == "test_tpl_0123456789ab_0123456789abcdef"
    assert isinstance(first_lease, _FakeLease)
    assert acquired_calls == [True]
    assert pinned_calls == []
    assert (tmp_path / "migrated.kept").read_text(encoding="utf-8") == first_name

    # Second local worker reads migrated.kept and pins the template instead of rebuilding.
    second_name, second_lease = conftest.prepare_migrated_template(tmp_path, createdb=True)
    assert second_name == first_name
    assert isinstance(second_lease, _FakeLease)
    assert acquired_calls == [True]
    assert pinned_calls == [first_name]

    # CI stays ephemeral and returns no lease.
    ci_dir = tmp_path / "ci"
    ci_dir.mkdir()
    monkeypatch.setenv("CI", "true")
    ci_name, ci_lease = conftest.prepare_migrated_template(ci_dir, createdb=False)
    assert ci_name == "ephemeral_db"
    assert ci_lease is None
    assert (ci_dir / "migrated.database").read_text(encoding="utf-8") == "ephemeral_db"
