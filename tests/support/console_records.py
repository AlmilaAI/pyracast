from dataclasses import dataclass
from datetime import timedelta
from uuid import uuid4

import pytest

from pyracast.accounts.adapters import AccountAdapter
from pyracast.accounts.authorization import Member
from pyracast.accounts.models import (
    OutboundMail,
    OutboundMailKind,
    SupportVisit,
    WorkspaceAdminChange,
    WorkspaceInvitation,
    WorkspaceMemberRemoval,
)
from pyracast.change_requests.operations import submit_incident
from pyracast.forecasts.models import CollectionJob, DispatcherStatus, ForecastResult
from pyracast.incidents.models import StopDecision
from pyracast.incidents.operations import save_incident
from pyracast.notifications.models import NotificationDelivery, NotificationSettings
from pyracast.notifications.operations import configure_reminders
from pyracast.notifications.scheduler import enqueue_due
from pyracast.plants.calibration_data import build_calibration_dataset
from pyracast.plants.events import record_plant_event
from pyracast.plants.models import (
    CalibrationActivation,
    CalibrationRun,
    ForecastIssuance,
    ForecastUpdateRefusalReason,
    IssueVersionReason,
    MethodIssueRefusal,
    MethodIssueVersion,
    Plant,
    PlantEventAction,
    ProductionObservation,
)
from pyracast.regions.models import RegionLocationChangeRequest
from tests.support.change_request_boundaries import incident_values, make_request_case
from tests.support.domain import NOW, ProviderSystem, System, with_provider_site
from tests.support.invariants import stored_again
from tests.support.method_email import TOMORROW, issue
from tests.support.method_issues import enroll
from tests.support.notifications import SLOT, member_set, prepare_without_wait
from tests.support.plant_operations import publish_snapshot, ready_run, snapshot_for
from tests.support.weather_acquisitions import grid_change

MARKER_FORECAST = 913.5827
MARKER_METER = 0.6183
MARKER_RECIPIENT = "marker-recipient@outside.invalid"
MARKER_MAIL = "marker-mail@outside.invalid"
MARKER_MAIL_CONTEXT = "marker-context@outside.invalid"
MARKER_UPLOAD = "marker-upload.csv"
MARKER_OUTAGE_TITLE = "MARKER-OUTAGE-TITLE"
MARKER_OUTAGE_NOTE = "MARKER-OUTAGE-NOTE"
MARKER_REQUEST_REASON = "MARKER-REQUEST-REASON"
MEMBER_ADDRESS = "workspace-member@example.com"
INVITATION_ADDRESS = "workspace-invite@example.com"
CALIBRATION_REASON = "insufficient_training_support"


@dataclass(frozen=True)
class ConsoleRecords:
    change_id: int
    system: ProviderSystem
    plant: Plant
    result: ForecastResult
    observation: ProductionObservation
    calibration: CalibrationRun
    delivery: NotificationDelivery


def published_result(system: ProviderSystem) -> ForecastResult:
    day = SLOT.date() + timedelta(days=1)
    snapshot = publish_snapshot(
        snapshot_for(
            system,
            day,
            collected_at=NOW,
            power_kw=MARKER_FORECAST * system.binding.capacity_kw / 1000,
        )
    )
    result = ForecastResult.objects.get(snapshot=snapshot)
    issuance = ForecastIssuance.objects.get(snapshot=snapshot, target_date=day)
    assert result.payload["intervals"][0]["ghi_wm2"] == MARKER_FORECAST
    issuance.payloads["60"]["intervals"][0]["mean_power_mw"] = MARKER_FORECAST
    stored_again(issuance, payloads=issuance.payloads)
    return result


def meter_and_calibration(
    system: System, plant: Plant
) -> tuple[ProductionObservation, CalibrationRun]:
    configuration = plant.current_configuration
    assert configuration is not None
    end = NOW - timedelta(days=2)
    observation = ProductionObservation.objects.create(
        plant=plant,
        configuration=configuration,
        measurement_basis=configuration.measurement_basis,
        starts_at=end - timedelta(hours=1),
        ends_at=end,
        energy_mwh=MARKER_METER,
        source="meter",
        recorded_by=system.member,
    )
    run = ready_run(system, plant)
    run.dataset_manifest = build_calibration_dataset(run, configuration).manifest
    assert str(MARKER_METER) in str(run.dataset_manifest)
    run.result.update(reasons=[CALIBRATION_REASON], power_regime_mw={"maximum": MARKER_METER})
    run.save(update_fields=("dataset_manifest", "result"))
    CalibrationActivation.objects.create(plant=plant, configuration=configuration, calibration=run)
    record_plant_event(
        PlantEventAction.PRODUCTION_CHANGED,
        plant_id=plant.pk,
        actor=system.member,
        details={
            "origin": "csv",
            "configuration_id": configuration.pk,
            "created_ids": [observation.pk],
            "unchanged": 0,
            "file_name": MARKER_UPLOAD,
            "file_sha256": "e" * 64,
        },
    )
    return observation, run


@pytest.fixture
def console_records(monkeypatch: pytest.MonkeyPatch) -> ConsoleRecords:
    case = make_request_case(monkeypatch)
    system, plant = with_provider_site(case.system), case.plant
    plant.name = "Boundary Ridge Solar"
    plant.save(update_fields=("name",))
    system.member.email = MEMBER_ADDRESS
    system.member.save(update_fields=("email",))
    WorkspaceInvitation.objects.create(
        tenant=system.tenant,
        email=INVITATION_ADDRESS,
        created_by=system.member,
        expires_at=NOW + timedelta(days=2),
    )
    WorkspaceAdminChange.objects.create(
        tenant=system.tenant,
        actor=system.admin,
        administrator=system.member,
    )
    WorkspaceMemberRemoval.objects.create(
        tenant=system.tenant, actor=system.member, user=system.admin
    )
    SupportVisit.objects.create(
        user=system.admin,
        tenant_id=system.tenant.pk,
        workspace=system.tenant.name,
        reason="Review a forecast",
        session_digest="a" * 64,
        started_at=NOW,
        ends_at=NOW + timedelta(minutes=30),
    )
    RegionLocationChangeRequest.objects.create(
        region=system.region,
        requested_by=system.member,
        base_revision=system.region.revision,
        latitude=41,
        longitude=29,
        timezone=system.region.timezone,
    )
    configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language="en",
        enabled=True,
        recipients=[MARKER_RECIPIENT],
        now=NOW,
    )
    result = published_result(system)
    live_issue = issue(enroll(system, plant, monkeypatch), TOMORROW, NOW, MARKER_FORECAST / 2)
    MethodIssueVersion.objects.create(
        issue=live_issue,
        plant=plant,
        capacity=live_issue.capacity,
        version_number=1,
        call_fingerprint="a" * 64,
        day_fingerprint="b" * 64,
        incident_revision_ids=[],
        reason=IssueVersionReason.OUTAGE_RECORD,
        calculated_at=NOW,
        committed_at=NOW,
        inputs={},
        diagnostics={},
        payloads=live_issue.payloads,
        steps=live_issue.steps,
    )
    MethodIssueRefusal.objects.create(
        issue=live_issue,
        plant=plant,
        call_fingerprint="c" * 64,
        day_fingerprint="d" * 64,
        reason=ForecastUpdateRefusalReason.WEATHER_WITHDRAWN,
        recorded_at=NOW,
    )
    (delivery_id,) = enqueue_due(SLOT)
    delivery = NotificationDelivery.objects.get(pk=delivery_id)
    assert list(delivery.recipient_rows.values_list("address", flat=True)) == [MARKER_RECIPIENT]
    prepare_without_wait(delivery, SLOT)
    delivery.refresh_from_db()
    assert str(MARKER_FORECAST) in str(delivery.prepared_message)
    observation, calibration = meter_and_calibration(system, plant)
    AccountAdapter().send_mail(
        OutboundMailKind.EMAIL_CHANGED,
        MARKER_MAIL,
        {"from_email": MARKER_MAIL, "to_email": MARKER_MAIL_CONTEXT},
    )
    mail = OutboundMail.objects.get()
    assert mail.recipient == MARKER_MAIL
    assert mail.context["to_email"] == MARKER_MAIL_CONTEXT
    values = incident_values() | {
        "title": MARKER_OUTAGE_TITLE,
        "notes": MARKER_OUTAGE_NOTE,
        "starts_at": NOW - timedelta(hours=4),
        "ends_at": NOW - timedelta(hours=3),
    }
    outage = save_incident(*case.scope(system.member), **values)
    assert (outage.title, outage.notes) == (MARKER_OUTAGE_TITLE, MARKER_OUTAGE_NOTE)
    StopDecision.objects.create(
        plant=outage.plant,
        starts_at=NOW - timedelta(hours=2),
        ends_at=NOW - timedelta(hours=1),
        still_standing=False,
        verdict="recorded",
        evidence={"actual_mwh": MARKER_METER},
        engine_version="stops-1",
        decided_at=NOW,
    )
    proposal = submit_incident(
        *case.scope(case.proposer),
        action="create",
        idempotency_key=uuid4(),
        reason=MARKER_REQUEST_REASON,
        values=incident_values(),
    )
    assert proposal.reason == MARKER_REQUEST_REASON
    NotificationSettings.objects.get_or_create(pk=1)
    DispatcherStatus.objects.create(phase="notifications", attempted_at=NOW, succeeded_at=NOW)
    assert CollectionJob.objects.filter(pk=result.snapshot.job_id, status="succeeded").exists()
    return ConsoleRecords(
        grid_change().pk, system, plant, result, observation, calibration, delivery
    )
