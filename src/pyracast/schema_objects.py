from dataclasses import dataclass

from django.contrib.postgres.operations import CreateExtension
from django.db.migrations.operations import RunSQL
from django.db.migrations.operations.base import Operation

type MigrationKey = tuple[str, str]


@dataclass(frozen=True)
class Extension:
    name: str
    migration: MigrationKey


@dataclass(frozen=True)
class Rename:
    created_as: str
    migration: MigrationKey


@dataclass(frozen=True)
class CompositeForeignKey:
    name: str
    table: str
    columns: tuple[str, ...]
    target: str
    target_columns: tuple[str, ...]
    migration: MigrationKey
    rename: Rename | None = None
    dropped_by: MigrationKey | None = None

    @property
    def created_as(self) -> str:
        return self.rename.created_as if self.rename else self.name

    def _add_sql(self, name: str) -> list[str]:
        return [
            f"ALTER TABLE {self.table} ADD CONSTRAINT {name} "
            f"FOREIGN KEY ({', '.join(self.columns)}) "
            f"REFERENCES {self.target} ({', '.join(self.target_columns)}) "
            "DEFERRABLE INITIALLY DEFERRED"
        ]

    def _remove_sql(self, name: str) -> list[str]:
        return [f"ALTER TABLE {self.table} DROP CONSTRAINT {name}"]

    def create_sql(self) -> list[str]:
        return self._add_sql(self.created_as)

    def uncreate_sql(self) -> list[str]:
        return self._remove_sql(self.created_as)

    def drop_sql(self) -> list[str]:
        return self._remove_sql(self.name)

    def restore_sql(self) -> list[str]:
        return self._add_sql(self.name)

    def rename_sql(self, old: str, new: str) -> list[str]:
        return [f"ALTER TABLE {self.table} RENAME CONSTRAINT {old} TO {new}"]


@dataclass(frozen=True)
class BodyRevision:
    created_with: str
    migration: MigrationKey


def _body_transition(
    revisions: tuple[BodyRevision, ...], body: str, migration: MigrationKey
) -> tuple[str, str] | None:
    for index, revision in enumerate(revisions):
        if revision.migration == migration:
            after = revisions[index + 1].created_with if index + 1 < len(revisions) else body
            return after, revision.created_with
    return None


@dataclass(frozen=True)
class RowTrigger:
    name: str
    table: str
    timing: str
    function: str
    body: str
    migration: MigrationKey
    revisions: tuple[BodyRevision, ...] = ()
    dropped_by: MigrationKey | None = None

    def function_sql(self, body: str, *, replace: bool = False) -> str:
        create = "CREATE OR REPLACE" if replace else "CREATE"
        return f"{create} FUNCTION {self.function}() RETURNS trigger LANGUAGE plpgsql AS $${body}$$"

    def trigger_sql(self) -> str:
        return (
            f"CREATE TRIGGER {self.name} {self.timing} ON {self.table} "
            f"FOR EACH ROW EXECUTE FUNCTION {self.function}()"
        )

    def create_sql(self) -> list[str]:
        return [
            self.function_sql(self.revisions[0].created_with if self.revisions else self.body),
            self.trigger_sql(),
        ]

    def body_transition(self, migration: MigrationKey) -> tuple[str, str] | None:
        return _body_transition(self.revisions, self.body, migration)

    def drop_sql(self) -> list[str]:
        return [f"DROP TRIGGER {self.name} ON {self.table}", f"DROP FUNCTION {self.function}()"]

    def uncreate_sql(self) -> list[str]:
        return self.drop_sql()

    def restore_sql(self) -> list[str]:
        return [self.function_sql(self.body), self.trigger_sql()]


@dataclass(frozen=True)
class ConstraintTrigger(RowTrigger):
    def trigger_sql(self) -> str:
        return (
            f"CREATE CONSTRAINT TRIGGER {self.name} {self.timing} ON {self.table} "
            f"DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION {self.function}()"
        )


type SchemaObject = Extension | CompositeForeignKey | RowTrigger


NAMING = {
    "accounts": "0005_schema_naming_convention",
    "change_requests": "0004_schema_naming_convention",
    "connections": "0004_schema_naming_convention",
    "forecasts": "0004_schema_naming_convention",
    "incidents": "0003_schema_naming_convention",
    "metering": "0004_schema_naming_convention",
    "notifications": "0005_schema_naming_convention",
    "plants": "0004_schema_naming_convention",
    "regions": "0003_schema_naming_convention",
}


_REGIONS_DROP = ("regions", "0014_drop_provider_records")
_PLANTS_DROP = ("plants", "0048_drop_calibration")
_INCIDENTS_DROP = ("incidents", "0019_drop_reference_scan")
_FORECASTS_DROP = ("forecasts", "0016_drop_provider_forecasts")
_REGIME_DROP = ("plants", "0050_drop_unread_licence_fields")


def _owner_key(
    name: str,
    created_as: str,
    table: str,
    columns: tuple[str, ...],
    target: str,
    target_columns: tuple[str, ...],
    app_label: str,
    migration: str = "0001_initial",
    *,
    dropped_by: MigrationKey | None = None,
) -> CompositeForeignKey:
    return CompositeForeignKey(
        name,
        table,
        columns,
        target,
        target_columns,
        (app_label, migration),
        Rename(created_as, (app_label, NAMING[app_label])),
        dropped_by,
    )


# Bodies are compared verbatim with pg_proc.prosrc, whitespace included; DELETE stays unguarded
# for the purge.
_ISSUANCE_GUARD = """
            BEGIN
                IF TG_OP = 'UPDATE' THEN
                    RAISE EXCEPTION 'Published forecast issuances are immutable'
                        USING ERRCODE = '23514';
                END IF;
                IF NOT EXISTS (
                    SELECT 1
                    FROM forecasts_forecastsnapshot AS source
                    JOIN plants_plantconfiguration AS configuration
                      ON configuration.binding_id = source.binding_id
                    WHERE source.id = NEW.snapshot_id
                      AND configuration.id = NEW.configuration_id
                      AND configuration.plant_id = NEW.plant_id
                      AND configuration.created_at <= source.collected_at
                      AND source.source_kind = 'forecast'
                      AND source.collected_at <= NEW.published_at
                      AND source.collected_at < NEW.cutoff_at
                      AND (source.issued_at IS NULL OR source.issued_at <= source.collected_at)
                      AND (
                        NEW.calibration_id IS NULL OR EXISTS (
                            SELECT 1
                            FROM plants_calibrationrun AS calibration
                            JOIN plants_calibrationactivation AS activation
                              ON activation.calibration_id = calibration.id
                             AND activation.configuration_id = NEW.configuration_id
                            WHERE calibration.id = NEW.calibration_id
                              AND calibration.configuration_id = NEW.configuration_id
                              AND calibration.factor = NEW.factor
                              AND calibration.status = 'ready'
                              AND calibration.created_at <= source.collected_at
                              AND calibration.cutoff_at <= source.collected_at
                              AND calibration.completed_at <= source.collected_at
                              AND activation.created_at <= source.collected_at
                        )
                      )
                ) THEN
                    RAISE EXCEPTION 'Forecast issuance acquisition lineage is invalid'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END;
            """

# DELETE stays unguarded on every archive table for the trash purge.
_OBSERVATION_GUARD_BEFORE_CODE_RUN = """
            BEGIN
                IF TG_OP = 'UPDATE' THEN
                    IF NOT (OLD.is_current AND NOT NEW.is_current)
                        OR to_jsonb(NEW) - 'is_current' <> to_jsonb(OLD) - 'is_current' THEN
                        RAISE EXCEPTION 'Production observation revisions are immutable'
                            USING ERRCODE = '23514';
                    END IF;
                ELSIF NEW.supersedes_id IS NOT NULL AND NOT EXISTS (
                    SELECT 1
                    FROM plants_productionobservation AS previous
                    WHERE previous.id = NEW.supersedes_id
                      AND previous.plant_id = NEW.plant_id
                      AND previous.starts_at = NEW.starts_at
                      AND previous.ends_at = NEW.ends_at
                ) THEN
                    RAISE EXCEPTION 'A production revision supersedes the same plant and interval'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END;
            """

_OBSERVATION_GUARD_BEFORE_BASIS = """
            BEGIN
                IF TG_OP = 'UPDATE' THEN
                    IF NOT (OLD.is_current AND NOT NEW.is_current)
                        OR to_jsonb(NEW) - 'is_current' <> to_jsonb(OLD) - 'is_current' THEN
                        RAISE EXCEPTION 'Production observation revisions are immutable'
                            USING ERRCODE = '23514';
                    END IF;
                ELSIF NEW.supersedes_id IS NOT NULL AND NOT EXISTS (
                    SELECT 1
                    FROM plants_productionobservation AS previous
                    WHERE previous.id = NEW.supersedes_id
                      AND previous.plant_id = NEW.plant_id
                      AND previous.starts_at = NEW.starts_at
                      AND previous.ends_at = NEW.ends_at
                ) THEN
                    RAISE EXCEPTION 'A production revision supersedes the same plant and interval'
                        USING ERRCODE = '23514';
                ELSIF NEW.supersedes_id IS NOT NULL AND NOT EXISTS (
                    SELECT 1
                    FROM plants_productionobservation AS previous
                    WHERE previous.id = NEW.supersedes_id
                      AND previous.code_run = NEW.code_run
                ) THEN
                    RAISE EXCEPTION 'A production revision supersedes the same code run'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END;
            """

_OBSERVATION_GUARD = """
            BEGIN
                IF TG_OP = 'UPDATE' THEN
                    IF NOT (OLD.is_current AND NOT NEW.is_current)
                        OR to_jsonb(NEW) - 'is_current' <> to_jsonb(OLD) - 'is_current' THEN
                        RAISE EXCEPTION 'Production observation revisions are immutable'
                            USING ERRCODE = '23514';
                    END IF;
                ELSIF NEW.supersedes_id IS NOT NULL AND NOT EXISTS (
                    SELECT 1
                    FROM plants_productionobservation AS previous
                    WHERE previous.id = NEW.supersedes_id
                      AND previous.plant_id = NEW.plant_id
                      AND previous.starts_at = NEW.starts_at
                      AND previous.ends_at = NEW.ends_at
                ) THEN
                    RAISE EXCEPTION 'A production revision supersedes the same plant and interval'
                        USING ERRCODE = '23514';
                ELSIF NEW.supersedes_id IS NOT NULL AND NOT EXISTS (
                    SELECT 1
                    FROM plants_productionobservation AS previous
                    WHERE previous.id = NEW.supersedes_id
                      AND previous.code_run = NEW.code_run
                ) THEN
                    RAISE EXCEPTION 'A production revision supersedes the same code run'
                        USING ERRCODE = '23514';
                ELSIF NEW.supersedes_id IS NOT NULL AND NOT EXISTS (
                    SELECT 1
                    FROM plants_productionobservation AS previous
                    WHERE previous.id = NEW.supersedes_id
                      AND previous.measurement_basis = NEW.measurement_basis
                ) THEN
                    RAISE EXCEPTION 'A production revision supersedes the same measurement basis'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END;
            """


# The collection stores a snapshot and publishes it by setting available_at
# (forecasts/jobs/publish.py); every other column is the acquisition and never changes.
_SNAPSHOT_GUARD = """
            BEGIN
                IF OLD.available_at IS NOT NULL
                    OR to_jsonb(NEW) - 'available_at' <> to_jsonb(OLD) - 'available_at' THEN
                    RAISE EXCEPTION 'Forecast snapshot acquisitions are immutable'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END;
            """
_MAPPING_IDENTITY_GUARD_BEFORE_VERIFICATION = """
            BEGIN
                IF TG_OP = 'INSERT' THEN
                    IF NEW.source = 'epias_pms' AND NOT EXISTS (
                        SELECT 1 FROM metering_epiasconnectionrevision AS revision
                        JOIN metering_epiasconnection AS connection
                            ON connection.id = revision.connection_id
                        WHERE revision.id = NEW.connection_revision_id
                            AND connection.plant_id = NEW.plant_id
                            AND revision.eic = NEW.plant_eic
                    ) THEN
                        RAISE EXCEPTION 'Official schedule connection belongs to another identity'
                            USING ERRCODE = '23514';
                    END IF;
                    RETURN NEW;
                END IF;
                IF NEW.plant_id IS DISTINCT FROM OLD.plant_id
                   OR NEW.starts_on IS DISTINCT FROM OLD.starts_on
                   OR NEW.measurement_basis IS DISTINCT FROM OLD.measurement_basis
                   OR NEW.created_at IS DISTINCT FROM OLD.created_at
                   OR NEW.source IS DISTINCT FROM OLD.source
                   OR NEW.plant_eic IS DISTINCT FROM OLD.plant_eic
                   OR NEW.pms_plant_id IS DISTINCT FROM OLD.pms_plant_id
                   OR NEW.connection_revision_id IS DISTINCT FROM OLD.connection_revision_id
                   OR (OLD.revoked_at IS NOT NULL AND
                       NEW.revoked_at IS DISTINCT FROM OLD.revoked_at)
                   OR (OLD.ends_before IS NOT NULL AND
                       (NEW.ends_before IS NULL OR NEW.ends_before > OLD.ends_before))
                THEN
                    RAISE EXCEPTION 'Official schedule mapping identity is immutable'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END;
            """

_METER_PERIOD_GUARD_BEFORE_CODE_RUN = """
            DECLARE
                previous metering_epiasconnectionrevision%ROWTYPE;
            BEGIN
                PERFORM pg_advisory_xact_lock(1348027721, hashtext(NEW.eic));
                IF EXISTS (
                    SELECT 1 FROM metering_epiasconnectionrevision
                    WHERE eic = NEW.eic AND id >= NEW.id
                ) THEN
                    RAISE EXCEPTION 'EPIAS revisions of a plant code are stored in order'
                        USING ERRCODE = '23514';
                END IF;
                IF NEW.meter_period_start = NEW.revision THEN
                    RETURN NEW;
                END IF;
                SELECT * INTO previous FROM metering_epiasconnectionrevision
                WHERE connection_id = NEW.connection_id AND revision = NEW.revision - 1;
                IF NOT FOUND
                    OR previous.eic <> NEW.eic
                    OR previous.provider_plant_id <> NEW.provider_plant_id
                    OR previous.meter_period_start <> NEW.meter_period_start
                    OR EXISTS (
                        SELECT 1 FROM metering_epiasconnectionrevision AS other
                        WHERE other.eic = NEW.eic
                            AND other.connection_id <> NEW.connection_id
                            AND other.id > previous.id
                    )
                THEN
                    RAISE EXCEPTION 'A meter period continues only the same meter without a break'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END;
            """

_METER_EVIDENCE_GUARD_BEFORE_INDEPENDENT = """
            DECLARE
                activation metering_epiasconnectionrevision%ROWTYPE;
                previous metering_epiasmeterevidence%ROWTYPE;
                item jsonb;
            BEGIN
                PERFORM 1 FROM metering_epiasconnection WHERE id = NEW.connection_id FOR UPDATE;
                SELECT * INTO activation FROM metering_epiasconnectionrevision
                WHERE id = NEW.connection_revision_id AND connection_id = NEW.connection_id;
                IF NOT FOUND OR NEW.effective_at < activation.connected_at
                    OR (NEW.entry_kind = 'opening' AND NEW.effective_at <> activation.connected_at)
                    OR (NEW.local_replacement_reason <> '' AND
                        (activation.revision <= 1
                         OR activation.meter_period_start <> activation.revision
                         OR (NEW.local_replacement_reason = 'eic_changed'
                             AND activation.code_run_start <> activation.revision)))
                THEN
                    RAISE EXCEPTION 'Invalid meter evidence boundary' USING ERRCODE = '23514';
                END IF;
                SELECT * INTO previous FROM metering_epiasmeterevidence
                WHERE connection_revision_id = NEW.connection_revision_id
                ORDER BY known_at DESC, id DESC LIMIT 1;
                IF NEW.entry_kind = 'update' AND (
                    NOT FOUND OR NEW.known_at < previous.known_at OR NEW.id <= previous.id
                    OR NEW.effective_at < previous.effective_at
                    OR (previous.settlement_plant_id IS NOT NULL AND
                        NEW.settlement_plant_id IS DISTINCT FROM previous.settlement_plant_id)
                    OR (NEW.outcome = 'contradicted' AND previous.settlement_plant_id IS NULL)
                    OR (NEW.outcome <> 'established' AND
                        NEW.settlement_plant_id IS DISTINCT FROM previous.settlement_plant_id)
                ) THEN
                    RAISE EXCEPTION 'Invalid settlement evidence update' USING ERRCODE = '23514';
                END IF;
                IF NEW.resolves_id IS NOT NULL AND (
                    NEW.outcome = 'contradicted' OR NOT EXISTS (
                        SELECT 1 FROM metering_epiasmeterevidence
                        WHERE id = NEW.resolves_id AND outcome = 'contradicted'
                            AND connection_id = NEW.connection_id AND known_at <= NEW.known_at
                    )
                ) THEN
                    RAISE EXCEPTION 'Invalid meter contradiction resolution'
                        USING ERRCODE = '23514';
                END IF;
                IF jsonb_typeof(NEW.settlement_candidates) <> 'array'
                    OR (NEW.outcome = 'ambiguous'
                        AND jsonb_array_length(NEW.settlement_candidates) < 2)
                THEN
                    RAISE EXCEPTION 'Invalid settlement candidates' USING ERRCODE = '23514';
                END IF;
                FOR item IN SELECT value FROM jsonb_array_elements(NEW.settlement_candidates) LOOP
                    IF jsonb_typeof(item) <> 'object'
                        OR NOT (item ?& ARRAY['directory','id','name'])
                        OR jsonb_typeof(item->'id') <> 'number'
                        OR (item->>'id') !~ '^[1-9][0-9]*$'
                        OR jsonb_typeof(item->'name') <> 'string'
                        OR item->>'directory' IS DISTINCT FROM 'settlement'
                    THEN
                        RAISE EXCEPTION 'Invalid settlement candidate' USING ERRCODE = '23514';
                    END IF;
                END LOOP;
                RETURN NEW;
            END;
            """

_METER_EVIDENCE_GUARD = """
            DECLARE
                parent_revision integer;
                activation metering_epiasconnectionrevision%ROWTYPE;
                predecessor metering_epiasconnectionrevision%ROWTYPE;
                previous metering_epiasmeterevidence%ROWTYPE;
                hold_id bigint;
                reason text := '';
                item jsonb;
            BEGIN
                IF current_setting('transaction_isolation') <> 'read committed' THEN
                    RAISE EXCEPTION 'EPIAS evidence requires read committed isolation'
                        USING ERRCODE = '25001';
                END IF;
                SELECT revision INTO parent_revision FROM metering_epiasconnection
                WHERE id = NEW.connection_id FOR UPDATE;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'EPIAS connection does not exist' USING ERRCODE = '23503';
                END IF;
                SELECT * INTO activation FROM metering_epiasconnectionrevision
                WHERE connection_id = NEW.connection_id ORDER BY revision DESC LIMIT 1;
                IF NOT FOUND OR activation.revision IS DISTINCT FROM parent_revision
                    OR activation.id IS DISTINCT FROM NEW.connection_revision_id
                    OR NEW.source = 'migration_seed' OR NEW.outcome = 'unknown'
                    OR NEW.effective_at < activation.connected_at
                THEN
                    RAISE EXCEPTION 'Invalid meter evidence boundary' USING ERRCODE = '23514';
                END IF;
                SELECT id INTO hold_id FROM metering_epiasmeterevidence h
                WHERE h.connection_id = NEW.connection_id AND h.outcome = 'contradicted'
                    AND NOT EXISTS (
                        SELECT FROM metering_epiasmeterevidence WHERE resolves_id = h.id
                    )
                ORDER BY h.known_at DESC, h.id DESC LIMIT 1;
                IF NEW.resolves_id IS DISTINCT FROM hold_id
                    OR (NEW.source = 'contradiction_resolution' AND hold_id IS NULL)
                    OR (hold_id IS NOT NULL AND NEW.outcome NOT IN ('established', 'absent'))
                THEN
                    RAISE EXCEPTION 'Invalid meter contradiction resolution'
                        USING ERRCODE = '23514';
                END IF;
                IF EXISTS (
                    SELECT FROM metering_epiasmeterevidence
                    WHERE connection_id = NEW.connection_id
                        AND (known_at > NEW.known_at OR id >= NEW.id)
                ) THEN
                    RAISE EXCEPTION 'Meter evidence must advance in knowledge order'
                        USING ERRCODE = '23514';
                END IF;
                IF NEW.entry_kind = 'opening' THEN
                    SELECT * INTO predecessor FROM metering_epiasconnectionrevision
                    WHERE connection_id = NEW.connection_id AND revision = activation.revision - 1;
                END IF;
                SELECT * INTO previous FROM metering_epiasmeterevidence
                WHERE connection_revision_id = CASE WHEN NEW.entry_kind = 'update'
                    THEN activation.id ELSE predecessor.id END
                ORDER BY known_at DESC, id DESC LIMIT 1;
                IF NEW.entry_kind = 'update' THEN
                    IF previous.id IS NULL
                        OR NEW.effective_at < previous.effective_at
                        OR (NEW.outcome = 'contradicted' AND (
                            previous.settlement_plant_id IS NULL
                            OR NEW.source <> 'scheduled_settlement'))
                        OR ((previous.settlement_plant_id IS NOT NULL
                            OR NEW.outcome <> 'established')
                            AND NEW.settlement_plant_id IS DISTINCT FROM
                                previous.settlement_plant_id)
                    THEN
                        RAISE EXCEPTION 'Invalid settlement evidence update'
                            USING ERRCODE = '23514';
                    END IF;
                ELSE
                    IF NEW.source NOT IN ('activation', 'contradiction_resolution')
                        OR NEW.outcome NOT IN ('established', 'absent')
                        OR NEW.effective_at <> activation.connected_at
                    THEN
                        RAISE EXCEPTION 'Invalid opening evidence' USING ERRCODE = '23514';
                    END IF;
                    IF predecessor.id IS NOT NULL THEN
                        IF predecessor.eic <> activation.eic THEN
                            reason := 'eic_changed';
                        ELSIF predecessor.provider_plant_id <> activation.provider_plant_id THEN
                            reason := 'realtime_changed';
                        ELSIF previous.id IS NULL THEN
                            RAISE EXCEPTION 'Missing predecessor settlement evidence'
                                USING ERRCODE = '23514';
                        ELSIF previous.settlement_plant_id IS NOT NULL
                            AND NEW.settlement_plant_id IS DISTINCT FROM
                                previous.settlement_plant_id
                        THEN
                            IF NEW.settlement_plant_id IS NULL THEN
                                RAISE EXCEPTION 'Missing retained settlement ID'
                                    USING ERRCODE = '23514';
                            END IF;
                            IF NEW.outcome <> 'established'
                                AND (NEW.source <> 'activation' OR NEW.operator_id IS NULL)
                            THEN
                                RAISE EXCEPTION 'Unconfirmed settlement switch requires activation'
                                    ' by a recorded operator'
                                    USING ERRCODE = '23514';
                            END IF;
                            reason := 'settlement_changed';
                        END IF;
                    END IF;
                    IF NEW.local_replacement_reason <> reason
                        OR activation.meter_period_start IS DISTINCT FROM
                            (CASE WHEN predecessor.id IS NULL OR reason <> ''
                                THEN activation.revision ELSE predecessor.meter_period_start END)
                        OR activation.code_run_start IS DISTINCT FROM
                            (CASE WHEN predecessor.id IS NULL OR reason = 'eic_changed'
                                THEN activation.revision ELSE predecessor.code_run_start END)
                    THEN
                        RAISE EXCEPTION 'Opening evidence does not match the meter transition'
                            USING ERRCODE = '23514';
                    END IF;
                END IF;
                IF jsonb_typeof(NEW.settlement_candidates) <> 'array'
                    OR (NEW.outcome = 'ambiguous'
                        AND jsonb_array_length(NEW.settlement_candidates) < 2)
                THEN
                    RAISE EXCEPTION 'Invalid settlement candidates' USING ERRCODE = '23514';
                END IF;
                FOR item IN SELECT value FROM jsonb_array_elements(NEW.settlement_candidates) LOOP
                    IF jsonb_typeof(item) <> 'object'
                        OR NOT (item ?& ARRAY['directory','id','name'])
                        OR jsonb_typeof(item->'id') <> 'number'
                        OR (item->>'id') !~ '^[1-9][0-9]*$'
                        OR jsonb_typeof(item->'name') <> 'string'
                        OR item->>'directory' IS DISTINCT FROM 'settlement'
                    THEN
                        RAISE EXCEPTION 'Invalid settlement candidate' USING ERRCODE = '23514';
                    END IF;
                END LOOP;
                RETURN NEW;
            END;
            """

_OPENING_EVIDENCE_CHECK = """
            BEGIN
                IF EXISTS (SELECT FROM metering_epiasconnectionrevision WHERE id = NEW.id)
                    AND NOT EXISTS (
                        SELECT FROM metering_epiasmeterevidence
                        WHERE connection_revision_id = NEW.id AND connection_id = NEW.connection_id
                            AND entry_kind = 'opening' AND effective_at = NEW.connected_at
                    )
                THEN
                    RAISE EXCEPTION 'A connection revision requires opening meter evidence'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NULL;
            END;
            """

_METER_PERIOD_GUARD_BEFORE_INDEPENDENT = """
            DECLARE
                previous metering_epiasconnectionrevision%ROWTYPE;
                has_previous boolean;
                other_holder boolean;
                same_code_run boolean;
            BEGIN
                PERFORM pg_advisory_xact_lock(1348027721, hashtext(NEW.eic));
                IF EXISTS (
                    SELECT 1 FROM metering_epiasconnectionrevision
                    WHERE eic = NEW.eic AND id >= NEW.id
                ) THEN
                    RAISE EXCEPTION 'EPIAS revisions of a plant code are stored in order'
                        USING ERRCODE = '23514';
                END IF;
                SELECT * INTO previous FROM metering_epiasconnectionrevision
                WHERE connection_id = NEW.connection_id AND revision = NEW.revision - 1;
                has_previous := FOUND;
                other_holder := has_previous AND EXISTS (
                    SELECT 1 FROM metering_epiasconnectionrevision AS other
                    WHERE other.eic = NEW.eic
                        AND other.connection_id <> NEW.connection_id
                        AND other.id > previous.id
                );
                same_code_run := has_previous
                    AND previous.eic = NEW.eic
                    AND NOT other_holder;
                IF NEW.meter_period_start <> NEW.revision AND (
                    NOT same_code_run
                    OR previous.provider_plant_id <> NEW.provider_plant_id
                    OR previous.meter_period_start <> NEW.meter_period_start
                ) THEN
                    RAISE EXCEPTION 'A meter period continues only the same meter without a break'
                        USING ERRCODE = '23514';
                END IF;
                IF same_code_run THEN
                    IF NEW.code_run_start <> previous.code_run_start THEN
                        RAISE EXCEPTION 'A code run continues the same code without a break'
                            USING ERRCODE = '23514';
                    END IF;
                ELSE
                    IF NEW.code_run_start <> NEW.revision THEN
                        RAISE EXCEPTION 'A new code run starts at its revision'
                            USING ERRCODE = '23514';
                    END IF;
                END IF;
                RETURN NEW;
            END;
            """
# At READ COMMITTED the volatile function reads a fresh local tail after waiting for the parent.
_METER_PERIOD_GUARD = """
            DECLARE
                previous metering_epiasconnectionrevision%ROWTYPE;
                parent_revision integer;
                has_previous boolean;
                same_code_run boolean;
            BEGIN
                IF current_setting('transaction_isolation') <> 'read committed' THEN
                    RAISE EXCEPTION 'EPIAS revisions require read committed isolation'
                        USING ERRCODE = '25001';
                END IF;
                SELECT revision INTO parent_revision FROM metering_epiasconnection
                WHERE id = NEW.connection_id FOR UPDATE;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'EPIAS connection does not exist' USING ERRCODE = '23503';
                END IF;
                IF NEW.revision <> parent_revision THEN
                    RAISE EXCEPTION 'EPIAS connection revision must match the connection revision'
                        USING ERRCODE = '23514';
                END IF;
                SELECT * INTO previous FROM metering_epiasconnectionrevision
                WHERE connection_id = NEW.connection_id ORDER BY revision DESC LIMIT 1;
                has_previous := FOUND;
                IF has_previous AND NEW.revision <= previous.revision THEN
                    RAISE EXCEPTION 'EPIAS revisions of a connection advance in order'
                        USING ERRCODE = '23514';
                END IF;
                same_code_run := has_previous AND NEW.revision = previous.revision + 1
                    AND previous.eic = NEW.eic;
                IF NEW.meter_period_start <> NEW.revision AND (
                    NOT same_code_run
                    OR previous.provider_plant_id <> NEW.provider_plant_id
                    OR previous.meter_period_start <> NEW.meter_period_start
                ) THEN
                    RAISE EXCEPTION 'A meter period continues only the same meter without a break'
                        USING ERRCODE = '23514';
                END IF;
                IF same_code_run THEN
                    IF NEW.code_run_start <> previous.code_run_start THEN
                        RAISE EXCEPTION 'A code run continues the same code without a break'
                            USING ERRCODE = '23514';
                    END IF;
                ELSE
                    IF NEW.code_run_start <> NEW.revision THEN
                        RAISE EXCEPTION 'A new code run starts at its revision'
                            USING ERRCODE = '23514';
                    END IF;
                END IF;
                RETURN NEW;
            END;
            """

_MAPPING_IDENTITY_GUARD_BEFORE_CONTRADICTION = """
            BEGIN
                IF TG_OP = 'INSERT' THEN
                    IF NEW.source = 'epias_pms' AND NOT EXISTS (
                        SELECT 1 FROM metering_epiasconnectionrevision AS revision
                        JOIN metering_epiasconnection AS connection
                            ON connection.id = revision.connection_id
                        WHERE revision.id = NEW.connection_revision_id
                            AND connection.plant_id = NEW.plant_id
                            AND revision.eic = NEW.plant_eic
                    ) OR (
                        NEW.source = 'epias_pms'
                        AND NEW.verified_revision_id IS DISTINCT FROM NEW.connection_revision_id
                    ) THEN
                        RAISE EXCEPTION 'Official schedule connection belongs to another identity'
                            USING ERRCODE = '23514';
                    END IF;
                    RETURN NEW;
                END IF;
                IF NEW.verified_revision_id IS DISTINCT FROM OLD.verified_revision_id
                   AND NOT EXISTS (
                        SELECT 1 FROM metering_epiasconnectionrevision AS revision
                        JOIN metering_epiasconnection AS connection
                            ON connection.id = revision.connection_id
                        JOIN metering_epiasconnectionrevision AS previous
                            ON previous.id = OLD.verified_revision_id
                        WHERE revision.id = NEW.verified_revision_id
                            AND connection.plant_id = NEW.plant_id
                            AND revision.connection_id = previous.connection_id
                            AND revision.eic = NEW.plant_eic
                            AND revision.revision > previous.revision
                   )
                THEN
                    RAISE EXCEPTION 'Official schedule mapping may be verified only again later'
                        USING ERRCODE = '23514';
                END IF;
                IF NEW.revoked_by_id IS DISTINCT FROM OLD.revoked_by_id
                   AND NOT (OLD.revoked_by_id IS NULL AND OLD.revoked_at IS NULL
                            AND NEW.revoked_at IS NOT NULL)
                THEN
                    RAISE EXCEPTION 'Official schedule mapping removal is recorded once'
                        USING ERRCODE = '23514';
                END IF;
                IF NEW.plant_id IS DISTINCT FROM OLD.plant_id
                   OR NEW.starts_on IS DISTINCT FROM OLD.starts_on
                   OR NEW.measurement_basis IS DISTINCT FROM OLD.measurement_basis
                   OR NEW.created_at IS DISTINCT FROM OLD.created_at
                   OR NEW.source IS DISTINCT FROM OLD.source
                   OR NEW.plant_eic IS DISTINCT FROM OLD.plant_eic
                   OR NEW.pms_plant_id IS DISTINCT FROM OLD.pms_plant_id
                   OR NEW.connection_revision_id IS DISTINCT FROM OLD.connection_revision_id
                   OR (OLD.revoked_at IS NOT NULL AND
                       NEW.revoked_at IS DISTINCT FROM OLD.revoked_at)
                   OR (OLD.ends_before IS NOT NULL AND
                       (NEW.ends_before IS NULL OR NEW.ends_before > OLD.ends_before))
                THEN
                    RAISE EXCEPTION 'Official schedule mapping identity is immutable'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END;
            """

_MAPPING_IDENTITY_GUARD = """
            BEGIN
                IF TG_OP = 'INSERT' THEN
                    IF NEW.source = 'epias_pms' AND NOT EXISTS (
                        SELECT 1 FROM metering_epiasconnectionrevision AS revision
                        JOIN metering_epiasconnection AS connection
                            ON connection.id = revision.connection_id
                        WHERE revision.id = NEW.connection_revision_id
                            AND connection.plant_id = NEW.plant_id
                            AND revision.eic = NEW.plant_eic
                    ) OR (
                        NEW.source = 'epias_pms'
                        AND NEW.verified_revision_id IS DISTINCT FROM NEW.connection_revision_id
                    ) THEN
                        RAISE EXCEPTION 'Official schedule connection belongs to another identity'
                            USING ERRCODE = '23514';
                    END IF;
                    RETURN NEW;
                END IF;
                IF NEW.verified_revision_id IS DISTINCT FROM OLD.verified_revision_id
                   AND NOT EXISTS (
                        SELECT 1 FROM metering_epiasconnectionrevision AS revision
                        JOIN metering_epiasconnection AS connection
                            ON connection.id = revision.connection_id
                        JOIN metering_epiasconnectionrevision AS previous
                            ON previous.id = OLD.verified_revision_id
                        WHERE revision.id = NEW.verified_revision_id
                            AND connection.plant_id = NEW.plant_id
                            AND revision.connection_id = previous.connection_id
                            AND revision.eic = NEW.plant_eic
                            AND revision.revision > previous.revision
                   )
                THEN
                    RAISE EXCEPTION 'Official schedule mapping may be verified only again later'
                        USING ERRCODE = '23514';
                END IF;
                IF NEW.revoked_by_id IS DISTINCT FROM OLD.revoked_by_id
                   AND NOT (OLD.revoked_by_id IS NULL AND OLD.revoked_at IS NULL
                            AND NEW.revoked_at IS NOT NULL)
                THEN
                    RAISE EXCEPTION 'Official schedule mapping removal is recorded once'
                        USING ERRCODE = '23514';
                END IF;
                IF NEW.catalogue_contradicted_on IS DISTINCT FROM OLD.catalogue_contradicted_on
                   AND OLD.catalogue_contradicted_on IS NOT NULL
                THEN
                    RAISE EXCEPTION
                        'Official schedule mapping catalogue contradiction is recorded once'
                        USING ERRCODE = '23514';
                END IF;
                IF NEW.plant_id IS DISTINCT FROM OLD.plant_id
                   OR NEW.starts_on IS DISTINCT FROM OLD.starts_on
                   OR NEW.measurement_basis IS DISTINCT FROM OLD.measurement_basis
                   OR NEW.created_at IS DISTINCT FROM OLD.created_at
                   OR NEW.source IS DISTINCT FROM OLD.source
                   OR NEW.plant_eic IS DISTINCT FROM OLD.plant_eic
                   OR NEW.pms_plant_id IS DISTINCT FROM OLD.pms_plant_id
                   OR NEW.connection_revision_id IS DISTINCT FROM OLD.connection_revision_id
                   OR (OLD.revoked_at IS NOT NULL AND
                       NEW.revoked_at IS DISTINCT FROM OLD.revoked_at)
                   OR (OLD.ends_before IS NOT NULL AND
                       (NEW.ends_before IS NULL OR NEW.ends_before > OLD.ends_before))
                THEN
                    RAISE EXCEPTION 'Official schedule mapping identity is immutable'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END;
            """

# The body forecasts 0003 created, while the collection still attached a weather reference.
_SNAPSHOT_GUARD_WITH_WEATHER = """
            BEGIN
                IF OLD.available_at IS NOT NULL
                    OR to_jsonb(NEW) - 'available_at' - 'weather_payload' - 'weather_error'
                        <> to_jsonb(OLD) - 'available_at' - 'weather_payload' - 'weather_error' THEN
                    RAISE EXCEPTION 'Forecast snapshot acquisitions are immutable'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END;
            """

# A choice belongs to a member of the schedule's workspace; DELETE stays unguarded for the purge.
_MEMBER_ROLE_GUARD = """
            BEGIN
                IF NOT EXISTS (
                    SELECT 1
                    FROM notifications_reminderschedule AS schedule
                    JOIN regions_region AS region ON region.id = schedule.region_id
                    JOIN accounts_membership AS membership
                      ON membership.tenant_id = region.tenant_id
                    WHERE schedule.id = NEW.schedule_id
                      AND membership.id = NEW.membership_id
                ) THEN
                    RAISE EXCEPTION 'A reminder member role names a member of its workspace'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END;
            """


_CONSUMPTION_SITE_UNLICENSED_GUARD = """
            BEGIN
                IF NOT EXISTS (
                    SELECT 1
                    FROM plants_plantregimerow AS row
                    WHERE row.id = NEW.regime_row_id
                      AND row.licence_kind = 'unlicensed'
                      AND row.feeds_consumer_at_connection_point IS TRUE
                ) THEN
                    RAISE EXCEPTION
                        'Consumption sites require an unlicensed regime row feeding a consumer'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END;
            """

_BALANCE_GROUP_IDENTITY_GUARD = """
            BEGIN
                IF TG_OP = 'INSERT' THEN
                    PERFORM 1
                    FROM plants_marketparticipant
                    WHERE id = NEW.participant_id AND tenant_id = NEW.tenant_id
                    FOR UPDATE;
                    RETURN NEW;
                END IF;
                IF OLD.revoked_at IS NULL
                   AND OLD.revoked_by_id IS NULL
                   AND NEW.revoked_at IS NOT NULL
                   AND NEW.revoked_by_id IS NOT NULL
                   AND to_jsonb(NEW) - 'revoked_at' - 'revoked_by_id' =
                       to_jsonb(OLD) - 'revoked_at' - 'revoked_by_id'
                THEN
                    RETURN NEW;
                END IF;
                RAISE EXCEPTION 'Balance group memberships are immutable once recorded'
                    USING ERRCODE = '23514';
            END;
            """


def _immutable(
    table: str, rows: str, migration: MigrationKey, *, dropped_by: MigrationKey | None = None
) -> RowTrigger:
    short = table.split("_", 1)[1]
    body = f"""
            BEGIN
                RAISE EXCEPTION '{rows} are immutable' USING ERRCODE = '23514';
            END;
            """
    return RowTrigger(
        f"{short}_immutable",
        table,
        "BEFORE UPDATE",
        f"refuse_{short}_update",
        body,
        migration,
        dropped_by=dropped_by,
    )


_PRIOR_NOT_MAILED = """(pred.status NOT IN ('sent', 'uncertain')
                        OR pred.transmit_started_at IS NULL)"""
_PRIOR_NOT_EARLIER = """pred.id > NEW.id
                        OR (NEW.gate = 'sale' AND pred.gate IN ('plan', 'day'))
                        OR (NEW.gate = 'plan' AND pred.gate = 'day')"""


def _update_mail_guard(
    *,
    prior_not_mailed: str,
    prior_not_earlier: str,
    prior_from_provider: str = "",
    prior_kinds: str = "'current', 'saved_complete', 'unavailable'",
) -> str:
    body = """
        DECLARE
            pred record;
        BEGIN
            IF TG_OP = 'UPDATE' AND (
                NEW.gate IS DISTINCT FROM OLD.gate
                OR NEW.target_date IS DISTINCT FROM OLD.target_date
                OR NEW.cutoff_at IS DISTINCT FROM OLD.cutoff_at
                OR (OLD.gate <> '' AND (
                    NEW.schedule_id IS DISTINCT FROM OLD.schedule_id
                    OR NEW.region_revision IS DISTINCT FROM OLD.region_revision
                    OR (OLD.transmit_started_at IS NOT NULL AND (
                        NEW.predecessor_id IS DISTINCT FROM OLD.predecessor_id
                        OR NEW.scheduled_for IS DISTINCT FROM OLD.scheduled_for
                    ))
                ))
            ) THEN
                RAISE EXCEPTION 'Cannot change the identity of a forecast email'
                    USING ERRCODE = '23514';
            END IF;
            IF NEW.gate = '' THEN
                RETURN NEW;
            END IF;
            IF TG_OP = 'INSERT' OR NEW.predecessor_id IS DISTINCT FROM OLD.predecessor_id
                OR NEW.region_revision IS DISTINCT FROM OLD.region_revision
                OR NEW.schedule_id IS DISTINCT FROM OLD.schedule_id
            THEN
                SELECT prior.*, issue.target_date AS issue_day, reg.timezone
                INTO pred
                FROM notifications_notificationdelivery AS prior
                JOIN notifications_reminderschedule AS schedule ON schedule.id = prior.schedule_id
                JOIN regions_region AS reg ON reg.id = schedule.region_id
                LEFT JOIN plants_methodissue AS issue ON issue.id = prior.method_issue_id
                WHERE prior.id = NEW.predecessor_id
                FOR KEY SHARE OF prior;

                IF NOT FOUND OR pred.id = NEW.id OR {prior_not_mailed}
                    OR pred.schedule_id <> NEW.schedule_id
                    OR pred.region_revision <> NEW.region_revision{prior_from_provider}
                    OR pred.forecast_kind NOT IN
                        ({prior_kinds})
                    OR (pred.method_issue_id IS NULL AND (
                        pred.gate <> '' OR pred.forecast_kind <> 'unavailable'
                        OR (pred.scheduled_for AT TIME ZONE pred.timezone)::date + 1
                            IS DISTINCT FROM NEW.target_date
                    ))
                    OR (pred.method_issue_id IS NOT NULL AND
                        COALESCE(pred.target_date, pred.issue_day) IS DISTINCT FROM NEW.target_date)
                    OR (pred.gate <> '' AND (
                        {prior_not_earlier}
                        OR pred.method_issue_id IS NULL
                        OR pred.forecast_kind NOT IN ('current', 'saved_complete')
                    ))
                THEN
                    RAISE EXCEPTION 'Invalid predecessor for an updated forecast email'
                        USING ERRCODE = '23514';
                END IF;
            END IF;
            RETURN NEW;
        END;
        """
    return body.format(
        prior_not_mailed=prior_not_mailed,
        prior_not_earlier=prior_not_earlier,
        prior_from_provider=prior_from_provider,
        prior_kinds=prior_kinds,
    )


def _update_mail_guard_beside_provider(*, prior_not_mailed: str, prior_not_earlier: str) -> str:
    return _update_mail_guard(
        prior_not_mailed=prior_not_mailed,
        prior_not_earlier=prior_not_earlier,
        prior_from_provider="\n                    OR pred.snapshot_id IS NOT NULL",
        prior_kinds="'current', 'saved_complete', 'saved_partial', 'unavailable'",
    )


def _delivery_figure_guard(*, with_target: bool) -> str:
    today = "(NEW.scheduled_for AT TIME ZONE issue_row.timezone)::date"
    tomorrow = f"{today} + 1"
    target_guard = ""
    if with_target:
        target_guard = "\n                AND NEW.target_date IS NOT DISTINCT FROM OLD.target_date"
        today = f"COALESCE(NEW.target_date - 1, {today})"
        tomorrow = f"COALESCE(NEW.target_date, {tomorrow})"
    body = """
        DECLARE
            expected_plant_id bigint;
            issue_row record;
            elem jsonb;
            matched_count integer;
        BEGIN
            IF TG_OP = 'UPDATE'
                AND NEW.schedule_id IS NOT DISTINCT FROM OLD.schedule_id{target_guard}
                AND NEW.scheduled_for IS NOT DISTINCT FROM OLD.scheduled_for
                AND NEW.method_issue_id IS NOT DISTINCT FROM OLD.method_issue_id
                AND NEW.today_issue_id IS NOT DISTINCT FROM OLD.today_issue_id
                AND NEW.method_issue_version_id IS NOT DISTINCT FROM OLD.method_issue_version_id
                AND NEW.today_issue_version_id IS NOT DISTINCT FROM OLD.today_issue_version_id
                AND NEW.today_overlay_revision_ids
                    IS NOT DISTINCT FROM OLD.today_overlay_revision_ids
                AND NEW.tomorrow_overlay_revision_ids
                    IS NOT DISTINCT FROM OLD.tomorrow_overlay_revision_ids
            THEN
                RETURN NEW;
            END IF;

            IF NEW.method_issue_id IS NULL
                AND NEW.today_issue_id IS NULL
                AND NEW.method_issue_version_id IS NULL
                AND NEW.today_issue_version_id IS NULL
                AND NEW.today_overlay_revision_ids IS NULL
                AND NEW.tomorrow_overlay_revision_ids IS NULL
            THEN
                RETURN NEW;
            END IF;

            SELECT plant.id INTO expected_plant_id
            FROM notifications_reminderschedule AS schedule
            JOIN plants_plant AS plant ON plant.region_id = schedule.region_id
            WHERE schedule.id = NEW.schedule_id;

            IF expected_plant_id IS NULL THEN
                RAISE EXCEPTION 'Delivery forecast identity requires a plant on the schedule region'
                    USING ERRCODE = '23514';
            END IF;

            IF NEW.method_issue_id IS NOT NULL THEN
                SELECT issue.plant_id, issue.origin, issue.status, issue.mode, issue.target_date,
                       cfg.timezone
                INTO issue_row
                FROM plants_methodissue AS issue
                JOIN plants_plantconfiguration AS cfg ON cfg.id = issue.configuration_id
                WHERE issue.id = NEW.method_issue_id
                FOR KEY SHARE OF issue;

                IF NOT FOUND
                    OR issue_row.plant_id <> expected_plant_id
                    OR issue_row.status <> 'issued'
                    OR issue_row.mode <> 'paid'
                    OR issue_row.origin <> 'live'
                THEN
                    RAISE EXCEPTION
                        'Delivery tomorrow issue must be a live paid issued issue of this plant'
                        USING ERRCODE = '23514';
                END IF;

                IF issue_row.target_date
                    <> {tomorrow}
                THEN
                    RAISE EXCEPTION
                        'Delivery tomorrow issue target date must match local tomorrow'
                        USING ERRCODE = '23514';
                END IF;
            END IF;

            IF NEW.today_issue_id IS NOT NULL THEN
                SELECT issue.plant_id, issue.origin, issue.status, issue.mode, issue.target_date,
                       cfg.timezone
                INTO issue_row
                FROM plants_methodissue AS issue
                JOIN plants_plantconfiguration AS cfg ON cfg.id = issue.configuration_id
                WHERE issue.id = NEW.today_issue_id
                FOR KEY SHARE OF issue;

                IF NOT FOUND
                    OR issue_row.plant_id <> expected_plant_id
                    OR issue_row.status <> 'issued'
                    OR issue_row.mode <> 'paid'
                    OR issue_row.origin <> 'live'
                THEN
                    RAISE EXCEPTION
                        'Delivery today issue must be a live paid issued issue of this plant'
                        USING ERRCODE = '23514';
                END IF;

                IF issue_row.target_date
                    <> {today}
                THEN
                    RAISE EXCEPTION
                        'Delivery today issue target date must match the scheduled local today'
                        USING ERRCODE = '23514';
                END IF;
            END IF;

            IF NEW.method_issue_version_id IS NOT NULL THEN
                IF NEW.method_issue_id IS NULL OR NOT EXISTS (
                    SELECT 1
                    FROM plants_methodissueversion AS ver
                    WHERE ver.id = NEW.method_issue_version_id
                      AND ver.issue_id = NEW.method_issue_id
                      AND ver.plant_id = expected_plant_id
                ) THEN
                    RAISE EXCEPTION
                        'Delivery tomorrow issue version must match tomorrow issue and plant'
                        USING ERRCODE = '23514';
                END IF;
            END IF;

            IF NEW.today_issue_version_id IS NOT NULL THEN
                IF NEW.today_issue_id IS NULL OR NOT EXISTS (
                    SELECT 1
                    FROM plants_methodissueversion AS ver
                    WHERE ver.id = NEW.today_issue_version_id
                      AND ver.issue_id = NEW.today_issue_id
                      AND ver.plant_id = expected_plant_id
                ) THEN
                    RAISE EXCEPTION
                        'Delivery today issue version must belong to the today issue and plant'
                        USING ERRCODE = '23514';
                END IF;
            END IF;

            IF NEW.today_overlay_revision_ids IS NOT NULL THEN
                IF jsonb_typeof(NEW.today_overlay_revision_ids) <> 'array' THEN
                    RAISE EXCEPTION 'Delivery today overlay revisions must be a JSON array'
                        USING ERRCODE = '23514';
                END IF;
                FOR elem IN
                    SELECT value
                    FROM jsonb_array_elements(NEW.today_overlay_revision_ids) AS t(value)
                LOOP
                    IF jsonb_typeof(elem) <> 'number'
                        OR elem::text !~ '^[1-9][0-9]*$'
                        OR elem::numeric > 9223372036854775807
                    THEN
                        RAISE EXCEPTION
                            'Delivery today overlay revision ids must be positive integers'
                            USING ERRCODE = '23514';
                    END IF;
                END LOOP;
                SELECT COUNT(DISTINCT rev.id) INTO matched_count
                FROM jsonb_array_elements_text(NEW.today_overlay_revision_ids) AS elem_text(val)
                JOIN incidents_incidentrevision AS rev ON rev.id = elem_text.val::bigint
                JOIN incidents_plantincident AS inc ON inc.id = rev.incident_id
                WHERE inc.plant_id = expected_plant_id;
                IF matched_count <> jsonb_array_length(NEW.today_overlay_revision_ids) THEN
                    RAISE EXCEPTION
                        'Delivery today overlay revisions must be distinct revisions of this plant'
                        USING ERRCODE = '23514';
                END IF;
            END IF;

            IF NEW.tomorrow_overlay_revision_ids IS NOT NULL THEN
                IF jsonb_typeof(NEW.tomorrow_overlay_revision_ids) <> 'array' THEN
                    RAISE EXCEPTION 'Delivery tomorrow overlay revisions must be a JSON array'
                        USING ERRCODE = '23514';
                END IF;
                FOR elem IN
                    SELECT value
                    FROM jsonb_array_elements(NEW.tomorrow_overlay_revision_ids) AS t(value)
                LOOP
                    IF jsonb_typeof(elem) <> 'number'
                        OR elem::text !~ '^[1-9][0-9]*$'
                        OR elem::numeric > 9223372036854775807
                    THEN
                        RAISE EXCEPTION
                            'Delivery tomorrow overlay revision ids must be positive integers'
                            USING ERRCODE = '23514';
                    END IF;
                END LOOP;
                SELECT COUNT(DISTINCT rev.id) INTO matched_count
                FROM jsonb_array_elements_text(NEW.tomorrow_overlay_revision_ids) AS elem_text(val)
                JOIN incidents_incidentrevision AS rev ON rev.id = elem_text.val::bigint
                JOIN incidents_plantincident AS inc ON inc.id = rev.incident_id
                WHERE inc.plant_id = expected_plant_id;
                IF matched_count <> jsonb_array_length(NEW.tomorrow_overlay_revision_ids) THEN
                    RAISE EXCEPTION
                        'Delivery tomorrow overlay revisions must be distinct for this plant'
                        USING ERRCODE = '23514';
                END IF;
            END IF;

            RETURN NEW;
        END;
        """
    return body.format(target_guard=target_guard, today=today, tomorrow=tomorrow)


# Raw database objects that Django models cannot declare. Each names the migration that
# creates it; an object added later belongs to the new migration that creates it, never to an
# applied one. The catalog test compares this list with the built schema.
_METHOD_ISSUE_VERSION_GUARD = """
            BEGIN
                IF TG_OP = 'UPDATE' THEN
                    RAISE EXCEPTION 'Stored method issue versions are immutable'
                        USING ERRCODE = '23514';
                END IF;
                IF NOT EXISTS (
                    SELECT 1 FROM plants_methodissue AS parent
                    WHERE parent.id = NEW.issue_id
                      AND parent.plant_id = NEW.plant_id
                      AND parent.origin = 'live'
                      AND parent.status = 'issued'
                      AND parent.mode = 'paid'
                ) THEN
                    RAISE EXCEPTION 'Method issue versions require a live issued paid parent'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END;
            """

_METHOD_ISSUE_REFUSAL_GUARD = """
            BEGIN
                IF TG_OP = 'UPDATE' THEN
                    RAISE EXCEPTION 'Stored method issue refusals are immutable'
                        USING ERRCODE = '23514';
                END IF;
                IF NOT EXISTS (
                    SELECT 1 FROM plants_methodissue AS parent
                    WHERE parent.id = NEW.issue_id
                      AND parent.plant_id = NEW.plant_id
                      AND parent.origin = 'live'
                      AND parent.status = 'issued'
                      AND parent.mode = 'paid'
                ) THEN
                    RAISE EXCEPTION 'Method issue refusals require a live issued paid parent'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END;
            """

SCHEMA_OBJECTS: tuple[SchemaObject, ...] = (
    # Needed by the GiST exclusion constraints of plants and incidents. Production provisions it
    # administratively (deploy/bootstrap.sql); the migration then skips the statement.
    Extension("btree_gist", ("accounts", "0001_initial")),
    _owner_key(
        "region_approved_binding_fk",
        "approved_binding_region_fk",
        "regions_region",
        ("approved_binding_id", "id"),
        "connections_sitebinding",
        ("id", "region_id"),
        "connections",
        "0002_initial",
        dropped_by=_REGIONS_DROP,
    ),
    _owner_key(
        "requestattempt_binding_provider_account_fk",
        "request_binding_account_fk",
        "forecasts_requestattempt",
        ("binding_id", "provider_account_id"),
        "connections_sitebinding",
        ("id", "provider_account_id"),
        "forecasts",
        dropped_by=_FORECASTS_DROP,
    ),
    _owner_key(
        "requestattempt_job_binding_fk",
        "request_job_binding_fk",
        "forecasts_requestattempt",
        ("job_id", "binding_id"),
        "forecasts_collectionjob",
        ("id", "binding_id"),
        "forecasts",
        dropped_by=_FORECASTS_DROP,
    ),
    _owner_key(
        "collectionjob_reference_import_binding_fk",
        "collection_import_binding_fk",
        "forecasts_collectionjob",
        ("reference_import_id", "binding_id"),
        "forecasts_historicalreferenceimport",
        ("id", "binding_id"),
        "forecasts",
        dropped_by=_FORECASTS_DROP,
    ),
    _owner_key(
        "forecastsnapshot_job_binding_fk",
        "snapshot_job_binding_fk",
        "forecasts_forecastsnapshot",
        ("job_id", "binding_id"),
        "forecasts_collectionjob",
        ("id", "binding_id"),
        "forecasts",
        dropped_by=_FORECASTS_DROP,
    ),
    _owner_key(
        "referencecapacitynormalization_snapshot_target_binding_fk",
        "normalization_snapshot_binding_fk",
        "forecasts_referencecapacitynormalization",
        ("snapshot_id", "target_binding_id"),
        "forecasts_forecastsnapshot",
        ("id", "binding_id"),
        "forecasts",
        dropped_by=_FORECASTS_DROP,
    ),
    _owner_key(
        "plant_current_configuration_fk",
        "plant_current_config_owner_fk",
        "plants_plant",
        ("current_configuration_id", "id"),
        "plants_plantconfiguration",
        ("id", "plant_id"),
        "plants",
    ),
    _owner_key(
        "plantconfiguration_plant_region_fk",
        "configuration_plant_region_fk",
        "plants_plantconfiguration",
        ("plant_id", "region_id"),
        "plants_plant",
        ("id", "region_id"),
        "plants",
    ),
    _owner_key(
        "plantconfiguration_binding_region_fk",
        "configuration_binding_region_fk",
        "plants_plantconfiguration",
        ("binding_id", "region_id"),
        "connections_sitebinding",
        ("id", "region_id"),
        "plants",
        dropped_by=_PLANTS_DROP,
    ),
    _owner_key(
        "productionobservation_configuration_plant_fk",
        "observation_config_owner_fk",
        "plants_productionobservation",
        ("configuration_id", "plant_id"),
        "plants_plantconfiguration",
        ("id", "plant_id"),
        "plants",
    ),
    _owner_key(
        "calibrationrun_configuration_plant_fk",
        "calibration_config_owner_fk",
        "plants_calibrationrun",
        ("configuration_id", "plant_id"),
        "plants_plantconfiguration",
        ("id", "plant_id"),
        "plants",
        dropped_by=_PLANTS_DROP,
    ),
    _owner_key(
        "calibrationrun_configuration_binding_fk",
        "calibration_config_binding_fk",
        "plants_calibrationrun",
        ("configuration_id", "binding_id"),
        "plants_plantconfiguration",
        ("id", "binding_id"),
        "plants",
        dropped_by=_PLANTS_DROP,
    ),
    _owner_key(
        "calibrationactivation_configuration_plant_fk",
        "activation_config_owner_fk",
        "plants_calibrationactivation",
        ("configuration_id", "plant_id"),
        "plants_plantconfiguration",
        ("id", "plant_id"),
        "plants",
        dropped_by=_PLANTS_DROP,
    ),
    _owner_key(
        "calibrationactivation_calibration_configuration_fk",
        "activation_calibration_config_fk",
        "plants_calibrationactivation",
        ("calibration_id", "configuration_id"),
        "plants_calibrationrun",
        ("id", "configuration_id"),
        "plants",
        dropped_by=_PLANTS_DROP,
    ),
    _owner_key(
        "calibrationrun_comparison_activation_configuration_fk",
        "calibration_comparison_config_fk",
        "plants_calibrationrun",
        ("comparison_activation_id", "configuration_id"),
        "plants_calibrationactivation",
        ("id", "configuration_id"),
        "plants",
        dropped_by=_PLANTS_DROP,
    ),
    _owner_key(
        "forecastissuance_configuration_plant_fk",
        "issuance_configuration_owner_fk",
        "plants_forecastissuance",
        ("configuration_id", "plant_id"),
        "plants_plantconfiguration",
        ("id", "plant_id"),
        "plants",
        dropped_by=_PLANTS_DROP,
    ),
    _owner_key(
        "forecastissuance_calibration_configuration_fk",
        "issuance_calibration_configuration_fk",
        "plants_forecastissuance",
        ("calibration_id", "configuration_id"),
        "plants_calibrationrun",
        ("id", "configuration_id"),
        "plants",
        dropped_by=_PLANTS_DROP,
    ),
    RowTrigger(
        "immutable_forecast_issuance",
        "plants_forecastissuance",
        "BEFORE INSERT OR UPDATE",
        "guard_forecast_issuance",
        _ISSUANCE_GUARD,
        ("plants", "0001_initial"),
        dropped_by=_PLANTS_DROP,
    ),
    _owner_key(
        "plantincident_declared_configuration_plant_fk",
        "incident_declared_config_owner_fk",
        "incidents_plantincident",
        ("declared_configuration_id", "plant_id"),
        "plants_plantconfiguration",
        ("id", "plant_id"),
        "incidents",
    ),
    CompositeForeignKey(
        "outagecandidate_incident_plant_fk",
        "incidents_outagecandidate",
        ("incident_id", "plant_id"),
        "incidents_plantincident",
        ("id", "plant_id"),
        ("incidents", "0005_outage_detection"),
    ),
    CompositeForeignKey(
        "outagedetectionscan_configuration_plant_fk",
        "incidents_outagedetectionscan",
        ("configuration_id", "plant_id"),
        "plants_plantconfiguration",
        ("id", "plant_id"),
        ("incidents", "0005_outage_detection"),
        dropped_by=_INCIDENTS_DROP,
    ),
    _owner_key(
        "epiascollectionjob_connection_plant_fk",
        "epias_job_connection_plant_fk",
        "metering_epiascollectionjob",
        ("connection_id", "plant_id"),
        "metering_epiasconnection",
        ("id", "plant_id"),
        "metering",
    ),
    _owner_key(
        "epiascollectionjob_configuration_plant_fk",
        "epias_job_configuration_plant_fk",
        "metering_epiascollectionjob",
        ("configuration_id", "plant_id"),
        "plants_plantconfiguration",
        ("id", "plant_id"),
        "metering",
    ),
    _owner_key(
        "epiassnapshot_job_connection_configuration_fk",
        "epias_snapshot_job_lineage_fk",
        "metering_epiassnapshot",
        ("job_id", "connection_id", "configuration_id"),
        "metering_epiascollectionjob",
        ("id", "connection_id", "configuration_id"),
        "metering",
    ),
    _owner_key(
        "changerequest_configuration_plant_fk",
        "proposal_configuration_owner_fk",
        "change_requests_changerequest",
        ("configuration_id", "plant_id"),
        "plants_plantconfiguration",
        ("id", "plant_id"),
        "change_requests",
    ),
    CompositeForeignKey(
        "methodissue_configuration_plant_fk",
        "plants_methodissue",
        ("configuration_id", "plant_id"),
        "plants_plantconfiguration",
        ("id", "plant_id"),
        ("plants", "0011_shadow_forecast_issues"),
    ),
    CompositeForeignKey(
        "methodissue_facts_plant_fk",
        "plants_methodissue",
        ("facts_id", "plant_id"),
        "plants_plantmethodfacts",
        ("id", "plant_id"),
        ("plants", "0011_shadow_forecast_issues"),
    ),
    CompositeForeignKey(
        "retrospectiverequest_facts_plant_fk",
        "method_forecasts_retrospectiverequest",
        ("facts_id", "plant_id"),
        "plants_plantmethodfacts",
        ("id", "plant_id"),
        ("method_forecasts", "0002_retrospective_values"),
    ),
    CompositeForeignKey(
        "methodissue_capacity_plant_fk",
        "plants_methodissue",
        ("capacity_id", "plant_id"),
        "plants_plantcapacity",
        ("id", "plant_id"),
        ("plants", "0017_plant_capacity"),
    ),
    CompositeForeignKey(
        "retrospectiverequest_capacity_plant_fk",
        "method_forecasts_retrospectiverequest",
        ("capacity_id", "plant_id"),
        "plants_plantcapacity",
        ("id", "plant_id"),
        ("method_forecasts", "0006_retrospective_capacity"),
    ),
    _immutable(
        "plants_plantcapacity", "Recorded capacity lists", ("plants", "0017_plant_capacity")
    ),
    _immutable(
        "plants_plantcapacityrow", "Recorded capacity rows", ("plants", "0017_plant_capacity")
    ),
    _immutable(
        "plants_plantcapacityarray",
        "Recorded capacity arrays",
        ("plants", "0027_capacity_layout"),
    ),
    _immutable(
        "plants_plantcapacitystation",
        "Recorded capacity stations",
        ("plants", "0027_capacity_layout"),
    ),
    ConstraintTrigger(
        "plantcapacityrow_arrays_chk",
        "plants_plantcapacityrow",
        "AFTER INSERT",
        "check_plantcapacityrow_arrays",
        """
            DECLARE
                array_count integer;
                share_sum numeric;
            BEGIN
                SELECT COUNT(*), COALESCE(SUM(dc_share), 0)
                INTO array_count, share_sum
                FROM plants_plantcapacityarray
                WHERE row_id = NEW.id;
                IF array_count < 1 OR share_sum <> 1 THEN
                    RAISE EXCEPTION 'Capacity row arrays must have positive shares summing to 1'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NULL;
            END;
            """,
        ("plants", "0027_capacity_layout"),
    ),
    ConstraintTrigger(
        "plantcapacityarray_shares_chk",
        "plants_plantcapacityarray",
        "AFTER INSERT",
        "check_plantcapacityarray_shares",
        """
            DECLARE
                array_count integer;
                share_sum numeric;
            BEGIN
                SELECT COUNT(*), COALESCE(SUM(dc_share), 0)
                INTO array_count, share_sum
                FROM plants_plantcapacityarray
                WHERE row_id = NEW.row_id;
                IF array_count < 1 OR share_sum <> 1 THEN
                    RAISE EXCEPTION 'Capacity row arrays must have positive shares summing to 1'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NULL;
            END;
            """,
        ("plants", "0027_capacity_layout"),
    ),
    ConstraintTrigger(
        "plantcapacityrow_stations_chk",
        "plants_plantcapacityrow",
        "AFTER INSERT",
        "check_plantcapacityrow_stations",
        """
            DECLARE
                station_count integer;
                max_number integer;
            BEGIN
                SELECT COUNT(*), COALESCE(MAX(number), 0)
                INTO station_count, max_number
                FROM plants_plantcapacitystation
                WHERE row_id = NEW.id;
                IF (NEW.inverter_station_count IS NULL AND station_count <> 0)
                    OR (
                        NEW.inverter_station_count IS NOT NULL
                        AND (
                            station_count <> NEW.inverter_station_count
                            OR max_number <> NEW.inverter_station_count
                        )
                    ) THEN
                    RAISE EXCEPTION
                        'Capacity row stations must match inverter_station_count numbered 1..N'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NULL;
            END;
            """,
        ("plants", "0027_capacity_layout"),
    ),
    ConstraintTrigger(
        "plantcapacitystation_count_chk",
        "plants_plantcapacitystation",
        "AFTER INSERT",
        "check_plantcapacitystation_count",
        """
            DECLARE
                expected_count smallint;
                station_count integer;
                max_number integer;
            BEGIN
                SELECT inverter_station_count
                INTO expected_count
                FROM plants_plantcapacityrow
                WHERE id = NEW.row_id;
                SELECT COUNT(*), COALESCE(MAX(number), 0)
                INTO station_count, max_number
                FROM plants_plantcapacitystation
                WHERE row_id = NEW.row_id;
                IF (expected_count IS NULL AND station_count <> 0)
                    OR (
                        expected_count IS NOT NULL
                        AND (
                            station_count <> expected_count
                            OR max_number <> expected_count
                        )
                    ) THEN
                    RAISE EXCEPTION
                        'Capacity row stations must match inverter_station_count numbered 1..N'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NULL;
            END;
            """,
        ("plants", "0027_capacity_layout"),
    ),
    _immutable(
        "method_forecasts_methodcheck",
        "Recorded forecast checks",
        ("method_forecasts", "0004_morning_checks"),
    ),
    RowTrigger(
        "plantmethodfacts_site_scope_guard",
        "plants_plantmethodfacts",
        "BEFORE INSERT",
        "guard_method_facts_site",
        """
        BEGIN
            IF NEW.site_location_change_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM regions_regionlocationchangerequest c
                JOIN plants_plant p ON p.region_id = c.region_id
                WHERE c.id = NEW.site_location_change_id AND p.id = NEW.plant_id
                  AND c.status = 'approved' AND c.latitude = NEW.latitude
                  AND c.longitude = NEW.longitude
            ) THEN
                RAISE EXCEPTION 'Invalid site for facts' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        """,
        ("plants", "0035_site_facts_validity_and_withdrawal_impacts"),
    ),
    _immutable(
        "plants_plantfactsvalidity",
        "Site confirmations",
        ("plants", "0035_site_facts_validity_and_withdrawal_impacts"),
    ),
    _immutable(
        "plants_withdrawalissueimpact",
        "Withdrawal impacts",
        ("plants", "0035_site_facts_validity_and_withdrawal_impacts"),
    ),
    RowTrigger(
        "plantfactsvalidity_scope_guard",
        "plants_plantfactsvalidity",
        "BEFORE INSERT",
        "guard_facts_validity",
        """
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM plants_plantmethodfacts f
                JOIN hosted_weather_hostedrunwithdrawal w ON w.run_id = NEW.withdrawal_id
                JOIN hosted_weather_hostedrunavailability a ON a.run_id = NEW.source_run_id
                WHERE f.id = NEW.facts_id AND f.plant_id = NEW.plant_id AND f.origin = 'system'
                  AND NEW.confirmed_at >= GREATEST(w.withdrawn_at, a.available_at, f.recorded_at)
                  AND NOT EXISTS (
                      SELECT 1 FROM hosted_weather_hostedrunwithdrawal prior
                      WHERE prior.run_id = NEW.source_run_id
                        AND prior.withdrawn_at <= NEW.confirmed_at
                  )
            ) THEN
                RAISE EXCEPTION 'Invalid site confirmation' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        """,
        ("plants", "0035_site_facts_validity_and_withdrawal_impacts"),
    ),
    RowTrigger(
        "hostedrunwithdrawal_immutable",
        "hosted_weather_hostedrunwithdrawal",
        "BEFORE DELETE OR UPDATE",
        "refuse_hostedrunwithdrawal_change",
        """
        BEGIN
            RAISE EXCEPTION 'Weather withdrawals are immutable' USING ERRCODE = '23514';
        END;
        """,
        ("hosted_weather", "0015_weather_withdrawals"),
    ),
    RowTrigger(
        "hostedrunwithdrawal_time_guard",
        "hosted_weather_hostedrunwithdrawal",
        "BEFORE INSERT",
        "guard_withdrawal_time",
        """
        BEGIN
            IF EXISTS (
                SELECT 1 FROM hosted_weather_hostedrunavailability
                WHERE run_id = NEW.run_id AND available_at > NEW.withdrawn_at
            ) THEN
                RAISE EXCEPTION 'Withdrawal predates availability' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        """,
        ("hosted_weather", "0015_weather_withdrawals"),
    ),
    _immutable(
        "plants_plantmethodfacts",
        "Recorded plant method facts",
        ("plants", "0011_shadow_forecast_issues"),
    ),
    _immutable(
        "plants_methodissue",
        "Stored method issues",
        ("plants", "0011_shadow_forecast_issues"),
    ),
    _immutable(
        "plants_publishedseries",
        "Recorded forecast publications",
        ("plants", "0012_published_series"),
        dropped_by=_PLANTS_DROP,
    ),
    _immutable(
        "forecasts_historicalreferenceimport",
        "Stored historical reference imports",
        ("forecasts", "0003_lease_import_and_archive_checks"),
        dropped_by=_FORECASTS_DROP,
    ),
    RowTrigger(
        "forecastsnapshot_publication_guard",
        "forecasts_forecastsnapshot",
        "BEFORE UPDATE",
        "guard_forecastsnapshot_publication",
        _SNAPSHOT_GUARD,
        ("forecasts", "0003_lease_import_and_archive_checks"),
        (
            BodyRevision(
                _SNAPSHOT_GUARD_WITH_WEATHER, ("forecasts", "0007_remove_weather_reference")
            ),
        ),
        dropped_by=_FORECASTS_DROP,
    ),
    CompositeForeignKey(
        "meterpublication_receipt_edition_fk",
        "metering_meterpublication",
        ("receipt_id", "edition_id"),
        "metering_meterreceipt",
        ("id", "edition_id"),
        ("metering", "0020_meter_editions"),
    ),
    RowTrigger(
        "meterwithdrawal_period_guard",
        "metering_meterwithdrawal",
        "BEFORE INSERT",
        "guard_meterwithdrawal_period",
        """
            BEGIN
                IF date_trunc('hour', NEW.starts_at, 'UTC') <> NEW.starts_at
                   OR date_trunc('hour', NEW.ends_at, 'UTC') <> NEW.ends_at
                   OR NOT EXISTS (
                       SELECT 1 FROM metering_meteredition WHERE id = NEW.edition_id
                       AND period_start <= NEW.starts_at AND period_end >= NEW.ends_at
                   ) THEN
                    RAISE EXCEPTION 'Invalid meter withdrawal interval' USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END;
            """,
        ("metering", "0020_meter_editions"),
    ),
    *(
        RowTrigger(
            f"{table}_immutable",
            f"metering_{table}",
            "BEFORE DELETE OR UPDATE",
            f"refuse_{table}_change",
            """
            BEGIN
                RAISE EXCEPTION 'Meter evidence is immutable' USING ERRCODE = '23514';
            END;
            """,
            ("metering", "0020_meter_editions"),
        )
        for table in (
            "meterrequest",
            "metersend",
            "meteredition",
            "meterreceipt",
            "meterpublication",
            "meterwithdrawal",
        )
    ),
    _immutable(
        "metering_epiassnapshot",
        "Stored EPIAS snapshots",
        ("metering", "0003_lease_check_and_snapshot_trigger"),
    ),
    RowTrigger(
        "officialschedulemapping_identity_guard",
        "metering_officialschedulemapping",
        "BEFORE INSERT OR UPDATE",
        "guard_officialschedulemapping_identity",
        _MAPPING_IDENTITY_GUARD,
        ("metering", "0006_official_plant_schedules"),
        (
            BodyRevision(
                _MAPPING_IDENTITY_GUARD_BEFORE_VERIFICATION,
                ("metering", "0014_plan_link_continuity"),
            ),
            BodyRevision(
                _MAPPING_IDENTITY_GUARD_BEFORE_CONTRADICTION,
                ("metering", "0017_manual_plan_catalogue_contradiction"),
            ),
        ),
    ),
    RowTrigger(
        "epiasconnectionrevision_meter_period_guard",
        "metering_epiasconnectionrevision",
        "BEFORE INSERT",
        "guard_epiasconnectionrevision_meter_period",
        _METER_PERIOD_GUARD,
        ("metering", "0015_meter_periods"),
        (
            BodyRevision(
                _METER_PERIOD_GUARD_BEFORE_CODE_RUN, ("metering", "0018_plant_code_proposal")
            ),
            BodyRevision(
                _METER_PERIOD_GUARD_BEFORE_INDEPENDENT, ("metering", "0027_independent_connections")
            ),
        ),
    ),
    CompositeForeignKey(
        "epiasmeterevidence_revision_connection_fk",
        "metering_epiasmeterevidence",
        ("connection_revision_id", "connection_id"),
        "metering_epiasconnectionrevision",
        ("id", "connection_id"),
        ("metering", "0022_meter_evidence"),
    ),
    CompositeForeignKey(
        "epiasmeterevidence_resolves_connection_fk",
        "metering_epiasmeterevidence",
        ("resolves_id", "connection_id"),
        "metering_epiasmeterevidence",
        ("id", "connection_id"),
        ("metering", "0022_meter_evidence"),
    ),
    _immutable(
        "metering_epiasmeterevidence",
        "Recorded EPIAS meter evidence",
        ("metering", "0022_meter_evidence"),
    ),
    RowTrigger(
        "epiasmeterevidence_insert_guard",
        "metering_epiasmeterevidence",
        "BEFORE INSERT",
        "guard_epiasmeterevidence_insert",
        _METER_EVIDENCE_GUARD,
        ("metering", "0022_meter_evidence"),
        (
            BodyRevision(
                _METER_EVIDENCE_GUARD_BEFORE_INDEPENDENT,
                ("metering", "0027_independent_connections"),
            ),
        ),
    ),
    ConstraintTrigger(
        "epiasconnectionrevision_opening_evidence_chk",
        "metering_epiasconnectionrevision",
        "AFTER INSERT",
        "check_epiasconnectionrevision_opening_evidence",
        _OPENING_EVIDENCE_CHECK,
        ("metering", "0027_independent_connections"),
    ),
    CompositeForeignKey(
        "directoryentry_content_scope_fk",
        "metering_directoryentry",
        ("content_id", "scope"),
        "metering_directorycontent",
        ("id", "scope"),
        ("metering", "0023_shared_market_directory"),
    ),
    _immutable(
        "metering_directorycontent",
        "Market directory content records",
        ("metering", "0023_shared_market_directory"),
    ),
    _immutable(
        "metering_directoryentry",
        "Market directory entry records",
        ("metering", "0023_shared_market_directory"),
    ),
    _immutable(
        "metering_directoryedition",
        "Market directory edition records",
        ("metering", "0023_shared_market_directory"),
    ),
    _immutable(
        "metering_directorynamenotice",
        "Market directory namenotice records",
        ("metering", "0023_shared_market_directory"),
    ),
    _immutable(
        "metering_epiasconnectionrevision",
        "Recorded EPIAS meter revisions",
        ("metering", "0015_meter_periods"),
    ),
    RowTrigger(
        "scheduleknowledge_immutable",
        "metering_scheduleknowledge",
        "BEFORE INSERT OR UPDATE",
        "guard_scheduleknowledge_immutable",
        """
            BEGIN
                IF TG_OP = 'INSERT' THEN
                    IF NEW.basis_id IS NOT NULL AND NOT EXISTS (
                        SELECT 1 FROM metering_officialschedulebasis b
                        JOIN metering_officialschedulemapping m ON m.id = b.mapping_id
                        WHERE b.id = NEW.basis_id AND m.plant_id = NEW.plant_id
                    ) THEN
                        RAISE EXCEPTION 'The basis must belong to this plant'
                            USING ERRCODE = '23514';
                    END IF;
                ELSIF OLD.available_at IS NOT NULL OR NEW.available_at IS NULL
                    OR NEW.available_at < OLD.recorded_at
                    OR to_jsonb(NEW) - 'available_at' <> to_jsonb(OLD) - 'available_at' THEN
                    RAISE EXCEPTION 'Schedule knowledge is immutable'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END;
            """,
        ("metering", "0019_official_schedule_knowledge"),
    ),
    _immutable(
        "metering_schedulestate",
        "Schedule states",
        ("metering", "0019_official_schedule_knowledge"),
    ),
    _immutable(
        "metering_schedulereceipt",
        "Schedule receipts",
        ("metering", "0019_official_schedule_knowledge"),
    ),
    _immutable(
        "metering_officialschedulebasis",
        "Recorded KGUP measurement-basis confirmations",
        ("metering", "0006_official_plant_schedules"),
    ),
    _immutable(
        "metering_officialscheduleunit",
        "Recorded KGUP unit identities",
        ("metering", "0006_official_plant_schedules"),
    ),
    _immutable(
        "metering_officialschedulesnapshot",
        "Archived first KGUP snapshots",
        ("metering", "0006_official_plant_schedules"),
    ),
    _immutable(
        "metering_officialschedulehour",
        "Archived first KGUP schedule hours",
        ("metering", "0006_official_plant_schedules"),
    ),
    _immutable(
        "metering_officialinput",
        "Official projection inputs",
        ("metering", "0024_official_publications"),
    ),
    *(
        RowTrigger(
            f"{table}_immutable",
            f"metering_{table}",
            "BEFORE DELETE OR UPDATE",
            f"refuse_{table}_change",
            """
            BEGIN
                RAISE EXCEPTION 'Official evidence is immutable' USING ERRCODE = '23514';
            END;
            """,
            ("metering", "0024_official_publications"),
        )
        for table in ("officialedition", "officialreceipt")
    ),
    RowTrigger(
        "officialincident_lifecycle",
        "metering_officialincident",
        "BEFORE DELETE OR UPDATE",
        "guard_officialincident_lifecycle",
        """
        BEGIN
            IF TG_OP = 'DELETE' OR OLD.status = 'resolved' OR
                (OLD.id, OLD.resource_id, OLD.product, OLD.scope_key, OLD.target_date,
                 OLD.kind, OLD.opened_at, OLD.first_attempt_id) IS DISTINCT FROM
                (NEW.id, NEW.resource_id, NEW.product, NEW.scope_key, NEW.target_date,
                 NEW.kind, NEW.opened_at, NEW.first_attempt_id)
            THEN
                RAISE EXCEPTION 'Official incident history is immutable' USING ERRCODE = '23514';
            END IF;
            IF NEW.status = 'resolved' AND NOT EXISTS (
                SELECT 1 FROM metering_officialreceipt r
                JOIN metering_officialedition e ON e.id = r.edition_id
                WHERE r.edition_id = NEW.resolved_by_edition_id
                  AND r.attempt_id = NEW.resolved_by_attempt_id AND e.scope_key = NEW.scope_key
                  AND r.attempt_id > OLD.last_attempt_id
            ) THEN
                RAISE EXCEPTION 'Missing resolving receipt' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        """,
        ("metering", "0024_official_publications"),
    ),
    RowTrigger(
        "hostedrun_immutable",
        "hosted_weather_hostedrun",
        "BEFORE DELETE OR UPDATE",
        "refuse_hostedrun_change",
        """
            BEGIN
                RAISE EXCEPTION 'Stored hosted runs are immutable' USING ERRCODE = '23514';
            END;
            """,
        ("hosted_weather", "0001_initial"),
    ),
    *(
        RowTrigger(
            f"{table}_immutable",
            f"hosted_weather_{table}",
            "BEFORE DELETE OR UPDATE",
            f"refuse_{table}_change",
            """
            BEGIN
                RAISE EXCEPTION 'Stored weather evidence and availability are immutable'
                    USING ERRCODE = '23514';
            END;
            """,
            ("hosted_weather", "0005_hosted_weather_contracts_and_availability"),
        )
        for table in ("hostedrunevidence", "hostedrunavailability")
    ),
    RowTrigger(
        "weatheracquisitionconflict_immutable",
        "hosted_weather_weatheracquisitionconflict",
        "BEFORE DELETE OR UPDATE",
        "refuse_weather_conflict_change",
        """
        BEGIN
            RAISE EXCEPTION 'Weather conflicts are immutable' USING ERRCODE = '23514';
        END;
        """,
        ("hosted_weather", "0006_weather_acquisition_coordination"),
    ),
    RowTrigger(
        "metertransmission_lifecycle",
        "metering_metertransmission",
        "BEFORE DELETE OR UPDATE",
        "guard_meter_transmission",
        """
        BEGIN
            IF TG_OP = 'DELETE' OR
                (OLD.status, NEW.status) NOT IN (
                    ('reserved','armed'), ('reserved','cancelled_unsent'),
                    ('reserved','abandoned_unsent'), ('armed','settled'),
                    ('armed','expired_in_flight'), ('expired_in_flight','settled')
                ) OR
                (OLD.id, OLD.token, OLD.requirement_id, OLD.generation, OLD.page_number,
                 OLD.call_kind, OLD.reserved_at)
                IS DISTINCT FROM
                (NEW.id, NEW.token, NEW.requirement_id, NEW.generation, NEW.page_number,
                 NEW.call_kind, NEW.reserved_at)
                OR (OLD.armed_at IS NOT NULL AND
                    (OLD.armed_at, OLD.claim_expires_at) IS DISTINCT FROM
                    (NEW.armed_at, NEW.claim_expires_at))
                OR (OLD.expired_at IS NOT NULL AND OLD.expired_at IS DISTINCT FROM NEW.expired_at)
            THEN
                RAISE EXCEPTION 'Invalid meter transmission transition' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        """,
        ("metering", "0025_meter_collection"),
    ),
    RowTrigger(
        "weatherpurchaseattempt_lifecycle",
        "hosted_weather_weatherpurchaseattempt",
        "BEFORE DELETE OR UPDATE",
        "guard_weather_acquisition",
        """
        BEGIN
            IF TG_OP = 'DELETE' OR
                (OLD.status, NEW.status) NOT IN (
                    ('reserved','armed'), ('reserved','cancelled_unsent'),
                    ('reserved','abandoned_unsent'), ('armed','settled'),
                    ('armed','expired_in_flight'), ('expired_in_flight','settled')
                ) OR
                (OLD.id, OLD.token, OLD.item_id, OLD.generation, OLD.target_version,
                 OLD.buyer, OLD.purpose, OLD.opportunity_at, OLD.slot_at, OLD.reserved_at,
                 OLD.debit_month)
                IS DISTINCT FROM
                (NEW.id, NEW.token, NEW.item_id, NEW.generation, NEW.target_version,
                 NEW.buyer, NEW.purpose, NEW.opportunity_at, NEW.slot_at, NEW.reserved_at,
                 NEW.debit_month)
                OR (OLD.armed_at IS NOT NULL AND
                    (OLD.armed_at IS DISTINCT FROM NEW.armed_at OR
                     OLD.claim_expires_at IS DISTINCT FROM NEW.claim_expires_at OR
                     NEW.charge_refunded_at IS NOT NULL))
                OR (OLD.expired_at IS NOT NULL AND OLD.expired_at IS DISTINCT FROM NEW.expired_at)
            THEN
                RAISE EXCEPTION 'Invalid weather attempt transition' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        """,
        ("hosted_weather", "0006_weather_acquisition_coordination"),
    ),
    *(
        RowTrigger(
            f"{table}_immutable",
            f"hosted_weather_{table}",
            "BEFORE DELETE OR UPDATE",
            f"refuse_{table}_change",
            """
            BEGIN
                RAISE EXCEPTION 'Weather grid changes and dispositions are immutable'
                    USING ERRCODE = '23514';
            END;
            """,
            ("hosted_weather", "0013_weather_grid_changes"),
        )
        for table in ("weathergridchange", "weathergriddisposition")
    ),
    RowTrigger(
        "weathergridchange_insert_guard",
        "hosted_weather_weathergridchange",
        "BEFORE INSERT",
        "guard_weathergridchange_insert",
        """
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM hosted_weather_hostedrunevidence ea
                JOIN hosted_weather_hostedrun a ON a.id = ea.run_id
                JOIN hosted_weather_hostedrunevidence eb
                  ON (ea.contract_version, ea.contract_sha256) =
                     (eb.contract_version, eb.contract_sha256)
                JOIN hosted_weather_hostedrun b ON b.id = eb.run_id
                WHERE ea.run_id = NEW.before_id AND eb.run_id = NEW.after_id
                  AND (a.latitude, a.longitude, a.mode, a.model, a.kind) =
                      (b.latitude, b.longitude, b.mode, b.model, b.kind)
                  AND EXTRACT(HOUR FROM a.first_hour AT TIME ZONE 'UTC') =
                      EXTRACT(HOUR FROM b.first_hour AT TIME ZONE 'UTC')
                  AND (a.first_hour, a.version) < (b.first_hour, b.version)
                  AND a.cell_latitude BETWEEN -90 AND 90 AND b.cell_latitude BETWEEN -90 AND 90
                  AND a.cell_longitude BETWEEN -180 AND 180
                  AND b.cell_longitude BETWEEN -180 AND 180
                  AND a.elevation_m >= -12000 AND a.elevation_m < 44331
                  AND b.elevation_m >= -12000 AND b.elevation_m < 44331
                  AND (a.cell_latitude, a.cell_longitude, a.elevation_m) <>
                      (b.cell_latitude, b.cell_longitude, b.elevation_m)
            ) THEN
                RAISE EXCEPTION 'Invalid weather grid comparison' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        """,
        ("hosted_weather", "0013_weather_grid_changes"),
    ),
    RowTrigger(
        "weatherterms_lifecycle",
        "hosted_weather_weatherterms",
        "BEFORE DELETE OR UPDATE",
        "guard_weatherterms",
        """
        BEGIN
            RAISE EXCEPTION 'Weather terms are immutable' USING ERRCODE = '23514';
        END;
        """,
        ("hosted_weather", "0014_weather_accounts"),
    ),
    RowTrigger(
        "weatherreceipt_lifecycle",
        "hosted_weather_weatherreceipt",
        "BEFORE DELETE OR UPDATE",
        "guard_weatherreceipt",
        """
        BEGIN
            IF TG_OP = 'DELETE' OR (OLD.status,NEW.status) NOT IN (
                    ('reserved','armed'),('reserved','abandoned_unsent'),
                    ('reserved','cancelled_unsent'),('armed','settled'),
                    ('armed','expired_in_flight'),('expired_in_flight','settled')
                ) OR OLD.processing_released AND NOT NEW.processing_released
                OR OLD.charge_refunded AND NOT NEW.charge_refunded
                OR OLD.weight_reconciled AND NOT NEW.weight_reconciled
                OR OLD.possible_transmission AND NOT NEW.possible_transmission
                OR (OLD.id,OLD.token,OLD.service_id,OLD.credential_generation,OLD.attempt_id,
                    OLD.terms_id,OLD.period_id,OLD.utc_date,OLD.usage_class,OLD.estimated_weight,
                    OLD.endpoint,OLD.exchange_kind,OLD.purpose,OLD.site_scoped,OLD.point_latitude,
                    OLD.point_longitude,OLD.point_mode,OLD.charge_bucket,OLD.debit_month)
                IS DISTINCT FROM
                   (NEW.id,NEW.token,NEW.service_id,NEW.credential_generation,NEW.attempt_id,
                    NEW.terms_id,NEW.period_id,NEW.utc_date,NEW.usage_class,NEW.estimated_weight,
                    NEW.endpoint,NEW.exchange_kind,NEW.purpose,NEW.site_scoped,NEW.point_latitude,
                    NEW.point_longitude,NEW.point_mode,NEW.charge_bucket,NEW.debit_month)
            THEN
                RAISE EXCEPTION 'Invalid weatherreceipt transition' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        """,
        ("hosted_weather", "0014_weather_accounts"),
    ),
    RowTrigger(
        "weatherincident_lifecycle",
        "hosted_weather_weatherincident",
        "BEFORE DELETE OR UPDATE",
        "guard_weatherincident",
        """
        BEGIN
            IF TG_OP = 'DELETE' OR OLD.status='resolved' OR NEW.last_observed_at < """
        """OLD.last_observed_at
                OR (OLD.id,OLD.service_id,OLD.generation,OLD.kind,OLD.scope,OLD.scope_key,
                    OLD.opened_at,OLD.site_scoped_origin,OLD.credential_generation,
                    OLD.trigger_receipt_id,OLD.endpoint,OLD.exchange_kind,OLD.contract_sha256,
                    OLD.point_latitude,OLD.point_longitude,OLD.model)
                IS DISTINCT FROM
                   (NEW.id,NEW.service_id,NEW.generation,NEW.kind,NEW.scope,NEW.scope_key,
                    NEW.opened_at,NEW.site_scoped_origin,NEW.credential_generation,
                    NEW.trigger_receipt_id,NEW.endpoint,NEW.exchange_kind,NEW.contract_sha256,
                    NEW.point_latitude,NEW.point_longitude,NEW.model)
            THEN
                RAISE EXCEPTION 'Invalid weatherincident transition' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        """,
        ("hosted_weather", "0014_weather_accounts"),
    ),
    RowTrigger(
        "morningopportunity_lifecycle",
        "hosted_weather_morningopportunity",
        "BEFORE DELETE OR UPDATE",
        "guard_morningopportunity_lifecycle",
        """
        BEGIN
            IF TG_OP = 'DELETE' THEN
                IF OLD.status IN ('sealed', 'superseded') AND
                    OLD.reference_at <= statement_timestamp() - INTERVAL '2 days' THEN
                    RETURN OLD;
                END IF;
            ELSIF (OLD.status, NEW.status) IN (
                ('pending','running'), ('pending','sealed'), ('pending','superseded'),
                ('running','running'), ('running','sealed')
            ) AND (OLD.id, OLD.latitude, OLD.longitude, OLD.mode, OLD.feed_contract_sha256,
                   OLD.timezone, OLD.reference_at, OLD.check_at, OLD.available_at, OLD.created_at)
                IS NOT DISTINCT FROM
                  (NEW.id, NEW.latitude, NEW.longitude, NEW.mode, NEW.feed_contract_sha256,
                   NEW.timezone, NEW.reference_at, NEW.check_at, NEW.available_at, NEW.created_at)
                AND (NOT OLD.paid_budget_spent OR NEW.paid_budget_spent)
                AND (OLD.started_at IS NULL OR OLD.started_at = NEW.started_at)
                AND (NEW.status <> 'sealed' OR OLD.paid_budget_spent = NEW.paid_budget_spent)
            THEN
                RETURN NEW;
            END IF;
            RAISE EXCEPTION 'Invalid morning opportunity transition' USING ERRCODE = '23514';
        END;
        """,
        ("hosted_weather", "0016_morning_opportunity"),
    ),
    RowTrigger(
        "supportvisit_close_once",
        "accounts_supportvisit",
        "BEFORE DELETE OR UPDATE",
        "guard_supportvisit_change",
        """
            BEGIN
                IF TG_OP = 'DELETE' THEN
                    IF OLD.started_at <= statement_timestamp() - INTERVAL '365 days' THEN
                        RETURN OLD;
                    END IF;
                ELSIF OLD.closed_at IS NULL AND NEW.closed_at IS NOT NULL
                    AND to_jsonb(NEW) - 'closed_at' - 'closing' =
                        to_jsonb(OLD) - 'closed_at' - 'closing' THEN
                    RETURN NEW;
                END IF;
                RAISE EXCEPTION 'Support visits can only close once and are retained for 365 days'
                    USING ERRCODE = '23514';
            END;
            """,
        ("accounts", "0010_support_visits"),
    ),
    RowTrigger(
        "supportread_insert_only",
        "accounts_supportread",
        "BEFORE DELETE OR UPDATE",
        "guard_supportread_change",
        """
            BEGIN
                IF TG_OP = 'DELETE'
                    AND OLD.read_at <= statement_timestamp() - INTERVAL '365 days' THEN
                    RETURN OLD;
                END IF;
                RAISE EXCEPTION 'Support reads are immutable and retained for 365 days'
                    USING ERRCODE = '23514';
            END;
            """,
        ("accounts", "0010_support_visits"),
    ),
    RowTrigger(
        "supportediting_insert_only",
        "accounts_supportediting",
        "BEFORE DELETE OR UPDATE",
        "guard_supportediting_change",
        """
            BEGIN
                IF TG_OP = 'DELETE' AND OLD.at <= statement_timestamp() - INTERVAL '365 days' THEN
                    RETURN OLD;
                END IF;
                RAISE EXCEPTION 'Support editing switches are immutable and retained for 365 days'
                    USING ERRCODE = '23514';
            END;
            """,
        ("accounts", "0014_support_editing_and_changes"),
    ),
    RowTrigger(
        "supportchange_insert_only",
        "accounts_supportchange",
        "BEFORE DELETE OR UPDATE",
        "guard_supportchange_change",
        """
            BEGIN
                IF TG_OP = 'DELETE' AND OLD.at <= statement_timestamp() - INTERVAL '365 days' THEN
                    RETURN OLD;
                END IF;
                RAISE EXCEPTION 'Support changes are immutable and retained for 365 days'
                    USING ERRCODE = '23514';
            END;
            """,
        ("accounts", "0014_support_editing_and_changes"),
    ),
    RowTrigger(
        "membership_platform_account_guard",
        "accounts_membership",
        "BEFORE INSERT OR UPDATE OF user_id",
        "guard_membership_platform_account",
        """
            DECLARE
                platform_account boolean;
            BEGIN
                SELECT is_staff OR is_superuser INTO platform_account
                FROM auth_user WHERE id = NEW.user_id FOR SHARE;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'Workspace memberships require an existing account'
                        USING ERRCODE = '23503';
                END IF;
                IF platform_account THEN
                    RAISE EXCEPTION
                        'Platform administrator accounts cannot hold a workspace membership'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END;
            """,
        ("accounts", "0012_platform_accounts_hold_no_membership"),
    ),
    RowTrigger(
        "user_platform_flags_guard",
        "auth_user",
        "BEFORE INSERT OR UPDATE OF id, is_staff, is_superuser",
        "guard_user_platform_flags",
        """
            BEGIN
                IF (NEW.is_staff OR NEW.is_superuser)
                    AND EXISTS (SELECT 1 FROM accounts_membership WHERE user_id = NEW.id) THEN
                    RAISE EXCEPTION
                        'Platform administrator accounts cannot hold a workspace membership'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END;
            """,
        ("accounts", "0012_platform_accounts_hold_no_membership"),
    ),
    CompositeForeignKey(
        "plantsubmission_base_configuration_plant_fk",
        "plants_plantsubmission",
        ("base_configuration_id", "plant_id"),
        "plants_plantconfiguration",
        ("id", "plant_id"),
        ("plants", "0007_plant_parameters_revision"),
    ),
    RowTrigger(
        "productionobservation_revision_guard",
        "plants_productionobservation",
        "BEFORE INSERT OR UPDATE",
        "guard_productionobservation_revision",
        _OBSERVATION_GUARD,
        ("plants", "0003_lease_check_and_observation_trigger"),
        (
            BodyRevision(_OBSERVATION_GUARD_BEFORE_CODE_RUN, ("plants", "0029_plant_code_run")),
            BodyRevision(
                _OBSERVATION_GUARD_BEFORE_BASIS,
                ("plants", "0033_production_observation_basis_and_import"),
            ),
        ),
    ),
    _immutable(
        "plants_productionimport",
        "Production imports",
        ("plants", "0033_production_observation_basis_and_import"),
    ),
    CompositeForeignKey(
        "productionobservation_import_plant_basis_fk",
        "plants_productionobservation",
        ("production_import_id", "plant_id", "measurement_basis"),
        "plants_productionimport",
        ("id", "plant_id", "measurement_basis"),
        ("plants", "0033_production_observation_basis_and_import"),
    ),
    CompositeForeignKey(
        "productionimportjob_config_plant_fk",
        "plants_productionimportjob",
        ("configuration_id", "plant_id"),
        "plants_plantconfiguration",
        ("id", "plant_id"),
        ("plants", "0034_production_import_job"),
    ),
    CompositeForeignKey(
        "productionimportjob_import_plant_basis_fk",
        "plants_productionimportjob",
        ("production_import_id", "plant_id", "measurement_basis"),
        "plants_productionimport",
        ("id", "plant_id", "measurement_basis"),
        ("plants", "0034_production_import_job"),
    ),
    CompositeForeignKey(
        "plantsensorreading_import_plant_fk",
        "plants_plantsensorreading",
        ("production_import_id", "plant_id"),
        "plants_productionimport",
        ("id", "plant_id"),
        ("plants", "0041_plant_sensor_readings"),
    ),
    RowTrigger(
        "remindermemberrole_workspace_guard",
        "notifications_remindermemberrole",
        "BEFORE INSERT OR UPDATE",
        "guard_remindermemberrole_workspace",
        _MEMBER_ROLE_GUARD,
        ("notifications", "0011_recipient_roles"),
    ),
    RowTrigger(
        "notificationdelivery_no_shadow_issue_guard",
        "notifications_notificationdelivery",
        "BEFORE INSERT OR UPDATE",
        "refuse_shadow_delivery_issue",
        """
        BEGIN
            IF (
                NEW.method_issue_id IS NOT NULL
                AND EXISTS (
                    SELECT 1 FROM plants_methodissue
                    WHERE id = NEW.method_issue_id AND origin = 'shadow'
                )
            ) OR (
                NEW.today_issue_id IS NOT NULL
                AND EXISTS (
                    SELECT 1 FROM plants_methodissue
                    WHERE id = NEW.today_issue_id AND origin = 'shadow'
                )
            ) THEN
                RAISE EXCEPTION 'Shadow forecast issues cannot be sent in customer email'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        """,
        ("notifications", "0024_no_shadow_delivery_issue"),
    ),
    RowTrigger(
        "notificationdelivery_figure_identity_guard",
        "notifications_notificationdelivery",
        "BEFORE INSERT OR UPDATE",
        "guard_notificationdelivery_figure_identity",
        _delivery_figure_guard(with_target=True),
        ("notifications", "0025_delivery_figure_identity"),
        revisions=(
            BodyRevision(
                _delivery_figure_guard(with_target=False),
                ("notifications", "0026_updated_forecast_mail"),
            ),
        ),
    ),
    RowTrigger(
        "notificationdelivery_update_mail_guard",
        "notifications_notificationdelivery",
        "BEFORE INSERT OR UPDATE",
        "guard_notificationdelivery_update_mail",
        _update_mail_guard(
            prior_not_mailed=_PRIOR_NOT_MAILED, prior_not_earlier=_PRIOR_NOT_EARLIER
        ),
        ("notifications", "0026_updated_forecast_mail"),
        revisions=(
            BodyRevision(
                _update_mail_guard_beside_provider(
                    prior_not_mailed="pred.status <> 'sent'",
                    prior_not_earlier="NEW.gate <> 'plan' OR pred.gate <> 'sale'",
                ),
                ("notifications", "0030_update_after_an_ended_update"),
            ),
            BodyRevision(
                _update_mail_guard_beside_provider(
                    prior_not_mailed=_PRIOR_NOT_MAILED,
                    prior_not_earlier="""pred.id > NEW.id
                        OR (NEW.gate = 'sale' AND pred.gate = 'plan')""",
                ),
                ("notifications", "0032_updates_throughout_the_day"),
            ),
            BodyRevision(
                _update_mail_guard_beside_provider(
                    prior_not_mailed=_PRIOR_NOT_MAILED, prior_not_earlier=_PRIOR_NOT_EARLIER
                ),
                ("notifications", "0033_drop_provider_snapshots"),
            ),
        ),
    ),
    CompositeForeignKey(
        "plantregimerow_regime_plant_fk",
        "plants_plantregimerow",
        ("regime_id", "plant_id"),
        "plants_plantregime",
        ("id", "plant_id"),
        ("plants", "0030_plant_regime"),
    ),
    CompositeForeignKey(
        "plantconsumptionsite_row_plant_fk",
        "plants_plantconsumptionsite",
        ("regime_row_id", "plant_id"),
        "plants_plantregimerow",
        ("id", "plant_id"),
        ("plants", "0030_plant_regime"),
        dropped_by=_REGIME_DROP,
    ),
    CompositeForeignKey(
        "balancegroupmembership_participant_tenant_fk",
        "plants_balancegroupmembership",
        ("participant_id", "tenant_id"),
        "plants_marketparticipant",
        ("id", "tenant_id"),
        ("plants", "0030_plant_regime"),
        dropped_by=_REGIME_DROP,
    ),
    _immutable("plants_plantregime", "Plant regime revisions", ("plants", "0030_plant_regime")),
    _immutable("plants_plantregimerow", "Plant regime rows", ("plants", "0030_plant_regime")),
    _immutable(
        "plants_plantconsumptionsite",
        "Plant consumption sites",
        ("plants", "0030_plant_regime"),
        dropped_by=_REGIME_DROP,
    ),
    _immutable(
        "plants_plantregimeevidence",
        "Plant regime evidence records",
        ("plants", "0030_plant_regime"),
    ),
    RowTrigger(
        "plantconsumptionsite_unlicensed_guard",
        "plants_plantconsumptionsite",
        "BEFORE INSERT",
        "guard_plantconsumptionsite_unlicensed",
        _CONSUMPTION_SITE_UNLICENSED_GUARD,
        ("plants", "0030_plant_regime"),
        dropped_by=_REGIME_DROP,
    ),
    RowTrigger(
        "balancegroupmembership_identity_guard",
        "plants_balancegroupmembership",
        "BEFORE INSERT OR UPDATE",
        "guard_balancegroupmembership_identity",
        _BALANCE_GROUP_IDENTITY_GUARD,
        ("plants", "0030_plant_regime"),
        dropped_by=_REGIME_DROP,
    ),
    CompositeForeignKey(
        "methodissueversion_issue_plant_fk",
        "plants_methodissueversion",
        ("issue_id", "plant_id"),
        "plants_methodissue",
        ("id", "plant_id"),
        ("plants", "0039_forecast_updates"),
    ),
    CompositeForeignKey(
        "methodissueversion_capacity_plant_fk",
        "plants_methodissueversion",
        ("capacity_id", "plant_id"),
        "plants_plantcapacity",
        ("id", "plant_id"),
        ("plants", "0039_forecast_updates"),
    ),
    CompositeForeignKey(
        "methodissuerefusal_issue_plant_fk",
        "plants_methodissuerefusal",
        ("issue_id", "plant_id"),
        "plants_methodissue",
        ("id", "plant_id"),
        ("plants", "0039_forecast_updates"),
    ),
    RowTrigger(
        "methodissueversion_guard",
        "plants_methodissueversion",
        "BEFORE INSERT OR UPDATE",
        "guard_methodissueversion",
        _METHOD_ISSUE_VERSION_GUARD,
        ("plants", "0039_forecast_updates"),
    ),
    RowTrigger(
        "methodissuerefusal_guard",
        "plants_methodissuerefusal",
        "BEFORE INSERT OR UPDATE",
        "guard_methodissuerefusal",
        _METHOD_ISSUE_REFUSAL_GUARD,
        ("plants", "0039_forecast_updates"),
    ),
)


def operations(app_label: str, migration: str) -> list[Operation]:
    selected = [item for item in SCHEMA_OBJECTS if item.migration == (app_label, migration)]
    created: list[Operation] = [
        CreateExtension(item.name) for item in selected if isinstance(item, Extension)
    ]
    raw = [item for item in selected if not isinstance(item, Extension)]
    if raw:
        created.append(
            RunSQL(
                [sql for item in raw for sql in item.create_sql()],
                [sql for item in reversed(raw) for sql in item.uncreate_sql()],
            )
        )
    renamed = [
        item
        for item in SCHEMA_OBJECTS
        if isinstance(item, CompositeForeignKey)
        and item.rename
        and item.rename.migration == (app_label, migration)
    ]
    if renamed:
        created.append(
            RunSQL(
                [sql for item in renamed for sql in item.rename_sql(item.created_as, item.name)],
                [sql for item in renamed for sql in item.rename_sql(item.name, item.created_as)],
            )
        )
    revised = [
        (item, transition)
        for item in SCHEMA_OBJECTS
        if isinstance(item, RowTrigger)
        and (transition := item.body_transition((app_label, migration))) is not None
    ]
    if revised:
        created.append(
            RunSQL(
                [item.function_sql(after, replace=True) for item, (after, _) in revised],
                [item.function_sql(before, replace=True) for item, (_, before) in revised],
            )
        )
    dropped = [
        item
        for item in SCHEMA_OBJECTS
        if not isinstance(item, Extension) and item.dropped_by == (app_label, migration)
    ]
    if dropped:
        created.append(
            RunSQL(
                [sql for item in dropped for sql in item.drop_sql()],
                [sql for item in reversed(dropped) for sql in item.restore_sql()],
            )
        )
    return created
