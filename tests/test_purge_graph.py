import ast
import inspect
import json
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO
from typing import Any, cast

import pytest
from allauth.account.models import EmailAddress
from django.apps import apps
from django.conf import LazySettings
from django.contrib.admin.models import DELETION, LogEntry
from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.db import connection, models, transaction
from django.db.models import QuerySet
from django.test import Client
from django.utils import timezone
from dramatiq import Message
from dramatiq.brokers.stub import StubBroker
from openpyxl import load_workbook

from pyracast import trash
from pyracast.accounts.authorization import Member
from pyracast.accounts.event_mail import enqueue_review_mail
from pyracast.accounts.models import OutboundMail
from pyracast.deletion_record import deletion_records
from pyracast.epias import EpiasClient, EpiasPlant
from pyracast.hosted_weather.contracts import contract_sha256
from pyracast.hosted_weather.models import (
    HostedRun,
    HostedRunAvailability,
    HostedRunEvidence,
    HostedRunRecheck,
    MorningOpportunity,
    WeatherAcquisitionConflict,
    WeatherArchiveFloor,
    WeatherDiscoveryCursor,
    WeatherExtensionDay,
    WeatherExtensionSpan,
    WeatherFeed,
    WeatherGridChange,
    WeatherGridDisposition,
    WeatherIncident,
    WeatherPeriod,
    WeatherPointRepairAllowance,
    WeatherPointSpend,
    WeatherPurchaseAttempt,
    WeatherReceipt,
    WeatherService,
    WeatherTerms,
    WeatherUsage,
)
from pyracast.incidents.operations import create_incident
from pyracast.local_time import local_day_bounds
from pyracast.metering.directory_models import (
    DirectoryContent,
    DirectoryEdition,
    DirectoryEntry,
    DirectoryHead,
    DirectoryNameNotice,
    DirectoryRefresh,
    DirectoryScope,
)
from pyracast.metering.models import (
    EpiasConnection,
    MeterCollection,
    MeterEdition,
    MeterIncident,
    MeterPeriod,
    MeterPublication,
    MeterReceipt,
    MeterRequest,
    MeterRequirement,
    MeterSend,
    MeterTransmission,
    MeterWithdrawal,
    OfficialAttempt,
    OfficialEdition,
    OfficialIncident,
    OfficialReceipt,
    OfficialRequest,
    OfficialResource,
    OfficialScheduleHour,
    OfficialScheduleMapping,
    OfficialScheduleSnapshot,
    OfficialScheduleUnit,
    PlantCodeProposal,
)
from pyracast.metering.official_schedules import collect_official_schedule
from pyracast.method_forecasts.models import (
    KeptPast,
    MethodCheck,
    MethodSlotJob,
    RetrospectiveRequest,
    SettledTermsMonth,
)
from pyracast.method_forecasts.operator import reconcile_method_facts
from pyracast.method_forecasts.weather_extension_discovery import admit_extension_spans
from pyracast.method_forecasts.weather_feeds import point_fields
from pyracast.notifications.models import NotificationDelivery, RecipientRole
from pyracast.notifications.scheduler import enqueue_due
from pyracast.openmeteo.series import Model, Point
from pyracast.orchestration.dispatcher import dispatch_epias
from pyracast.orchestration.kinds import REMINDER, register_actors
from pyracast.outreach.models import Comparison
from pyracast.plants.models import (
    MethodIssue,
    Plant,
    PlantMethodFacts,
    PlantProductionPlan,
    PlantProductionPlanHour,
    PlantSensorReading,
    ProductionImport,
    ProductionObservation,
)
from pyracast.plants.production_changes import ObservationInput
from pyracast.regions.models import AuditEvent, Region
from pyracast.trash import RETENTION, trash_region
from tests.support.delivery_health import health_count
from tests.support.domain import NOW, System
from tests.support.market_directory import publish
from tests.support.meter_periods import CODE, OTHER_CODE
from tests.support.metering import FixtureClient
from tests.support.method_email import stable_workbook as stable_workbook
from tests.support.method_issues import VERSION, capacity_of, enroll, pending_slot
from tests.support.notification_groups import group, member
from tests.support.notifications import SLOT, chosen
from tests.support.official_schedule_jobs import TODAY, JobProvider, manual_mapping
from tests.support.plant_operations import make_plant
from tests.support.production_files import import_file
from tests.support.provisional_measurements import DAY, acquisition
from tests.support.trash_operations import DETACHED, PURGED, revised_observation
from tests.support.weather_acquisitions import platform_observations
from tests.support.weather_loads import WeatherKey, midnight, seed_held
from tests.support.workspace_isolation import (
    database_fingerprint,
    record_plan_receipt,
    rows_as_json,
)
from tests.support.workspace_screens import client_for

ROOTS = frozenset(
    {
        "links.HourUse",  # Decisions keep IDs only and leave with their plant.
        "links.SourceAccount",  # Grants point to accounts, which leave after the last grant.
        "regions.Region",
        "plants.Plant",
        "plants.PlantConfiguration",
    }
)
# How the purge keeps every committed prefix consistent for each reference among purged rows.
ORDERED = "the referencing rows are deleted before the referenced table"
CLEARED = "the reference is cleared before the referenced table is deleted"
LEAVES_FIRST = "only rows no other row references are deleted, chunk by chunk"
FOREIGN_KEYS = {
    ("change_requests.ChangeRequest", "configuration"): ORDERED,
    ("change_requests.ChangeRequest", "plant"): ORDERED,
    ("change_requests.IncidentChange", "applied_revision"): ORDERED,
    ("change_requests.IncidentChange", "incident"): ORDERED,
    ("change_requests.IncidentChange", "request"): ORDERED,
    ("change_requests.ProductionChangeItem", "applied_observation"): ORDERED,
    ("change_requests.ProductionChangeItem", "expected_head"): ORDERED,
    ("change_requests.ProductionChangeItem", "request"): ORDERED,
    ("incidents.IncidentRevision", "incident"): ORDERED,
    ("incidents.IncidentAcknowledgement", "revision"): ORDERED,
    ("incidents.OpenLossAnswer", "revision"): ORDERED,
    ("incidents.PartialLossContradiction", "plant"): ORDERED,
    ("incidents.PartialLossContradiction", "incident"): ORDERED,
    ("incidents.PartialLossContradiction", "revision"): ORDERED,
    ("incidents.OutageCandidate", "incident"): ORDERED,
    ("incidents.OutageCandidate", "plant"): ORDERED,
    ("incidents.StopDecision", "candidate"): ORDERED,
    ("incidents.StopDecision", "plant"): ORDERED,
    ("incidents.OutageCandidateEvidence", "candidate"): ORDERED,
    ("incidents.PlantIncident", "declared_configuration"): ORDERED,
    ("incidents.PlantIncident", "plant"): ORDERED,
    ("incidents.PriceStopSetting", "plant"): ORDERED,
    ("metering.EpiasCollectionJob", "configuration"): ORDERED,
    ("metering.EpiasCollectionJob", "connection"): ORDERED,
    ("metering.EpiasCollectionJob", "plant"): ORDERED,
    ("metering.EpiasCollectionJob", "subscription"): ORDERED,
    ("metering.MeterSubscription", "plant"): ORDERED,
    ("metering.MeterSubscription", "connection"): ORDERED,
    ("metering.PlantCodeProposal", "plant"): ORDERED,
    ("metering.PlantCodeProposal", "restored_from"): LEAVES_FIRST,
    ("metering.EicVerification", "lookup"): ORDERED,
    ("metering.EicVerification", "contradiction"): ORDERED,
    ("metering.EpiasMeterEvidence", "connection"): ORDERED,
    ("metering.EpiasMeterEvidence", "connection_revision"): ORDERED,
    ("metering.EpiasMeterEvidence", "resolves"): LEAVES_FIRST,
    ("links.Device", "grant"): ORDERED,
    ("links.Device", "replaces"): LEAVES_FIRST,
    ("links.DeviceDay", "device"): ORDERED,
    ("links.LinkedHour", "grant"): ORDERED,
    ("links.SourceGrant", "account"): ORDERED,
    ("links.SourceGrant", "plant"): ORDERED,
    ("links.SourceInvite", "plant"): ORDERED,
    ("links.SourceReply", "grant"): ORDERED,
    ("metering.EpiasConnection", "plant"): ORDERED,
    ("metering.EpiasConnectionRevision", "connection"): ORDERED,
    ("metering.EpiasSnapshot", "configuration"): ORDERED,
    ("metering.EpiasSnapshot", "connection"): ORDERED,
    ("metering.EpiasSnapshot", "job"): ORDERED,
    ("metering.OfficialInput", "receipt"): ORDERED,
    ("metering.OfficialSubscription", "mapping"): ORDERED,
    ("metering.OfficialScheduleJob", "capacity_refused_configuration"): ORDERED,
    ("metering.OfficialScheduleJob", "capacity_refused_capacity"): ORDERED,
    ("metering.ScheduleKnowledge", "plant"): ORDERED,
    ("metering.ScheduleKnowledge", "configuration"): ORDERED,
    ("metering.ScheduleKnowledge", "enabled_connection_revision"): ORDERED,
    ("metering.ScheduleKnowledge", "basis"): ORDERED,
    ("metering.ScheduleState", "knowledge"): ORDERED,
    ("metering.ScheduleState", "mapping"): ORDERED,
    ("metering.ScheduleState", "verified_revision"): ORDERED,
    ("metering.ScheduleReceipt", "knowledge"): ORDERED,
    ("metering.ScheduleReceipt", "mapping"): ORDERED,
    ("metering.ScheduleReceipt", "snapshot"): ORDERED,
    ("metering.OfficialScheduleBasis", "mapping"): ORDERED,
    ("metering.ScheduleDiscoveryJob", "connection_revision"): ORDERED,
    ("metering.OfficialScheduleHour", "snapshot"): ORDERED,
    ("metering.OfficialScheduleJob", "mapping"): ORDERED,
    ("metering.OfficialScheduleMapping", "connection_revision"): ORDERED,
    ("metering.OfficialScheduleMapping", "plant"): ORDERED,
    ("metering.OfficialScheduleMapping", "verified_revision"): ORDERED,
    ("metering.OfficialScheduleSnapshot", "mapping"): ORDERED,
    ("metering.OfficialScheduleUnit", "mapping"): ORDERED,
    ("method_forecasts.KeptPast", "plant"): ORDERED,
    ("method_forecasts.MethodCheck", "job"): ORDERED,
    ("method_forecasts.MethodSlotJob", "plant"): ORDERED,
    ("method_forecasts.RetrospectiveRequest", "capacity"): ORDERED,
    ("method_forecasts.RetrospectiveRequest", "facts"): ORDERED,
    ("method_forecasts.RetrospectiveRequest", "plant"): ORDERED,
    ("method_forecasts.RetrospectiveUnit", "request"): ORDERED,
    ("method_forecasts.SettledTermsMonth", "plant"): ORDERED,
    ("notifications.DeliveryRecipient", "delivery"): ORDERED,
    ("notifications.MailReturn", "delivery"): ORDERED,
    ("notifications.NotificationDelivery", "method_issue"): ORDERED,
    ("notifications.NotificationDelivery", "method_issue_version"): ORDERED,
    ("notifications.NotificationDelivery", "predecessor"): LEAVES_FIRST,
    ("notifications.NotificationDelivery", "schedule"): ORDERED,
    ("notifications.OutboundMail", "plant"): CLEARED,
    ("notifications.OutboundMail", "audit_event"): CLEARED,
    ("outreach.LastMailDay", "plant"): ORDERED,
    ("outreach.Offer", "plant"): CLEARED,
    ("outreach.ProofRequest", "plant"): CLEARED,
    ("notifications.NotificationDelivery", "today_issue"): ORDERED,
    ("notifications.NotificationDelivery", "today_issue_version"): ORDERED,
    ("orchestration.HealthFault", "delivery"): ORDERED,
    ("orchestration.HealthFault", "region"): ORDERED,
    ("notifications.ReminderMemberRole", "schedule"): ORDERED,
    ("notifications.ReminderRecipient", "schedule"): ORDERED,
    ("notifications.ReminderRecipientTie", "recipient"): ORDERED,
    ("notifications.ReminderSchedule", "region"): ORDERED,
    ("outreach.Comparison", "plant"): CLEARED,
    ("plants.ForecastUpdateState", "plant"): ORDERED,
    ("plants.MethodIssue", "configuration"): ORDERED,
    ("plants.MethodIssue", "capacity"): ORDERED,
    ("plants.MethodIssue", "facts"): ORDERED,
    ("plants.MethodIssue", "plant"): ORDERED,
    ("plants.MethodIssueRefusal", "issue"): ORDERED,
    ("plants.MethodIssueRefusal", "plant"): ORDERED,
    ("plants.MethodIssueVersion", "capacity"): ORDERED,
    ("plants.MethodIssueVersion", "issue"): ORDERED,
    ("plants.MethodIssueVersion", "plant"): ORDERED,
    ("plants.Plant", "current_configuration"): CLEARED,
    ("plants.Plant", "region"): ORDERED,
    ("plants.PlantCapacity", "plant"): ORDERED,
    ("plants.PlantCapacityArray", "row"): ORDERED,
    ("plants.PlantCapacityRow", "capacity"): ORDERED,
    ("plants.PlantCapacityStation", "row"): ORDERED,
    ("plants.PlantConfiguration", "plant"): ORDERED,
    ("plants.PlantConfiguration", "region"): ORDERED,
    ("plants.PlantEvent", "plant"): ORDERED,
    ("plants.PlantMethodFacts", "plant"): ORDERED,
    ("plants.PlantMethodFacts", "site_location_change"): ORDERED,
    ("plants.PlantFactsValidity", "plant"): ORDERED,
    ("plants.PlantFactsValidity", "facts"): ORDERED,
    ("plants.WithdrawalIssueImpact", "plant"): ORDERED,
    ("plants.FiledPlanConfirmation", "plant"): ORDERED,
    ("plants.FiledPlanConfirmation", "configuration"): ORDERED,
    ("plants.FiledPlanConfirmation", "method_issue"): ORDERED,
    ("plants.FiledPlanConfirmation", "method_issue_version"): ORDERED,
    ("plants.FiledPlanConfirmation", "supersedes"): LEAVES_FIRST,
    ("plants.FiledPlanConfirmationHour", "confirmation"): ORDERED,
    ("plants.PlantProductionPlan", "plant"): ORDERED,
    ("plants.PlantProductionPlanHour", "plan"): ORDERED,
    ("plants.PlantRegime", "plant"): ORDERED,
    ("plants.PlantRegimeEvidence", "plant"): ORDERED,
    ("plants.PlantRegimeRow", "plant"): ORDERED,
    ("plants.PlantRegimeRow", "regime"): ORDERED,
    ("plants.PlantSensorReading", "plant"): ORDERED,
    ("plants.PlantSensorReading", "production_import"): ORDERED,
    ("plants.PlantSubmission", "base_configuration"): ORDERED,
    ("plants.PlantSubmission", "plant"): ORDERED,
    ("plants.ProductionImportJob", "production_import"): ORDERED,
    ("plants.ProductionImportJob", "configuration"): ORDERED,
    ("plants.ProductionImportJob", "plant"): ORDERED,
    ("plants.ProductionImport", "plant"): ORDERED,
    ("plants.ProductionObservation", "configuration"): ORDERED,
    ("plants.ProductionObservation", "plant"): ORDERED,
    ("plants.ProductionObservation", "production_import"): ORDERED,
    ("plants.ProductionObservation", "supersedes"): LEAVES_FIRST,
    ("regions.AuditEvent", "region"): ORDERED,
    ("regions.RegionLocationChangeRequest", "region"): ORDERED,
}
DELETERS = frozenset({"_delete", "_delete_leaves_first"})


def _references(model: type[models.Model]) -> set[tuple[str, str]]:
    references: set[tuple[str, str]] = set()
    for field in model._meta.concrete_fields:
        if isinstance(field, models.ForeignKey) and field.remote_field.on_delete is not None:
            rule = field.remote_field.on_delete.__name__
            references.add((field.related_model._meta.label, rule))
    return references


def _dependants() -> set[str]:
    reached = set(ROOTS)
    while True:
        found = {
            model._meta.label
            for model in apps.get_models()
            if any(target in reached for target, _ in _references(model))
        } - reached
        if not found:
            return reached
        reached |= found


def _purged_references() -> dict[tuple[str, str], str]:
    """Every foreign key from a purged or detached row to a purged row, with its target."""
    return {
        (model._meta.label, field.name): field.related_model._meta.label
        for model in apps.get_models()
        if model._meta.label in PURGED | DETACHED
        for field in model._meta.concrete_fields
        if isinstance(field, models.ForeignKey) and field.related_model._meta.label in PURGED
    }


def _deleted_by_name() -> set[str]:
    names: set[str] = set()
    module = ast.parse(inspect.getsource(trash))
    callers = [
        node
        for node in module.body
        if isinstance(node, ast.FunctionDef) and node.name not in DELETERS
    ]
    for node in (inner for caller in callers for inner in ast.walk(caller)):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id not in DELETERS:
                continue
            value = node.args[0]
            while isinstance(value, ast.Call | ast.Attribute):
                value = value.func if isinstance(value, ast.Call) else value.value
            if isinstance(value, ast.Name) and value.id == "plant":
                for attribute in ast.walk(node.args[0]):
                    if isinstance(attribute, ast.Attribute) and isinstance(
                        attribute.value, ast.Name
                    ):
                        relation = Plant._meta.get_field(attribute.attr)
                        assert isinstance(relation, models.ManyToOneRel)
                        names.add(relation.related_model.__name__)
            elif isinstance(value, ast.Name):
                names.add(value.id)
    labels = {model.__name__: model._meta.label for model in apps.get_models()}
    return {labels.get(name, name) for name in names}


def test_every_model_that_depends_on_a_purged_row_has_one_purge_rule() -> None:
    assert _dependants() == PURGED | DETACHED
    assert PURGED.isdisjoint(DETACHED)


def test_the_purge_deletes_exactly_the_models_named_for_it() -> None:
    assert _deleted_by_name() == PURGED


def test_every_reference_among_purged_rows_states_its_handling() -> None:
    references = _purged_references()
    assert set(references) == set(FOREIGN_KEYS)
    for (label, field), target in references.items():
        if label == target:
            assert FOREIGN_KEYS[label, field] != ORDERED, (label, field)


def _recording(
    events: list[tuple[str, str, frozenset[str]]], kind: str, original: Callable[..., None]
) -> Callable[..., None]:
    def record(queryset: QuerySet[Any], *args: Any, **values: Any) -> None:
        fields = values if kind == "detach" else args[:1] if kind == "leaves" else ()
        events.append((kind, queryset.model._meta.label, frozenset(fields)))
        original(queryset, *args, **values)

    return record


@pytest.mark.django_db(transaction=True)
def test_every_purge_statement_keeps_the_stated_references_consistent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.incidents.models import OpenLossAnswer, PriceStopSetting
    from pyracast.incidents.operations import set_price_stops
    from tests.support.filed_plans import record_for
    from tests.support.method_email import TODAY, TOMORROW
    from tests.support.method_email import issue as held_issue
    from tests.support.plant_operations import record_answered_partial_loss

    system, plant = make_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch, at=NOW)
    _, answer = record_answered_partial_loss(
        monkeypatch,
        system.member,
        system.tenant.pk,
        system.region.pk,
        plant,
        answered_at=NOW,
        title="Reduced panels",
    )
    previous = NOW - timedelta(days=1)
    retrospective = RetrospectiveRequest.objects.create(
        plant=plant,
        capacity=capacity_of(plant),
        facts=facts,
        actor=system.admin,
        first_day=NOW.date(),
        last_day=NOW.date(),
        times=["09:50"],
        created_at=NOW,
    )
    unit = retrospective.units.create(target_date=NOW.date(), slot_at=previous, available_at=NOW)
    job = pending_slot(plant, NOW)
    KeptPast.objects.create(plant=plant, target_date=NOW.date(), members=b"members", due_at=NOW)
    SettledTermsMonth.objects.create(plant=plant, month=NOW.date().replace(day=1))
    check = MethodCheck.objects.create(
        job=job,
        check_at=NOW,
        started_at=NOW,
        finished_at=NOW,
        runs=[],
        issued=[],
        late_days=[],
        meter_day_complete=False,
    )
    issue = MethodIssue.objects.create(
        plant=plant,
        capacity=capacity_of(plant),
        configuration_id=plant.current_configuration_id,
        facts=facts,
        version=VERSION,
        slot_at=NOW,
        reference_at=NOW,
        issued_at=NOW,
        mode="paid",
        status="too_few_members",
        target_date=NOW.date() + timedelta(days=1),
        cutoff_at=NOW + timedelta(days=1),
    )
    record_for(plant, system.member)
    record_for(plant, system.member, revision=1)
    set_price_stops(
        Member(system.member), system.tenant.pk, system.region.pk, plant.pk, automatic=False
    )
    revised_observation(system, plant, 2)
    holder = member(system, "holder@example.com")
    schedule = group(system, ["holder@example.com", "external@example.com"])
    chosen(schedule, holder, RecipientRole.BCC)
    today = held_issue(facts, TODAY, SLOT - timedelta(days=1), 40)
    tomorrow = held_issue(facts, TOMORROW, SLOT - timedelta(hours=1), 50)
    (delivery_id,) = enqueue_due(SLOT)
    NotificationDelivery.objects.filter(pk=delivery_id).update(
        today_issue=today, method_issue=tomorrow
    )
    comparison = Comparison.objects.create(
        plant=plant,
        plant_name=plant.name,
        first_month=NOW.date(),
        last_month=NOW.date(),
        public=False,
        statement={"blocks": []},
        table=b"hourly output",
        table_name="table.xlsx",
        created_at=NOW,
    )
    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    events: list[tuple[str, str, frozenset[str]]] = []
    for name, kind in (
        ("_delete", "delete"),
        ("_detach", "detach"),
        ("_delete_leaves_first", "leaves"),
    ):
        monkeypatch.setattr(trash, name, _recording(events, kind, getattr(trash, name)))
    original = trash._purge_region

    def statement_by_statement(region: Region, plants: list[Plant], budget: trash._Budget) -> None:
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
        original(region, plants, budget)

    monkeypatch.setattr(trash, "_purge_region", statement_by_statement)
    monkeypatch.setattr(trash, "PURGE_CHUNK_SIZE", 1)

    purged = trash.purge_expired(NOW + RETENTION)
    assert purged == {"regions": 1, "plants": 1}
    assert not MethodIssue.objects.filter(pk=issue.pk).exists()
    assert not OpenLossAnswer.objects.filter(pk=answer.pk).exists()
    assert not MethodIssue.objects.filter(pk__in=(today.pk, tomorrow.pk)).exists()
    assert not NotificationDelivery.objects.filter(pk=delivery_id).exists()
    assert not KeptPast.objects.filter(plant_id=plant.pk).exists()
    assert not SettledTermsMonth.objects.filter(plant_id=plant.pk).exists()
    assert not PriceStopSetting.objects.filter(plant_id=plant.pk).exists()
    assert not MethodCheck.objects.filter(pk=check.pk).exists()
    assert not MethodSlotJob.objects.filter(pk=job.pk).exists()
    assert not type(unit).objects.filter(pk=unit.pk).exists()
    assert not RetrospectiveRequest.objects.filter(pk=retrospective.pk).exists()
    assert not PlantMethodFacts.objects.filter(pk=facts.pk).exists()
    comparison.refresh_from_db()
    assert (comparison.plant_id, bytes(comparison.table)) == (None, b"")

    def positions(label: str, *kinds: str) -> list[int]:
        return [
            index
            for index, (kind, model, _) in enumerate(events)
            if model == label and kind in kinds
        ]

    for (label, field), target in _purged_references().items():
        removed = min(positions(target, "delete"))
        handling = FOREIGN_KEYS[label, field]
        if handling == ORDERED:
            assert max(positions(label, "delete")) < removed, (label, field)
        elif handling == CLEARED:
            cleared = [
                index
                for index, (kind, model, fields) in enumerate(events)
                if kind == "detach" and model == label and field in fields
            ]
            assert cleared, (label, field)
            assert cleared[0] < removed, (label, field)
        else:
            leaves = [event for event in events if event == ("leaves", label, frozenset({field}))]
            assert len(leaves) == len(positions(label, "delete")), (label, field)


@pytest.mark.django_db(transaction=True)
def test_plant_purge_deletes_regime_rows_and_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import date

    from pyracast.plants.models import PlantRegime, PlantRegimeEvidence, PlantRegimeRow

    system, plant = make_plant(monkeypatch)
    regime = PlantRegime.objects.create(
        plant=plant,
        revision=1,
        recorded_at=NOW,
        actor=system.member,
        origin="workspace",
    )
    row = PlantRegimeRow.objects.create(
        regime=regime,
        plant=plant,
        entry=1,
        first_day=date(2026, 1, 1),
        licence_kind="unlicensed",
        seller="incumbent_supplier",
        grid_level="distribution",
        feeds_consumer_at_connection_point=True,
        field_sources={
            "licence_kind": "declared",
            "seller": "declared",
            "grid_level": "assumed",
            "feeds_consumer_at_connection_point": "declared",
        },
    )
    evidence = PlantRegimeEvidence.objects.create(
        plant=plant,
        kind="call_letter_or_connection",
        reference="CM-PURGE-1",
        note="",
        checked_by=system.admin,
        checked_at=NOW,
    )
    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    purged = trash.purge_expired(NOW + RETENTION)
    assert purged == {"regions": 1, "plants": 1}

    assert not PlantRegimeRow.objects.filter(pk=row.pk).exists()
    assert not PlantRegime.objects.filter(pk=regime.pk).exists()
    assert not PlantRegimeEvidence.objects.filter(pk=evidence.pk).exists()


OFFICIAL_OBSERVATIONS = (
    OfficialAttempt,
    OfficialEdition,
    OfficialReceipt,
    OfficialRequest,
    OfficialIncident,
)

DIRECTORIES = (
    DirectoryEntry,
    DirectoryContent,
    DirectoryEdition,
    DirectoryHead,
    DirectoryRefresh,
    DirectoryNameNotice,
)
PUBLIC_KEYS = {
    (DirectoryEntry, "provider_plant_id"),
    (DirectoryEntry, "eic"),
    (DirectoryEntry, "match_eic"),
    (DirectoryNameNotice, "provider_plant_id"),
    (DirectoryNameNotice, "eic"),
}
PUBLIC_REFERENCES = {
    (DirectoryEntry, "content"): DirectoryContent,
    (DirectoryEdition, "content"): DirectoryContent,
    (DirectoryEdition, "previous_edition"): DirectoryEdition,
    (DirectoryNameNotice, "edition"): DirectoryEdition,
    (DirectoryNameNotice, "previous_edition"): DirectoryEdition,
    (DirectoryRefresh, "published_edition"): DirectoryEdition,
    (DirectoryHead, "current_edition"): DirectoryEdition,
}
METER_OBSERVATIONS = (MeterRequest, MeterSend, MeterReceipt, MeterEdition, MeterPublication)

OBSERVATIONS = (
    MeterCollection,
    MeterPeriod,
    MeterRequirement,
    MeterTransmission,
    MeterIncident,
    *DIRECTORIES,
    *METER_OBSERVATIONS,
    HostedRun,
    HostedRunRecheck,
    HostedRunEvidence,
    HostedRunAvailability,
    MorningOpportunity,
    WeatherPurchaseAttempt,
    WeatherAcquisitionConflict,
    WeatherReceipt,
    WeatherIncident,
    WeatherService,
    WeatherTerms,
    WeatherPeriod,
    WeatherUsage,
    WeatherGridChange,
    WeatherGridDisposition,
    WeatherArchiveFloor,
    WeatherDiscoveryCursor,
    WeatherExtensionSpan,
    WeatherExtensionDay,
    WeatherFeed,
    WeatherPointSpend,
    WeatherPointRepairAllowance,
)


def test_platform_observations_have_no_private_owner_or_purge_rule() -> None:
    private = _dependants() | PURGED | DETACHED

    for public_model in (*OFFICIAL_OBSERVATIONS, OfficialResource):
        assert public_model._meta.label not in private
        for field in public_model._meta.concrete_fields:
            if public_model is OfficialResource and field.name in {"stopped_by", "reopened_by"}:
                assert field.related_model is apps.get_model("auth.User")
                assert field.null
            elif field.is_relation:
                assert field.related_model in (*OFFICIAL_OBSERVATIONS, OfficialResource)
            else:
                assert not set(field.name.split("_")) & {
                    "tenant",
                    "workspace",
                    "plant",
                    "region",
                    "proposal",
                    "member",
                    "user",
                    "owner",
                    "email",
                    "recipient",
                    "account",
                    "customer",
                    "actor",
                }
                if field.name.endswith(("_id", "_eic")):
                    allowed = (
                        {"uevcb_eic", "last_uevcb_id", "last_org_id"}
                        if public_model is OfficialResource
                        else {"uevcb_eic", "organization_id", "uevcb_id"}
                    )
                    assert field.name in allowed
    assert MeterWithdrawal._meta.label not in private
    assert {
        field.name: field.related_model
        for field in MeterWithdrawal._meta.concrete_fields
        if field.is_relation
    } == {"edition": MeterEdition, "recorded_by": User}
    for model in OBSERVATIONS:
        assert model._meta.label not in private
        for field in model._meta.concrete_fields:
            if model is MeterCollection and field.name in {"eic", "provider_plant_id"}:
                assert not field.is_relation
                continue
            if (
                model in (MeterPeriod, MeterRequirement, MeterTransmission, MeterIncident)
                and field.is_relation
            ):
                assert field.related_model in (
                    MeterCollection,
                    MeterPeriod,
                    MeterRequirement,
                    MeterTransmission,
                    *METER_OBSERVATIONS,
                )
                continue
            if (model, field.name) in PUBLIC_REFERENCES:
                assert field.related_model is PUBLIC_REFERENCES[model, field.name]
            elif model in METER_OBSERVATIONS and field.is_relation:
                assert field.related_model in METER_OBSERVATIONS
            elif model in (HostedRunEvidence, HostedRunAvailability) and field.name == "run":
                assert field.related_model is HostedRun
            elif model is WeatherGridChange and field.name in {"before", "after"}:
                assert field.related_model is HostedRunEvidence
            elif model is WeatherGridDisposition and field.name == "change":
                assert field.related_model is WeatherGridChange
            elif model is WeatherGridDisposition and field.name == "actor":
                assert field.related_model is User
                continue
            elif model is WeatherPurchaseAttempt and field.name in {"item", "stored_run"}:
                assert field.related_model is (
                    HostedRunRecheck if field.name == "item" else HostedRun
                )
            elif model is WeatherExtensionDay and field.name in {"last_attempt", "resolved_run"}:
                assert field.related_model is (
                    WeatherPurchaseAttempt if field.name == "last_attempt" else HostedRun
                )
            elif model is WeatherAcquisitionConflict and field.name == "attempt":
                assert field.related_model is WeatherPurchaseAttempt
            elif field.is_relation and model in (
                WeatherReceipt,
                WeatherIncident,
                WeatherService,
                WeatherTerms,
                WeatherPeriod,
                WeatherUsage,
            ):
                assert field.related_model in (
                    WeatherService,
                    WeatherPeriod,
                    WeatherTerms,
                    WeatherPurchaseAttempt,
                    WeatherReceipt,
                )
            else:
                assert not field.is_relation
            if (model, field.name) in PUBLIC_KEYS:
                continue
            if model is MeterRequest and field.name == "eic":
                assert not field.is_relation
                continue
            assert not set(field.name.split("_")) & {
                "tenant",
                "workspace",
                "plant",
                "region",
                "proposal",
                "member",
                "user",
                "owner",
                "email",
                "eic",
                "recipient",
                "account",
                "customer",
                "actor",
            }
            assert not field.name.endswith("_id")


def _seed_directories(provider_plant_id: int = 7, *, extra: Sequence[EpiasPlant] = ()) -> None:
    class Directory(FixtureClient):
        name = "Public"

        def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
            return (
                EpiasPlant(provider_plant_id, CODE, self.name, "S"),
                *extra,
            )

    client = Directory()
    for name in ("Public", "Renamed"):
        client.name = name
        assert (
            publish(DirectoryScope.REALTIME, cast(EpiasClient, client), timezone.now()).status
            == "succeeded"
        )
    assert all(model.objects.exists() for model in DIRECTORIES)


def _public_payload(value: object, markers: tuple[str, ...]) -> None:
    if isinstance(value, dict):
        for key, part in value.items():
            assert not set(str(key).lower().split("_")) & {
                "tenant",
                "workspace",
                "plant",
                "region",
                "proposal",
                "member",
                "user",
                "owner",
                "email",
                "recipient",
                "account",
                "customer",
                "actor",
            }
            _public_payload(part, markers)
    elif isinstance(value, list):
        for part in value:
            _public_payload(part, markers)
    elif isinstance(value, str):
        assert not any(marker in value for marker in markers)


def _market_records(system: System, plant: Plant, label: str, code: str) -> None:
    config = plant.current_configuration
    assert config is not None
    meter, created = EpiasConnection.objects.get_or_create(
        plant=plant,
        provider_plant_id=2,
        eic=code,
        defaults={"name": label, "connected_by": system.member},
    )
    if created:
        from tests.support.meter_periods import seed_activation

        seed_activation(meter)
    acquisition((config, meter), raw_payload={"reference": f"{label}-meter-payload"})
    start, _ = local_day_bounds(DAY, config.timezone)
    mapping = OfficialScheduleMapping.objects.create(
        plant=plant,
        starts_on=DAY,
        ends_before=DAY + timedelta(days=1),
        measurement_basis=config.measurement_basis,
        plant_eic=meter.eic,
    )
    OfficialScheduleUnit.objects.create(
        mapping=mapping,
        organization_id=17,
        uevcb_id=29,
        uevcb_eic="40W0123456789ABC",
        name=f"{label}-market-unit",
    )
    snapshot = OfficialScheduleSnapshot.objects.create(
        mapping=mapping,
        target_date=DAY,
        retrieved_at=NOW - timedelta(minutes=47),
        content_sha256="c" * 64,
        unit_series=[{"name": f"{label}-plan-series"}],
    )
    OfficialScheduleHour.objects.bulk_create(
        OfficialScheduleHour(
            snapshot=snapshot, interval_start=start + timedelta(hours=index), planned_mwh=Decimal(8)
        )
        for index in range(24)
    )
    record_plan_receipt(snapshot)
    plan = PlantProductionPlan.objects.create(
        plant=plant,
        target_date=DAY,
        decision_at=start - timedelta(hours=12),
        measurement_basis=config.measurement_basis,
        source="company",
        source_version=f"{label}-company-version",
        recorded_by=system.member,
    )
    PlantProductionPlanHour.objects.create(plan=plan, starts_at=start, energy_mwh=Decimal(14))


def _market_answers(client: Client, system: System, plant: Plant) -> tuple[bytes, bytes, bytes]:
    url = f"/api/tenants/{system.tenant.pk}/regions/{plant.region_id}/plants/{plant.pk}/"
    dates = {"start_date": DAY.isoformat(), "end_date": DAY.isoformat()}
    history = client.get(url + "production/", dates)
    comparison = client.get(url + "performance/", dates)
    export = client.get(url + "performance/export/", dates)
    assert history.status_code == comparison.status_code == export.status_code == 200
    assert history.json()["intervals"][0]["provider_originals"]
    assert any(h["planned_energy_mwh"] is not None for h in comparison.json()["days"][0]["hours"])
    return history.content, comparison.content, export.content


def _retained_data(*, include_directory: bool = True, include_feed: bool = True) -> str:
    # Django's administration log is operational audit metadata with independent retention.
    keys = frozenset(key for key in database_fingerprint() if key[0] != "django_admin_log")
    if not include_directory:
        keys = frozenset(
            key for key in keys if key[0] not in {model._meta.db_table for model in DIRECTORIES}
        )
    if not include_feed:
        keys = frozenset(key for key in keys if key[0] != MeterCollection._meta.db_table)
    rows = rows_as_json(keys)
    for row in rows:
        if row["table"] == "metering_meterrequest" and row["eic"] == CODE:
            del row["eic"]
    return json.dumps(rows, ensure_ascii=False)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("keep_neighbor", [False, True])
@pytest.mark.parametrize("interrupted", [False, True])
def test_purge_erases_plant_details_and_preserves_shared_weather(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    keep_neighbor: bool,
    interrupted: bool,
    stable_workbook: None,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    settings.PYRACAST_OPENMETEO_API_KEY = "test-only-WEATHER"
    if keep_neighbor:
        neighbor, remaining = make_plant(monkeypatch, label="retained")
        revised_observation(neighbor, remaining, 2)
        _market_records(neighbor, remaining, "remaining", OTHER_CODE)
        client = client_for(neighbor.member)
        answers = _market_answers(client, neighbor, remaining)
    _seed_directories(2, extra=(EpiasPlant(7, "40X000000000002R", "Other", "O"),))
    preserved = database_fingerprint()
    system, plant = make_plant(monkeypatch, label="outgoing", eic=CODE, mounting_type="tracking")
    seed_held(plant, [WeatherKey(Model.ICON_GLOBAL, midnight(NOW.date()))], fetched_at=NOW)
    run = HostedRun.objects.get()
    HostedRunRecheck.objects.create(
        contract_sha256=contract_sha256(run.mode, run.model, run.kind),
        latitude=run.latitude,
        longitude=run.longitude,
        mode=run.mode,
        model=run.model,
        kind=run.kind,
        first_hour=run.first_hour,
        recorded_at=NOW,
    )
    (facts,) = reconcile_method_facts(NOW)
    assert (facts.plant_id, facts.origin, facts.source_run_id) == (plant.pk, "system", run.pk)
    assert facts.history_from == NOW.date() - timedelta(days=365)
    platform_observations(Point(float(run.latitude), float(run.longitude)))
    from uuid import uuid4

    from pyracast.epias import EpiasError
    from tests.support.job_states import fail_meter_requirement

    feed = MeterCollection.objects.create(
        source_kind="realtime_generation",
        eic="40X000000000002R",
        provider_plant_id=7,
        opened_at=NOW,
    )
    period = MeterPeriod.objects.create(
        collection=feed, period_start=NOW.date(), period_end=NOW.date()
    )
    req = MeterRequirement.objects.create(
        period=period,
        reason="initial",
        check_key="initial",
        scheduled_for=NOW,
        available_at=NOW,
    )
    req = fail_meter_requirement(
        req,
        now=NOW,
        mode="sent_failure",
        error=EpiasError("epias_response_changed", retryable=False, received=True),
        extra_live_due=lambda *_: False,
        competing=(),
        expect_next=None,
    )
    assert MeterTransmission.objects.filter(requirement=req, generation=req.generation).exists()
    assert MeterIncident.objects.filter(
        collection=feed, period=period, fault_kind="response_changed"
    ).exists()
    start, _ = local_day_bounds(facts.history_from, system.region.timezone)
    hour = timedelta(hours=1)
    import_file(
        system,
        plant,
        [
            ObservationInput(start - hour, start, Decimal("0.0")),
            ObservationInput(start, start + hour, Decimal("0.0")),
        ],
        name="removed-meter-729.csv",
    )
    assert set(
        ProductionObservation.objects.filter(plant=plant).values_list("starts_at", flat=True)
    ) == {start - hour, start}
    PlantSensorReading.objects.create(
        plant=plant,
        production_import=ProductionImport.objects.get(plant=plant),
        quantity="light",
        plane="unknown",
        starts_at=start,
        interval_minutes=60,
        value=0,
    )
    from pyracast.epias import EpiasDay
    from pyracast.metering.models import EpiasCollectionJob, EpiasConnection, EpiasSnapshot
    from tests.support.meter_periods import Meter, attach
    from tests.support.metering import day_data, run_admitted_epias_job

    meter = attach(monkeypatch, plant, system.admin, NOW, Meter(2, code=CODE))
    connected = PlantCodeProposal.objects.get(plant=plant, resolution="connected")
    assert connected.accepted_version
    EpiasConnection.objects.filter(pk=meter.pk).update(name="private-meter-806")
    job = EpiasCollectionJob.objects.get(
        connection=meter, target_date=date(2026, 11, 8), source_kind="realtime_generation"
    )

    def answer(identity: EpiasPlant, day: date) -> EpiasDay:
        data = day_data(identity, day)
        readings = tuple(replace(row, total=Decimal("87.6543")) for row in data.readings)
        return replace(
            data,
            readings=readings,
            raw_payload=json.dumps(
                {
                    "items": [
                        {"date": row.timestamp.isoformat(), "hour": row.hour, "total": 87.6543}
                        for row in readings
                    ]
                }
            ),
        )

    assert run_admitted_epias_job(job.pk, fetch=answer, now=NOW)
    assert EpiasSnapshot.objects.get(job=job).complete
    assert "87.6543" in _retained_data()
    _market_records(system, plant, "removed", CODE)
    outgoing_answers = _market_answers(client_for(system.member), system, plant)
    access = Member(system.member)
    trash_region(access, system.tenant.pk, plant.region_id)
    trash.restore_region(access, system.tenant.pk, plant.region_id)
    markers = (
        "removed-site-347",
        "removed-array-241",
        CODE,
        "removed-inbox@example.com",
        "removed-identity-502",
        "removed-incident-935",
        "removed-note-489",
        "removed-message-123",
        "removed-meter-729.csv",
        "private-meter-806",
        connected.accepted_version,
        "removed-meter-payload",
        "removed-market-unit",
        "removed-plan-series",
        "removed-company-version",
        "39.001347",
    )
    Region.objects.filter(pk=plant.region_id).update(name=markers[0])
    Plant.objects.filter(pk=plant.pk).update(name=markers[1])
    PlantCodeProposal.objects.filter(plant=plant, resolution="replaced").update(
        candidates=[{"directory": "realtime", "id": 7, "name": markers[4]}], outcome="ambiguous"
    )
    access = Member(system.member)
    create_incident(
        access,
        system.tenant.pk,
        plant.region_id,
        plant.pk,
        idempotency_key=uuid4(),
        kind="inverter",
        title=markers[5],
        notes=markers[6],
        starts_at=NOW - timedelta(hours=2),
        ends_at=None,
        effect="unknown",
        stations_out=[],
        available_dc_mw=None,
    )
    system.member.email = "south@example.com"
    system.member.save(update_fields=["email"])
    EmailAddress.objects.create(
        user=system.member, email=system.member.email, primary=True, verified=True
    )
    event = AuditEvent.objects.filter(region=system.region).latest("pk")
    with transaction.atomic():
        enqueue_review_mail(system.tenant.pk, event.pk, "approved", NOW, plant_id=plant.pk)
    notice = OutboundMail.objects.get(recipient=system.member.email)
    assert (notice.context, notice.audit_event_id, notice.plant_id) == ({}, event.pk, plant.pk)
    group(system, [markers[3]])
    (delivery_id,) = enqueue_due(SLOT)
    NotificationDelivery.objects.filter(pk=delivery_id).update(
        prepared_message={"format": "plain", "body": markers[7], "subject": markers[1]}
    )
    broker = StubBroker()
    actor = register_actors(broker)[REMINDER.actor]
    actor.send(delivery_id)
    queued = broker.queues[REMINDER.queue]
    assert queued.qsize() == 1
    from tests.support.weather_loads import weather_feed

    point_feed = weather_feed(plant, calls=3)
    from pyracast.method_forecasts.morning_schedule import schedule_morning_opportunities
    from pyracast.update_clock import morning_of

    schedule_morning_opportunities(morning_of(point_feed.opened_at) + timedelta(days=1))
    assert MorningOpportunity.objects.filter(
        latitude=point_feed.latitude, longitude=point_feed.longitude
    ).exists()
    point = point_fields(point_feed)
    first = point_feed.entry_first_day - timedelta(days=1)
    WeatherArchiveFloor.objects.get_or_create(
        mode=point_feed.mode, model=Model.ICON_GLOBAL, kind="fixed_24h"
    )
    WeatherDiscoveryCursor.objects.get_or_create(pk=1)
    assert admit_extension_spans(point, [(first, point_feed.entry_first_day)], NOW)
    WeatherExtensionDay.objects.create(
        **point,
        model=Model.ICON_GLOBAL,
        kind="fixed_24h",
        first_hour=midnight(first),
        day=first,
        status="permanent_gap",
        recorded_at=NOW,
    )
    WeatherPointRepairAllowance.objects.create(
        latitude=point_feed.latitude,
        longitude=point_feed.longitude,
        mode=point_feed.mode,
        month=NOW.date().replace(day=1),
        calls=1,
    )
    Region.objects.filter(pk=plant.region_id).update(latitude=float(markers[-1]))
    before = _retained_data()
    for marker in markers:
        assert marker in before
    trash_region(access, system.tenant.pk, plant.region_id)
    due = NOW + RETENTION
    observations = {model._meta.db_table for model in OBSERVATIONS}
    baseline = database_fingerprint()
    protected = {
        key: value for key, value in baseline.items() if key in preserved or key[0] in observations
    }
    assert {table for table, _ in protected} >= observations
    if interrupted:
        with monkeypatch.context() as limit:
            limit.setattr(trash, "PURGE_STATEMENT_BUDGET", 2)
            partial = trash.purge_expired(due)
            assert partial == {"regions": 0, "plants": 0}
        assert Region.objects.get(pk=plant.region_id).purge_started_at == due
        assert not NotificationDelivery.objects.filter(pk=delivery_id).exists()
        assert protected.items() <= database_fingerprint().items()
    purged = trash.purge_expired(due)
    assert purged == {"regions": 1, "plants": 1}
    assert Plant.objects.count() == int(keep_neighbor)
    assert Region.objects.count() == int(keep_neighbor)
    assert not PlantMethodFacts.objects.filter(plant_id=plant.pk).exists()
    assert not ProductionObservation.objects.filter(plant_id=plant.pk).exists()
    after = database_fingerprint()
    assert protected.items() <= after.items()
    # The one new row is the record of the deletion, which names the plant and its firm.
    record = LogEntry.objects.filter(pk__in=deletion_records().values("pk")).values().get()
    assert after.keys() - baseline.keys() == {(LogEntry._meta.db_table, str(record["id"]))}
    assert record == {
        "id": record["id"],
        "action_time": record["action_time"],
        "user_id": system.member.pk,
        "content_type_id": ContentType.objects.get_for_model(Plant).pk,
        "object_id": str(plant.pk),
        "object_repr": markers[1],
        "action_flag": DELETION,
        "change_message": record["change_message"],
    }
    kept = json.loads(record["change_message"])
    assert kept.keys() == {
        "deleted",
        "tenant_id",
        "workspace",
        "asked_by",
        "counts",
        "first_day",
        "last_day",
        "live_score",
        "do_not_call",
    }
    assert (kept["workspace"], kept["asked_by"]) == (system.tenant.name, "")
    assert all(marker not in record["change_message"] for marker in markers)
    assert system.member.get_username() not in record["change_message"]
    stored = _retained_data(include_directory=False, include_feed=False)
    public_and_private = _retained_data()
    assert CODE in public_and_private
    for marker in markers:
        if marker != CODE:
            assert marker not in public_and_private
    for data in queued.queue:
        message = Message.decode(data)
        assert message.args == (delivery_id,)
        assert message.kwargs == {}
        for marker in markers:
            assert marker.encode() not in data
    from django.core import mail

    for marker in markers:
        assert marker not in stored
        for outgoing in mail.outbox:
            assert marker.encode() not in outgoing.message().as_bytes()
            assert marker not in str(outgoing.attachments)
    assert EpiasCollectionJob.objects.count() == int(keep_neighbor)
    assert EpiasSnapshot.objects.count() == int(keep_neighbor)
    assert not EpiasCollectionJob.objects.filter(plant=plant).exists()
    assert not EpiasSnapshot.objects.filter(connection=meter).exists()
    assert "87.6543" in stored
    if keep_neighbor:
        assert _market_answers(client, neighbor, remaining) == answers
    for history, comparison, export in [outgoing_answers] + ([answers] if keep_neighbor else []):
        assert all(
            key not in history
            for key in (b'"snapshot_id"', b'"collected_at"', b'"available_at"', b'"content_sha256"')
        )
        assert b'"retrieved_at"' not in comparison
        assert b'"source_version"' not in comparison
        book = load_workbook(BytesIO(export))
        try:
            assert len(book.worksheets) == 3
            assert book.worksheets[0].title == "Days"
            assert book.worksheets[1].title == "Hours"
            assert book.worksheets[2].title == "About"
        finally:
            book.close()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("keep_neighbor", [False, True])
@pytest.mark.parametrize("interrupted", [False, True])
def test_purge_preserves_a_live_reader_of_the_same_market_code(
    monkeypatch: pytest.MonkeyPatch, keep_neighbor: bool, interrupted: bool
) -> None:
    from pyracast.accounts.authorization import Platform
    from pyracast.metering.code_state import plant_code_state
    from pyracast.metering.models import EicVerification, EpiasConnection
    from pyracast.metering.operations import reconnect_epias
    from tests.support.meter_periods import attach

    if keep_neighbor:
        neighbor, retained = make_plant(monkeypatch, label="neighbor")
        attach(monkeypatch, retained, neighbor.admin, NOW)
    preserved = database_fingerprint()
    system, plant = make_plant(monkeypatch, label="outgoing")
    seed_held(plant, [WeatherKey(Model.ICON_GLOBAL, midnight(NOW.date()))], fetched_at=NOW)
    run = HostedRun.objects.get()
    HostedRunRecheck.objects.create(
        contract_sha256=contract_sha256(run.mode, run.model, run.kind),
        latitude=run.latitude,
        longitude=run.longitude,
        model=run.model,
        mode=run.mode,
        kind=run.kind,
        first_hour=run.first_hour,
        recorded_at=NOW,
    )
    platform_observations(Point(float(run.latitude), float(run.longitude)))
    _seed_directories()
    protected = {
        key: value
        for key, value in database_fingerprint().items()
        if key[0] in {model._meta.db_table for model in OBSERVATIONS}
    }
    assert len(protected) >= 2
    meter = attach(monkeypatch, plant, system.admin, NOW)
    connected = PlantCodeProposal.objects.get(plant=plant, resolution="connected")
    assert connected.accepted_at is not None
    assert connected.accepted_by_id == system.admin.pk
    markers = (CODE, connected.accepted_version, "removed-meter-name-2389")
    EpiasConnection.objects.filter(pk=meter.pk).update(name=markers[2])
    reconnected = reconnect_epias(
        plant.pk, access=Platform(system.admin), expected_version=plant_code_state(plant).version
    )
    assert reconnected
    assert EicVerification.objects.filter(lookup__plant=plant).exists()
    trash_region(Member(system.member), system.tenant.pk, plant.region_id)
    meter.refresh_from_db()
    assert not meter.enabled
    assert meter.reconnect_required
    assert meter.disconnect_cause == "bin"
    assert not EicVerification.objects.exists()
    before = _retained_data(include_directory=False, include_feed=False)
    assert all(marker in before for marker in markers)
    due = NOW + RETENTION
    protected = preserved | protected
    assert protected.items() <= database_fingerprint().items()
    if interrupted:
        with monkeypatch.context() as limit:
            limit.setattr(trash, "PURGE_STATEMENT_BUDGET", 2)
            assert trash.purge_expired(due) == {"regions": 0, "plants": 0}
            result = {"regions": 0, "plants": 0}
            while Region.objects.filter(pk=plant.region_id).exists():
                before_rows = database_fingerprint()
                assert protected.items() <= before_rows.items()
                assert result == {"regions": 0, "plants": 0}
                result = trash.purge_expired(due)
                assert database_fingerprint() != before_rows
            assert result == {"regions": 1, "plants": 1}
    else:
        assert trash.purge_expired(due) == {"regions": 1, "plants": 1}
    assert protected.items() <= database_fingerprint().items()
    assert Plant.objects.count() == int(keep_neighbor)
    assert EpiasConnection.objects.filter(enabled=True, eic=CODE).count() == int(keep_neighbor)
    assert EpiasConnection.objects.count() == int(keep_neighbor)
    assert PlantCodeProposal.objects.count() == int(keep_neighbor)
    assert MeterCollection.objects.filter(eic=CODE).exists()
    after = _retained_data(include_directory=False, include_feed=False)
    assert (CODE in after) == keep_neighbor
    assert all(marker not in after for marker in markers[1:])
    assert CODE in _retained_data()
    assert all(marker not in _retained_data() for marker in markers[1:])
    for model in OBSERVATIONS:
        fields = [
            field.name
            for field in model._meta.concrete_fields
            if isinstance(field, (models.JSONField, models.TextField, models.CharField))
        ]
        for row in model.objects.values_list(*fields):
            for value in row:
                _public_payload(value, markers[1:])


@pytest.mark.django_db(transaction=True)
def test_purging_a_plant_removes_automatic_replacement_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.method_forecasts.models import RetrospectiveUnit
    from pyracast.orchestration.reconcile import reconcile
    from tests.support.method_issues import count_stations
    from tests.support.retrospective import NOW as PLANNED
    from tests.support.retrospective import held_issue, retrospective_plant

    system, plant, facts = retrospective_plant(monkeypatch)
    held_issue(facts)
    count_stations(plant, system.admin, PLANNED)
    from pyracast.hosted_weather.models import WeatherHistorySettings

    WeatherHistorySettings.objects.get_or_create(pk=1)
    reconcile(PLANNED)
    assert RetrospectiveRequest.objects.count() == 1
    request = RetrospectiveRequest.objects.get()
    assert request.actor_id is None
    request.units.update(status="done", outcome="replaced", finished_at=PLANNED)
    RetrospectiveRequest.objects.update(status="finished", finished_at=PLANNED)
    trash_region(Member(system.member), system.tenant.pk, plant.region_id)
    purged = trash.purge_expired(PLANNED + RETENTION)
    assert purged == {"regions": 1, "plants": 1}
    assert not RetrospectiveUnit.objects.exists()
    assert not RetrospectiveRequest.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_single_plant_purge_erases_private_official_rows_and_public_collection_continues_until_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    provider = JobProvider()
    monkeypatch.setattr("pyracast.metering.official_schedules.get_epias_client", lambda: provider)
    mapping = manual_mapping(system, plant)
    assert collect_official_schedule(mapping.pk, TODAY) is not None
    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    assert trash.purge_expired(NOW + RETENTION)["plants"] == 1
    assert not OfficialScheduleSnapshot.objects.exists()
    assert dispatch_epias(register_actors(StubBroker()), now=NOW + RETENTION) == 1
    assert apps.get_model("metering", "OfficialEdition").objects.filter(product="plan").count() == 1


@pytest.mark.django_db(transaction=True)
def test_purge_and_future_days_cannot_resolve_a_broken_publication(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.epias import EpiasError
    from pyracast.metering.market_controls import recheck_official_incident, stop_official_resource
    from pyracast.metering.models import OfficialIncident, OfficialRequest, OfficialResource
    from pyracast.metering.official_publication_runtime import run_official_publication

    system, plant = make_plant(monkeypatch)
    provider = JobProvider()
    monkeypatch.setattr("pyracast.metering.official_schedules.get_epias_client", lambda: provider)
    mapping = manual_mapping(system, plant)
    provider.error = EpiasError("invalid_epias_schema", received=True)
    with pytest.raises(EpiasError, match="invalid_epias_schema"):
        collect_official_schedule(mapping.pk, TODAY)
    incident = OfficialIncident.objects.get()
    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    assert trash.purge_expired(NOW + RETENTION)["plants"] == 1
    at = NOW + RETENTION + timedelta(days=2)
    assert health_count("official_schedule_incidents", at) == 1
    provider.error = None
    actors = register_actors(StubBroker())
    assert dispatch_epias(actors, now=at) == 1
    request = OfficialRequest.objects.get(product="plan", status="pending")
    assert run_official_publication(request.pk, now=at, client=provider)
    assert provider.requests == [TODAY, request.target_date]
    assert health_count("official_schedule_incidents", at) == 1
    resource = OfficialResource.objects.get()
    stop_official_resource(
        resource.pk, actor=system.admin, expected_revision=resource.revision, reason="End"
    )
    assert dispatch_epias(actors, now=at + timedelta(days=1)) == 0
    assert health_count("stopped_official_schedule_incidents", at) == 1
    assert recheck_official_incident(incident.pk, actor=system.admin, now=at)
    check = OfficialRequest.objects.get(product="plan", status="pending")
    assert run_official_publication(check.pk, now=at, client=provider)
    assert provider.requests == [TODAY, request.target_date, TODAY]
    assert OfficialIncident.objects.get().status == "resolved"
    assert OfficialResource.objects.get().state == "stopped"


@pytest.mark.django_db(transaction=True)
def test_interrupted_purge_removes_private_confirmation_and_approval_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.plants.approval import decide_review
    from pyracast.regions.models import AuditAction, AuditEvent
    from tests.support.admin_setup import form_fields, setup_url
    from tests.support.api import verified_admin
    from tests.support.meter_periods import attach

    make_plant(monkeypatch, label="retained")
    system, plant = make_plant(monkeypatch, label="outgoing")
    meter = attach(monkeypatch, plant, system.admin, NOW)
    row = PlantCodeProposal.objects.get(plant=plant, resolution="connected")
    assert row.accepted_eic == meter.eic
    assert row.offer_registered_name == row.accepted_registered_name == meter.name
    assert decide_review(system.admin, plant.region_id, "suspend", reason="Check")
    admin, _ = verified_admin()
    url = setup_url(system)
    seen = form_fields(admin.get(url).content, "approve")
    assert admin.post(url, {**seen, "action": "approve"}).status_code == 302
    event = AuditEvent.objects.filter(
        region=system.region, action=AuditAction.REGION_APPROVED
    ).latest("pk")
    assert event.details["market_code"]["registered_name"] == row.accepted_registered_name
    markers = (row.accepted_eic, row.accepted_version, row.offer_registered_name)
    assert all(marker in _retained_data() for marker in markers)
    trash_region(Member(system.member), system.tenant.pk, plant.region_id)
    due = NOW + RETENTION
    with monkeypatch.context() as limit:
        limit.setattr(trash, "PURGE_STATEMENT_BUDGET", 2)
        assert trash.purge_expired(due) == {"regions": 0, "plants": 0}
    assert trash.purge_expired(due) == {"regions": 1, "plants": 1}
    assert not AuditEvent.objects.filter(pk=event.pk).exists()
    after = _retained_data(include_feed=False)
    assert all(marker not in after for marker in markers)
    assert all(marker not in _retained_data() for marker in markers[1:])


@pytest.mark.django_db(transaction=True)
def test_purge_removes_the_private_report_and_preserves_an_equal_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from base64 import b64encode
    from io import BytesIO

    from openpyxl import Workbook

    retained = []
    for label in ("remaining", "departing"):
        system, plant = make_plant(monkeypatch, label=label)
        Plant.objects.filter(pk=plant.pk).update(name="Ova")
        group(system, [f"{label}@example.com"])
        enqueue_due(SLOT)
        delivery = NotificationDelivery.objects.get(schedule__region=system.region)
        book = Workbook()
        book.worksheets[0]["A1"] = f"{label} private workbook"
        buffer = BytesIO()
        book.save(buffer)
        payload = {
            "format": "xlsx",
            "subject": label,
            "body": label,
            "attachment_base64": b64encode(buffer.getvalue()).decode(),
            "report_context": {
                "workspace_name": system.tenant.name,
                "plant_name": "Ova",
                "tenant_id": system.tenant.pk,
                "region_id": system.region.pk,
                "days": [{"forecast_basis": {"panel_capacity_mwp": 91}}],
            },
        }
        NotificationDelivery.objects.filter(pk=delivery.pk).update(prepared_message=payload)
        retained.append((delivery.pk, payload))
    trash_region(Member(system.member), system.tenant.pk, plant.region_id)
    purged = trash.purge_expired(NOW + RETENTION)
    assert purged["plants"] == 1
    assert list(NotificationDelivery.objects.values_list("pk", "prepared_message")) == retained[:1]
    assert str(retained[1][1]["attachment_base64"]) not in _retained_data()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("interrupted", [False, True])
def test_purge_removes_every_meter_edition_and_reversal_without_changing_a_neighbor(
    monkeypatch: pytest.MonkeyPatch, interrupted: bool
) -> None:
    from pyracast.metering.models import EpiasConnection, EpiasSnapshot
    from pyracast.plants.measurements import select_measurements
    from tests.support.meter_periods import OTHER_CODE
    from tests.support.production_changes import edit, provider, revert_token, write
    from tests.support.provisional_measurements import DAY, acquisition

    neighbor, kept = make_plant(monkeypatch, label="neighbor")
    kept_link = provider(neighbor, kept)
    kept_source = kept.current_configuration, kept_link
    complete = acquisition(kept_source, complete=True)
    acquisition(kept_source, minute=1, values=["0"])
    protected = database_fingerprint()
    system, plant = make_plant(monkeypatch, label="outgoing")
    link = EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=2,
        settlement_plant_id=77,
        eic=OTHER_CODE,
        name="removed-meter-name-2389",
        connected_by=system.member,
    )
    pair = (plant.current_configuration, link)
    marker = "private-publication-4586"
    for kind in ("realtime_generation", "settlement_injection"):
        for minute, values in enumerate((["12"] * 24, ["0"], [])):
            acquisition(
                pair,
                kind,
                minute=minute,
                values=list(values),
                complete=minute == 0,
                raw_payload={"marker": marker},
            )
    chain = revised_observation(system, plant, 1)
    last = ProductionObservation.objects.get(pk=chain[-1])
    write(
        system,
        plant,
        [
            edit(
                last.starts_at,
                0,
                action="revert",
                revision_id=last.pk,
                expected_revert_token=revert_token(plant, last.starts_at),
            )
        ],
    )
    assert ProductionObservation.objects.filter(plant=plant, is_reverted=True).exists()
    assert EpiasSnapshot.objects.filter(connection=link).count() == 6
    trash_region(Member(system.member), system.tenant.pk, plant.region_id)
    assert marker in _retained_data()
    due = NOW + RETENTION
    if interrupted:
        with monkeypatch.context() as limit:
            limit.setattr(trash, "PURGE_STATEMENT_BUDGET", 2)
            assert trash.purge_expired(due) == {"regions": 0, "plants": 0}
        assert protected.items() <= database_fingerprint().items()
    assert trash.purge_expired(due) == {"regions": 1, "plants": 1}
    assert not EpiasSnapshot.objects.filter(connection=link).exists()
    assert not ProductionObservation.objects.filter(plant=plant).exists()
    assert marker not in _retained_data()
    assert protected.items() <= database_fingerprint().items()
    start, end = local_day_bounds(DAY, kept.current_configuration.timezone)
    rows, ids = select_measurements(kept.current_configuration, start, end, NOW)
    assert (ids, [r.energy_mwh for r in rows]) == ([complete.pk], [26] * 24)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("workspace", [False, True])
def test_purge_removes_the_filed_plan_chain_before_its_forecast(
    monkeypatch: pytest.MonkeyPatch, workspace: bool
) -> None:
    from tests.support.filed_plans import HOUR, declaration, filed_url, signed_in
    from tests.support.method_email import TOMORROW
    from tests.support.updated_forecast_mail import lowered_version, mail_plant

    site = mail_plant(monkeypatch)
    system, plant = site.system, site.facts.plant
    row = site.publish(SLOT - HOUR)
    version = lowered_version(row, SLOT)
    site.at(SLOT)
    client = signed_in(system.member)
    path = filed_url(plant)
    day = TOMORROW.isoformat()
    forecast = client.get(path.replace("filed-plan/", "forecast/"), {"date": day}).json()
    saved = client.post(
        path,
        declaration(day=TOMORROW)
        | {
            "action": "copied_forecast",
            "copied_figure": {
                "forecast_id": row.pk,
                "figure_stamp": forecast["figure_stamp"],
                "copied_at": forecast["as_of"],
                "copied_from_trial": False,
            },
        },
        content_type="application/json",
    )
    assert saved.status_code == 200, saved.content
    assert plant.filed_plan_confirmations.get().method_issue_version_id == version.pk
    removed = client.post(
        path + "retract/",
        {"target_date": day, "expected_revision": 1},
        content_type="application/json",
    )
    assert removed.status_code == 200
    assert plant.filed_plan_confirmations.count() == 2
    if workspace:
        trash_region(Member(system.member), system.tenant.pk, system.region.pk)
        assert client.get(path, {"date": day}).status_code == 404
        assert trash.purge_expired(SLOT + RETENTION) == {"regions": 1, "plants": 1}
    else:
        with transaction.atomic():
            type(system.tenant).objects.select_for_update().get(pk=system.tenant.pk)
            Region.objects.select_for_update().get(pk=plant.region_id)
            trash.empty_plant(Plant.objects.select_for_update().get(pk=plant.pk), SLOT)
    assert not plant.filed_plan_confirmations.exists()
    assert not MethodIssue.objects.filter(pk=row.pk).exists()
