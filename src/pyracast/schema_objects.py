from dataclasses import dataclass


@dataclass(frozen=True)
class Extension:
    name: str


@dataclass(frozen=True)
class CompositeForeignKey:
    name: str
    table: str
    columns: tuple[str, ...]
    target: str
    target_columns: tuple[str, ...]


@dataclass(frozen=True)
class RowTrigger:
    name: str
    table: str
    timing: str
    function: str
    body: str


@dataclass(frozen=True)
class ConstraintTrigger(RowTrigger):
    """Deferred to the end of the transaction."""


type SchemaObject = Extension | CompositeForeignKey | RowTrigger


# Bodies are compared verbatim with pg_proc.prosrc, whitespace included. DELETE stays unguarded
# on every archive table for the trash purge.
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


# A choice belongs to a member of the schedule's workspace; DELETE stays unguarded for the purge.
_GRANT_GUARD = """
        BEGIN
            IF NEW.granted_by_id IS NOT NULL THEN
                SELECT m.user_id INTO NEW.granted_user_id
                FROM plants_plant p JOIN regions_region r ON r.id = p.region_id
                JOIN accounts_membership m ON m.tenant_id = r.tenant_id
                WHERE p.id = NEW.plant_id AND m.id = NEW.granted_by_id;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'A grant requires a member of the plant workspace'
                        USING ERRCODE = '23514';
                END IF;
            END IF;
            RETURN NEW;
        END;
        """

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


def _immutable(table: str, rows: str) -> RowTrigger:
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
    )


_UPDATE_MAIL_GUARD = """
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

                IF NOT FOUND OR pred.id = NEW.id OR (pred.status NOT IN ('sent', 'uncertain')
                        OR pred.transmit_started_at IS NULL)
                    OR pred.schedule_id <> NEW.schedule_id
                    OR pred.region_revision <> NEW.region_revision
                    OR pred.forecast_kind NOT IN
                        ('current', 'saved_complete', 'unavailable')
                    OR (pred.method_issue_id IS NULL AND (
                        pred.gate <> '' OR pred.forecast_kind <> 'unavailable'
                        OR (pred.scheduled_for AT TIME ZONE pred.timezone)::date + 1
                            IS DISTINCT FROM NEW.target_date
                    ))
                    OR (pred.method_issue_id IS NOT NULL AND
                        COALESCE(pred.target_date, pred.issue_day) IS DISTINCT FROM NEW.target_date)
                    OR (pred.gate <> '' AND (
                        pred.id > NEW.id
                        OR (NEW.gate = 'sale' AND pred.gate IN ('plan', 'day'))
                        OR (NEW.gate = 'plan' AND pred.gate = 'day')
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


_DELIVERY_FIGURE_GUARD = """
        DECLARE
            expected_plant_id bigint;
            issue_row record;
            elem jsonb;
            matched_count integer;
        BEGIN
            IF TG_OP = 'UPDATE'
                AND NEW.schedule_id IS NOT DISTINCT FROM OLD.schedule_id
                AND NEW.target_date IS NOT DISTINCT FROM OLD.target_date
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
                    <> COALESCE(NEW.target_date, (NEW.scheduled_for AT TIME ZONE issue_row.timezone)::date + 1)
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
                    <> COALESCE(NEW.target_date - 1, (NEW.scheduled_for AT TIME ZONE issue_row.timezone)::date)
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
        """  # noqa: E501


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

# The living database objects that Django models cannot declare. Migrations hold their SQL in full
# and never import this list; the catalog test compares it with the schema they build.
SCHEMA_OBJECTS: tuple[SchemaObject, ...] = (
    # Needed by the GiST exclusion constraints of plants and incidents. Production provisions it
    # administratively (deploy/bootstrap.sql); the migration then skips the statement.
    Extension("btree_gist"),
    CompositeForeignKey(
        "plant_current_configuration_fk",
        "plants_plant",
        ("current_configuration_id", "id"),
        "plants_plantconfiguration",
        ("id", "plant_id"),
    ),
    CompositeForeignKey(
        "plantconfiguration_plant_region_fk",
        "plants_plantconfiguration",
        ("plant_id", "region_id"),
        "plants_plant",
        ("id", "region_id"),
    ),
    CompositeForeignKey(
        "productionobservation_configuration_plant_fk",
        "plants_productionobservation",
        ("configuration_id", "plant_id"),
        "plants_plantconfiguration",
        ("id", "plant_id"),
    ),
    CompositeForeignKey(
        "plantincident_declared_configuration_plant_fk",
        "incidents_plantincident",
        ("declared_configuration_id", "plant_id"),
        "plants_plantconfiguration",
        ("id", "plant_id"),
    ),
    CompositeForeignKey(
        "outagecandidate_incident_plant_fk",
        "incidents_outagecandidate",
        ("incident_id", "plant_id"),
        "incidents_plantincident",
        ("id", "plant_id"),
    ),
    _immutable("incidents_incidentacknowledgement", "Recorded incident acknowledgements"),
    _immutable("incidents_incidentrevision", "Recorded incident revisions"),
    _immutable("incidents_pricestopsetting", "Recorded price stop choices"),
    _immutable("links_houruse", "Recorded link decisions"),
    _immutable("links_linkedhour", "Recorded link hours"),
    RowTrigger(
        "plantconfiguration_immutable",
        "plants_plantconfiguration",
        "BEFORE UPDATE",
        "refuse_plantconfiguration_update",
        """
            BEGIN
                IF OLD.code_run = 0
                    AND NEW.code_run > 0
                    AND btrim(NEW.eic) <> ''
                    AND (OLD.eic = '' OR NEW.eic = OLD.eic)
                    AND to_jsonb(NEW) - ARRAY['eic', 'code_run']
                        = to_jsonb(OLD) - ARRAY['eic', 'code_run']
                THEN
                    RETURN NEW;
                END IF;
                RAISE EXCEPTION 'Recorded plant configurations are immutable'
                    USING ERRCODE = '23514';
            END;
            """,
    ),
    CompositeForeignKey(
        "epiascollectionjob_connection_plant_fk",
        "metering_epiascollectionjob",
        ("connection_id", "plant_id"),
        "metering_epiasconnection",
        ("id", "plant_id"),
    ),
    CompositeForeignKey(
        "epiascollectionjob_configuration_plant_fk",
        "metering_epiascollectionjob",
        ("configuration_id", "plant_id"),
        "plants_plantconfiguration",
        ("id", "plant_id"),
    ),
    CompositeForeignKey(
        "epiassnapshot_job_connection_configuration_fk",
        "metering_epiassnapshot",
        ("job_id", "connection_id", "configuration_id"),
        "metering_epiascollectionjob",
        ("id", "connection_id", "configuration_id"),
    ),
    CompositeForeignKey(
        "changerequest_configuration_plant_fk",
        "change_requests_changerequest",
        ("configuration_id", "plant_id"),
        "plants_plantconfiguration",
        ("id", "plant_id"),
    ),
    CompositeForeignKey(
        "methodissue_configuration_plant_fk",
        "plants_methodissue",
        ("configuration_id", "plant_id"),
        "plants_plantconfiguration",
        ("id", "plant_id"),
    ),
    CompositeForeignKey(
        "methodissue_facts_plant_fk",
        "plants_methodissue",
        ("facts_id", "plant_id"),
        "plants_plantmethodfacts",
        ("id", "plant_id"),
    ),
    CompositeForeignKey(
        "retrospectiverequest_facts_plant_fk",
        "method_forecasts_retrospectiverequest",
        ("facts_id", "plant_id"),
        "plants_plantmethodfacts",
        ("id", "plant_id"),
    ),
    CompositeForeignKey(
        "methodissue_capacity_plant_fk",
        "plants_methodissue",
        ("capacity_id", "plant_id"),
        "plants_plantcapacity",
        ("id", "plant_id"),
    ),
    CompositeForeignKey(
        "retrospectiverequest_capacity_plant_fk",
        "method_forecasts_retrospectiverequest",
        ("capacity_id", "plant_id"),
        "plants_plantcapacity",
        ("id", "plant_id"),
    ),
    _immutable("plants_plantcapacity", "Recorded capacity lists"),
    _immutable("plants_plantcapacityrow", "Recorded capacity rows"),
    _immutable("plants_plantcapacityarray", "Recorded capacity arrays"),
    _immutable("plants_plantcapacitystation", "Recorded capacity stations"),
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
    ),
    _immutable("method_forecasts_methodcheck", "Recorded forecast checks"),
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
    ),
    _immutable("plants_plantfactsvalidity", "Site confirmations"),
    _immutable("plants_withdrawalissueimpact", "Withdrawal impacts"),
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
    ),
    _immutable("plants_plantmethodfacts", "Recorded plant method facts"),
    _immutable("plants_methodissue", "Stored method issues"),
    CompositeForeignKey(
        "meterpublication_receipt_edition_fk",
        "metering_meterpublication",
        ("receipt_id", "edition_id"),
        "metering_meterreceipt",
        ("id", "edition_id"),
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
    _immutable("metering_epiassnapshot", "Stored EPIAS snapshots"),
    RowTrigger(
        "officialschedulemapping_identity_guard",
        "metering_officialschedulemapping",
        "BEFORE INSERT OR UPDATE",
        "guard_officialschedulemapping_identity",
        _MAPPING_IDENTITY_GUARD,
    ),
    RowTrigger(
        "epiasconnectionrevision_meter_period_guard",
        "metering_epiasconnectionrevision",
        "BEFORE INSERT",
        "guard_epiasconnectionrevision_meter_period",
        _METER_PERIOD_GUARD,
    ),
    CompositeForeignKey(
        "epiasmeterevidence_revision_connection_fk",
        "metering_epiasmeterevidence",
        ("connection_revision_id", "connection_id"),
        "metering_epiasconnectionrevision",
        ("id", "connection_id"),
    ),
    CompositeForeignKey(
        "epiasmeterevidence_resolves_connection_fk",
        "metering_epiasmeterevidence",
        ("resolves_id", "connection_id"),
        "metering_epiasmeterevidence",
        ("id", "connection_id"),
    ),
    _immutable("metering_epiasmeterevidence", "Recorded EPIAS meter evidence"),
    RowTrigger(
        "epiasmeterevidence_insert_guard",
        "metering_epiasmeterevidence",
        "BEFORE INSERT",
        "guard_epiasmeterevidence_insert",
        _METER_EVIDENCE_GUARD,
    ),
    ConstraintTrigger(
        "epiasconnectionrevision_opening_evidence_chk",
        "metering_epiasconnectionrevision",
        "AFTER INSERT",
        "check_epiasconnectionrevision_opening_evidence",
        _OPENING_EVIDENCE_CHECK,
    ),
    CompositeForeignKey(
        "directoryentry_content_scope_fk",
        "metering_directoryentry",
        ("content_id", "scope"),
        "metering_directorycontent",
        ("id", "scope"),
    ),
    _immutable("metering_directorycontent", "Market directory content records"),
    _immutable("metering_directoryentry", "Market directory entry records"),
    _immutable("metering_directoryedition", "Market directory edition records"),
    _immutable("metering_directorynamenotice", "Market directory namenotice records"),
    _immutable("metering_epiasconnectionrevision", "Recorded EPIAS meter revisions"),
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
    ),
    _immutable("metering_schedulestate", "Schedule states"),
    _immutable("metering_schedulereceipt", "Schedule receipts"),
    _immutable("metering_officialschedulebasis", "Recorded KGUP measurement-basis confirmations"),
    _immutable("metering_officialscheduleunit", "Recorded KGUP unit identities"),
    _immutable("metering_officialschedulesnapshot", "Archived first KGUP snapshots"),
    _immutable("metering_officialschedulehour", "Archived first KGUP schedule hours"),
    _immutable("metering_officialinput", "Official projection inputs"),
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
    ),
    CompositeForeignKey(
        "plantsubmission_base_configuration_plant_fk",
        "plants_plantsubmission",
        ("base_configuration_id", "plant_id"),
        "plants_plantconfiguration",
        ("id", "plant_id"),
    ),
    RowTrigger(
        "productionobservation_revision_guard",
        "plants_productionobservation",
        "BEFORE INSERT OR UPDATE",
        "guard_productionobservation_revision",
        _OBSERVATION_GUARD,
    ),
    _immutable("plants_productionimport", "Production imports"),
    CompositeForeignKey(
        "productionobservation_import_plant_basis_fk",
        "plants_productionobservation",
        ("production_import_id", "plant_id", "measurement_basis"),
        "plants_productionimport",
        ("id", "plant_id", "measurement_basis"),
    ),
    CompositeForeignKey(
        "productionimportjob_config_plant_fk",
        "plants_productionimportjob",
        ("configuration_id", "plant_id"),
        "plants_plantconfiguration",
        ("id", "plant_id"),
    ),
    CompositeForeignKey(
        "productionimportjob_import_plant_basis_fk",
        "plants_productionimportjob",
        ("production_import_id", "plant_id", "measurement_basis"),
        "plants_productionimport",
        ("id", "plant_id", "measurement_basis"),
    ),
    CompositeForeignKey(
        "plantsensorreading_import_plant_fk",
        "plants_plantsensorreading",
        ("production_import_id", "plant_id"),
        "plants_productionimport",
        ("id", "plant_id"),
    ),
    RowTrigger(
        "sourcegrant_workspace_guard",
        "links_sourcegrant",
        "BEFORE INSERT OR UPDATE OF granted_by_id, plant_id, granted_user_id",
        "guard_sourcegrant_workspace",
        _GRANT_GUARD,
    ),
    RowTrigger(
        "remindermemberrole_workspace_guard",
        "notifications_remindermemberrole",
        "BEFORE INSERT OR UPDATE",
        "guard_remindermemberrole_workspace",
        _MEMBER_ROLE_GUARD,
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
    ),
    RowTrigger(
        "notificationdelivery_figure_identity_guard",
        "notifications_notificationdelivery",
        "BEFORE INSERT OR UPDATE",
        "guard_notificationdelivery_figure_identity",
        _DELIVERY_FIGURE_GUARD,
    ),
    RowTrigger(
        "notificationdelivery_update_mail_guard",
        "notifications_notificationdelivery",
        "BEFORE INSERT OR UPDATE",
        "guard_notificationdelivery_update_mail",
        _UPDATE_MAIL_GUARD,
    ),
    CompositeForeignKey(
        "plantregimerow_regime_plant_fk",
        "plants_plantregimerow",
        ("regime_id", "plant_id"),
        "plants_plantregime",
        ("id", "plant_id"),
    ),
    _immutable("plants_plantregime", "Plant regime revisions"),
    _immutable("plants_plantregimerow", "Plant regime rows"),
    _immutable("plants_plantregimeevidence", "Plant regime evidence records"),
    CompositeForeignKey(
        "methodissueversion_issue_plant_fk",
        "plants_methodissueversion",
        ("issue_id", "plant_id"),
        "plants_methodissue",
        ("id", "plant_id"),
    ),
    CompositeForeignKey(
        "methodissueversion_capacity_plant_fk",
        "plants_methodissueversion",
        ("capacity_id", "plant_id"),
        "plants_plantcapacity",
        ("id", "plant_id"),
    ),
    CompositeForeignKey(
        "methodissuerefusal_issue_plant_fk",
        "plants_methodissuerefusal",
        ("issue_id", "plant_id"),
        "plants_methodissue",
        ("id", "plant_id"),
    ),
    RowTrigger(
        "methodissueversion_guard",
        "plants_methodissueversion",
        "BEFORE INSERT OR UPDATE",
        "guard_methodissueversion",
        _METHOD_ISSUE_VERSION_GUARD,
    ),
    RowTrigger(
        "methodissuerefusal_guard",
        "plants_methodissuerefusal",
        "BEFORE INSERT OR UPDATE",
        "guard_methodissuerefusal",
        _METHOD_ISSUE_REFUSAL_GUARD,
    ),
    *(
        RowTrigger(
            f"{table}_append_only",
            f"market_rules_{table}",
            "BEFORE DELETE OR UPDATE",
            f"refuse_{table}_change",
            """
            BEGIN
                RAISE EXCEPTION 'Market decisions are append-only' USING ERRCODE = '23514';
            END;
            """,
        )
        for table in ("marketdecision", "marketrulevalue")
    ),
    RowTrigger(
        "pastdaysstart_append_only",
        "plants_pastdaysstart",
        "BEFORE DELETE OR UPDATE",
        "refuse_pastdaysstart_change",
        """
        BEGIN
            RAISE EXCEPTION 'The first past day is append-only' USING ERRCODE = '23514';
        END;
        """,
    ),
    CompositeForeignKey(
        "filedplanconfirmation_configuration_plant_fk",
        "plants_filedplanconfirmation",
        ("configuration_id", "plant_id"),
        "plants_plantconfiguration",
        ("id", "plant_id"),
    ),
    CompositeForeignKey(
        "filedplanconfirmation_method_issue_plant_fk",
        "plants_filedplanconfirmation",
        ("method_issue_id", "plant_id"),
        "plants_methodissue",
        ("id", "plant_id"),
    ),
    RowTrigger(
        "filedplanconfirmation_immutable",
        "plants_filedplanconfirmation",
        "BEFORE INSERT OR UPDATE",
        "guard_filedplanconfirmation_immutable",
        """
        BEGIN
            IF TG_OP = 'UPDATE' THEN
                IF OLD.available_at IS NULL AND NEW.available_at >= OLD.recorded_at
                   AND to_jsonb(NEW) - 'available_at' = to_jsonb(OLD) - 'available_at' THEN
                    RETURN NEW;
                END IF;
                IF OLD.method_issue_id IS NOT NULL AND NEW.method_issue_id IS NULL
                   AND NEW.method_issue_version_id IS NULL
                   AND to_jsonb(NEW) - ARRAY['method_issue_id', 'method_issue_version_id']
                     = to_jsonb(OLD) - ARRAY['method_issue_id', 'method_issue_version_id'] THEN
                    RETURN NEW;
                END IF;
                RAISE EXCEPTION 'Filed plan confirmations are immutable' USING ERRCODE = '23514';
            END IF;
            IF NEW.supersedes_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM plants_filedplanconfirmation p
                WHERE p.id = NEW.supersedes_id AND p.plant_id = NEW.plant_id
                  AND p.target_date = NEW.target_date AND p.filing_kind = NEW.filing_kind
                  AND p.revision = NEW.revision - 1
            ) THEN
                RAISE EXCEPTION 'Invalid filed plan predecessor' USING ERRCODE = '23514';
            END IF;
            IF NEW.method_issue_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM plants_methodissue i
                WHERE i.id = NEW.method_issue_id AND i.plant_id = NEW.plant_id
                  AND i.target_date = NEW.target_date
                  AND i.status = 'issued' AND i.origin = 'live'
            ) THEN
                RAISE EXCEPTION 'Invalid filed plan forecast' USING ERRCODE = '23514';
            END IF;
            IF NEW.method_issue_version_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM plants_methodissueversion v
                WHERE v.id = NEW.method_issue_version_id AND v.issue_id = NEW.method_issue_id
                  AND v.plant_id = NEW.plant_id
            ) THEN
                RAISE EXCEPTION 'Invalid filed plan forecast version' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        """,
    ),
    _immutable("plants_filedplanconfirmationhour", "Recorded filed plan confirmation hours"),
    ConstraintTrigger(
        "filedplanconfirmation_hours_chk",
        "plants_filedplanconfirmation",
        "AFTER INSERT",
        "check_filedplanconfirmation_hours",
        """
        BEGIN
            IF NEW.hour_count <> (
                SELECT count(*) FROM plants_filedplanconfirmationhour
                WHERE confirmation_id = NEW.id
            ) THEN
                RAISE EXCEPTION 'Incomplete filed plan' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        """,
    ),
)
