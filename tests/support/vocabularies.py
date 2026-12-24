from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Any, cast
from uuid import uuid4

import pytest
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import IntegrityError, models, transaction
from django.utils import timezone
from psycopg.errors import CheckViolation
from rest_framework import serializers

from pyracast.accounts.authorization import Member
from pyracast.accounts.invitations import invite_workspace_member
from pyracast.accounts.language import save_user_language
from pyracast.accounts.models import (
    Membership,
    OutboundMail,
    SupportVisit,
    Tenant,
    UserLanguagePreference,
    WorkspaceInvitation,
)
from pyracast.api.session import LanguageInput
from pyracast.change_requests.models import ChangeRequest, IncidentChange, ProductionChangeItem
from pyracast.change_requests.operations import submit_incident, submit_production
from pyracast.change_requests.serializers import IncidentRequestInput
from pyracast.connections.models import ProviderAccount, SiteBinding
from pyracast.connections.operations import create_account
from pyracast.forecasts.models import (
    CollectionJob,
    DispatcherStatus,
    ForecastSnapshot,
    RequestAttempt,
)
from pyracast.forecasts.quota import reserve_account_request
from pyracast.incidents.api import IncidentInput, StillOpenInput
from pyracast.incidents.detection_state import (
    OutageDetectionScan,
    OutageReferenceDecision,
    OutageReferenceSource,
    OutageReferenceUnresolvedReason,
)
from pyracast.incidents.models import OutageCandidate, PlantIncident, StopDecision
from pyracast.incidents.operations import record_open_loss_answer, save_incident
from pyracast.local_time import local_day_bounds
from pyracast.metering.models import (
    DirectoryContent,
    DirectoryEdition,
    DirectoryEntry,
    DirectoryHead,
    DirectoryNameNotice,
    DirectoryRefresh,
    EicVerification,
    EpiasCollectionJob,
    EpiasConnection,
    EpiasConnectionRevision,
    EpiasMeterEvidence,
    EpiasSnapshot,
    MarketAccount,
    MarketDispatchCleanup,
    MarketDispatchKind,
    MarketPrice,
    MarketPriceFeed,
    MeterCollection,
    MeterEdition,
    MeterIncident,
    MeterPeriod,
    MeterReceipt,
    MeterRequest,
    MeterRequirement,
    MeterSend,
    MeterSubscription,
    MeterTransmission,
    OfficialAttempt,
    OfficialEdition,
    OfficialIncident,
    OfficialRequest,
    OfficialResource,
    OfficialScheduleJob,
    PlantCodeProposal,
    ProposalResolution,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_schedule_models import (
    OfficialScheduleBasis,
    OfficialScheduleMapping,
    ScheduleKnowledge,
    ScheduleReceipt,
)
from pyracast.notifications.models import (
    DeliveryRecipient,
    ForecastMailUpdateStatus,
    ForecastUpdateGate,
    ForecastUpdateMailReason,
    NotificationDelivery,
    PreparedMessageFormat,
    PreparedMessageKind,
    RecipientRole,
    ReminderMemberRole,
    ReminderRecipient,
    ReminderSchedule,
)
from pyracast.notifications.operations import configure_reminders
from pyracast.notifications.serializers import ReminderInput
from pyracast.plants.approval import decide_review
from pyracast.plants.capacity import Values
from pyracast.plants.models import (
    CalibrationRun,
    ForecastUpdateCallScope,
    ForecastUpdateLane,
    ForecastUpdateRefusalReason,
    ForecastUpdateState,
    ForecastUpdateStatus,
    IssueVersionReason,
    LightPlane,
    MeasurementBasis,
    MethodIssue,
    MethodIssueRefusal,
    MethodIssueStatus,
    MethodIssueVersion,
    Plant,
    PlantCapacity,
    PlantCapacityArray,
    PlantCapacityRow,
    PlantConfiguration,
    PlantConsumptionSite,
    PlantEvent,
    PlantMethodFacts,
    PlantProductionPlan,
    PlantRegime,
    PlantRegimeEvidence,
    PlantRegimeRow,
    PlantSensorReading,
    PlantSubmission,
    ProductionImport,
    ProductionImportJob,
    ProductionImportUnit,
    ProductionObservation,
    ProductionPlanSource,
    PublishedSeries,
    SensorQuantity,
    WithdrawalIssueImpact,
)
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.production_changes import (
    ObservationInput,
    ProductionChange,
)
from pyracast.plants.serializers import PlantInput, ProductionChangeRow
from pyracast.regions.models import AuditEvent, Region, RegionLocationChangeRequest
from pyracast.regions.operations import configure_binding
from tests.support.change_request_boundaries import (
    incident_request,
    incident_values,
    make_request_case,
    production_request,
)
from tests.support.domain import NOW, make_system, plant_today, provider_key, with_provider_site
from tests.support.epias_api import archive_source
from tests.support.incident_calibration import incident
from tests.support.metering import connected
from tests.support.method_issues import SLOT, VERSION, capacity_of, enroll
from tests.support.notifications import chosen, configured, member_set, ready
from tests.support.plant_operations import (
    make_plant,
    make_provider_plant,
    saved_actuals,
    snapshot_for,
)
from tests.support.production_files import enter_observations

OUTSIDE = "xx"
COVERED_APPS = (
    "accounts",
    "regions",
    "connections",
    "change_requests",
    "forecasts",
    "metering",
    "plants",
    "incidents",
    "notifications",
)

type Row = Callable[[pytest.MonkeyPatch], models.Model]
type Operation = Callable[[pytest.MonkeyPatch], Callable[[str], object]]


@dataclass(frozen=True)
class StoredVocabulary:
    model: type[models.Model]
    field: str
    row: Row
    retired: tuple[str, ...] = ()
    published: bool = True
    # A vocabulary stored under a key of a JSON column names its enumeration explicitly.
    key: str = ""
    enumeration: type[models.TextChoices] | None = None

    @property
    def id(self) -> str:
        return f"{self.model._meta.label}.{self.field}" + (f".{self.key}" if self.key else "")

    @property
    def lookup(self) -> str:
        return f"{self.field}__{self.key}" if self.key else self.field

    @property
    def choices(self) -> list[tuple[str, Any]]:
        if self.enumeration is not None:
            return list(self.enumeration.choices)
        return list(getattr(self.model._meta.get_field(self.field), "choices", None) or ())

    @property
    def blank(self) -> bool:
        return not self.key and bool(
            getattr(self.model._meta.get_field(self.field), "blank", False)
        )

    def assignment(self, row: models.Model, value: str) -> dict[str, object]:
        if not self.key:
            return {self.field: value}
        return {self.field: {**getattr(row, self.field), self.key: value}}

    @property
    def rejected(self) -> tuple[str, ...]:
        return (OUTSIDE, *self.retired)


@dataclass(frozen=True)
class InputVocabulary:
    id: str
    serializer: type[serializers.Serializer[Any]] | None
    data: dict[str, object]
    field: str
    operation: Operation
    accepted: str
    error: str
    rejected: tuple[str, ...] = (OUTSIDE,)


def derived_check(vocabulary: StoredVocabulary) -> models.CheckConstraint | None:
    values = [value for value, _ in vocabulary.choices]
    if vocabulary.blank:
        values = ["", *values]
    expected = models.Q(**{f"{vocabulary.lookup}__in": values})
    return next(
        (
            constraint
            for constraint in vocabulary.model._meta.constraints
            if isinstance(constraint, models.CheckConstraint) and constraint.condition == expected
        ),
        None,
    )


def assert_database_rejects(row: models.Model, values: dict[str, object]) -> None:
    with pytest.raises(IntegrityError) as raised, transaction.atomic():
        type(row)._default_manager.filter(pk=row.pk).update(**values)
    assert isinstance(raised.value.__cause__, CheckViolation)


def _support_visit(_monkeypatch: pytest.MonkeyPatch) -> SupportVisit:
    user = User.objects.create(username="support")
    return SupportVisit.objects.create(
        user=user,
        tenant_id=1,
        workspace="Workspace",
        reason="Review",
        session_digest="a" * 64,
        started_at=NOW,
        ends_at=NOW + timedelta(minutes=30),
    )


def assert_serializer_rejects(case: InputVocabulary, value: str) -> None:
    assert case.serializer is not None
    accepted = case.serializer(data=case.data)
    assert accepted.is_valid(), accepted.errors
    refused = case.serializer(data={**case.data, case.field: value})
    assert not refused.is_valid()
    assert case.field in refused.errors


def assert_operation_rejects(
    case: InputVocabulary, operation: Callable[[str], object], value: str
) -> None:
    with pytest.raises(ValidationError) as raised:
        operation(value)
    assert raised.value.messages == [case.error]
    operation(case.accepted)


def _membership(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    tenant = Tenant.objects.create(name="Vocabulary workspace")
    return Membership.objects.create(tenant=tenant, user=User.objects.create(username="viewer"))


def _invitation(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    tenant = Tenant.objects.create(name="Vocabulary workspace")
    return WorkspaceInvitation.objects.create(
        tenant=tenant,
        email="invitee@example.test",
        token_hash="0" * 64,
        created_by=User.objects.create(username="inviter"),
        expires_at=timezone.now() + timedelta(days=7),
    )


def _language(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    return UserLanguagePreference.objects.create(
        user=User.objects.create(username="reader"), language="en"
    )


def _region(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    return make_system().region


def _location_change(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    system = make_system()
    return RegionLocationChangeRequest.objects.create(
        region=system.region,
        requested_by=system.member,
        base_revision=system.region.revision,
        latitude=41,
        longitude=29,
        timezone="Europe/Istanbul",
    )


def _audit_event(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    return AuditEvent.objects.filter(region=make_system().region).earliest("pk")


def _account(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    return create_account(
        User.objects.create(username="platform", is_superuser=True, is_staff=True),
        provider="solcast",
        external_account_id="vocabulary",
        api_key=provider_key(),
        authorization_reference="contract",
    )


def _binding(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    return with_provider_site(make_system()).binding


def _production_request(monkeypatch: pytest.MonkeyPatch) -> ChangeRequest:
    return production_request(make_request_case(monkeypatch))


def _production_item(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    return ProductionChangeItem.objects.get(request=_production_request(monkeypatch))


def _incident_change(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    return IncidentChange.objects.get(request=incident_request(make_request_case(monkeypatch)))


def _dispatcher_status(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    return DispatcherStatus.objects.create(phase="collection", attempted_at=NOW)


def _collection_job(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    return CollectionJob.objects.create(
        binding=with_provider_site(make_system()).binding,
        scheduled_for=NOW,
        target_date=NOW.date(),
        available_at=NOW,
    )


def _request_attempt(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    system = with_provider_site(make_system())
    return RequestAttempt.objects.create(
        provider_account=system.account,
        binding=system.binding,
        utc_day=NOW.date(),
        created_at=NOW,
        purpose="validation",
    )


def _forecast_snapshot(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    return snapshot_for(with_provider_site(make_system()), NOW.date())


def _feed(monkeypatch: pytest.MonkeyPatch) -> MeterCollection:
    return MeterCollection.objects.create(
        source_kind="realtime_generation",
        eic="40X000000000001R",
        provider_plant_id=7,
        opened_at=NOW,
    )


def _period(monkeypatch: pytest.MonkeyPatch) -> MeterPeriod:
    return MeterPeriod.objects.create(
        collection=_feed(monkeypatch), period_start=NOW.date(), period_end=NOW.date()
    )


def _requirement(monkeypatch: pytest.MonkeyPatch) -> MeterRequirement:
    return MeterRequirement.objects.create(
        period=_period(monkeypatch),
        reason="initial",
        check_key="initial",
        scheduled_for=NOW,
        available_at=NOW,
    )


def _transmission(monkeypatch: pytest.MonkeyPatch) -> MeterTransmission:
    return MeterTransmission.objects.create(
        requirement=_requirement(monkeypatch), generation=1, token=uuid4(), reserved_at=NOW
    )


def _incident(monkeypatch: pytest.MonkeyPatch) -> MeterIncident:
    return MeterIncident.objects.create(
        collection=_feed(monkeypatch), fault_kind="directory_omitted", opened_at=NOW
    )


def _subscription(monkeypatch: pytest.MonkeyPatch) -> MeterSubscription:
    return MeterSubscription.objects.get(
        connection=connected(monkeypatch)[2], source_kind="realtime_generation"
    )


def _meter_receipt(monkeypatch: pytest.MonkeyPatch) -> MeterReceipt:
    from tests.support.metering import day_data, run_admitted_epias_job

    _, _, link = connected(monkeypatch)
    job = EpiasCollectionJob.objects.filter(connection=link).earliest("pk")
    assert run_admitted_epias_job(job.pk, fetch=day_data, now=NOW)
    return MeterReceipt.objects.get()


def _meter_edition(monkeypatch: pytest.MonkeyPatch) -> MeterEdition:
    receipt = _meter_receipt(monkeypatch)
    assert receipt.edition is not None
    return receipt.edition


def _meter_send(monkeypatch: pytest.MonkeyPatch) -> MeterSend:
    return MeterSend.objects.get(request=_meter_receipt(monkeypatch).request)


def _epias_snapshot(monkeypatch: pytest.MonkeyPatch) -> EpiasSnapshot:
    return archive_source(connected(monkeypatch)[2], "realtime_generation", {0: "1"})


def _plant_code_proposal(monkeypatch: pytest.MonkeyPatch) -> PlantCodeProposal:
    _, plant = make_plant(monkeypatch)
    return PlantCodeProposal.objects.create(
        plant=plant,
        eic="48W0000000001234",
        available_at=NOW,
    )


def _retired_plant_code_proposal(monkeypatch: pytest.MonkeyPatch) -> PlantCodeProposal:
    _, plant = make_plant(monkeypatch)
    return PlantCodeProposal.objects.create(
        plant=plant,
        eic="48W0000000001234",
        available_at=NOW,
        retired_at=NOW,
        resolution=ProposalResolution.WITHDRAWN,
    )


def _meter_evidence(monkeypatch: pytest.MonkeyPatch) -> EpiasMeterEvidence:
    return EpiasMeterEvidence.objects.get(connection=connected(monkeypatch)[2])


def _epias_connection_disabled(monkeypatch: pytest.MonkeyPatch) -> EpiasConnection:
    _, _, linked = connected(monkeypatch)
    EpiasConnection.objects.filter(pk=linked.pk).update(enabled=False)
    linked.refresh_from_db()
    return linked


def _directory_content(_patch: pytest.MonkeyPatch) -> DirectoryContent:
    return DirectoryContent.objects.create(
        scope="realtime", content_sha256="a" * 64, entry_count=1, keyed_entry_count=1
    )


def _directory_entry(patch: pytest.MonkeyPatch) -> DirectoryEntry:
    return DirectoryEntry.objects.create(
        scope="realtime",
        content=_directory_content(patch),
        provider_plant_id=7,
        name="Solar",
        short_name="S",
    )


def _directory_edition(patch: pytest.MonkeyPatch) -> DirectoryEdition:
    return DirectoryEdition.objects.create(
        scope="realtime",
        content=_directory_content(patch),
        acquired_at=NOW,
        published_at=NOW,
        content_changed=True,
    )


def _directory_head(_patch: pytest.MonkeyPatch) -> DirectoryHead:
    return DirectoryHead.objects.get_or_create(scope="realtime")[0]


def _directory_notice(patch: pytest.MonkeyPatch) -> DirectoryNameNotice:
    before = _directory_edition(patch)
    content = DirectoryContent.objects.create(
        scope="realtime", content_sha256="b" * 64, entry_count=1, keyed_entry_count=1
    )
    after = DirectoryEdition.objects.create(
        scope="realtime",
        content=content,
        previous_edition=before,
        acquired_at=NOW,
        published_at=NOW,
        content_changed=True,
    )
    return DirectoryNameNotice.objects.create(
        scope="realtime",
        edition=after,
        previous_edition=before,
        provider_plant_id=7,
        previous_name="First",
        new_name="Second",
        recorded_at=NOW,
    )


def _market_price(_patch: pytest.MonkeyPatch) -> MarketPrice:
    return MarketPrice.objects.create(
        series="day_ahead", starts_at=NOW, publication=1, price=0, first_seen_at=NOW
    )


def _market_price_feed(_patch: pytest.MonkeyPatch) -> MarketPriceFeed:
    return MarketPriceFeed.objects.create(series="day_ahead", available_at=NOW)


def _directory_refresh(_patch: pytest.MonkeyPatch) -> DirectoryRefresh:
    return DirectoryRefresh.objects.create(scope="realtime", requested_at=NOW, available_at=NOW)


def _eic_verification(monkeypatch: pytest.MonkeyPatch) -> EicVerification:
    proposal = _plant_code_proposal(monkeypatch)
    return EicVerification.objects.create(
        lookup=proposal,
        operator=User.objects.create(username="operator", is_staff=True, is_superuser=True),
        action="connect",
        expected_eic=proposal.eic,
        provider_plant_id=1,
        requested_at=NOW,
    )


def _market_account(monkeypatch: pytest.MonkeyPatch) -> MarketAccount:
    return MarketAccount.objects.get_or_create(pk=1)[0]


def _market_dispatch_cleanup(monkeypatch: pytest.MonkeyPatch) -> MarketDispatchCleanup:
    return MarketDispatchCleanup.objects.create(
        kind=MarketDispatchKind.PUBLICATION, work_id=1, dispatched_at=NOW
    )


def _epias_job(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    return _epias_snapshot(monkeypatch).job


def _plant_submission(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    system = make_system()
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=plant_today(), name="Plant"),
        Values(1, 1, mounting_type="fixed"),
    )
    return PlantSubmission.objects.get(plant=plant)


def _plant_configuration(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    return PlantConfiguration.objects.get(plant=make_plant(monkeypatch)[1])


def _stream(_patch: pytest.MonkeyPatch) -> OfficialResource:
    return OfficialResource.objects.create(uevcb_eic="40W000000000841Z", opened_at=NOW)


def _request(_patch: pytest.MonkeyPatch) -> OfficialRequest:
    return OfficialRequest.objects.create(
        product="plant_list",
        purpose="catalogue",
        scope_key="plants",
        target_date=NOW.date(),
        available_at=NOW,
    )


def _attempt(patch: pytest.MonkeyPatch) -> OfficialAttempt:
    return OfficialAttempt.objects.create(request=_request(patch), started_at=NOW)


def _edition(patch: pytest.MonkeyPatch) -> OfficialEdition:
    return OfficialEdition.objects.create(
        product="plant_list",
        target_date=NOW.date(),
        scope_key="plants",
        edition_number=1,
        attempt=_attempt(patch),
        content_sha256="a" * 64,
        page_count=1,
        page_digests=["b" * 64],
        coherence_proof="single_page",
        payload=[],
        retrieved_at=NOW,
    )


def _incident_row(patch: pytest.MonkeyPatch) -> OfficialIncident:
    attempt = _attempt(patch)
    return OfficialIncident.objects.create(
        product="plant_list",
        target_date=NOW.date(),
        scope_key="plants",
        kind="response_changed",
        first_attempt=attempt,
        last_attempt=attempt,
        opened_at=NOW,
        last_seen_at=NOW,
        last_error="invalid_epias_schema",
    )


def _official_schedule_mapping(monkeypatch: pytest.MonkeyPatch) -> OfficialScheduleMapping:
    system, plant = make_plant(monkeypatch)
    return OfficialScheduleMapping.objects.create(
        plant=plant, starts_on=NOW.date(), configured_by=system.admin
    )


def _schedule_receipt(monkeypatch: pytest.MonkeyPatch) -> ScheduleReceipt:
    mapping = _official_schedule_mapping(monkeypatch)
    return ScheduleReceipt.objects.create(
        knowledge=ScheduleKnowledge.objects.filter(plant=mapping.plant).latest("pk"),
        mapping=mapping,
        target_date=NOW.date(),
        completeness="incomplete",
        outcome="partial",
        proof_kind="unproven",
        retrieved_at=NOW,
    )


def _official_schedule_basis(monkeypatch: pytest.MonkeyPatch) -> OfficialScheduleBasis:
    mapping = _official_schedule_mapping(monkeypatch)
    assert mapping.configured_by is not None
    return OfficialScheduleBasis.objects.create(
        mapping=mapping,
        starts_on=mapping.starts_on,
        measurement_basis=MeasurementBasis.NET_EXPORT,
        confirmed_by=mapping.configured_by,
        confirmed_at=NOW,
    )


def _official_schedule_job(monkeypatch: pytest.MonkeyPatch) -> OfficialScheduleJob:
    mapping = _official_schedule_mapping(monkeypatch)
    return OfficialScheduleJob.objects.create(
        mapping=mapping, target_date=mapping.starts_on, available_at=NOW
    )


def _official_schedule_discovery_job(
    monkeypatch: pytest.MonkeyPatch,
) -> ScheduleDiscoveryJob:
    connection = connected(monkeypatch)[2]
    revision = EpiasConnectionRevision.objects.get(
        connection=connection, revision=connection.revision
    )
    return ScheduleDiscoveryJob.objects.create(connection_revision=revision, available_at=NOW)


def _production_plan(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    system, plant = make_plant(monkeypatch)
    return PlantProductionPlan.objects.create(
        plant=plant,
        target_date=NOW.date(),
        decision_at=NOW - timedelta(days=1),
        measurement_basis=MeasurementBasis.NET_EXPORT,
        source=ProductionPlanSource.COMPANY,
        source_version="schedule-1",
        recorded_by=system.member,
    )


def _production_import(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    system, plant = make_plant(monkeypatch)
    return ProductionImport.objects.create(
        plant=plant,
        import_key=uuid4(),
        file_sha256="a" * 64,
        file_name="meter.csv",
        unit=ProductionImportUnit.MWH,
        interval_minutes=60,
        measurement_basis=MeasurementBasis.NET_EXPORT,
        imported_by=system.member,
    )


def _sensor_reading(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    production_import = _production_import(monkeypatch)
    assert isinstance(production_import, ProductionImport)
    return PlantSensorReading.objects.create(
        plant=production_import.plant,
        production_import=production_import,
        quantity=SensorQuantity.LIGHT,
        plane=LightPlane.UNKNOWN,
        starts_at=NOW,
        interval_minutes=15,
        value=500,
    )


def _import_job(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    system, plant = make_plant(monkeypatch)
    return ProductionImportJob.objects.create(
        plant=plant,
        configuration=plant.current_configuration,
        actor=system.member,
        measurement_basis="net_export",
        code_run=0,
        capacity_revision=1,
        file_name="test.csv",
        file_format="csv",
        file_sha256="a" * 64,
        file_bytes=b"x",
        file_size=1,
        cutoff_at=NOW,
        available_at=NOW,
        expires_at=NOW + timedelta(days=1),
    )


def _observation(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    system, plant = make_plant(monkeypatch)
    configuration = PlantConfiguration.objects.get(plant=plant)
    return ProductionObservation.objects.create(
        plant=plant,
        configuration=configuration,
        measurement_basis=configuration.measurement_basis,
        starts_at=NOW - timedelta(hours=1),
        ends_at=NOW,
        energy_mwh=1,
        source="meter",
        recorded_by=system.member,
    )


def _calibration_run(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    system, plant = make_provider_plant(monkeypatch)
    return CalibrationRun.objects.create(
        plant=plant,
        configuration=PlantConfiguration.objects.get(plant=plant),
        binding=system.binding,
        requested_by=system.member,
        window_start=NOW.date() - timedelta(days=7),
        window_end=NOW.date() - timedelta(days=1),
        cutoff_at=NOW,
    )


def _plant_event(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    return PlantEvent.objects.filter(plant=make_plant(monkeypatch)[1]).earliest("pk")


def _plant_capacity(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    return capacity_of(make_plant(monkeypatch)[1])


def _plant_capacity_row(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    return PlantCapacityRow.objects.filter(
        capacity=capacity_of(make_plant(monkeypatch)[1])
    ).earliest("pk")


def _plant_capacity_array(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    return PlantCapacityArray.objects.filter(
        row__capacity=capacity_of(make_plant(monkeypatch)[1])
    ).earliest("pk")


def _plant_regime(monkeypatch: pytest.MonkeyPatch) -> PlantRegime:
    system, plant = make_plant(monkeypatch)
    return PlantRegime.objects.create(
        plant=plant,
        revision=1,
        recorded_at=NOW,
        actor=system.member,
        origin="workspace",
    )


def _plant_regime_row(monkeypatch: pytest.MonkeyPatch) -> PlantRegimeRow:
    regime = _plant_regime(monkeypatch)
    return PlantRegimeRow.objects.create(
        regime=regime,
        plant=regime.plant,
        entry=1,
        first_day=NOW.date(),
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


def _plant_consumption_site(monkeypatch: pytest.MonkeyPatch) -> PlantConsumptionSite:
    row = _plant_regime_row(monkeypatch)
    return PlantConsumptionSite.objects.create(
        regime_row=row,
        plant=row.plant,
        position=1,
        name="Main Factory",
        field_sources={"name": "declared"},
    )


def _plant_regime_evidence(monkeypatch: pytest.MonkeyPatch) -> PlantRegimeEvidence:
    system, plant = make_plant(monkeypatch)
    return PlantRegimeEvidence.objects.create(
        plant=plant,
        kind="epdk_licence",
        reference="EU-1",
        note="",
        checked_by=system.admin,
        checked_at=NOW,
    )


def _plant_method_facts(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    system, plant = make_plant(monkeypatch)
    return enroll(system, plant, monkeypatch)


def _withdrawal_impact(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    from pyracast.hosted_weather.models import HostedRunWithdrawal
    from tests.support.retrospective import held_issue, held_run

    system, plant = make_plant(monkeypatch)
    issue = held_issue(enroll(system, plant, monkeypatch))
    run = held_run(SLOT.replace(hour=0, minute=0), fetched_at=SLOT)
    withdrawal = HostedRunWithdrawal.objects.create(
        run=run,
        actor=system.admin,
        withdrawn_at=SLOT,
        reason="Unusable",
        replacement_state="explicit_gap_no_feed",
    )
    return WithdrawalIssueImpact.objects.create(
        plant=plant,
        withdrawal=withdrawal,
        recorded_issue_id=issue.pk,
        issue_origin=issue.origin,
        slot_at=issue.slot_at,
        target_date=issue.target_date,
        usage_kind="target_weather",
        mail_status="none",
    )


def _method_issue(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    system, plant = make_plant(monkeypatch)
    return MethodIssue.objects.create(
        plant=plant,
        capacity=capacity_of(plant),
        facts=enroll(system, plant, monkeypatch),
        version=VERSION,
        slot_at=SLOT,
        reference_at=SLOT,
        target_date=SLOT.date(),
        cutoff_at=SLOT,
        issued_at=SLOT,
        mode="paid",
        status=MethodIssueStatus.METHOD_ERROR,
    )


def _method_issue_version(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    system, plant = make_plant(monkeypatch)
    capacity = capacity_of(plant)
    issue = MethodIssue.objects.create(
        plant=plant,
        capacity=capacity,
        configuration=plant.current_configuration,
        facts=enroll(system, plant, monkeypatch),
        version=VERSION,
        slot_at=SLOT,
        reference_at=SLOT,
        target_date=SLOT.date(),
        cutoff_at=SLOT,
        issued_at=SLOT,
        mode="paid",
        origin="live",
        status=MethodIssueStatus.ISSUED,
        payloads={},
        steps=[],
        outage_scenarios={},
    )
    return MethodIssueVersion.objects.create(
        issue=issue,
        plant=plant,
        capacity=capacity,
        version_number=1,
        call_fingerprint="a" * 64,
        day_fingerprint="b" * 64,
        incident_revision_ids=[],
        reason=IssueVersionReason.OUTAGE_RECORD,
        calculated_at=SLOT,
        committed_at=SLOT,
        inputs={},
        diagnostics={},
        payloads={},
        steps=[],
    )


def _method_issue_refusal(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    system, plant = make_plant(monkeypatch)
    issue = MethodIssue.objects.create(
        plant=plant,
        capacity=capacity_of(plant),
        configuration=plant.current_configuration,
        facts=enroll(system, plant, monkeypatch),
        version=VERSION,
        slot_at=SLOT,
        reference_at=SLOT,
        target_date=SLOT.date(),
        cutoff_at=SLOT,
        issued_at=SLOT,
        mode="paid",
        origin="live",
        status=MethodIssueStatus.ISSUED,
        payloads={},
        steps=[],
        outage_scenarios={},
    )
    return MethodIssueRefusal.objects.create(
        issue=issue,
        plant=plant,
        call_fingerprint="a" * 64,
        day_fingerprint="b" * 64,
        reason=ForecastUpdateRefusalReason.WEATHER_WITHDRAWN,
        recorded_at=SLOT,
    )


def _forecast_update_state(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    _system, plant = make_plant(monkeypatch)
    return ForecastUpdateState.objects.create(
        plant=plant,
        reference_at=SLOT,
        slot_at=SLOT,
        call_scope=ForecastUpdateCallScope.AHEAD,
        lane=ForecastUpdateLane.FORWARD,
        priority_band=0,
        focus_date=SLOT.date(),
        automatic_candidate=True,
        target_call_fingerprint="a" * 64,
        due_since=SLOT,
        status=ForecastUpdateStatus.PENDING,
        available_at=SLOT,
    )


def _published_series(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    system, plant = make_plant(monkeypatch)
    return PublishedSeries.objects.create(
        plant=plant,
        series=VERSION,
        first_day=SLOT.date(),
        recorded_at=SLOT,
        actor=system.admin,
        reason="Publish the method series",
    )


def _plant_incident(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    system, plant = make_plant(monkeypatch)
    return incident(system, plant, NOW - timedelta(hours=2), None)


def _reminder_schedule(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    return configured()[1]


def _notification_delivery(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    return ready()


def _reminder_recipient(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    return ReminderRecipient.objects.get(schedule=configured()[1])


def _member_role(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    system, schedule = configured()
    return chosen(schedule, system.member, RecipientRole.TO)


def _delivery_recipient(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    return DeliveryRecipient.objects.get(delivery=ready())


def _outbound_mail(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    system = make_system()
    invite_workspace_member(Member(system.member), system.tenant.pk, "guest@example.com")
    return OutboundMail.objects.get()


def _prepared_delivery(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    delivery = ready()
    delivery.prepared_message = {
        "format": PreparedMessageFormat.PLAIN,
        "subject": "Pyracast forecast unavailable",
        "body": "Tomorrow's saved forecast could not be prepared.",
    }
    delivery.forecast_kind, delivery.prepared_at = PreparedMessageKind.UNAVAILABLE, NOW
    delivery.save(update_fields=("prepared_message", "forecast_kind", "prepared_at"))
    return delivery


def _issued_delivery(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    from pyracast.notifications.reminder_slot import slot_days
    from pyracast.notifications.scheduler import enqueue_due
    from tests.support.method_email import enroll_reminder, issue
    from tests.support.notifications import SLOT

    system, _ = configured()
    facts = enroll_reminder(system, monkeypatch)
    (delivery_id,) = enqueue_due(SLOT)
    delivery = NotificationDelivery.objects.select_related("schedule__region").get(pk=delivery_id)
    today, tomorrow = slot_days(delivery)
    delivery.today_issue = issue(facts, today, delivery.scheduled_for - timedelta(days=1), 50)
    delivery.method_issue = issue(facts, tomorrow, delivery.scheduled_for - timedelta(hours=1), 60)
    delivery.save(update_fields=("today_issue", "method_issue"))
    return delivery


def _outage_candidate(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    _, plant = make_plant(monkeypatch)
    start = NOW - timedelta(hours=2)
    return OutageCandidate.objects.create(
        plant=plant,
        kind="short_stop",
        status="ongoing",
        priority="red",
        starts_at=start,
        observed_through=NOW,
        tracked_from=start,
        tracked_through=NOW,
        actual_mwh=0.0,
        expected_mwh=4.0,
        severity=1.0,
        evidence={},
        evidence_start=start,
        evidence_end=NOW,
        evaluated_at=NOW,
        algorithm_version="test-v1",
    )


def _stop_decision(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    _, plant = make_plant(monkeypatch)
    return StopDecision.objects.create(
        plant=plant,
        starts_at=NOW - timedelta(hours=2),
        ends_at=NOW,
        still_standing=False,
        verdict="price",
        evidence={},
        engine_version="test-v1",
        decided_at=NOW,
    )


def _outage_scan(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    _, plant = make_plant(monkeypatch)
    configuration = plant.current_configuration
    assert configuration is not None
    return OutageDetectionScan.objects.create(
        plant=plant, configuration=configuration, next_scan_at=NOW
    )


def _outage_scan_unresolved(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    _, plant = make_plant(monkeypatch)
    configuration = plant.current_configuration
    assert configuration is not None
    return OutageDetectionScan.objects.create(
        plant=plant,
        configuration=configuration,
        next_scan_at=NOW,
        reference_unresolved_reason=OutageReferenceUnresolvedReason.FIT_NOT_ESTABLISHED,
        reference_unresolved_configuration=configuration,
        reference_unresolved_models={
            OutageReferenceSource.SATELLITE: "dwd_sis_europe_africa_v4/horizontal-irradiance-v1"
        },
        reference_unresolved_at=NOW,
    )


def _outage_reference_decision(monkeypatch: pytest.MonkeyPatch) -> models.Model:
    _, plant = make_plant(monkeypatch)
    configuration = plant.current_configuration
    assert configuration is not None
    return OutageReferenceDecision.objects.bulk_create(
        [
            OutageReferenceDecision(configuration=configuration, source=source, evidence={})
            for source in OutageReferenceSource
        ]
    )[0]


STORED_VOCABULARIES = (
    StoredVocabulary(MeterCollection, "source_kind", _feed, published=False),
    StoredVocabulary(MeterCollection, "status", _feed, published=False),
    StoredVocabulary(MeterPeriod, "coverage_state", _period, published=False),
    StoredVocabulary(MeterRequirement, "reason", _requirement, published=False),
    StoredVocabulary(MeterRequirement, "status", _requirement, published=False),
    StoredVocabulary(MeterRequirement, "last_error", _requirement, published=False),
    StoredVocabulary(MeterRequirement, "last_call", _requirement, published=False),
    StoredVocabulary(MeterTransmission, "call_kind", _transmission, published=False),
    StoredVocabulary(MeterTransmission, "status", _transmission, published=False),
    StoredVocabulary(MeterTransmission, "outcome_code", _transmission, published=False),
    StoredVocabulary(MeterIncident, "fault_kind", _incident, published=False),
    StoredVocabulary(MeterSubscription, "source_kind", _subscription, published=False),
    StoredVocabulary(OfficialResource, "state", _stream, published=False),
    StoredVocabulary(OfficialResource, "reopen_origin", _stream, published=False),
    StoredVocabulary(OfficialRequest, "product", _request, published=False),
    StoredVocabulary(OfficialRequest, "purpose", _request, published=False),
    StoredVocabulary(OfficialRequest, "status", _request, published=False),
    StoredVocabulary(OfficialRequest, "last_call", _request, published=False),
    StoredVocabulary(OfficialEdition, "product", _edition, published=False),
    StoredVocabulary(OfficialEdition, "coherence_proof", _edition, published=False),
    StoredVocabulary(OfficialAttempt, "status", _attempt, published=False),
    StoredVocabulary(OfficialAttempt, "last_call", _attempt, published=False),
    StoredVocabulary(OfficialIncident, "product", _incident_row, published=False),
    StoredVocabulary(OfficialIncident, "status", _incident_row, published=False),
    StoredVocabulary(OfficialIncident, "kind", _incident_row, published=False),
    StoredVocabulary(OfficialIncident, "last_call", _incident_row, published=False),
    StoredVocabulary(SupportVisit, "closing", _support_visit, published=False),
    StoredVocabulary(Membership, "role", _membership),
    StoredVocabulary(WorkspaceInvitation, "role", _invitation),
    StoredVocabulary(WorkspaceInvitation, "delivery_status", _invitation, retired=("accepted",)),
    StoredVocabulary(WorkspaceInvitation, "revoked_reason", _invitation, published=False),
    StoredVocabulary(UserLanguagePreference, "language", _language),
    StoredVocabulary(Region, "status", _region),
    StoredVocabulary(RegionLocationChangeRequest, "status", _location_change),
    StoredVocabulary(
        AuditEvent,
        "action",
        _audit_event,
        retired=("approved", "rejected", "suspended", "binding_validated"),
    ),
    StoredVocabulary(ProviderAccount, "provider", _account, published=False),
    StoredVocabulary(SiteBinding, "power_basis", _binding),
    StoredVocabulary(SiteBinding, "health", _binding),
    StoredVocabulary(ChangeRequest, "kind", _production_request),
    StoredVocabulary(ChangeRequest, "status", _production_request),
    StoredVocabulary(ProductionChangeItem, "action", _production_item),
    StoredVocabulary(ProductionChangeItem, "quality", _production_item),
    StoredVocabulary(
        ProductionChangeItem, "baseline_source_kind", _production_item, retired=("provider",)
    ),
    StoredVocabulary(IncidentChange, "action", _incident_change),
    StoredVocabulary(IncidentChange, "kind", _incident_change),
    StoredVocabulary(IncidentChange, "effect", _incident_change),
    StoredVocabulary(DispatcherStatus, "phase", _dispatcher_status),
    StoredVocabulary(CollectionJob, "endpoint", _collection_job),
    StoredVocabulary(CollectionJob, "status", _collection_job),
    StoredVocabulary(
        CollectionJob, "last_error", _collection_job, retired=("old_worker", "provider_timeout")
    ),
    StoredVocabulary(RequestAttempt, "purpose", _request_attempt, retired=("operator",)),
    StoredVocabulary(RequestAttempt, "outcome", _request_attempt),
    StoredVocabulary(ForecastSnapshot, "source_kind", _forecast_snapshot),
    StoredVocabulary(DirectoryContent, "scope", _directory_content, published=False),
    StoredVocabulary(DirectoryEntry, "scope", _directory_entry, published=False),
    StoredVocabulary(DirectoryEdition, "scope", _directory_edition, published=False),
    StoredVocabulary(DirectoryNameNotice, "scope", _directory_notice, published=False),
    StoredVocabulary(DirectoryHead, "scope", _directory_head, published=False),
    StoredVocabulary(DirectoryRefresh, "scope", _directory_refresh, published=False),
    StoredVocabulary(DirectoryRefresh, "status", _directory_refresh, published=False),
    StoredVocabulary(DirectoryRefresh, "last_call", _directory_refresh, published=False),
    StoredVocabulary(DirectoryRefresh, "last_error", _directory_refresh, published=False),
    StoredVocabulary(MarketPrice, "series", _market_price, published=False),
    StoredVocabulary(MarketPriceFeed, "series", _market_price_feed, published=False),
    StoredVocabulary(PlantCodeProposal, "outcome", _plant_code_proposal, published=False),
    StoredVocabulary(PlantCodeProposal, "origin", _plant_code_proposal, published=False),
    StoredVocabulary(PlantCodeProposal, "accepted_origin", _plant_code_proposal, published=False),
    StoredVocabulary(
        PlantCodeProposal, "resolution", _retired_plant_code_proposal, published=False
    ),
    StoredVocabulary(
        EpiasConnection, "disconnect_cause", _epias_connection_disabled, published=False
    ),
    StoredVocabulary(EpiasMeterEvidence, "entry_kind", _meter_evidence, published=False),
    StoredVocabulary(EpiasMeterEvidence, "source", _meter_evidence, published=False),
    StoredVocabulary(EpiasMeterEvidence, "outcome", _meter_evidence, published=False),
    StoredVocabulary(
        EpiasMeterEvidence, "local_replacement_reason", _meter_evidence, published=False
    ),
    StoredVocabulary(EicVerification, "action", _eic_verification, published=False),
    StoredVocabulary(EpiasCollectionJob, "last_call", _epias_job, published=False),
    StoredVocabulary(MarketAccount, "last_call", _market_account, published=False),
    StoredVocabulary(MarketDispatchCleanup, "kind", _market_dispatch_cleanup, published=False),
    StoredVocabulary(
        ScheduleDiscoveryJob, "last_call", _official_schedule_discovery_job, published=False
    ),
    StoredVocabulary(EpiasCollectionJob, "source_kind", _epias_job, published=False),
    StoredVocabulary(EpiasCollectionJob, "status", _epias_job, published=False, retired=("retry",)),
    StoredVocabulary(
        EpiasCollectionJob, "last_error", _epias_job, published=False, retired=("upstream_error",)
    ),
    *(
        StoredVocabulary(
            MeterRequest, field, lambda patch: _meter_receipt(patch).request, published=False
        )
        for field in ("provider", "product")
    ),
    *(
        StoredVocabulary(MeterEdition, field, _meter_edition, published=False)
        for field in ("provider", "product", "energy_unit")
    ),
    StoredVocabulary(MeterSend, "call_kind", _meter_send, published=False),
    StoredVocabulary(MeterReceipt, "call_name", _meter_receipt, published=False),
    StoredVocabulary(MeterReceipt, "outcome", _meter_receipt, published=False),
    StoredVocabulary(EpiasSnapshot, "source_kind", _epias_snapshot, published=False),
    StoredVocabulary(OfficialScheduleJob, "status", _official_schedule_job, published=False),
    StoredVocabulary(OfficialScheduleJob, "last_error", _official_schedule_job, published=False),
    StoredVocabulary(OfficialScheduleJob, "last_call", _official_schedule_job, published=False),
    StoredVocabulary(
        ScheduleDiscoveryJob, "status", _official_schedule_discovery_job, published=False
    ),
    StoredVocabulary(
        ScheduleDiscoveryJob,
        "last_error",
        _official_schedule_discovery_job,
        published=False,
    ),
    StoredVocabulary(OfficialScheduleMapping, "measurement_basis", _official_schedule_mapping),
    StoredVocabulary(
        OfficialScheduleMapping, "source", _official_schedule_mapping, published=False
    ),
    StoredVocabulary(ScheduleReceipt, "completeness", _schedule_receipt, published=False),
    StoredVocabulary(ScheduleReceipt, "outcome", _schedule_receipt, published=False),
    StoredVocabulary(ScheduleReceipt, "proof_kind", _schedule_receipt, published=False),
    StoredVocabulary(OfficialScheduleBasis, "measurement_basis", _official_schedule_basis),
    StoredVocabulary(PlantSubmission, "measurement_basis", _plant_submission),
    StoredVocabulary(PlantConfiguration, "measurement_basis", _plant_configuration),
    StoredVocabulary(PlantCapacityRow, "storage_coupling", _plant_capacity_row),
    StoredVocabulary(PlantCapacityArray, "placement", _plant_capacity_array),
    StoredVocabulary(PlantCapacityArray, "mount", _plant_capacity_array),
    StoredVocabulary(PlantCapacityArray, "thermal_class", _plant_capacity_array),
    StoredVocabulary(PlantProductionPlan, "measurement_basis", _production_plan),
    StoredVocabulary(PlantProductionPlan, "source", _production_plan),
    StoredVocabulary(ProductionImportJob, "measurement_basis", _import_job, published=True),
    StoredVocabulary(ProductionImportJob, "status", _import_job, published=False),
    StoredVocabulary(ProductionImportJob, "file_format", _import_job, published=False),
    StoredVocabulary(ProductionImportJob, "file_unit", _import_job, published=False),
    StoredVocabulary(ProductionImportJob, "stop_reason", _import_job, published=False),
    StoredVocabulary(ProductionImport, "unit", _production_import, published=False),
    StoredVocabulary(ProductionImport, "measurement_basis", _production_import),
    StoredVocabulary(PlantSensorReading, "quantity", _sensor_reading, published=False),
    StoredVocabulary(PlantSensorReading, "plane", _sensor_reading, published=False),
    StoredVocabulary(PlantSensorReading, "mark", _sensor_reading, published=False),
    StoredVocabulary(ProductionObservation, "measurement_basis", _observation),
    StoredVocabulary(ProductionObservation, "quality", _observation),
    StoredVocabulary(CalibrationRun, "status", _calibration_run, published=False),
    StoredVocabulary(
        CalibrationRun, "last_error", _calibration_run, published=False, retired=("ValueError",)
    ),
    StoredVocabulary(CalibrationRun, "assessment", _calibration_run, published=False),
    StoredVocabulary(PlantEvent, "action", _plant_event),
    StoredVocabulary(PlantCapacity, "origin", _plant_capacity, published=False),
    StoredVocabulary(PlantRegime, "origin", _plant_regime, published=False),
    StoredVocabulary(PlantRegimeRow, "licence_kind", _plant_regime_row),
    StoredVocabulary(PlantRegimeRow, "seller", _plant_regime_row),
    StoredVocabulary(PlantRegimeRow, "scheme", _plant_regime_row),
    StoredVocabulary(PlantRegimeRow, "grid_level", _plant_regime_row),
    StoredVocabulary(PlantConsumptionSite, "subscriber_group", _plant_consumption_site),
    StoredVocabulary(PlantConsumptionSite, "voltage_level", _plant_consumption_site),
    StoredVocabulary(PlantConsumptionSite, "tariff_time_structure", _plant_consumption_site),
    StoredVocabulary(PlantRegimeEvidence, "kind", _plant_regime_evidence, published=False),
    StoredVocabulary(WithdrawalIssueImpact, "mail_status", _withdrawal_impact, published=False),
    StoredVocabulary(WithdrawalIssueImpact, "usage_kind", _withdrawal_impact, published=False),
    StoredVocabulary(WithdrawalIssueImpact, "issue_origin", _withdrawal_impact, published=False),
    StoredVocabulary(PlantMethodFacts, "origin", _plant_method_facts, published=False),
    StoredVocabulary(MethodIssue, "version", _method_issue, published=False),
    StoredVocabulary(MethodIssue, "mode", _method_issue, published=False),
    StoredVocabulary(MethodIssue, "origin", _method_issue, published=False),
    StoredVocabulary(MethodIssue, "status", _method_issue, published=False),
    StoredVocabulary(MethodIssueVersion, "reason", _method_issue_version, published=False),
    StoredVocabulary(MethodIssueRefusal, "reason", _method_issue_refusal, published=False),
    StoredVocabulary(ForecastUpdateState, "call_scope", _forecast_update_state, published=False),
    StoredVocabulary(ForecastUpdateState, "lane", _forecast_update_state, published=False),
    StoredVocabulary(ForecastUpdateState, "status", _forecast_update_state, published=False),
    StoredVocabulary(PublishedSeries, "series", _published_series, published=False),
    StoredVocabulary(PlantIncident, "kind", _plant_incident),
    StoredVocabulary(PlantIncident, "effect", _plant_incident),
    StoredVocabulary(OutageCandidate, "kind", _outage_candidate),
    StoredVocabulary(OutageCandidate, "status", _outage_candidate),
    StoredVocabulary(OutageCandidate, "priority", _outage_candidate),
    StoredVocabulary(OutageCandidate, "review_status", _outage_candidate),
    StoredVocabulary(StopDecision, "verdict", _stop_decision, published=False),
    StoredVocabulary(OutageDetectionScan, "data_status", _outage_scan, published=False),
    StoredVocabulary(
        OutageDetectionScan,
        "reference_unresolved_reason",
        _outage_scan_unresolved,
        published=False,
    ),
    StoredVocabulary(
        OutageReferenceDecision, "source", _outage_reference_decision, published=False
    ),
    StoredVocabulary(ReminderSchedule, "language", _reminder_schedule),
    StoredVocabulary(ReminderSchedule, "updates", _reminder_schedule),
    StoredVocabulary(ReminderRecipient, "role", _reminder_recipient),
    StoredVocabulary(ReminderMemberRole, "role", _member_role),
    StoredVocabulary(DeliveryRecipient, "role", _delivery_recipient),
    StoredVocabulary(
        NotificationDelivery,
        "gate",
        _notification_delivery,
        published=False,
        enumeration=ForecastUpdateGate,
    ),
    StoredVocabulary(
        NotificationDelivery,
        "update_decision_reason",
        _notification_delivery,
        published=False,
        enumeration=ForecastUpdateMailReason,
    ),
    StoredVocabulary(NotificationDelivery, "status", _notification_delivery),
    StoredVocabulary(NotificationDelivery, "language", _notification_delivery),
    StoredVocabulary(
        NotificationDelivery, "last_error", _notification_delivery, retired=("smtp_failure",)
    ),
    StoredVocabulary(
        NotificationDelivery,
        "prepared_message",
        _prepared_delivery,
        retired=("html",),
        key="format",
        enumeration=PreparedMessageFormat,
    ),
    StoredVocabulary(NotificationDelivery, "forecast_kind", _prepared_delivery),
    StoredVocabulary(
        NotificationDelivery,
        "today_update_status",
        _issued_delivery,
        published=False,
        enumeration=ForecastMailUpdateStatus,
    ),
    StoredVocabulary(
        NotificationDelivery,
        "tomorrow_update_status",
        _issued_delivery,
        published=False,
        enumeration=ForecastMailUpdateStatus,
    ),
    StoredVocabulary(OutboundMail, "kind", _outbound_mail, published=False),
    StoredVocabulary(OutboundMail, "status", _outbound_mail, published=False),
    StoredVocabulary(OutboundMail, "language", _outbound_mail),
    StoredVocabulary(OutboundMail, "last_error", _outbound_mail, published=False),
)


def _create_account(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], object]:
    administrator = User.objects.create(username="platform", is_superuser=True, is_staff=True)
    return lambda provider: create_account(
        administrator,
        provider=provider,
        external_account_id="vocabulary",
        authorization_reference="contract",
    )


def _configure_binding(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], object]:
    system = with_provider_site(make_system())
    return lambda basis: configure_binding(
        system.admin,
        system.region.pk,
        provider_account_id=system.account.pk,
        site_id="other-site",
        capacity_kw=2,
        power_basis=basis,
        capacity_semantics_verified=True,
    )


def _review_decision(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], object]:
    system = make_system()
    return lambda decision: decide_review(
        system.admin, system.region.pk, decision, reason="A review reason."
    )


def _save_language(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], object]:
    user = User.objects.create(username="reader")
    return lambda language: save_user_language(user, cast(Any, language))


def _submit_incident(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], object]:
    case = make_request_case(monkeypatch)
    return lambda action: submit_incident(
        *case.scope(case.proposer),
        action=action,
        idempotency_key=uuid4(),
        reason="Observed equipment outage",
        values=incident_values(),
    )


def _submit_change(monkeypatch: pytest.MonkeyPatch) -> Callable[..., object]:
    case = make_request_case(monkeypatch)
    configuration = case.plant.current_configuration_id
    assert configuration is not None
    return lambda **values: submit_production(
        *case.scope(case.proposer),
        configuration_id=configuration,
        unit="kWh",
        changes=[
            ProductionChange(NOW - timedelta(hours=1), NOW, None, energy=Decimal(1), **values)
        ],
        reason="Verified meter reading",
        idempotency_key=uuid4(),
    )


def _submit_production(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], object]:
    submit = _submit_change(monkeypatch)
    return lambda action: submit(action=action)


def _submit_production_quality(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], object]:
    submit = _submit_change(monkeypatch)
    return lambda quality: submit(action="set", quality=quality)


def _submit_incident_kind(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], object]:
    case = make_request_case(monkeypatch)
    return lambda kind: submit_incident(
        *case.scope(case.proposer),
        action="create",
        idempotency_key=uuid4(),
        reason="Observed equipment outage",
        values={**incident_values(), "kind": kind},
    )


def _create_plant(monkeypatch: pytest.MonkeyPatch) -> Callable[..., object]:
    system = make_system()

    def create(*, mounting_type: str = "fixed", measurement_basis: str = "net_export") -> Plant:
        return create_plant(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            PlantParameters(
                name="Plant",
                production_start=plant_today(),
                measurement_basis=measurement_basis,
            ),
            Values(1, 1, mounting_type=mounting_type),
        )

    return create


def _measurement_basis(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], object]:
    create = _create_plant(monkeypatch)
    return lambda basis: create(measurement_basis=basis)


def _mounting_type(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], object]:
    create = _create_plant(monkeypatch)
    return lambda mounting: create(mounting_type=mounting)


def _import_observation(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], object]:
    system, plant = make_provider_plant(monkeypatch)
    configuration = plant.current_configuration_id
    assert configuration is not None
    end = NOW - timedelta(days=1)
    saved_actuals(system, end.date())
    return lambda quality: enter_observations(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        configuration_id=configuration,
        unit="MWh",
        observations=[
            ObservationInput(end - timedelta(hours=1), end, Decimal(1), quality, "meter")
        ],
    )


def _save_incident(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], object]:
    system, plant = make_plant(monkeypatch)
    return lambda kind: save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        **{**incident_values(), "kind": kind},
    )


def _record_open_loss_answer(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], object]:
    system, plant = make_plant(monkeypatch)
    loss = save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="panels",
        title="Panels reduced",
        notes="",
        starts_at=local_day_bounds(NOW.date(), system.region.timezone)[0],
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=100,
    )
    return lambda question: record_open_loss_answer(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=loss.pk,
        expected_revision=1,
        question=question,
        previous_answer_id=None,
    )


def _configure_reminders(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], object]:
    system = make_system(approved=True)
    return lambda language: configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        enabled=True,
        recipients=["ops@example.test"],
        language=language,
        now=NOW,
    )


def _reserve_request(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], object]:
    account = with_provider_site(make_system()).account
    return lambda purpose: reserve_account_request(account, NOW, purpose=cast(Any, purpose))


PLANT_DATA: dict[str, object] = {
    "name": "Plant",
    "dc_capacity_mw": 1,
    "export_limit_mw": 1,
    "mounting_type": "fixed",
    "production_start": "2025-10-23",
}
OBSERVATION_DATA: dict[str, object] = {
    "starts_at": "2026-11-09T12:00:00Z",
    "ends_at": "2026-11-09T13:00:00Z",
    "energy": 1,
    "quality": "valid",
    "source": "meter",
}

INPUT_VOCABULARIES = (
    InputVocabulary(
        "provider",
        None,
        {"provider": "solcast", "external_account_id": "account", "api_key": "key"},
        "provider",
        _create_account,
        accepted="fixture",
        error="Invalid provider account identity.",
    ),
    InputVocabulary(
        "power_basis",
        None,
        {
            "provider_account_id": 1,
            "site_id": "site",
            "capacity_kw": 1,
            "capacity_semantics_verified": True,
            "installation_date": "2026-01-01",
        },
        "power_basis",
        _configure_binding,
        accepted="dc",
        error="An AC or DC power basis is required.",
    ),
    InputVocabulary(
        "review_decision",
        None,
        {"decision": "suspend"},
        "decision",
        _review_decision,
        accepted="reject",
        error="Choose a review decision.",
        rejected=(OUTSIDE, "approved", "pending"),
    ),
    InputVocabulary(
        "language",
        LanguageInput,
        {"language": "en"},
        "language",
        _save_language,
        accepted="tr",
        error="Something went wrong. Try again.",
    ),
    InputVocabulary(
        "incident_change_action",
        IncidentRequestInput,
        {"action": "create", "idempotency_key": str(uuid4())},
        "action",
        _submit_incident,
        accepted="create",
        error="Something went wrong. Try again.",
    ),
    InputVocabulary(
        "production_change_action",
        ProductionChangeRow,
        {
            "starts_at": "2026-11-09T12:00:00Z",
            "ends_at": "2026-11-09T13:00:00Z",
            "expected_revision_id": None,
            "action": "set",
            "energy": 1,
        },
        "action",
        _submit_production,
        accepted="set",
        error="Something went wrong. Try again.",
    ),
    InputVocabulary(
        "production_change_quality",
        ProductionChangeRow,
        {
            "starts_at": "2026-11-09T12:00:00Z",
            "ends_at": "2026-11-09T13:00:00Z",
            "expected_revision_id": None,
            "action": "set",
            "energy": 1,
            "quality": "valid",
        },
        "quality",
        _submit_production_quality,
        accepted="outage",
        error="Something went wrong. Try again.",
    ),
    InputVocabulary(
        "incident_change_kind",
        None,
        {},
        "kind",
        _submit_incident_kind,
        accepted="grid",
        error="Something went wrong. Try again.",
    ),
    InputVocabulary(
        "measurement_basis",
        PlantInput,
        PLANT_DATA,
        "measurement_basis",
        _measurement_basis,
        accepted="ac_generation",
        error="Choose a meter point.",
    ),
    InputVocabulary(
        "mounting_type",
        PlantInput,
        PLANT_DATA,
        "mounting_type",
        _mounting_type,
        accepted="tracking",
        error="Choose the panel mounting.",
    ),
    InputVocabulary(
        "observation_quality",
        ProductionChangeRow,
        OBSERVATION_DATA | {"expected_revision_id": None, "action": "set"},
        "quality",
        _import_observation,
        accepted="outage",
        error="Something went wrong. Try again.",
    ),
    InputVocabulary(
        "incident_kind",
        IncidentInput,
        {
            "kind": "inverter",
            "title": "Inverter outage",
            "starts_at": "2026-11-09T11:00:00Z",
            "effect": "plant_stopped",
        },
        "kind",
        _save_incident,
        accepted="grid",
        error="Something went wrong. Try again.",
    ),
    InputVocabulary(
        "open_loss_question",
        StillOpenInput,
        {
            "expected_revision": 1,
            "question": "still_so",
            "previous_answer_id": None,
        },
        "question",
        _record_open_loss_answer,
        accepted="still_so",
        error="Something went wrong. Try again.",
    ),
    InputVocabulary(
        "reminder_language",
        ReminderInput,
        {
            "enabled": True,
            "include_workspace_members": False,
            "language": "en",
            "recipients": [],
            "expected_revision": 0,
        },
        "language",
        _configure_reminders,
        accepted="tr",
        error="A supported reminder language is required.",
    ),
    InputVocabulary(
        "request_purpose",
        None,
        {},
        "purpose",
        _reserve_request,
        accepted="validation",
        error="Unknown request purpose.",
        rejected=(OUTSIDE, "operator"),
    ),
)

FREE_TEXT = frozenset(
    {
        ("accounts.Tenant", "name"),
        ("accounts.ServiceCursor", "scope"),
        ("accounts.WorkspaceInvitation", "email"),
        ("accounts.WorkspaceInvitation", "token_hash"),
        ("accounts.SupportVisit", "workspace"),
        ("accounts.SupportVisit", "reason"),
        ("accounts.SupportVisit", "session_digest"),
        ("accounts.SupportRead", "resource"),
        ("accounts.SupportChange", "method"),
        ("accounts.SupportChange", "resource"),
        ("accounts.AuthenticationCacheEntry", "cache_key"),
        ("regions.Region", "name"),
        ("regions.Region", "timezone"),
        ("regions.RegionLocationChangeRequest", "timezone"),
        ("regions.RegionLocationChangeRequest", "reason"),
        ("regions.RegionLocationChangeRequest", "decision_reason"),
        ("connections.ProviderAccount", "external_account_id"),
        ("connections.ProviderAccount", "encrypted_api_key"),
        ("connections.ProviderAccount", "api_key_fingerprint"),
        ("connections.ProviderAccount", "authorization_reference"),
        ("connections.SiteBinding", "site_id"),
        ("connections.SiteBinding", "settings_verification_reference"),
        ("connections.SiteBinding", "timezone"),
        ("change_requests.ChangeRequest", "reason"),
        ("change_requests.ChangeRequest", "payload_sha256"),
        ("change_requests.ChangeRequest", "decision_reason"),
        ("change_requests.ProductionChangeItem", "source"),
        ("change_requests.IncidentChange", "title"),
        ("change_requests.IncidentChange", "notes"),
        ("forecasts.HistoricalReferenceImport", "content_sha256"),
        ("forecasts.HistoricalReferenceImport", "source_name"),
        ("forecasts.ReferenceCapacityNormalization", "authorization_reference"),
        ("metering.DirectoryContent", "content_sha256"),
        ("metering.DirectoryEntry", "eic"),
        ("metering.DirectoryEntry", "match_eic"),
        ("metering.DirectoryEntry", "name"),
        ("metering.DirectoryEntry", "short_name"),
        ("metering.DirectoryRefresh", "last_call_status"),
        ("metering.DirectoryNameNotice", "eic"),
        ("metering.DirectoryNameNotice", "previous_name"),
        ("metering.DirectoryNameNotice", "new_name"),
        ("metering.PlantCodeProposal", "eic"),
        ("metering.PlantCodeProposal", "epias_name"),
        ("metering.PlantCodeProposal", "accepted_version"),
        ("metering.PlantCodeProposal", "offer_registered_name"),
        ("metering.PlantCodeProposal", "accepted_registered_name"),
        ("metering.PlantCodeProposal", "accepted_eic"),
        ("metering.EicVerification", "expected_eic"),
        ("metering.MeterCollection", "provider"),
        ("metering.MeterCollection", "timezone_name"),
        ("metering.MeterCollection", "eic"),
        ("metering.MeterCollection", "public_scope_key"),
        ("metering.MeterCollection", "contract_version"),
        ("metering.MeterCollection", "block_reason"),
        ("metering.MeterCollection", "stopped_reason"),
        ("metering.MeterRequirement", "check_key"),
        ("metering.MeterRequirement", "last_call_status"),
        ("metering.MeterIncident", "required_edition"),
        ("metering.EpiasCollectionJob", "last_call_status"),
        ("metering.MeterRequest", "market_zone"),
        ("metering.MeterRequest", "normalization_contract"),
        ("metering.MeterRequest", "endpoint"),
        ("metering.MeterRequest", "eic"),
        ("metering.MeterRequest", "directory_edition_ref"),
        ("metering.MeterEdition", "market_zone"),
        ("metering.MeterEdition", "normalization_contract"),
        ("metering.MeterEdition", "edition_key"),
        ("metering.MeterEdition", "supplied_revision"),
        ("metering.MeterEdition", "content_sha256"),
        ("metering.MeterReceipt", "call_status"),
        ("metering.MeterReceipt", "error_code"),
        ("metering.MeterReceipt", "pages_sha256"),
        ("metering.MeterReceipt", "supplied_revision"),
        ("metering.MeterReceipt", "candidate_content_sha256"),
        ("metering.MeterReceipt", "quarantine_reason"),
        ("metering.MeterWithdrawal", "notice_reference"),
        ("metering.MeterWithdrawal", "notice_sha256"),
        ("metering.MeterWithdrawal", "reason"),
        ("metering.MarketAccount", "kind"),
        ("metering.MarketAccount", "last_call_status"),
        ("metering.ScheduleDiscoveryJob", "last_call_status"),
        ("metering.EpiasConnection", "eic"),
        ("metering.EpiasConnection", "name"),
        ("metering.EpiasConnectionRevision", "eic"),
        ("metering.EpiasSnapshot", "endpoint"),
        ("metering.EpiasSnapshot", "normalization_policy"),
        ("metering.EpiasSnapshot", "content_sha256"),
        ("metering.OfficialResource", "provider"),
        ("metering.OfficialResource", "market_zone"),
        ("metering.OfficialResource", "contract_version"),
        ("metering.OfficialResource", "uevcb_eic"),
        ("metering.OfficialResource", "stop_reason"),
        ("metering.OfficialResource", "reopen_reason"),
        ("metering.OfficialRequest", "provider"),
        ("metering.OfficialRequest", "market_zone"),
        ("metering.OfficialRequest", "contract_version"),
        ("metering.OfficialRequest", "scope_key"),
        ("metering.OfficialRequest", "last_call_status"),
        ("metering.OfficialEdition", "provider"),
        ("metering.OfficialEdition", "market_zone"),
        ("metering.OfficialEdition", "contract_version"),
        ("metering.OfficialEdition", "scope_key"),
        ("metering.OfficialEdition", "uevcb_eic"),
        ("metering.OfficialEdition", "content_sha256"),
        ("metering.OfficialEdition", "provider_revision_token"),
        ("metering.OfficialAttempt", "last_call_status"),
        ("metering.OfficialAttempt", "provider_revision_token"),
        ("metering.OfficialIncident", "scope_key"),
        ("metering.OfficialIncident", "last_call_status"),
        ("metering.OfficialInput", "uevcb_eic"),
        ("metering.OfficialScheduleJob", "last_call_status"),
        ("metering.ScheduleKnowledge", "comparison_eic"),
        ("metering.ScheduleReceipt", "proof_edition"),
        ("metering.ScheduleReceipt", "content_sha256"),
        ("metering.OfficialScheduleMapping", "plant_eic"),
        ("metering.OfficialScheduleSnapshot", "content_sha256"),
        ("metering.OfficialScheduleUnit", "uevcb_eic"),
        ("metering.OfficialScheduleUnit", "name"),
        ("plants.Plant", "name"),
        ("plants.PlantCapacityRow", "other_generation_kind"),
        ("plants.PlantCapacityArray", "other_description"),
        ("plants.PlantCapacityStation", "name"),
        ("plants.PlantCapacityStation", "inverter_make"),
        ("plants.PlantConfiguration", "eic"),
        ("plants.PlantConfiguration", "timezone"),
        ("plants.PlantProductionPlan", "source_version"),
        ("plants.PlantProductionPlanHour", "currency"),
        ("plants.PlantRegimeRow", "aggregator_name"),
        ("plants.PlantRegimeRow", "aggregator_code"),
        ("plants.PlantRegimeRow", "seller_other"),
        ("plants.PlantRegimeRow", "seller_fee_currency"),
        ("plants.PlantRegimeRow", "scheme_other"),
        ("plants.PlantRegimeRow", "scheme_version"),
        ("plants.PlantRegimeRow", "scheme_addition"),
        ("plants.PlantRegimeRow", "call_letter_reference"),
        ("plants.PlantConsumptionSite", "name"),
        ("plants.PlantConsumptionSite", "subscriber_group_other"),
        ("plants.PlantConsumptionSite", "meter_code"),
        ("plants.PlantRegimeEvidence", "reference"),
        ("plants.PlantRegimeEvidence", "note"),
        ("plants.MarketParticipant", "name"),
        ("plants.BalanceGroupMembership", "group_name"),
        ("plants.BalanceGroupMembership", "group_code"),
        ("plants.ProductionImport", "file_sha256"),
        ("plants.ProductionImport", "file_name"),
        ("plants.ProductionImportJob", "file_name"),
        ("plants.ProductionImportJob", "file_sha256"),
        ("plants.ProductionObservation", "source"),
        ("plants.CalibrationRun", "measurement_selection_policy"),
        ("plants.CalibrationRun", "input_sha256"),
        ("plants.CalibrationRun", "dataset_sha256"),
        ("plants.ForecastIssuance", "model_version"),
        ("plants.MethodIssueVersion", "call_fingerprint"),
        ("plants.MethodIssueVersion", "day_fingerprint"),
        ("plants.MethodIssueRefusal", "call_fingerprint"),
        ("plants.MethodIssueRefusal", "day_fingerprint"),
        ("plants.MethodIssueRefusal", "detail"),
        ("plants.ForecastUpdateState", "target_call_fingerprint"),
        ("incidents.PlantIncident", "title"),
        ("incidents.PlantIncident", "notes"),
        ("incidents.OutageCandidate", "algorithm_version"),
        ("incidents.OutageCandidate", "decision_reason"),
        ("incidents.StopDecision", "engine_version"),
        ("notifications.OutboundMail", "recipient"),
    }
)
# Exception class names and counted region failures written by the dispatcher: an open set.
FAILURE_CODES = frozenset(
    {
        ("metering.OfficialRequest", "last_error"),
        ("metering.OfficialIncident", "last_error"),
        ("metering.OfficialAttempt", "error_code"),
        ("forecasts.DispatcherStatus", "last_error"),
        ("metering.PlantCodeProposal", "manual_error"),
        ("plants.ForecastUpdateState", "last_error"),
    }
)
