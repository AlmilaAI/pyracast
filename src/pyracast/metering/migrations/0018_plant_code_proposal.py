from typing import Any, ClassVar

from django.apps.registry import Apps
from django.conf import settings
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation
from django.utils import timezone

from pyracast import schema_objects
from pyracast.db import fire_deferred_checks

EIC_PATTERN = r"^[A-Z0-9-]{16}$"

MARKET_CALL_VALUES = [
    "",
    "sign_in",
    "plant_list",
    "units_by_plant",
    "units_by_org",
    "organization_list",
    "unit_check",
    "plan",
    "realtime_directory",
    "settlement_directory",
    "realtime_generation",
    "settlement_injection",
]
ACTING_ROLES = [
    ("workspace", "Workspace"),
    ("support_visit", "Support visit"),
    ("platform", "Platform"),
    ("system", "System"),
]
ACTING_ROLE_VALUES = ["", *(value for value, _ in ACTING_ROLES)]
PROPOSAL_RESOLUTIONS = [
    ("connected", "Connected"),
    ("withdrawn", "Withdrawn"),
    ("replaced", "Replaced"),
    ("superseded", "Superseded"),
]
PROPOSAL_RESOLUTION_VALUES = ["", *(value for value, _ in PROPOSAL_RESOLUTIONS)]
DISCONNECT_CAUSES = [
    ("plant_code_changed", "Plant code changed"),
    ("code_removed", "Plant code removed"),
    ("operator", "Disconnected by hand"),
    ("bin", "Plant moved to recycle bin"),
]
DISCONNECT_CAUSE_VALUES = ["", *(value for value, _ in DISCONNECT_CAUSES)]

REFUSAL_KEYS = (
    "unclassified",
    "refused_live_connection_on_binned_plant",
    "refused_duplicate_live_connection_code",
    "refused_non_canonical_connection_code",
    "refused_config_multiple_code_runs",
    "plants_that_would_hold_two_open_proposals",
    "connections_without_current_revision_row",
    "refused_non_canonical_declared_code",
)

# Read-only classification of the pre-migration schema (plants 0026, metering 0017).
# Assigns every stored row in connection revisions, configurations, observations, connections,
# lookups, verifications and active plants with declared codes to exactly one outcome.
CLASSIFICATION_SQL = """
WITH rev_ordered AS (
    SELECT
        r.id,
        r.connection_id,
        r.revision,
        r.eic,
        r.connected_at,
        r.meter_period_start,
        LAG(r.id) OVER (PARTITION BY r.connection_id ORDER BY r.revision) AS prev_id,
        LAG(r.revision) OVER (PARTITION BY r.connection_id ORDER BY r.revision) AS prev_rev,
        LAG(r.eic) OVER (PARTITION BY r.connection_id ORDER BY r.revision) AS prev_eic
    FROM metering_epiasconnectionrevision AS r
),
rev_breaks AS (
    SELECT
        ro.*,
        CASE
            WHEN ro.prev_rev IS NULL
                OR ro.prev_rev <> ro.revision - 1
                OR ro.prev_eic <> ro.eic
                OR ro.prev_id > ro.id
                OR EXISTS (
                    SELECT 1
                    FROM metering_epiasconnectionrevision AS other
                    WHERE other.eic = ro.eic
                      AND other.connection_id <> ro.connection_id
                      AND other.id > ro.prev_id
                      AND other.id < ro.id
                )
            THEN 1
            ELSE 0
        END AS is_break
    FROM rev_ordered AS ro
),
rev_grouped AS (
    SELECT
        rb.*,
        SUM(rb.is_break) OVER (
            PARTITION BY rb.connection_id
            ORDER BY rb.revision
            ROWS UNBOUNDED PRECEDING
        ) AS run_group
    FROM rev_breaks AS rb
),
rev_runs AS (
    SELECT
        rg.id,
        rg.connection_id,
        rg.revision,
        rg.eic,
        rg.connected_at,
        rg.meter_period_start,
        FIRST_VALUE(rg.revision) OVER (
            PARTITION BY rg.connection_id, rg.run_group
            ORDER BY rg.revision
        ) AS code_run_start
    FROM rev_grouped AS rg
),
config_runs AS (
    SELECT
        k.id AS configuration_id,
        k.plant_id,
        k.eic,
        k.measurement_basis,
        k.timezone,
        CASE
            WHEN k.eic = '' THEN 'K0'
            WHEN COALESCE(m.run_count, 0) = 1 THEN 'K1'
            WHEN COALESCE(m.run_count, 0) = 0 THEN 'K2'
            WHEN m.run_count > 1 THEN 'refused_config_multiple_code_runs'
            ELSE 'unclassified'
        END AS outcome,
        CASE
            WHEN k.eic = '' THEN 0
            WHEN COALESCE(m.run_count, 0) = 1 THEN m.single_run
            WHEN COALESCE(m.run_count, 0) = 0 THEN 0
            ELSE NULL
        END AS classified_run,
        m.first_connected_at
    FROM plants_plantconfiguration AS k
    LEFT JOIN metering_epiasconnection AS c ON c.plant_id = k.plant_id
    LEFT JOIN LATERAL (
        SELECT
            COUNT(DISTINCT rr.code_run_start) AS run_count,
            MIN(rr.code_run_start) AS single_run,
            MIN(rr.connected_at) AS first_connected_at
        FROM rev_runs AS rr
        WHERE rr.connection_id = c.id
          AND rr.eic = k.eic
    ) AS m ON k.eic <> ''
),
obs_classified AS (
    SELECT
        o.id,
        o.plant_id,
        o.configuration_id,
        o.starts_at,
        o.ends_at,
        o.created_at,
        o.is_current,
        o.is_reverted,
        cr.outcome AS config_outcome,
        cr.classified_run,
        cr.first_connected_at,
        cr.measurement_basis,
        CASE
            WHEN cr.classified_run IS NOT NULL THEN 'classified'
            WHEN cr.outcome = 'refused_config_multiple_code_runs'
                THEN 'refused_config_multiple_code_runs'
            ELSE 'unclassified'
        END AS outcome
    FROM plants_productionobservation AS o
    JOIN config_runs AS cr ON cr.configuration_id = o.configuration_id
),
run0_fallback AS (
    SELECT
        o.id,
        o.plant_id,
        o.starts_at,
        o.ends_at,
        cur_k.timezone AS current_timezone
    FROM obs_classified AS o
    JOIN plants_plant AS p ON p.id = o.plant_id
    JOIN regions_region AS r ON r.id = p.region_id
    JOIN config_runs AS cur_k ON cur_k.configuration_id = p.current_configuration_id
    WHERE r.deleted_at IS NULL
      AND o.is_current = TRUE
      AND o.is_reverted = FALSE
      AND o.classified_run = 0
      AND p.current_configuration_id IS NOT NULL
      AND o.configuration_id <> p.current_configuration_id
      AND cur_k.classified_run > 0
      AND o.measurement_basis = cur_k.measurement_basis
      AND NOT EXISTS (
          SELECT 1
          FROM plants_productionobservation AS cur_o
          WHERE cur_o.plant_id = o.plant_id
            AND cur_o.configuration_id = p.current_configuration_id
            AND cur_o.is_current = TRUE
            AND cur_o.is_reverted = FALSE
            AND cur_o.starts_at < o.ends_at
            AND cur_o.ends_at > o.starts_at
      )
),
live_code_counts AS (
    SELECT eic, COUNT(*) AS live_count
    FROM metering_epiasconnection
    WHERE enabled = TRUE OR reconnect_required = TRUE
    GROUP BY eic
),
conn_classified AS (
    SELECT
        c.id,
        c.plant_id,
        c.eic,
        c.enabled,
        c.reconnect_required,
        (c.eic !~ '^[A-Z0-9-]{16}$') AS non_canonical,
        (r.deleted_at IS NOT NULL AND (c.enabled = TRUE OR c.reconnect_required = TRUE))
            AS live_on_binned,
        ((c.enabled = TRUE OR c.reconnect_required = TRUE) AND COALESCE(lc.live_count, 0) > 1)
            AS duplicate_live,
        (NOT EXISTS (
            SELECT 1
            FROM metering_epiasconnectionrevision AS rev
            WHERE rev.connection_id = c.id AND rev.revision = c.revision
        )) AS missing_current_rev,
        CASE
            WHEN r.deleted_at IS NULL AND c.enabled = FALSE AND c.reconnect_required = TRUE
                THEN 'conn_held_operator'
            WHEN r.deleted_at IS NOT NULL OR c.enabled = TRUE OR c.reconnect_required = FALSE
                THEN 'conn_blank_cause'
            ELSE 'unclassified'
        END AS outcome
    FROM metering_epiasconnection AS c
    JOIN plants_plant AS p ON p.id = c.plant_id
    JOIN regions_region AS r ON r.id = p.region_id
    LEFT JOIN live_code_counts AS lc ON lc.eic = c.eic
),
lookup_classified AS (
    SELECT
        l.id,
        l.plant_id,
        l.eic,
        c.revision AS connection_revision,
        CASE
            WHEN l.retired_at IS NOT NULL THEN 'retired_to_superseded'
            WHEN l.parameters_revision <> p.parameters_revision THEN 'older_revision_to_replaced'
            WHEN c.id IS NOT NULL
                AND c.enabled = TRUE
                AND c.eic = l.eic
                AND latest_rev.id IS NOT NULL
                AND latest_rev.eic = l.eic
                AND latest_rev.provider_plant_id = l.provider_plant_id
                AND l.outcome = 'matched'
                AND l.provider_plant_id = c.provider_plant_id
                AND (
                    c.settlement_plant_id IS NULL
                    OR l.settlement_plant_id IS NULL
                    OR c.settlement_plant_id = l.settlement_plant_id
                )
                AND v.id IS NULL
                AND l.manual_error = ''
                THEN 'L1_connected'
            WHEN r.deleted_at IS NOT NULL THEN 'L2_binned_superseded'
            WHEN c.id IS NOT NULL
                AND (c.enabled = TRUE OR c.reconnect_required = TRUE)
                AND c.eic = l.eic
                AND l.outcome = 'matched'
                AND (
                    l.provider_plant_id <> c.provider_plant_id
                    OR (
                        c.settlement_plant_id IS NOT NULL
                        AND l.settlement_plant_id IS NOT NULL
                        AND l.settlement_plant_id <> c.settlement_plant_id
                    )
                )
                THEN 'L4_open_identity_differs'
            WHEN c.id IS NOT NULL
                AND c.enabled = FALSE
                AND c.reconnect_required = TRUE
                AND c.eic = l.eic
                AND v.id IS NULL
                THEN 'L2_held_superseded'
            WHEN l.retired_at IS NULL AND l.parameters_revision = p.parameters_revision
                THEN 'L3_open'
            ELSE 'unclassified'
        END AS outcome
    FROM metering_eiclookup AS l
    JOIN plants_plant AS p ON p.id = l.plant_id
    JOIN regions_region AS r ON r.id = p.region_id
    LEFT JOIN metering_epiasconnection AS c ON c.plant_id = l.plant_id
    LEFT JOIN metering_epiasconnectionrevision AS latest_rev
        ON latest_rev.connection_id = c.id AND latest_rev.revision = c.revision
    LEFT JOIN metering_eicverification AS v ON v.lookup_id = l.id
),
plant_declared AS (
    SELECT
        p.id AS plant_id,
        COALESCE(
            CASE
                WHEN s.id IS NOT NULL
                    AND s.base_configuration_id IS NOT DISTINCT FROM p.current_configuration_id
                THEN s.eic
                ELSE k.eic
            END,
            ''
        ) AS declared_eic,
        c.id AS connection_id,
        c.eic AS connection_eic,
        COALESCE(c.enabled, FALSE) AS conn_enabled,
        COALESCE(c.reconnect_required, FALSE) AS conn_held
    FROM plants_plant AS p
    JOIN regions_region AS r ON r.id = p.region_id
    LEFT JOIN plants_plantsubmission AS s ON s.plant_id = p.id
    LEFT JOIN plants_plantconfiguration AS k ON k.id = p.current_configuration_id
    LEFT JOIN metering_epiasconnection AS c ON c.plant_id = p.id
    WHERE r.deleted_at IS NULL
),
new_proposals AS (
    SELECT
        pd.plant_id,
        pd.declared_eic,
        (pd.declared_eic !~ '^[A-Z0-9-]{16}$') AS non_canonical
    FROM plant_declared AS pd
    WHERE pd.declared_eic <> ''
      AND NOT (
          pd.connection_id IS NOT NULL
          AND (pd.conn_enabled OR pd.conn_held)
          AND pd.connection_eic = pd.declared_eic
      )
      AND NOT EXISTS (
          SELECT 1
          FROM lookup_classified AS lc
          WHERE lc.plant_id = pd.plant_id
            AND lc.outcome IN ('L3_open', 'L4_open_identity_differs')
            AND lc.eic = pd.declared_eic
      )
),
open_proposal_counts AS (
    SELECT plant_id, COUNT(*) AS open_count
    FROM (
        SELECT plant_id
        FROM lookup_classified
        WHERE outcome IN ('L3_open', 'L4_open_identity_differs')
        UNION ALL
        SELECT plant_id
        FROM new_proposals
    ) AS all_open
    GROUP BY plant_id
)
SELECT
    (
        (SELECT COUNT(*) FROM config_runs WHERE outcome = 'unclassified')
        + (SELECT COUNT(*) FROM obs_classified WHERE outcome = 'unclassified')
        + (SELECT COUNT(*) FROM conn_classified WHERE outcome = 'unclassified')
        + (SELECT COUNT(*) FROM lookup_classified WHERE outcome = 'unclassified')
    )::int AS unclassified,
    (
        SELECT COUNT(*) FROM lookup_classified WHERE outcome = 'L1_connected'
    )::int AS "L1_connected",
    (
        SELECT COUNT(*) FROM lookup_classified WHERE outcome = 'L4_open_identity_differs'
    )::int AS "L4_open_identity_differs",
    (
        SELECT COUNT(*) FROM lookup_classified WHERE outcome = 'L2_binned_superseded'
    )::int AS "L2_binned_superseded",
    (
        SELECT COUNT(*) FROM lookup_classified WHERE outcome = 'L2_held_superseded'
    )::int AS "L2_held_superseded",
    (
        SELECT COUNT(*) FROM lookup_classified WHERE outcome = 'L3_open'
    )::int AS "L3_open",
    (
        SELECT COUNT(*) FROM lookup_classified WHERE outcome = 'older_revision_to_replaced'
    )::int AS older_revision_to_replaced,
    (
        SELECT COUNT(*) FROM lookup_classified WHERE outcome = 'retired_to_superseded'
    )::int AS retired_to_superseded,
    (SELECT COUNT(*) FROM new_proposals)::int AS new_proposals_from_declared_code,
    (SELECT COUNT(*) FROM config_runs WHERE outcome = 'K0')::int AS "K0_configurations",
    (SELECT COUNT(*) FROM config_runs WHERE outcome = 'K1')::int AS "K1_configurations",
    (SELECT COUNT(*) FROM config_runs WHERE outcome = 'K2')::int AS "K2_configurations",
    (
        SELECT COUNT(*) FROM conn_classified WHERE outcome = 'conn_held_operator'
    )::int AS conn_held_operator,
    (
        SELECT COUNT(*) FROM conn_classified WHERE outcome = 'conn_blank_cause'
    )::int AS conn_blank_cause,
    (
        SELECT COUNT(*)
        FROM obs_classified
        WHERE config_outcome = 'K1'
          AND first_connected_at IS NOT NULL
          AND created_at < first_connected_at
    )::int AS entered_values_before_first_connect,
    (SELECT COUNT(*) FROM run0_fallback)::int AS run0_fallback_entering_figures_values,
    (
        SELECT COUNT(DISTINCT (rf.plant_id, bucket))::int
        FROM run0_fallback AS rf
        CROSS JOIN LATERAL generate_series(
            date_trunc('hour', rf.starts_at, rf.current_timezone),
            date_trunc('hour', rf.ends_at - interval '1 microsecond', rf.current_timezone),
            interval '1 hour'
        ) AS bucket
    ) AS run0_fallback_entering_figures_hours,
    (
        SELECT COUNT(DISTINCT (plant_id, (starts_at AT TIME ZONE current_timezone)::date))::int
        FROM run0_fallback
    ) AS run0_fallback_entering_figures_days,
    (
        SELECT COUNT(*) FROM conn_classified WHERE live_on_binned
    )::int AS refused_live_connection_on_binned_plant,
    (
        SELECT COUNT(*) FROM conn_classified WHERE duplicate_live
    )::int AS refused_duplicate_live_connection_code,
    (
        SELECT COUNT(*) FROM conn_classified WHERE non_canonical
    )::int AS refused_non_canonical_connection_code,
    (
        SELECT COUNT(*) FROM config_runs WHERE outcome = 'refused_config_multiple_code_runs'
    )::int AS refused_config_multiple_code_runs,
    (
        SELECT COUNT(*) FROM open_proposal_counts WHERE open_count > 1
    )::int AS plants_that_would_hold_two_open_proposals,
    (
        SELECT COUNT(*) FROM conn_classified WHERE missing_current_rev
    )::int AS connections_without_current_revision_row,
    (
        SELECT COUNT(*) FROM new_proposals WHERE non_canonical
    )::int AS refused_non_canonical_declared_code
"""


def classify(cursor: Any) -> dict[str, int]:
    cursor.execute(CLASSIFICATION_SQL)
    columns = [col[0] for col in cursor.description]
    row = cursor.fetchone()
    return {name: int(value) for name, value in zip(columns, row, strict=True)}


def validate_pre_migration(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    with schema_editor.connection.cursor() as cursor:
        counts = classify(cursor)
    refusals = {key: counts[key] for key in REFUSAL_KEYS if counts[key] > 0}
    if refusals:
        summary = ", ".join(f"{key}={value}" for key, value in sorted(refusals.items()))
        raise ValueError(f"Plant code migration refused: {summary}")


def backfill_code_run_start(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            "ALTER TABLE metering_epiasconnectionrevision "
            "DISABLE TRIGGER epiasconnectionrevision_immutable"
        )
        try:
            cursor.execute(
                """
                WITH rev_ordered AS (
                    SELECT
                        r.id,
                        r.connection_id,
                        r.revision,
                        r.eic,
                        LAG(r.id) OVER (
                            PARTITION BY r.connection_id ORDER BY r.revision
                        ) AS prev_id,
                        LAG(r.revision) OVER (
                            PARTITION BY r.connection_id ORDER BY r.revision
                        ) AS prev_rev,
                        LAG(r.eic) OVER (
                            PARTITION BY r.connection_id ORDER BY r.revision
                        ) AS prev_eic
                    FROM metering_epiasconnectionrevision AS r
                ),
                rev_breaks AS (
                    SELECT
                        ro.*,
                        CASE
                            WHEN ro.prev_rev IS NULL
                                OR ro.prev_rev <> ro.revision - 1
                                OR ro.prev_eic <> ro.eic
                                OR ro.prev_id > ro.id
                                OR EXISTS (
                                    SELECT 1
                                    FROM metering_epiasconnectionrevision AS other
                                    WHERE other.eic = ro.eic
                                      AND other.connection_id <> ro.connection_id
                                      AND other.id > ro.prev_id
                                      AND other.id < ro.id
                                )
                            THEN 1
                            ELSE 0
                        END AS is_break
                    FROM rev_ordered AS ro
                ),
                rev_grouped AS (
                    SELECT
                        rb.*,
                        SUM(rb.is_break) OVER (
                            PARTITION BY rb.connection_id
                            ORDER BY rb.revision
                            ROWS UNBOUNDED PRECEDING
                        ) AS run_group
                    FROM rev_breaks AS rb
                ),
                rev_runs AS (
                    SELECT
                        rg.id,
                        FIRST_VALUE(rg.revision) OVER (
                            PARTITION BY rg.connection_id, rg.run_group
                            ORDER BY rg.revision
                        ) AS code_run_start
                    FROM rev_grouped AS rg
                )
                UPDATE metering_epiasconnectionrevision AS rev
                SET code_run_start = rev_runs.code_run_start
                FROM rev_runs
                WHERE rev.id = rev_runs.id
                """
            )
            fire_deferred_checks(schema_editor)
        finally:
            cursor.execute(
                "ALTER TABLE metering_epiasconnectionrevision "
                "ENABLE TRIGGER epiasconnectionrevision_immutable"
            )


def apply_classification(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    now = timezone.now()
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            """
            UPDATE metering_epiasconnection AS c
            SET disconnect_cause = CASE
                WHEN r.deleted_at IS NULL AND c.enabled = FALSE AND c.reconnect_required = TRUE
                THEN 'operator'
                ELSE ''
            END
            FROM plants_plant AS p
            JOIN regions_region AS r ON r.id = p.region_id
            WHERE c.plant_id = p.id
            """
        )
        cursor.execute(
            """
            WITH lookup_outcomes AS (
                SELECT
                    l.id,
                    c.revision AS connection_revision,
                    CASE
                        WHEN l.retired_at IS NOT NULL THEN 'retired_to_superseded'
                        WHEN l.parameters_revision <> p.parameters_revision
                            THEN 'older_revision_to_replaced'
                        WHEN c.id IS NOT NULL
                            AND c.enabled = TRUE
                            AND c.eic = l.eic
                            AND latest_rev.id IS NOT NULL
                            AND latest_rev.eic = l.eic
                            AND latest_rev.provider_plant_id = l.provider_plant_id
                            AND l.outcome = 'matched'
                            AND l.provider_plant_id = c.provider_plant_id
                            AND (
                                c.settlement_plant_id IS NULL
                                OR l.settlement_plant_id IS NULL
                                OR c.settlement_plant_id = l.settlement_plant_id
                            )
                            AND v.id IS NULL
                            AND l.manual_error = ''
                            THEN 'L1_connected'
                        WHEN r.deleted_at IS NOT NULL THEN 'L2_binned_superseded'
                        WHEN c.id IS NOT NULL
                            AND (c.enabled = TRUE OR c.reconnect_required = TRUE)
                            AND c.eic = l.eic
                            AND l.outcome = 'matched'
                            AND (
                                l.provider_plant_id <> c.provider_plant_id
                                OR (
                                    c.settlement_plant_id IS NOT NULL
                                    AND l.settlement_plant_id IS NOT NULL
                                    AND l.settlement_plant_id <> c.settlement_plant_id
                                )
                            )
                            THEN 'L4_open_identity_differs'
                        WHEN c.id IS NOT NULL
                            AND c.enabled = FALSE
                            AND c.reconnect_required = TRUE
                            AND c.eic = l.eic
                            AND v.id IS NULL
                            THEN 'L2_held_superseded'
                        ELSE 'L3_open'
                    END AS outcome
                FROM metering_plantcodeproposal AS l
                JOIN plants_plant AS p ON p.id = l.plant_id
                JOIN regions_region AS r ON r.id = p.region_id
                LEFT JOIN metering_epiasconnection AS c ON c.plant_id = l.plant_id
                LEFT JOIN metering_epiasconnectionrevision AS latest_rev
                    ON latest_rev.connection_id = c.id AND latest_rev.revision = c.revision
                LEFT JOIN metering_eicverification AS v ON v.lookup_id = l.id
            ),
            dropped_verifications AS (
                DELETE FROM metering_eicverification AS v
                USING lookup_outcomes AS lo
                WHERE v.lookup_id = lo.id
                  AND lo.outcome IN (
                      'older_revision_to_replaced',
                      'L2_binned_superseded',
                      'retired_to_superseded'
                  )
            )
            UPDATE metering_plantcodeproposal AS prop
            SET
                retired_at = CASE
                    WHEN lo.outcome = 'retired_to_superseded' THEN prop.retired_at
                    WHEN lo.outcome IN (
                        'L1_connected',
                        'L2_binned_superseded',
                        'L2_held_superseded',
                        'older_revision_to_replaced'
                    ) THEN %s
                    ELSE NULL
                END,
                resolution = CASE
                    WHEN lo.outcome = 'L1_connected' THEN 'connected'
                    WHEN lo.outcome = 'older_revision_to_replaced' THEN 'replaced'
                    WHEN lo.outcome IN (
                        'L2_binned_superseded',
                        'L2_held_superseded',
                        'retired_to_superseded'
                    ) THEN 'superseded'
                    ELSE ''
                END,
                connected_revision = CASE
                    WHEN lo.outcome = 'L1_connected' THEN lo.connection_revision
                    ELSE NULL
                END,
                lease_token = CASE
                    WHEN lo.outcome IN ('L3_open', 'L4_open_identity_differs')
                    THEN prop.lease_token
                    ELSE NULL
                END,
                lease_expires_at = CASE
                    WHEN lo.outcome IN ('L3_open', 'L4_open_identity_differs')
                    THEN prop.lease_expires_at
                    ELSE NULL
                END
            FROM lookup_outcomes AS lo
            WHERE prop.id = lo.id
            """,
            [now],
        )
        cursor.execute(
            """
            INSERT INTO metering_plantcodeproposal (
                plant_id,
                parameters_revision,
                eic,
                origin,
                accepted_origin,
                accepted_version,
                operator_verified,
                resolution,
                outcome,
                epias_name,
                candidates,
                attempts,
                available_at,
                last_call,
                last_call_status,
                manual_only,
                manual_error,
                manual_candidates,
                manual_last_call,
                manual_last_call_status
            )
            SELECT
                p.id,
                p.parameters_revision,
                pd.declared_eic,
                '',
                '',
                '',
                FALSE,
                '',
                'pending',
                '',
                '[]'::jsonb,
                0,
                %s,
                '',
                '',
                FALSE,
                '',
                '[]'::jsonb,
                '',
                ''
            FROM (
                SELECT
                    p.id AS plant_id,
                    COALESCE(
                        CASE
                            WHEN s.id IS NOT NULL
                                AND s.base_configuration_id
                                    IS NOT DISTINCT FROM p.current_configuration_id
                            THEN s.eic
                            ELSE k.eic
                        END,
                        ''
                    ) AS declared_eic,
                    c.id AS connection_id,
                    c.eic AS connection_eic,
                    COALESCE(c.enabled, FALSE) AS conn_enabled,
                    COALESCE(c.reconnect_required, FALSE) AS conn_held
                FROM plants_plant AS p
                JOIN regions_region AS r ON r.id = p.region_id
                LEFT JOIN plants_plantsubmission AS s ON s.plant_id = p.id
                LEFT JOIN plants_plantconfiguration AS k ON k.id = p.current_configuration_id
                LEFT JOIN metering_epiasconnection AS c ON c.plant_id = p.id
                WHERE r.deleted_at IS NULL
            ) AS pd
            JOIN plants_plant AS p ON p.id = pd.plant_id
            WHERE pd.declared_eic <> ''
              AND NOT (
                  pd.connection_id IS NOT NULL
                  AND (pd.conn_enabled OR pd.conn_held)
                  AND pd.connection_eic = pd.declared_eic
              )
              AND NOT EXISTS (
                  SELECT 1
                  FROM metering_plantcodeproposal AS existing
                  WHERE existing.plant_id = pd.plant_id
                    AND existing.retired_at IS NULL
                    AND existing.eic = pd.declared_eic
              )
            """,
            [now],
        )
    fire_deferred_checks(schema_editor)


def restore_parameters_revision(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Test-only reverse: restores parameters_revision when every plant has at most one proposal
    row compatible with the 0016 schema; refuses otherwise naming counts only."""
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT COUNT(*) FROM (
                SELECT plant_id
                FROM metering_plantcodeproposal
                GROUP BY plant_id
                HAVING COUNT(*) > 1
            ) AS multi
            """
        )
        multi = int(cursor.fetchone()[0])
        cursor.execute(
            """
            SELECT COUNT(*)
            FROM metering_plantcodeproposal
            WHERE manual_only = TRUE AND provider_plant_id IS NOT NULL
            """
        )
        manual_matched = int(cursor.fetchone()[0])
        if multi > 0 or manual_matched > 0:
            raise ValueError(
                "Cannot reverse metering 0018: "
                f"plants_with_multiple_proposals={multi}, "
                f"manual_only_with_realtime_id={manual_matched}"
            )
        cursor.execute(
            """
            UPDATE metering_plantcodeproposal AS prop
            SET parameters_revision = p.parameters_revision
            FROM plants_plant AS p
            WHERE prop.plant_id = p.id
            """
        )
        cursor.execute(
            """
            UPDATE metering_eicverification AS v
            SET parameters_revision = prop.parameters_revision
            FROM metering_plantcodeproposal AS prop
            WHERE v.lookup_id = prop.id
            """
        )
    fire_deferred_checks(schema_editor)


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("metering", "0017_manual_plan_catalogue_contradiction"),
        ("plants", "0026_capacity_row_station_count"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.RunPython(validate_pre_migration, migrations.RunPython.noop),
        migrations.AddField(
            model_name="epiasconnectionrevision",
            name="code_run_start",
            field=models.PositiveIntegerField(null=True),
        ),
        migrations.AddField(
            model_name="epiasconnection",
            name="disconnect_cause",
            field=models.CharField(
                blank=True, choices=DISCONNECT_CAUSES, default="", max_length=24
            ),
            preserve_default=False,
        ),
        migrations.RunPython(backfill_code_run_start, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="epiasconnectionrevision",
            name="code_run_start",
            field=models.PositiveIntegerField(),
        ),
        migrations.AddConstraint(
            model_name="epiasconnectionrevision",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    code_run_start__gte=1,
                    code_run_start__lte=models.F("meter_period_start"),
                ),
                name="epiasconnectionrevision_code_run_start_chk",
            ),
        ),
        *schema_objects.operations("metering", "0018_plant_code_proposal"),
        migrations.RemoveIndex(model_name="eiclookup", name="eiclookup_due_idx"),
        migrations.RemoveConstraint(model_name="eiclookup", name="eiclookup_declaration_uniq"),
        migrations.RemoveConstraint(model_name="eiclookup", name="eiclookup_outcome_chk"),
        migrations.RemoveConstraint(model_name="eiclookup", name="eiclookup_declaration_chk"),
        migrations.RemoveConstraint(model_name="eiclookup", name="eiclookup_lease_chk"),
        migrations.RemoveConstraint(model_name="eiclookup", name="eiclookup_refusal_pair_chk"),
        migrations.RemoveConstraint(model_name="eiclookup", name="eiclookup_refusal_status_chk"),
        migrations.RemoveConstraint(model_name="eiclookup", name="eiclookup_matched_plant_chk"),
        migrations.RemoveConstraint(model_name="eiclookup", name="eiclookup_manual_only_chk"),
        migrations.RemoveConstraint(
            model_name="eiclookup", name="eiclookup_manual_refusal_pair_chk"
        ),
        migrations.RemoveConstraint(model_name="eiclookup", name="eiclookup_last_call_chk"),
        migrations.RemoveConstraint(model_name="eiclookup", name="eiclookup_manual_last_call_chk"),
        migrations.RemoveConstraint(
            model_name="eicverification", name="eicverification_identity_chk"
        ),
        migrations.RenameModel(old_name="EicLookup", new_name="PlantCodeProposal"),
        migrations.AddField(
            model_name="plantcodeproposal",
            name="proposed_by",
            field=models.ForeignKey(
                null=True,
                on_delete=models.deletion.PROTECT,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="plantcodeproposal",
            name="proposed_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="plantcodeproposal",
            name="origin",
            field=models.CharField(blank=True, choices=ACTING_ROLES, default="", max_length=20),
            preserve_default=False,
        ),
        migrations.AddField(
            model_name="plantcodeproposal",
            name="accepted_by",
            field=models.ForeignKey(
                null=True,
                on_delete=models.deletion.PROTECT,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="plantcodeproposal",
            name="accepted_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="plantcodeproposal",
            name="accepted_origin",
            field=models.CharField(blank=True, choices=ACTING_ROLES, default="", max_length=20),
            preserve_default=False,
        ),
        migrations.AddField(
            model_name="plantcodeproposal",
            name="accepted_version",
            field=models.CharField(blank=True, default="", max_length=64),
            preserve_default=False,
        ),
        migrations.AddField(
            model_name="plantcodeproposal",
            name="restored_from",
            field=models.ForeignKey(
                null=True,
                on_delete=models.deletion.PROTECT,
                related_name="+",
                to="metering.plantcodeproposal",
            ),
        ),
        migrations.AddField(
            model_name="plantcodeproposal",
            name="operator_verified",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="plantcodeproposal",
            name="resolution",
            field=models.CharField(
                blank=True, choices=PROPOSAL_RESOLUTIONS, default="", max_length=16
            ),
            preserve_default=False,
        ),
        migrations.AddField(
            model_name="plantcodeproposal",
            name="connected_revision",
            field=models.PositiveIntegerField(null=True),
        ),
        migrations.RunPython(apply_classification, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="plantcodeproposal",
            name="parameters_revision",
            field=models.PositiveIntegerField(null=True),
        ),
        migrations.AlterField(
            model_name="eicverification",
            name="parameters_revision",
            field=models.PositiveIntegerField(null=True),
        ),
        migrations.RunPython(migrations.RunPython.noop, restore_parameters_revision),
        migrations.RemoveField(model_name="plantcodeproposal", name="parameters_revision"),
        migrations.RemoveField(model_name="eicverification", name="parameters_revision"),
        migrations.AddConstraint(
            model_name="epiasconnection",
            constraint=models.CheckConstraint(
                condition=models.Q(disconnect_cause__in=DISCONNECT_CAUSE_VALUES),
                name="epiasconnection_disconnect_cause_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasconnection",
            constraint=models.CheckConstraint(
                condition=models.Q(enabled=False) | models.Q(disconnect_cause=""),
                name="epiasconnection_enabled_disconnect_cause_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasconnection",
            constraint=models.CheckConstraint(
                condition=models.Q(eic__regex=EIC_PATTERN),
                name="epiasconnection_eic_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasconnection",
            constraint=models.UniqueConstraint(
                condition=models.Q(enabled=True) | models.Q(reconnect_required=True),
                fields=("eic",),
                name="epiasconnection_held_code_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.UniqueConstraint(
                condition=models.Q(retired_at__isnull=True),
                fields=("plant",),
                name="plantcodeproposal_open_plant_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    outcome__in=["pending", "matched", "not_found", "ambiguous", "failed"]
                ),
                name="plantcodeproposal_outcome_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(origin__in=ACTING_ROLE_VALUES),
                name="plantcodeproposal_origin_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(accepted_origin__in=ACTING_ROLE_VALUES),
                name="plantcodeproposal_accepted_origin_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(resolution__in=PROPOSAL_RESOLUTION_VALUES),
                name="plantcodeproposal_resolution_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(last_call__in=MARKET_CALL_VALUES),
                name="plantcodeproposal_last_call_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(manual_last_call__in=MARKET_CALL_VALUES),
                name="plantcodeproposal_manual_last_call_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(eic__regex=EIC_PATTERN),
                name="plantcodeproposal_eic_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(lease_expires_at__isnull=True, lease_token__isnull=True)
                | models.Q(lease_expires_at__isnull=False, lease_token__isnull=False),
                name="plantcodeproposal_lease_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(last_call="", last_call_status="")
                | (~models.Q(last_call="") & ~models.Q(last_call_status="")),
                name="plantcodeproposal_refusal_pair_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    last_call_status__regex=r"^([1-9][0-9]{2}|timeout|network|too_large|slow_body)?$"
                ),
                name="plantcodeproposal_refusal_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=~models.Q(outcome="matched")
                | models.Q(provider_plant_id__gte=1, provider_plant_id__isnull=False),
                name="plantcodeproposal_matched_plant_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(manual_last_call="", manual_last_call_status="")
                | (~models.Q(manual_last_call="") & ~models.Q(manual_last_call_status="")),
                name="plantcodeproposal_manual_refusal_pair_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(manual_only=False) | models.Q(lease_token__isnull=True),
                name="plantcodeproposal_manual_only_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(retired_at__isnull=True, resolution="")
                | (models.Q(retired_at__isnull=False) & ~models.Q(resolution="")),
                name="plantcodeproposal_retired_resolution_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(proposed_by__isnull=True, proposed_at__isnull=True, origin="")
                | (
                    models.Q(proposed_by__isnull=False, proposed_at__isnull=False)
                    & ~models.Q(origin="")
                ),
                name="plantcodeproposal_proposed_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    accepted_by__isnull=True,
                    accepted_at__isnull=True,
                    accepted_origin="",
                    accepted_version="",
                )
                | (
                    models.Q(accepted_by__isnull=False, accepted_at__isnull=False)
                    & ~models.Q(accepted_origin="")
                    & ~models.Q(accepted_version="")
                ),
                name="plantcodeproposal_accepted_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    resolution="connected",
                    connected_revision__isnull=False,
                    connected_revision__gte=1,
                )
                | (~models.Q(resolution="connected") & models.Q(connected_revision__isnull=True)),
                name="plantcodeproposal_connected_revision_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(operator_verified=False)
                | models.Q(provider_plant_id__isnull=False, manual_error=""),
                name="plantcodeproposal_operator_verified_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="plantcodeproposal",
            index=models.Index(
                condition=models.Q(manual_only=False, outcome="pending", retired_at__isnull=True),
                fields=("available_at", "id"),
                name="plantcodeproposal_due_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="eicverification",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    expected_eic__regex=EIC_PATTERN,
                    provider_plant_id__gte=1,
                )
                & (
                    models.Q(settlement_plant_id__isnull=True)
                    | models.Q(settlement_plant_id__gte=1)
                )
                & (
                    models.Q(action="connect", connection_revision__isnull=True)
                    | models.Q(connection_revision__gte=1, connection_revision__isnull=False)
                ),
                name="eicverification_identity_chk",
            ),
        ),
    ]
