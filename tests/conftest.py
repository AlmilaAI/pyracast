import gc
import logging
import math
import os
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import cast

import pytest
from django.conf import settings as django_settings
from django.core.cache import caches
from django.db import connections
from django.db.backends.base.base import NO_DB_ALIAS, BaseDatabaseWrapper
from django.db.backends.signals import connection_created
from django.utils.log import configure_logging
from hypothesis import settings
from pytest_django import DjangoDbBlocker

from pyracast import provider_retry

pytest.register_assert_rewrite("tests.support")

# The gate must be reproducible across runs and workers; `explore` is for local searches.
settings.register_profile("gate", derandomize=True, deadline=None, database=None)
settings.register_profile("explore", max_examples=2000, deadline=None)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "gate"))


E2E = Path(__file__).resolve().parent / "e2e"
TOOLING = frozenset(
    {
        "test_agent_graph",
        "test_api_schema_generation",
        "test_boot_script",
        "test_capacity_measurement",
        "test_ci_artifacts",
        "test_ci_images",
        "test_ci_result",
        "test_container_log_lines",
        "test_database_dead_peer",
        "test_deadline_ladder",
        "test_deployment_backup",
        "test_deployment_backup_lock",
        "test_deployment_bootstrap",
        "test_deployment_checks",
        "test_deployment_entry_points",
        "test_deployment_helpers",
        "test_deployment_host",
        "test_deployment_previous_helper",
        "test_deployment_rehearsal",
        "test_deployment_release_state",
        "test_deployment_reset",
        "test_deployment_secrets",
        "test_deployment_watchdog",
        "test_dev_dependencies",
        "test_dev_launcher",
        "test_documentation",
        "test_same_tree",
        "test_edge_gate",
        "test_er_diagram",
        "test_forecast_method_reference_script",
        "test_gmail_authorization",
        "test_hooks",
        "test_host_contract",
        "test_host_secrets",
        "test_image_scans",
        "test_infrastructure_settings",
        "test_merge_queue",
        "test_npm_audit",
        "test_openmeteo_access",
        "test_openmeteo_script",
        "test_operations_contracts",
        "test_operations_events",
        "test_pinned_image",
        "test_probe_origin",
        "test_probe_origin_pull",
        "test_pytest_shard",
        "test_quality_gate",
        "test_refresh_test_durations",
        "test_release_authorization",
        "test_release_environment",
        "test_release_images",
        "test_release_recovery",
        "test_release_scope",
        "test_release_unit",
        "test_release_workflow",
        "test_schema_snapshot",
        "test_shutdown_process",
        "test_solcast_capture",
        "test_sonar_configuration",
        "test_sonar_main",
        "test_start_postgres",
        "test_suite_conventions",
        "test_translations",
        "test_transmitting_mail",
        "test_version_pins",
    }
)
SUBPROCESS = frozenset(
    {
        "test_agent_graph",
        "test_api_schema_generation",
        "test_ci_images",
        "test_company_registration",
        "test_container_log_lines",
        "test_database_dead_peer",
        "test_deployment_helpers",
        "test_deployment_previous_helper",
        "test_deployment_reset",
        "test_dev_launcher",
        "test_environment",
        "test_er_diagram",
        "test_forecast_method_purity",
        "test_hooks",
        "test_image_scans",
        "test_ledgered_migrations",
        "test_operations_contracts",
        "test_package",
        "test_pinned_image",
        "test_pytest_shard",
        "test_release_authorization",
        "test_release_images",
        "test_release_recovery",
        "test_release_scope",
        "test_release_workflow",
        "test_retired_history_migrations",
        "test_shutdown_process",
        "test_solcast_capture",
        "test_sonar_configuration",
        "test_sonar_main",
        "test_stuck_worker_restart",
        "test_test_settings",
        "test_translations",
        "test_version_pins",
    }
)


def migration_modules(tests: Path) -> frozenset[str]:
    return frozenset(
        path.stem
        for path in tests.glob("test_*.py")
        if path.stem.endswith(("_migration", "_migrations"))
    )


MIGRATION = migration_modules(Path(__file__).resolve().parent)
# Modules that drive every writer of the tables with stored invariants. After each passing test
# of these modules the rows are checked with raw queries written independently of the CHECK and
# trigger definitions.
INVARIANT_AUDIT = frozenset(
    {
        "test_account_mail_outbox",
        "test_account_rotation",
        "test_admin_health_queries",
        "test_admin_health_views",
        "test_admin_plant_console",
        "test_admin_setup",
        "test_admin_workspace_management",
        "test_archive_invariants",
        "test_audit_details",
        "test_capacity_normalization",
        "test_capacity_normalization_boundaries",
        "test_change_request_boundaries",
        "test_change_request_concurrency",
        "test_change_request_constraints",
        "test_change_requests",
        "test_collection_calendar_windows",
        "test_collection_history",
        "test_collection_resilience",
        "test_collection_review_regressions",
        "test_company_registration",
        "test_epias_api",
        "test_historical_reference_import",
        "test_historical_upload",
        "test_invitation_acceptance",
        "test_invitation_lifecycle",
        "test_invitation_limits",
        "test_job_lease_invariants",
        "test_jobs",
        "test_location_correction",
        "test_mail_outcomes",
        "test_meter_period_continuity",
        "test_metering",
        "test_metering_nightly",
        "test_metering_settlement",
        "test_nightly_solcast",
        "test_notification_group_boundaries",
        "test_notification_groups",
        "test_notification_preparation",
        "test_notification_recipient_history",
        "test_notification_revocations",
        "test_notification_transmission",
        "test_notifications",
        "test_outbound_mail",
        "test_plant_code_operations",
        "test_plant_operations",
        "test_platform_workspace_authority",
        "test_production_changes",
        "test_provider_account_invariants",
        "test_provider_identity",
        "test_provider_recovery",
        "test_provider_retry",
        "test_provider_snapshot_restore",
        "test_region_editing",
        "test_reminder_boundary",
        "test_reminder_catch_up",
        "test_reminder_recipient_shape",
        "test_revalidation_schedule",
        "test_secret_reencryption",
        "test_shared_reminder_schedule",
        "test_social_accounts",
        "test_transactional_mail",
        "test_trash_operations",
        "test_workspace_admin_invitations",
        "test_workspace_http_failures",
        "test_workspace_ledger_constraints",
        "test_workspace_member_removal",
        "test_workspaces",
    }
)
SELECTION_SETS = {
    "tooling": TOOLING,
    "subprocess": SUBPROCESS,
    "migration": MIGRATION,
    "browser": frozenset(path.stem for path in E2E.glob("test_*.py")),
    "live": frozenset({"test_epias_live", "test_live_queue"}),
}
MODULE_MARKERS = {
    module: frozenset(marker for marker, modules in SELECTION_SETS.items() if module in modules)
    for module in set[str]().union(*SELECTION_SETS.values())
}


MIGRATION_TIMEOUT_SECONDS = 900
# Both count collections of the middle generation, which come before every full one.
FULL_COLLECTION_BETWEEN_TESTS = 250
FULL_COLLECTION_WITHIN_A_TEST = 1000
DATABASE_FIXTURES = frozenset({"db", "transactional_db", "live_server"})


def _should_apply_migration_timeout(config: pytest.Config) -> bool:
    if not (
        config.pluginmanager.hasplugin("timeout")
        or config.pluginmanager.hasplugin("pytest_timeout")
    ):
        return False
    # An item marker takes precedence over even an explicit command-line timeout.
    if config.getoption("timeout", default=None) is not None or "PYTEST_TIMEOUT" in os.environ:
        return False
    overrides = config.getoption("override_ini", default=None) or ()
    if any(entry.partition("=")[0].strip() == "timeout" for entry in overrides):
        return False
    configured = float(config.getini("timeout") or 0)
    return math.isfinite(configured) and 0 < configured < MIGRATION_TIMEOUT_SECONDS


def uses_database(item: pytest.Item) -> bool:
    fixtures: list[str] = getattr(item, "fixturenames", [])
    return item.get_closest_marker("django_db") is not None or not DATABASE_FIXTURES.isdisjoint(
        fixtures
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    # xdist hands out the order in even runs, so some workers have work while one migrates.
    items.sort(key=uses_database)
    apply_migration_timeout = _should_apply_migration_timeout(config)
    for item in items:
        for marker in MODULE_MARKERS.get(item.path.stem, ()):
            item.add_marker(marker)
        if (
            apply_migration_timeout
            and item.get_closest_marker("migration") is not None
            and item.get_closest_marker("timeout") is None
        ):
            item.add_marker(pytest.mark.timeout(MIGRATION_TIMEOUT_SECONDS))


def pytest_collection_finish() -> None:
    # Every full garbage collection walks the collected suite again, a tenth of the time of a
    # database test. The young generations keep their pace, because tests measure memory, and
    # nothing is frozen, because Hypothesis looks up referrers.
    young, middle, _ = gc.get_threshold()
    gc.set_threshold(young, middle, FULL_COLLECTION_WITHIN_A_TEST)


def collect_garbage_between_tests() -> None:
    # A full collection stops every thread. After minutes of tests it takes seconds, on a hosted
    # machine longer than a test waits for its other thread.
    if gc.get_count()[2] >= FULL_COLLECTION_BETWEEN_TESTS:
        gc.collect()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item: pytest.Item) -> Iterator[None]:
    # Runs after the test body and before fixture teardown flushes its database.
    yield
    if item.path.stem in INVARIANT_AUDIT and item.get_closest_marker("django_db"):
        # Imported here: the support module loads models, which needs Django set up.
        from tests.support.invariants import stored_violations

        assert stored_violations() == {}


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown() -> Iterator[None]:
    # pytest-django leaves a non-transactional test's connection open; the next test on the
    # worker would then reach the database through close_old_connections without access.
    try:
        yield
    finally:
        connections.close_all()
        collect_garbage_between_tests()


@pytest.fixture(autouse=True)
def fresh_throttle_counters() -> None:
    caches["throttle"].clear()


@pytest.fixture(autouse=True)
def fresh_deferrals(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.support.deferrals import reset_deferrals

    reset_deferrals(monkeypatch)


@pytest.fixture(autouse=True)
def fresh_unread_outages(monkeypatch: pytest.MonkeyPatch) -> None:
    if jobs := sys.modules.get("pyracast.notifications.jobs"):
        monkeypatch.setattr(jobs._unread_outages, "_found_at", None)


@pytest.fixture(autouse=True)
def fresh_quiet_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    from pyracast.method_forecasts import retrospective_throttle

    monkeypatch.setattr(retrospective_throttle._Quiet, "since", None)


@pytest.fixture(autouse=True)
def retry_jitter(monkeypatch: pytest.MonkeyPatch) -> Callable[[int], None]:
    def set_jitter(seconds: int) -> None:
        checked = provider_retry.checked_jitter_seconds(seconds)
        monkeypatch.setattr(provider_retry, "draw_jitter_seconds", lambda: checked)

    set_jitter(0)
    return set_jitter


@pytest.fixture
def paid_road_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """For what the paid account does by itself; tests/test_weather_roads.py has every road."""
    from pyracast.openmeteo.access import ROADS, Mode, Road

    monkeypatch.setitem(cast("dict[Mode, tuple[Road, ...]]", ROADS), Mode.PAID, (Road.PAID,))


@pytest.fixture(autouse=True)
def silent_weather_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """The provider's public store is down unless a test opens it with its own answers."""
    from pyracast.openmeteo import fetch
    from tests.support.public_store import store_is_down

    monkeypatch.setattr(fetch, "read_run_apart", store_is_down)


@pytest.fixture(autouse=True)
def silent_weather_centres(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the tests of their collection and of the dispatcher's budget ask for their runs."""
    from pyracast.weather_centres import collection

    monkeypatch.setattr(collection, "_dispatch", lambda _actor, _now: 0)


@pytest.fixture
def restored_logging() -> Iterator[None]:
    # Request it before `capsys`: the handlers it rebuilds must bind the streams capsys restores.
    yield
    configure_logging(django_settings.LOGGING_CONFIG, django_settings.LOGGING)


@pytest.fixture
def pyracast_logs(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> pytest.LogCaptureFixture:
    # The "pyracast" logger does not propagate, so caplog sees its records only through this.
    monkeypatch.setattr(logging.getLogger("pyracast"), "propagate", True)
    caplog.set_level(logging.INFO, logger="pyracast")
    return caplog


@pytest.fixture(scope="session")
def database_maintenance_timeout() -> Iterator[None]:
    def set_maintenance_deadline(connection: BaseDatabaseWrapper, **kwargs: object) -> None:
        if connection.vendor == "postgresql" and connection.alias == NO_DB_ALIAS:
            with connection.cursor() as cursor:
                cursor.execute("SET statement_timeout = '300s'")

    # Keep the receiver installed through pytest-django's CREATE and DROP DATABASE.
    connection_created.connect(set_maintenance_deadline, weak=False)
    try:
        yield
    finally:
        connection_created.disconnect(set_maintenance_deadline)


def is_xdist_worker(config: pytest.Config) -> bool:
    return hasattr(config, "workerinput")


@pytest.fixture(scope="session")
def run_directory(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The directory all workers of this run share."""
    own = tmp_path_factory.getbasetemp()
    return own.parent if is_xdist_worker(request.config) else own


@pytest.fixture(scope="session")
def migrated_template_database(
    run_directory: Path, django_db_blocker: DjangoDbBlocker, database_maintenance_timeout: None
) -> str:
    from tests.support.shared_databases import migrated_database, shared_database

    with django_db_blocker.unblock():
        return shared_database(run_directory, "migrated", migrated_database)


@pytest.fixture(scope="session")
def django_db_modify_db_settings(
    request: pytest.FixtureRequest,
    django_db_modify_db_settings: None,
    django_db_keepdb: bool,
    django_db_use_migrations: bool,
    database_maintenance_timeout: None,
) -> None:
    if is_xdist_worker(request.config) and django_db_use_migrations and not django_db_keepdb:
        template = request.getfixturevalue("migrated_template_database")
        connections["default"].settings_dict["TEST"]["TEMPLATE"] = template


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session: pytest.Session) -> None:
    # Runs once per run: xdist's controller finishes after its workers dropped their copies.
    if not is_xdist_worker(session.config):
        from tests.support.shared_databases import drop_shared_databases

        directories: pytest.TempPathFactory = vars(session.config)["_tmp_path_factory"]
        drop_shared_databases(directories.getbasetemp())


@pytest.fixture(autouse=True)
def weather_services(request: pytest.FixtureRequest) -> None:
    # Transactional tests flush the migration's platform accounts between examples.
    if not request.node.get_closest_marker("django_db"):
        return
    request.getfixturevalue("_django_db_helper")
    from tests.support.weather_accounts import seed_services

    seed_services()
