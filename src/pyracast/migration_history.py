import re
from collections.abc import Sequence
from typing import Any, Literal

from django.db import migrations, models
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.migrations.migration import Migration
from django.db.migrations.operations.base import Operation
from django.db.migrations.state import ProjectState

type MigrationClass = Literal["additive", "closing"]

HISTORY: tuple[tuple[str, str], ...] = (
    ("accounts", "0001_initial"),
    ("change_requests", "0001_initial"),
    ("hosted_weather", "0001_initial"),
    ("incidents", "0001_initial"),
    ("metering", "0001_initial"),
    ("method_forecasts", "0001_initial"),
    ("notifications", "0001_initial"),
    ("orchestration", "0001_initial"),
    ("outreach", "0001_initial"),
    ("outreach", "0002_mail_recipients"),
    ("plants", "0001_initial"),
    ("regions", "0001_initial"),
    ("weather_centres", "0001_initial"),
    ("hosted_weather", "0002_point_history"),
    ("weather_centres", "0002_point_history"),
    ("weather_centres", "0003_centrerun_valid_day_uniq"),
    ("metering", "0002_plantcodeproposal_agreed_consent"),
    ("accounts", "0002_terms_acceptance"),
    ("notifications", "0002_forecast_recipient_preferences"),
    ("hosted_weather", "0003_weatherservice_in_use"),
    ("metering", "0003_system_plan_basis"),
    ("plants", "0002_productionobservation_plant_n_distinct"),
    ("metering", "0004_market_history_pause"),
    ("orchestration", "0002_health_faults"),
    ("orchestration", "0003_forecast_phase_label"),
    ("metering", "0005_system_marginal_price"),
    ("market_rules", "0001_initial"),
    ("market_rules", "0002_rates"),
    ("incidents", "0002_partiallosscontradiction"),
    ("incidents", "0003_check_open_partial_losses"),
    ("method_forecasts", "0002_kept_past"),
    ("weather_centres", "0004_centrerunstate"),
    ("incidents", "0004_drop_expected_return"),
    ("change_requests", "0002_drop_expected_return"),
    ("incidents", "0005_fault_reason"),
    ("change_requests", "0003_fault_reason"),
    ("plants", "0003_plant_stop_judgement_dispatched_at"),
    ("weather_centres", "0005_hosted_run_states"),
    ("method_forecasts", "0003_keptpast_finished_at"),
    ("metering", "0006_official_schedule_unit_not_listed"),
    ("metering", "0007_schedule_repair_requested_at"),
    ("incidents", "0006_grid_limit"),
    ("change_requests", "0004_grid_limit"),
    ("incidents", "0007_stop_question_period"),
    ("weather_centres", "0006_weathernext_renewal"),
    ("plants", "0004_panel_care"),
    ("metering", "0008_directory_conflict"),
    ("incidents", "0008_incident_acknowledgement"),
    ("accounts", "0003_workspace_trial_roles"),
    ("outreach", "0003_workspace_call_record"),
    ("accounts", "0004_portfolio_feed_token"),
    ("weather_centres", "0007_centrerun_layout_sha256"),
    ("plants", "0005_filed_plan_confirmation"),
    ("outreach", "0004_proof_request"),
    ("market_rules", "0003_price_limits"),
    ("incidents", "0009_system_price_stops"),
    ("accounts", "0005_workspace_deletion"),
    ("method_forecasts", "0004_deleted_days"),
    ("outreach", "0005_closed_by_deletion"),
    ("method_forecasts", "0005_settled_terms_month"),
    ("outreach", "0006_register"),
    ("weather_centres", "0008_countryrun"),
    ("market_rules", "0004_grid_fees"),
    ("plants", "0006_past_days_start"),
    ("incidents", "0010_price_stop_choices"),
    ("plants", "0007_support_price"),
    ("market_rules", "0005_dollar_rates"),
    ("links", "0001_initial"),
    ("accounts", "0006_user_activity"),
)

_QUOTED_LITERALS = re.compile(r"'(?:''|[^'])*'")
_CREATE_TABLE = re.compile(r'^CREATE TABLE "([^"]+)" \(')
_CREATE_INDEX = re.compile(r'^CREATE (?:UNIQUE )?INDEX "[^"]+" ON "([^"]+)" ')
_ALTER_CREATED_TABLE = re.compile(
    r'^ALTER TABLE "([^"]+)" (?:ADD CONSTRAINT |ADD COLUMN |ALTER COLUMN "[^"]+" DROP DEFAULT$)'
)
_TABLE_REFERENCE = re.compile(
    r'\b(?:REFERENCES|INHERITS|LIKE)\s+(?:"[^"]+"\.)?"([^"]+)"',
    re.IGNORECASE,
)
_ADD_NULLABLE_COLUMN = re.compile(r'^ALTER TABLE "([^"]+)" ADD COLUMN "[^"]+" (.+) NULL$')
_PLAIN_COLUMN_TYPE = re.compile(
    r"^(?:"
    r"boolean|smallint|integer|bigint|double precision|text|bytea"
    r"|date|time|timestamp with time zone|interval|uuid|jsonb|inet"
    r"|varchar(?:\(\d+\))?|numeric(?:\(\d+, \d+\))?"
    r")$"
)


def _new_tables(before: ProjectState, after: ProjectState) -> set[str]:
    tables: set[str] = set()
    for app, model_name in after.models.keys() - before.models.keys():
        model = after.apps.get_model(app, model_name)
        if model._meta.managed and not model._meta.proxy:
            tables.add(model._meta.db_table)
    return tables


def _table_of(state: ProjectState, app_label: str, model_name: str) -> str:
    return str(state.apps.get_model(app_label, model_name)._meta.db_table)


def _references_existing(model: type[models.Model], created_tables: set[str]) -> bool:
    for field in (*model._meta.local_fields, *model._meta.local_many_to_many):
        if (remote := field.remote_field) is not None and (
            remote.model._meta.db_table not in created_tables
        ):
            return True
    return False


def _additive_field(field: models.Field[Any, Any]) -> bool:
    return (
        field.null is True
        and not isinstance(field, models.GeneratedField)
        and field.default is models.NOT_PROVIDED
        and field.db_default is models.NOT_PROVIDED
        and not field.unique
        and not field.primary_key
        and not getattr(field, "db_index", False)
        and not field.is_relation
    )


def _additive_operation(
    operation: Operation,
    app_label: str,
    before: ProjectState,
    after: ProjectState,
    created_tables: set[str],
) -> bool:
    if isinstance(operation, migrations.CreateModel):
        added = _new_tables(before, after)
        if not added:
            return False
        created_tables.update(added)
        return not any(
            _references_existing(after.apps.get_model(app, name), created_tables)
            for app, name in after.models.keys() - before.models.keys()
        )
    if isinstance(operation, migrations.AddField):
        if _table_of(before, app_label, operation.model_name) in created_tables:
            model = after.apps.get_model(app_label, operation.model_name)
            return not _references_existing(model, created_tables)
        return _additive_field(operation.field)
    if isinstance(operation, migrations.AddIndex | migrations.AddConstraint):
        return _table_of(before, app_label, operation.model_name) in created_tables
    return False


def _references_only(statement: str, created_tables: frozenset[str]) -> bool:
    unquoted = _QUOTED_LITERALS.sub("''", statement)
    return all(match.group(1) in created_tables for match in _TABLE_REFERENCE.finditer(unquoted))


def _additive_statement(statement: str, created_tables: frozenset[str]) -> bool:
    normalized = " ".join(statement.split()).removesuffix(";")
    if ";" in _QUOTED_LITERALS.sub("''", normalized):
        return False
    for pattern in (_CREATE_TABLE, _CREATE_INDEX, _ALTER_CREATED_TABLE):
        if match := pattern.match(normalized):
            if match.group(1) in created_tables:
                return _references_only(normalized, created_tables)
            break
    if match := _ADD_NULLABLE_COLUMN.match(normalized):
        return _PLAIN_COLUMN_TYPE.fullmatch(match.group(2)) is not None
    return False


def classify_migration(
    migration: Migration,
    before_state: ProjectState,
    connection: BaseDatabaseWrapper,
) -> MigrationClass:
    """Sort a forward migration into `additive` (creates tables referencing no existing table or
    adds plain-type nullable columns without defaults, checks, indexes, foreign keys or
    generation) or `closing` (everything else), checking operations and SQL."""
    if not migration.atomic or not migration.operations:
        return "closing"
    created_tables: set[str] = set()
    steps: list[tuple[Operation, ProjectState, ProjectState]] = []
    state = before_state.clone()
    for operation in migration.operations:
        next_state = state.clone()
        operation.state_forwards(migration.app_label, next_state)
        if not _additive_operation(
            operation, migration.app_label, state, next_state, created_tables
        ):
            return "closing"
        steps.append((operation, state, next_state))
        state = next_state
    with connection.schema_editor(collect_sql=True, atomic=False) as editor:
        for operation, step_before, step_after in steps:
            operation.database_forwards(migration.app_label, editor, step_before, step_after)
    created = frozenset(created_tables)
    if all(_additive_statement(sql, created) for sql in editor.collected_sql):
        return "additive"
    return "closing"


def classify_migrations(
    plan: Sequence[tuple[Migration, bool]],
    initial_state: ProjectState,
    connection: BaseDatabaseWrapper,
) -> dict[tuple[str, str], MigrationClass]:
    """Classify each migration of a migration plan in execution order."""
    if any(backwards for _, backwards in plan):
        return {(migration.app_label, migration.name): "closing" for migration, _ in plan}
    classes: dict[tuple[str, str], MigrationClass] = {}
    state = initial_state.clone()
    for migration, _ in plan:
        key = (migration.app_label, migration.name)
        classes[key] = classify_migration(migration, state, connection)
        state = migration.mutate_state(state, preserve=True)
    return classes
