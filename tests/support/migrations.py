from collections.abc import Collection
from datetime import date, datetime
from typing import Any, cast
from uuid import uuid4

from django.apps.registry import Apps
from django.contrib.auth.models import User
from django.core.management.color import no_style
from django.db import connection, migrations
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.recorder import MigrationRecorder
from django.db.migrations.state import ProjectState
from django.db.models import Manager, Model, QuerySet

from pyracast.accounts.models import Membership, Tenant
from pyracast.connections.models import ProviderAccount, SiteBinding
from pyracast.metering.models import EpiasCollectionJob, EpiasConnection
from pyracast.plants.models import Plant, PlantConfiguration, PlantEvent, PlantSubmission
from pyracast.regions.models import Region
from tests.support.domain import NOW, System


def historical_state(*targets: tuple[str, str]) -> Apps:
    return MigrationExecutor(connection).loader.project_state(list(targets)).apps


def historical_rows[M: Model](apps: Apps, model: type[M]) -> Manager[M]:
    historical = apps.get_model(model._meta.app_label, model._meta.object_name)
    return cast("Manager[M]", historical._default_manager)


def historical_create[M: Model](apps: Apps, model: type[M], **values: object) -> M:
    if model in (PlantConfiguration, PlantSubmission):
        values.setdefault("mounting_type", "fixed")
    return historical_rows(apps, model).create(**values)


def legacy_system(apps: Apps) -> System:
    member = User.objects.create(username="member")
    admin = User.objects.create(username="admin", is_staff=True, is_superuser=True)
    tenant = historical_create(apps, Tenant, name="Tenant")
    historical_create(apps, Membership, tenant_id=tenant.pk, user_id=member.pk, role="admin")
    region = historical_create(
        apps,
        Region,
        tenant_id=tenant.pk,
        name="Site",
        latitude=40,
        longitude=29,
        timezone="Europe/Istanbul",
    )
    account = historical_create(
        apps,
        ProviderAccount,
        provider="fixture",
        external_account_id="customer",
    )
    binding = historical_create(
        apps,
        SiteBinding,
        region_id=region.pk,
        provider_account_id=account.pk,
        region_revision=1,
        latitude=40,
        longitude=29,
        timezone="Europe/Istanbul",
        site_id="site",
        capacity_kw=1,
        capacity_semantics_verified=True,
        health="healthy",
        validated_at=NOW,
        validated_credential_revision=1,
    )
    return System(member, admin, tenant, region, account, binding)


def legacy_configuration(apps: Apps, system: System) -> tuple[int, int]:
    plant = apps.get_model("plants", "Plant")._default_manager.create(
        region_id=system.region.pk, name="Plant"
    )
    configuration = apps.get_model("plants", "PlantConfiguration")._default_manager.create(
        **{
            "plant_id": plant.pk,
            "region_id": system.region.pk,
            "binding_id": system.binding.pk,
            "created_by_id": system.member.pk,
            "revision": 1,
            "dc_capacity_mw": 130,
            "export_limit_mw": 100,
            "mounting_type": "fixed",
            **(
                {
                    "region_revision": system.region.revision,
                    "latitude": system.region.latitude,
                    "longitude": system.region.longitude,
                    "timezone": system.region.timezone,
                }
                if any(
                    field.name == "region_revision"
                    for field in apps.get_model("plants", "PlantConfiguration")._meta.fields
                )
                else {}
            ),
        }
    )
    plant.current_configuration_id = configuration.pk
    plant.save(update_fields=("current_configuration",))
    return plant.pk, configuration.pk


def legacy_epias_job(
    apps: Apps, system: System, plant_id: int, configuration_id: int
) -> EpiasCollectionJob:
    connection = historical_create(
        apps,
        EpiasConnection,
        plant_id=plant_id,
        provider_plant_id=2,
        eic="40X0000000000002",
        name="Plant",
        connected_by_id=system.admin.pk,
    )
    historical_create(
        apps,
        PlantEvent,
        plant_id=plant_id,
        actor_id=system.admin.pk,
        action="epias_connected",
        details={
            "revision": 1,
            "provider_plant_id": connection.provider_plant_id,
            "eic": connection.eic,
        },
    )
    return historical_create(
        apps,
        EpiasCollectionJob,
        plant_id=plant_id,
        configuration_id=configuration_id,
        connection_id=connection.pk,
        connection_revision=1,
        provider_plant={"id": connection.provider_plant_id, "eic": connection.eic},
        target_day=NOW.date(),
        scheduled_for=NOW,
        next_attempt_at=NOW,
    )


def legacy_proposal(
    apps: Apps,
    system: System,
    plant_id: int,
    configuration_id: int,
    *,
    proposer_id: int,
    kind: str,
    **review: object,
) -> Any:
    membership = historical_rows(apps, Membership).get(
        tenant_id=system.tenant.pk,
        user_id=proposer_id,
    )
    return apps.get_model("change_requests", "ChangeRequest")._default_manager.create(
        kind=kind,
        plant_id=plant_id,
        configuration_id=configuration_id,
        proposer_membership_id=membership.pk,
        proposed_by_id=proposer_id,
        idempotency_key=uuid4(),
        payload_sha256="a" * 64,
        **review,
    )


def record_cutover_facts(plant_id: int, actor_id: int, recorded_at: datetime) -> None:
    location = ("plants", "0016_configuration_location")
    migrate(location)
    apps = historical_state(location)
    plant = historical_rows(apps, Plant).get(pk=plant_id)
    configuration_id = plant.current_configuration_id
    assert configuration_id is not None
    historical_rows(apps, PlantConfiguration).filter(
        pk=configuration_id, created_at__gt=recorded_at
    ).update(created_at=recorded_at)
    facts = apps.get_model("plants", "PlantMethodFacts")
    facts._default_manager.create(
        **{
            "plant_id": plant_id,
            "revision": 1,
            "altitude_m": 1000,
            "history_from": date(2025, 11, 1),
            "recorded_at": recorded_at,
            "actor_id": actor_id,
            "reason": "Record plant history",
            "facts": [{"first_day": "2025-11-01", "dc_mw": 130, "export_limit_mw": 100}],
        }
    )


def leaf_nodes() -> list[tuple[str, str]]:
    return list(MigrationExecutor(connection).loader.graph.leaf_nodes())


def _unapply(executor: MigrationExecutor, plan: list[tuple[migrations.Migration, bool]]) -> None:
    # Follows Django's private backwards migration-state setup; recheck on Django upgrades.
    executor.recorder.ensure_schema()
    # Follow Django's full forward plan, including applied nodes outside the rollback.
    # Snapshot definitions before each target without re-rendering related models.
    loader = executor.loader
    state = ProjectState(real_apps=loader.unmigrated_apps)
    needed = {migration for migration, _ in plan}
    before = {}
    for migration, _ in executor.migration_plan(loader.graph.leaf_nodes(), clean_start=True):
        if (migration.app_label, migration.name) not in loader.applied_migrations:
            continue
        if migration in needed:
            before[migration] = state
        state = migration.mutate_state(state, preserve=migration in needed)

    for migration, _ in plan:
        state = before.pop(migration)
        # Render once so the operation states inside this node can share the registry.
        _ = state.apps
        executor.unapply_migration(state, migration)
    executor.check_replacements()


def migrate(*targets: tuple[str, str]) -> None:
    executor = MigrationExecutor(connection)
    plan = executor.migration_plan(list(targets))
    months = []
    refusals = []
    for migration, backwards in plan:
        if backwards and (migration.app_label, migration.name) == (
            "hosted_weather",
            "0014_weather_accounts",
        ):
            from django.db.models import Sum
            from django.db.models.functions import TruncMonth

            from pyracast.hosted_weather.models import HISTORY, WeatherIncident, WeatherUsage

            months = list(
                WeatherUsage.objects.filter(usage_class__in=HISTORY)
                .annotate(month=TruncMonth("utc_date"))
                .values("month")
                .annotate(calls=Sum("calls"))
            )
            refusals = list(
                WeatherIncident.objects.filter(
                    scope__in=["account", "credential_generation"], status="open"
                ).values_list("opened_at", flat=True)
            )
        # Historical fixtures need the earlier schema only. No inverse transfer exists.
        if (
            backwards
            and migration.app_label == "hosted_weather"
            and migration.name in ("0007_weather_feeds", "0014_weather_accounts")
        ):
            operations = migration.operations
            assert isinstance(operations, list)
            operations[:] = [
                op for op in migration.operations if not isinstance(op, migrations.RunPython)
            ]
    # Carrying weather history across the rollback needs Django's final project state.
    if plan and all(backwards for _, backwards in plan) and not (months or refusals):
        _unapply(executor, plan)
        return
    state = executor.migrate(list(targets), plan=plan)
    if months or refusals:
        tables = connection.introspection.table_names()
        if "hosted_weather_weatherhistoryallowance" in tables:
            for month in months:
                state.apps.get_model(
                    "hosted_weather", "WeatherHistoryAllowance"
                )._default_manager.create(**month)
            if refusals:
                hold = state.apps.get_registered_model("hosted_weather", "WeatherHistoryHold")
                fields: dict[str, object] = {"access_refused": True}
                if "access_refused_at" in {field.name for field in hold._meta.fields}:
                    fields.update(access_refused_at=max(refusals), refusal_generation=1)
                hold._default_manager.update_or_create(pk=1, defaults=fields)


def migrate_schema(*targets: tuple[str, str]) -> Apps:
    migrate(*targets)
    loader = MigrationLoader(connection)
    applied = loader.applied_migrations.keys() & loader.graph.nodes.keys()
    # A backward plan can also remove dependents outside its target apps.
    heads = [
        node
        for node in sorted(applied)
        if all(child.key not in applied for child in loader.graph.node_map[node].children)
    ]
    return loader.project_state(heads).apps


def row_values(rows: QuerySet[Model], fields: Collection[str] | None = None) -> dict[str, Any]:
    """The one row's values in the columns its table has at the current migration state."""
    with connection.cursor() as cursor:
        present = {
            column.name
            for column in connection.introspection.get_table_description(
                cursor, rows.model._meta.db_table
            )
        }
    names = [
        field.attname
        for field in rows.model._meta.concrete_fields
        if field.column in present and (fields is None or field.attname in fields)
    ]
    return rows.values(*names).get()


def table_columns(table: str) -> tuple[str, ...]:
    with connection.cursor() as cursor:
        return tuple(
            item.name for item in connection.introspection.get_table_description(cursor, table)
        )


def forward() -> None:
    migrate(*leaf_nodes())


def clear_migration_rows() -> None:
    # A transaction the test left open would hold the restore uncommitted; closing discards it.
    connection.close()
    # Rows a failed test left can make a forward migration refuse; teardown deletes them anyway.
    with connection.cursor() as cursor:
        tables = connection.introspection.table_names(cursor)
    recorder = MigrationRecorder.Migration._meta.db_table
    connection.ops.execute_sql_flush(
        connection.ops.sql_flush(
            no_style(), [table for table in tables if table != recorder], allow_cascade=True
        )
    )


def reset_to_leaf() -> None:
    clear_migration_rows()
    forward()


def constraints(table: str) -> dict[str, Any]:
    with connection.cursor() as cursor:
        return dict(connection.introspection.get_constraints(cursor, table))


def checks(table: str) -> set[str]:
    return {name for name, details in constraints(table).items() if details["check"]}


def triggers() -> set[str]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT tgname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
            "JOIN pg_namespace ns ON ns.oid = c.relnamespace "
            "WHERE ns.nspname = current_schema() AND NOT t.tgisinternal"
        )
        return {name for (name,) in cursor.fetchall()}
