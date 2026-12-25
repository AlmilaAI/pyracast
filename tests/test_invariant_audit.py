import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import pytest
from _pytest.mark import ParameterSet
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connection, models, transaction
from django.db.models import F

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import OutboundMail, WorkspaceAdminChange, WorkspaceInvitation
from pyracast.change_requests.models import ChangeRequest, IncidentChange
from pyracast.change_requests.operations import reject_request
from pyracast.metering.models import (
    DirectoryRefresh,
    EpiasCollectionJob,
    EpiasConnection,
    EpiasConnectionRevision,
)
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.plants.models import (
    Plant,
    PlantConfiguration,
    ProductionImportJob,
    ProductionObservation,
)
from pyracast.plants.production_import_jobs import upload
from pyracast.regions.models import AuditEvent
from tests.support.change_request_boundaries import (
    incident_request,
    make_request_case,
    production_request,
)
from tests.support.domain import NOW, System, make_system
from tests.support.invariants import (
    ADMINISTRATOR_CHANGE_RULE,
    AUDIT_DETAILS_RULE,
    CODE_RUN_RULE,
    INCIDENT_INTERVAL_RULE,
    INVITATION_ACCEPTOR_RULE,
    INVITATION_STATE_RULE,
    LEASE_RULES,
    MAIL_CONTEXT_RULE,
    MAIL_INVITATION_RULE,
    METER_PERIOD_RULE,
    OBSERVATION_CODE_RUN_LINEAGE_RULE,
    OBSERVATION_LINEAGE_RULE,
    OPEN_INVITATION_RULE,
    PLANT_NOTICE_RULE,
    REJECTION_REASON_RULE,
    SEALED_CODE_RULE,
    STORED_RULES,
    stored_violations,
)
from tests.support.metering import PROVIDER_PLANT, FixtureClient, connected
from tests.support.plant_operations import make_plant
from tests.support.trash_operations import sibling_plant

pytestmark = pytest.mark.django_db

type Rule = tuple[str, str]
type Rows = models.QuerySet[Any]
type Write = Callable[[], object]
type Stage = Callable[[pytest.MonkeyPatch], Write]

TOKEN = uuid.uuid4()
UNAVAILABLE = {
    "format": "plain",
    "kind": "unavailable",
    "subject": "Pyracast forecast unavailable",
    "body": "Tomorrow's saved forecast could not be prepared.",
    "prepared_at": NOW.isoformat(),
}


@pytest.fixture(autouse=True)
def providers_answer_inside_the_case_transaction(monkeypatch: pytest.MonkeyPatch) -> None:
    # The provider doubles refuse a caller inside a transaction; these cases stage rows in one.
    monkeypatch.setattr(FixtureClient, "list_plants", lambda self: (PROVIDER_PLANT,))


@dataclass(frozen=True)
class Guard:
    lift: str
    refusal: str


def check(table: str, name: str) -> Guard:
    return Guard(f"ALTER TABLE {table} DROP CONSTRAINT {name}", name)


def unique_index(name: str) -> Guard:
    return Guard(f"DROP INDEX {name}", name)


def row_trigger(table: str, name: str, message: str) -> Guard:
    return Guard(f"ALTER TABLE {table} DISABLE TRIGGER {name}", message)


@dataclass(frozen=True)
class Breach:
    rule: Rule
    stage: Stage
    guard: Guard
    rows: int = 1
    extra_rules: tuple[Rule, ...] = ()


def breach(
    name: str,
    rule: Rule,
    stage: Stage,
    guard: Guard,
    rows: int = 1,
    *,
    extra_rules: tuple[Rule, ...] = (),
) -> ParameterSet:
    return pytest.param(Breach(rule, stage, guard, rows, extra_rules), id=f"{rule[0]}-{name}")


def changing(stored: Callable[[pytest.MonkeyPatch], Rows], **values: object) -> Stage:
    def stage(monkeypatch: pytest.MonkeyPatch) -> Write:
        rows = stored(monkeypatch)
        return lambda: rows.update(**values)

    return stage


def epias_job(monkeypatch: pytest.MonkeyPatch) -> Rows:
    connected(monkeypatch)
    return EpiasCollectionJob.objects.filter(pk=EpiasCollectionJob.objects.earliest("pk").pk)


def directory_refresh(monkeypatch: pytest.MonkeyPatch) -> Rows:
    refresh = DirectoryRefresh.objects.create(scope="realtime", requested_at=NOW, available_at=NOW)
    return DirectoryRefresh.objects.filter(pk=refresh.pk)


def production_import_job(monkeypatch: pytest.MonkeyPatch) -> Rows:
    system, plant = make_plant(monkeypatch)
    job, _ = upload(
        Member(system.member),
        system.tenant.pk,
        plant.region_id,
        plant.pk,
        SimpleUploadedFile("meter.csv", b"time,kW\n2026-05-01 12:00,850\n"),
    )
    return ProductionImportJob.objects.filter(pk=job.pk)


def meter_period_continued_over(**identity: object) -> Stage:
    def stage(monkeypatch: pytest.MonkeyPatch) -> Write:
        _, _, linked = connected(monkeypatch)
        first = EpiasConnectionRevision.objects.get(connection=linked)
        values = {
            "connection": linked,
            "revision": first.revision + 1,
            "provider_plant_id": first.provider_plant_id,
            "eic": first.eic,
            "connected_at": first.connected_at,
            "meter_period_start": first.meter_period_start,
            "code_run_start": first.code_run_start,
        }
        EpiasConnection.objects.filter(pk=linked.pk).update(
            revision=identity.get("revision", first.revision + 1)
        )
        return lambda: EpiasConnectionRevision.objects.create(**(values | identity))

    return stage


def delivery(monkeypatch: pytest.MonkeyPatch) -> Rows:
    system = make_system()
    row = NotificationDelivery.objects.create(
        schedule=ReminderSchedule.objects.create(region=system.region, effective_from=NOW),
        scheduled_for=NOW,
        available_at=NOW,
        region_revision=system.region.revision,
        preparation_deadline=NOW,
        status="failed",
        last_error="mail_rejected",
        prepared_message=UNAVAILABLE,
    )
    return NotificationDelivery.objects.filter(pk=row.pk)


def invitation(system: System, email: str, **values: object) -> WorkspaceInvitation:
    return WorkspaceInvitation.objects.create(
        tenant=system.tenant,
        created_by=system.member,
        email=email,
        token_hash=uuid.uuid4().hex,
        expires_at=NOW + timedelta(days=7),
        **values,
    )


def open_invitation(monkeypatch: pytest.MonkeyPatch) -> Rows:
    return WorkspaceInvitation.objects.filter(pk=invitation(make_system(), "a@example.com").pk)


def accepted_invitation(monkeypatch: pytest.MonkeyPatch) -> Rows:
    accepted = invitation(make_system(), "a@example.com", accepted_at=NOW)
    return WorkspaceInvitation.objects.filter(pk=accepted.pk)


def acceptor_without_acceptance(monkeypatch: pytest.MonkeyPatch) -> Write:
    system = make_system()
    rows = WorkspaceInvitation.objects.filter(pk=invitation(system, "a@example.com").pk)
    return lambda: rows.update(accepted_by=system.member)


def second_open_invitation(**values: object) -> Stage:
    def stage(monkeypatch: pytest.MonkeyPatch) -> Write:
        system = make_system()
        invitation(system, "a@example.com", role="admin")
        rows = WorkspaceInvitation.objects.filter(pk=invitation(system, "b@example.com").pk)
        return lambda: rows.update(**values)

    return stage


def invitation_mail(monkeypatch: pytest.MonkeyPatch) -> Rows:
    system = make_system()
    mail = OutboundMail.objects.create(
        kind="workspace_invitation",
        recipient="guest@example.com",
        invitation=invitation(system, "guest@example.com"),
        language="en",
        created_at=NOW,
        available_at=NOW,
        expires_at=NOW + timedelta(days=1),
    )
    return OutboundMail.objects.filter(pk=mail.pk)


def code_mail(monkeypatch: pytest.MonkeyPatch) -> Rows:
    mail = OutboundMail.objects.create(
        kind="account/email/login_code",
        recipient="person@example.com",
        language="en",
        sealed_code="sealed",
        created_at=NOW,
        available_at=NOW,
        expires_at=NOW + timedelta(days=1),
    )
    return OutboundMail.objects.filter(pk=mail.pk)


def administrator_change(monkeypatch: pytest.MonkeyPatch) -> Write:
    system = make_system()
    change = WorkspaceAdminChange.objects.create(
        tenant=system.tenant, actor=system.admin, administrator=system.member
    )
    rows = WorkspaceAdminChange.objects.filter(pk=change.pk)
    return lambda: rows.update(previous_administrator=system.member)


def rejected_request(monkeypatch: pytest.MonkeyPatch) -> Rows:
    case = make_request_case(monkeypatch)
    request = production_request(case)
    reject_request(
        Member(case.system.member), case.system.tenant.pk, request.pk, reason="Wrong meter"
    )
    return ChangeRequest.objects.filter(pk=request.pk)


def incident_change(monkeypatch: pytest.MonkeyPatch) -> Rows:
    return IncidentChange.objects.filter(request=incident_request(make_request_case(monkeypatch)))


def audit_event(monkeypatch: pytest.MonkeyPatch) -> Rows:
    event = AuditEvent.objects.filter(region=make_system().region).earliest("pk")
    return AuditEvent.objects.filter(pk=event.pk)


def observation(
    system: System, plant: Plant, start: datetime, length: timedelta, **values: object
) -> ProductionObservation:
    configuration = PlantConfiguration.objects.get(plant=plant)
    return ProductionObservation.objects.create(
        **{
            "plant": plant,
            "configuration": configuration,
            "measurement_basis": configuration.measurement_basis,
            "starts_at": start,
            "ends_at": start + length,
            "energy_mwh": 1,
            "source": "manual",
            "recorded_by": system.member,
            **values,
        }
    )


def revision_of_another(
    *, start: timedelta, length: timedelta, plant: bool = False, code_run: int = 0
) -> Stage:
    def stage(monkeypatch: pytest.MonkeyPatch) -> Write:
        system, own = make_plant(monkeypatch)
        begins = NOW - timedelta(days=2)
        previous = observation(system, own, begins, timedelta(hours=1))
        ProductionObservation.objects.filter(pk=previous.pk).update(is_current=False)
        target = sibling_plant(system) if plant else own
        return lambda: observation(
            system, target, begins + start, length, supersedes=previous, code_run=code_run
        )

    return stage


OWNERLESS = {"lease_token": None, "lease_expires_at": NOW + timedelta(days=1)}


def lease_breaches(
    table: str,
    rows: Callable[[pytest.MonkeyPatch], Rows],
    held: str,
    closed: str,
    observed: dict[str, dict[str, object]] | None = None,
) -> list[ParameterSet]:
    rule = (table, LEASE_RULES[table])
    guard = check(table, f"{table.split('_', 1)[1]}_lease_chk")
    branches: dict[str, dict[str, object]] = {
        "token-without-expiry": {"status": held, "lease_token": TOKEN},
        "expiry-without-token": {"lease_expires_at": NOW},
        f"{held}-without-lease": {"status": held},
        f"{held}-with-expiry-only": {"status": held, **OWNERLESS},
        "lease-while-closed": {"status": closed, "lease_token": TOKEN, "lease_expires_at": NOW},
        **(observed or {}),
    }
    return [
        breach(name, rule, changing(rows, **values), guard) for name, values in branches.items()
    ]


INVITATIONS = "accounts_workspaceinvitation"
MAIL = "notifications_outboundmail"
OBSERVATIONS = "plants_productionobservation"
LINEAGE = row_trigger(
    OBSERVATIONS,
    "productionobservation_revision_guard",
    "A production revision supersedes the same plant and interval",
)
CODE_RUN_LINEAGE = row_trigger(
    OBSERVATIONS,
    "productionobservation_revision_guard",
    "A production revision supersedes the same code run",
)
REVISIONS = "metering_epiasconnectionrevision"
METER_PERIOD_GUARD = row_trigger(
    REVISIONS,
    "epiasconnectionrevision_meter_period_guard",
    "A meter period continues only the same meter without a break",
)
CODE_RUN_GUARD = row_trigger(
    REVISIONS,
    "epiasconnectionrevision_meter_period_guard",
    "A new code run starts at its revision",
)
BREACHES = [
    *lease_breaches(
        "metering_epiascollectionjob",
        epias_job,
        "running",
        "pending",
        {"failed-with-lease": {"status": "failed", "lease_token": TOKEN, "lease_expires_at": NOW}},
    ),
    *lease_breaches("metering_directoryrefresh", directory_refresh, "running", "pending"),
    *lease_breaches(
        "plants_productionimportjob",
        production_import_job,
        "analysing",
        "uploaded",
        {
            "writing-without-lease": {"status": "writing"},
            "writing-with-expiry-only": {"status": "writing", **OWNERLESS},
            "queued-with-lease": {
                "status": "queued",
                "lease_token": TOKEN,
                "lease_expires_at": NOW,
            },
        },
    ),
    *lease_breaches(
        "notifications_notificationdelivery",
        delivery,
        "sending",
        "failed",
        {"uncertain-with-token": {"status": "uncertain", "lease_token": TOKEN}},
    ),
    *lease_breaches(MAIL, invitation_mail, "sending", "pending"),
    breach(
        "previous-administrator-is-the-new-one",
        ("accounts_workspaceadminchange", ADMINISTRATOR_CHANGE_RULE),
        administrator_change,
        check("accounts_workspaceadminchange", "workspaceadminchange_administrator_chk"),
    ),
    breach(
        "reason-without-revocation",
        (INVITATIONS, INVITATION_STATE_RULE),
        changing(open_invitation, revoked_reason="cancelled"),
        check(INVITATIONS, "workspaceinvitation_revoked_at_chk"),
    ),
    breach(
        "revoked-after-acceptance",
        (INVITATIONS, INVITATION_STATE_RULE),
        changing(accepted_invitation, revoked_at=NOW, revoked_reason="cancelled"),
        check(INVITATIONS, "workspaceinvitation_revoked_at_chk"),
    ),
    breach(
        "second-open-for-one-address",
        (INVITATIONS, OPEN_INVITATION_RULE),
        second_open_invitation(email="a@example.com"),
        unique_index("workspaceinvitation_tenant_email_uniq"),
        rows=2,
    ),
    breach(
        "second-open-for-the-administrator",
        (INVITATIONS, OPEN_INVITATION_RULE),
        second_open_invitation(role="admin"),
        unique_index("workspaceinvitation_tenant_administrator_uniq"),
        rows=2,
    ),
    breach(
        "acceptor-without-acceptance",
        (INVITATIONS, INVITATION_ACCEPTOR_RULE),
        acceptor_without_acceptance,
        check(INVITATIONS, "workspaceinvitation_accepted_by_chk"),
    ),
    breach(
        "rejected-without-reason",
        ("change_requests_changerequest", REJECTION_REASON_RULE),
        changing(rejected_request, decision_reason=""),
        check("change_requests_changerequest", "changerequest_decision_reason_chk"),
    ),
    *(
        breach(
            name,
            ("change_requests_incidentchange", INCIDENT_INTERVAL_RULE),
            changing(incident_change, ends_at=F("starts_at") + shift),
            check("change_requests_incidentchange", "incidentchange_ends_at_chk"),
        )
        for name, shift in (
            ("ends-at-start", timedelta()),
            ("ends-before-start", -timedelta(hours=1)),
        )
    ),
    breach(
        "code-of-a-mail-without-one",
        (MAIL, SEALED_CODE_RULE),
        changing(invitation_mail, sealed_code="sealed"),
        check(MAIL, "outboundmail_sealed_code_chk"),
    ),
    breach(
        "code-after-sending",
        (MAIL, SEALED_CODE_RULE),
        changing(code_mail, status="sent"),
        check(MAIL, "outboundmail_sealed_code_chk"),
    ),
    breach(
        "invitation-mail-without-invitation",
        (MAIL, MAIL_INVITATION_RULE),
        changing(invitation_mail, invitation=None),
        check(MAIL, "outboundmail_invitation_chk"),
    ),
    breach(
        "invitation-on-another-mail",
        (MAIL, MAIL_INVITATION_RULE),
        changing(invitation_mail, kind="account/email/password_changed"),
        check(MAIL, "outboundmail_invitation_chk"),
    ),
    breach(
        "plant-notice-without-authority",
        (MAIL, PLANT_NOTICE_RULE),
        changing(invitation_mail, kind="plant_approved", invitation=None),
        check(MAIL, "outboundmail_plant_notice_chk"),
    ),
    *(
        breach(
            name,
            (MAIL, MAIL_CONTEXT_RULE),
            changing(invitation_mail, context=context),
            check(MAIL, "outboundmail_context_chk"),
        )
        for name, context in (
            ("context-not-an-object", []),
            ("context-value-not-text", {"to_email": 1}),
            ("context-key-not-allowed", {"subject": "Welcome"}),
        )
    ),
    *(
        breach(
            name,
            ("regions_auditevent", AUDIT_DETAILS_RULE),
            changing(audit_event, details=details),
            check("regions_auditevent", "auditevent_details_chk"),
        )
        for name, details in (("details-a-list", []), ("details-text", "changed"))
    ),
    *(
        breach(
            name,
            (REVISIONS, METER_PERIOD_RULE),
            meter_period_continued_over(**identity),
            METER_PERIOD_GUARD,
            extra_rules=extra,
        )
        for name, identity, extra in (
            ("period-across-another-realtime-id", {"provider_plant_id": 8}, ()),
            (
                "period-across-another-plant-code",
                {"eic": "40X0000000000009"},
                ((REVISIONS, CODE_RUN_RULE),),
            ),
            ("period-across-a-revision-gap", {"revision": 3}, ((REVISIONS, CODE_RUN_RULE),)),
        )
    ),
    *(
        breach(
            name,
            (REVISIONS, CODE_RUN_RULE),
            meter_period_continued_over(**identity),
            CODE_RUN_GUARD,
        )
        for name, identity in (
            (
                "code-run-across-another-plant-code",
                {"eic": "40X0000000000009", "meter_period_start": 2},
            ),
            ("code-run-across-a-revision-gap", {"revision": 3, "meter_period_start": 3}),
        )
    ),
    breach(
        "revision-of-another-start",
        (OBSERVATIONS, OBSERVATION_LINEAGE_RULE),
        revision_of_another(start=timedelta(minutes=30), length=timedelta(minutes=30)),
        LINEAGE,
    ),
    breach(
        "revision-of-the-next-interval",
        (OBSERVATIONS, OBSERVATION_LINEAGE_RULE),
        revision_of_another(start=timedelta(hours=1), length=timedelta(hours=1)),
        LINEAGE,
    ),
    breach(
        "revision-of-another-length",
        (OBSERVATIONS, OBSERVATION_LINEAGE_RULE),
        revision_of_another(start=timedelta(), length=timedelta(minutes=30)),
        LINEAGE,
    ),
    breach(
        "revision-of-another-plant",
        (OBSERVATIONS, OBSERVATION_LINEAGE_RULE),
        revision_of_another(start=timedelta(), length=timedelta(hours=1), plant=True),
        LINEAGE,
    ),
    breach(
        "revision-of-another-code-run",
        (OBSERVATIONS, OBSERVATION_CODE_RUN_LINEAGE_RULE),
        revision_of_another(start=timedelta(), length=timedelta(hours=1), code_run=1),
        CODE_RUN_LINEAGE,
    ),
]


@contextmanager
def lifted(guard: Guard) -> Iterator[None]:
    with transaction.atomic():
        with connection.cursor() as cursor:
            # Deferred key checks the staged rows queued would block the DDL.
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
            cursor.execute(guard.lift)
            cursor.execute("SET CONSTRAINTS epiasconnectionrevision_opening_evidence_chk DEFERRED")
        yield
        transaction.set_rollback(True)


@pytest.mark.parametrize("case", BREACHES)
def test_the_database_refuses_a_breach(case: Breach, monkeypatch: pytest.MonkeyPatch) -> None:
    write = case.stage(monkeypatch)
    assert stored_violations() == {}

    with pytest.raises(IntegrityError, match=case.guard.refusal), transaction.atomic():
        write()


@pytest.mark.parametrize("case", BREACHES)
def test_the_audit_reports_a_breach_once_the_guard_is_lifted(
    case: Breach, monkeypatch: pytest.MonkeyPatch
) -> None:
    write = case.stage(monkeypatch)
    assert stored_violations() == {}

    with lifted(case.guard):
        write()
        reported = stored_violations()

    assert reported == {
        f"{table}: {rule}": case.rows for table, rule in (case.rule, *case.extra_rules)
    }


def test_every_stored_rule_has_a_breach() -> None:
    covered = {param.values[0].rule for param in BREACHES if isinstance(param.values[0], Breach)}

    assert len(set(STORED_RULES)) == len(STORED_RULES)
    assert covered == set(STORED_RULES)
# Run once beside this change.
