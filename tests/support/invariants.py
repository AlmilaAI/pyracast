import json
from collections.abc import Sequence
from typing import Any

from django.db import connection, models, transaction
from psycopg import sql

from pyracast.accounts.models import CODED_MAIL, OPEN_MAIL, OutboundMailStatus
from pyracast.change_requests.models import ChangeRequestStatus
from pyracast.metering.models import EpiasJobStatus
from pyracast.notifications.models import NotificationDeliveryStatus


def _held_only_while(status: str) -> str:
    return (
        "(lease_token IS NULL) = (lease_expires_at IS NULL)"
        f" AND (lease_token IS NOT NULL) = (status = '{status}')"
    )


SENDING = NotificationDeliveryStatus.SENDING
UNCERTAIN = NotificationDeliveryStatus.UNCERTAIN

# Written independently of the CHECK definitions so that a writer audit can count violations
# on a database that does not enforce them.
LEASE_RULES = {
    "plants_productionimportjob": (
        "(lease_token IS NULL) = (lease_expires_at IS NULL)"
        " AND (lease_token IS NOT NULL) = (status IN ('analysing','writing'))"
    ),
    "metering_directoryrefresh": _held_only_while("running"),
    "metering_epiascollectionjob": _held_only_while(EpiasJobStatus.RUNNING),
    "notifications_notificationdelivery": (
        "(lease_token IS NULL) = (lease_expires_at IS NULL)"
        f" AND (status <> '{SENDING}' OR lease_token IS NOT NULL)"
        f" AND (lease_token IS NULL OR status IN ('{SENDING}', '{UNCERTAIN}'))"
    ),
    "notifications_outboundmail": (
        "(lease_token IS NULL) = (lease_expires_at IS NULL)"
        f" AND (status <> '{OutboundMailStatus.SENDING}' OR lease_token IS NOT NULL)"
        " AND (lease_token IS NULL"
        f" OR status IN ('{OutboundMailStatus.SENDING}', '{OutboundMailStatus.UNCERTAIN}'))"
    ),
}

OBSERVATION_LINEAGE_RULE = (
    "supersedes_id IS NULL OR EXISTS (SELECT 1 FROM plants_productionobservation AS previous"
    " WHERE previous.id = plants_productionobservation.supersedes_id"
    " AND previous.plant_id = plants_productionobservation.plant_id"
    " AND previous.starts_at = plants_productionobservation.starts_at"
    " AND previous.ends_at = plants_productionobservation.ends_at)"
)
OBSERVATION_CODE_RUN_LINEAGE_RULE = (
    "supersedes_id IS NULL OR EXISTS (SELECT 1 FROM plants_productionobservation AS previous"
    " WHERE previous.id = plants_productionobservation.supersedes_id"
    " AND previous.code_run = plants_productionobservation.code_run)"
)
ADMINISTRATOR_CHANGE_RULE = (
    "previous_administrator_id IS NULL OR previous_administrator_id <> administrator_id"
)
INVITATION_STATE_RULE = (
    "(revoked_at IS NULL AND revoked_reason = '')"
    " OR (revoked_at IS NOT NULL AND accepted_at IS NULL)"
)
INVITATION_ACCEPTOR_RULE = "accepted_by_id IS NULL OR accepted_at IS NOT NULL"
OPEN_INVITATION_RULE = """
accepted_at IS NOT NULL OR revoked_at IS NOT NULL OR NOT EXISTS (
    SELECT 1 FROM accounts_workspaceinvitation AS other
    WHERE other.id <> accounts_workspaceinvitation.id
      AND other.tenant_id = accounts_workspaceinvitation.tenant_id
      AND other.accepted_at IS NULL AND other.revoked_at IS NULL
      AND (other.email = accounts_workspaceinvitation.email
           OR (other.role = 'admin' AND accounts_workspaceinvitation.role = 'admin')))
"""
REJECTION_REASON_RULE = f"status <> '{ChangeRequestStatus.REJECTED}' OR length(decision_reason) > 0"
INCIDENT_INTERVAL_RULE = "starts_at IS NULL OR ends_at IS NULL OR starts_at < ends_at"
# The JSON rules unpack the values with set-returning functions, apart from the jsonpath
# expressions of the CHECK constraints; CASE keeps a value of another type from raising.
RECIPIENTS_RULE = """CASE WHEN jsonb_typeof(recipients) = 'array' THEN NOT EXISTS (
    SELECT 1 FROM jsonb_array_elements(recipients) AS item WHERE jsonb_typeof(item) <> 'string')
    ELSE false END"""
REVOKED_RECIPIENTS_RULE = """CASE WHEN jsonb_typeof(revoked_recipients) = 'array'
    THEN NOT EXISTS (SELECT 1 FROM jsonb_array_elements(revoked_recipients) AS item
                     WHERE jsonb_typeof(item) <> 'string')
    ELSE false END"""
MEMBERSHIPS_RULE = """CASE WHEN jsonb_typeof(recipient_memberships) = 'object' THEN NOT EXISTS (
    SELECT 1 FROM jsonb_each(recipient_memberships) AS entry WHERE CASE
        WHEN jsonb_typeof(entry.value) = 'array' THEN EXISTS (
            SELECT 1 FROM jsonb_array_elements(entry.value) AS member WHERE CASE
                WHEN jsonb_typeof(member) = 'number'
                THEN member::numeric < 1 OR member::numeric <> trunc(member::numeric)
                ELSE true END)
        ELSE true END)
    ELSE false END"""
AUDIT_DETAILS_RULE = "left(details::text, 1) = '{'"
SEALED_CODE_RULE = (
    "sealed_code = '' OR (kind IN ("
    + ", ".join(f"'{kind}'" for kind in CODED_MAIL)
    + ") AND status IN ("
    + ", ".join(f"'{status}'" for status in OPEN_MAIL)
    + "))"
)
PLANT_NOTICE_RULE = """CASE WHEN kind IN
    ('plant_approved','plant_rejected','plant_suspended','plant_purge_warning')
    THEN context = '{}'::jsonb AND CASE WHEN recipient = '' THEN
        status NOT IN ('pending','retry','sending') AND finished_at IS NOT NULL
        AND num_nonnulls(recipient_user_id, tenant_id, audit_event_id, plant_id) = 0
    ELSE num_nonnulls(recipient_user_id, tenant_id, audit_event_id) = 3 END
    ELSE recipient <> ''
        AND num_nonnulls(recipient_user_id, tenant_id, audit_event_id, plant_id) = 0
    END"""
MAIL_INVITATION_RULE = "(kind = 'workspace_invitation') = (invitation_id IS NOT NULL)"
MAIL_CONTEXT_RULE = """CASE WHEN jsonb_typeof(context) = 'object' THEN NOT EXISTS (
    SELECT 1 FROM jsonb_each(context) AS entry
    WHERE jsonb_typeof(entry.value) <> 'string' OR entry.key NOT IN (
        'from_email', 'to_email', 'deleted_email', 'provider', 'timestamp', 'ip', 'user_agent',
        'subject_id'))
    ELSE false END"""
METER_PERIOD_RULE = """meter_period_start BETWEEN 1 AND revision AND (
    meter_period_start = revision OR EXISTS (
        SELECT 1 FROM metering_epiasconnectionrevision AS previous
        WHERE previous.connection_id = metering_epiasconnectionrevision.connection_id
          AND previous.revision = metering_epiasconnectionrevision.revision - 1
          AND previous.eic = metering_epiasconnectionrevision.eic
          AND previous.provider_plant_id = metering_epiasconnectionrevision.provider_plant_id
          AND previous.meter_period_start = metering_epiasconnectionrevision.meter_period_start))"""
CODE_RUN_RULE = """code_run_start BETWEEN 1 AND revision AND (
    code_run_start = revision OR EXISTS (
        SELECT 1 FROM metering_epiasconnectionrevision AS previous
        WHERE previous.connection_id = metering_epiasconnectionrevision.connection_id
          AND previous.revision = metering_epiasconnectionrevision.revision - 1
          AND previous.eic = metering_epiasconnectionrevision.eic
          AND previous.code_run_start = metering_epiasconnectionrevision.code_run_start))"""
# Every row invariant the database enforces on the constrained tables; archive immutability is
# a before/after property and is audited by `rewritten_archive_rows`.
STORED_RULES: tuple[tuple[str, str], ...] = (
    *LEASE_RULES.items(),
    ("accounts_workspaceadminchange", ADMINISTRATOR_CHANGE_RULE),
    ("accounts_workspaceinvitation", INVITATION_STATE_RULE),
    ("accounts_workspaceinvitation", OPEN_INVITATION_RULE),
    ("accounts_workspaceinvitation", INVITATION_ACCEPTOR_RULE),
    ("change_requests_changerequest", REJECTION_REASON_RULE),
    ("change_requests_incidentchange", INCIDENT_INTERVAL_RULE),
    ("notifications_outboundmail", SEALED_CODE_RULE),
    ("notifications_outboundmail", MAIL_INVITATION_RULE),
    ("notifications_outboundmail", MAIL_CONTEXT_RULE),
    ("notifications_outboundmail", PLANT_NOTICE_RULE),
    ("regions_auditevent", AUDIT_DETAILS_RULE),
    ("metering_epiasconnectionrevision", METER_PERIOD_RULE),
    ("metering_epiasconnectionrevision", CODE_RUN_RULE),
    ("plants_productionobservation", OBSERVATION_LINEAGE_RULE),
    ("plants_productionobservation", OBSERVATION_CODE_RUN_LINEAGE_RULE),
)
OBSERVATIONS = "plants_productionobservation"
ARCHIVES = (
    "metering_epiassnapshot",
    OBSERVATIONS,
)


def violations(table: str, rule: str) -> int:
    query = sql.SQL("SELECT count(*) FROM {} WHERE NOT ({})").format(
        sql.Identifier(table), sql.SQL(rule)
    )
    with connection.cursor() as cursor:
        cursor.execute(query)
        (count,) = cursor.fetchone()
    return int(count)


def stored_again[Row: models.Model](row: Row, **changes: Any) -> Row:
    """Archive rows refuse updates, so a test stores another shape of one by deleting it and
    inserting it again under the same key in one transaction; the keys of its dependents are
    deferred, so they still hold at commit."""
    for name, value in changes.items():
        setattr(row, name, value)
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(
            sql.SQL("DELETE FROM {} WHERE id = %s").format(sql.Identifier(row._meta.db_table)),
            [row.pk],
        )
        row.save(force_insert=True)
    return row


def lease_violations() -> dict[str, int]:
    return {table: violations(table, rule) for table, rule in LEASE_RULES.items()}


def stored_violations(rules: Sequence[tuple[str, str]] = STORED_RULES) -> dict[str, int]:
    query = sql.SQL(" UNION ALL ").join(
        sql.SQL("SELECT {}, count(*) FROM {} WHERE NOT ({})").format(
            sql.Literal(f"{table}: {rule}"), sql.Identifier(table), sql.SQL(rule)
        )
        for table, rule in rules
    )
    with connection.cursor() as cursor:
        cursor.execute(query)
        return {label: count for label, count in cursor.fetchall() if count}


def archived_rows() -> dict[str, dict[int, dict[str, Any]]]:
    rows: dict[str, dict[int, dict[str, Any]]] = {}
    with connection.cursor() as cursor:
        for table in ARCHIVES:
            cursor.execute(
                sql.SQL("SELECT id, to_jsonb(stored) FROM {} AS stored").format(
                    sql.Identifier(table)
                )
            )
            rows[table] = {key: json.loads(row) for key, row in cursor.fetchall()}
    return rows


def superseded_revisions(
    before: dict[str, dict[int, dict[str, Any]]], after: dict[str, dict[int, dict[str, Any]]]
) -> set[int]:
    return {
        key
        for key, row in before[OBSERVATIONS].items()
        if row["is_current"] and not after[OBSERVATIONS].get(key, row)["is_current"]
    }


def rewritten_archive_rows(
    before: dict[str, dict[int, dict[str, Any]]], after: dict[str, dict[int, dict[str, Any]]]
) -> dict[str, list[int]]:
    """Archive rows stored before a writer ran that it changed or removed; a production
    revision may only leave the current set."""
    superseded = superseded_revisions(before, after)
    changed: dict[str, list[int]] = {}
    for table, rows in before.items():
        for key, row in rows.items():
            stored = after[table].get(key)
            if stored is not None and table == OBSERVATIONS and key in superseded:
                stored = {**stored, "is_current": True}
            if stored != row:
                changed.setdefault(table, []).append(key)
    return changed
