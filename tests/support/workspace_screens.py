from dataclasses import dataclass
from datetime import timedelta

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, Tenant, WorkspaceInvitation
from pyracast.api.permissions import PLANT, REGION, TENANT
from pyracast.change_requests.models import ChangeRequest
from pyracast.change_requests.operations import reject_request
from pyracast.incidents.models import OutageCandidate, PlantIncident
from pyracast.incidents.operations import create_incident
from pyracast.metering.models import EpiasConnection
from pyracast.notifications.models import (
    DeliveryRecipient,
    NotificationDelivery,
    ReminderMemberRole,
    ReminderRecipient,
    ReminderSchedule,
)
from pyracast.plants.capacity import Values
from pyracast.plants.models import Plant, ProductionObservation
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.production_import_jobs import upload
from pyracast.plants.production_import_runtime import deliver_production_import
from pyracast.regions.models import Region, RegionLocationChangeRequest
from pyracast.regions.operations import submit_region
from tests.support.change_request_boundaries import (
    RequestCase,
    incident_request,
    incident_values,
    make_request_case,
    production_request,
)
from tests.support.domain import NOW, System, address, labelled, plant_today

DISTRIBUTION = "support-parity-forecast-operations-overnight-distribution"
ADDRESS = address(DISTRIBUTION, "")
VIEWER = "support-parity-viewer"
VIEWER_ADDRESS = address(VIEWER, "")
OUTAGE_TITLE = "West inverter isolation at breaker 781"
LOCATION_NOTE = "Keep the coordinates on the approved connection record"


@dataclass(frozen=True)
class WorkspaceScreens:
    system: System
    tenant: Tenant
    admin: User
    viewer: User
    plant: Plant
    second: Plant
    proposal: ChangeRequest
    decided: ChangeRequest
    outage: PlantIncident
    candidate: OutageCandidate
    invitation: WorkspaceInvitation
    trash: Region
    location: RegionLocationChangeRequest
    import_id: int

    @property
    def base(self) -> str:
        return f"/api/tenants/{self.tenant.pk}/"

    def region_path(self, plant: Plant) -> str:
        return f"{self.base}regions/{plant.region_id}/"

    @property
    def plant_path(self) -> str:
        return f"{self.region_path(self.plant)}plants/{self.plant.pk}/"

    def paths(self) -> dict[str, str]:
        region = self.region_path(self.plant)
        return {
            "pending": self.base + "change-requests/?scope=pending",
            "history": self.base + "change-requests/?scope=history",
            "mine": self.base + "change-requests/?scope=mine",
            "proposal": self.base + f"change-requests/{self.proposal.pk}/",
            "decided": self.base + f"change-requests/{self.decided.pk}/",
            "invitations": self.base + "invitations/",
            "members": self.base + "members/",
            "unreachable": self.base + "unreachable-addresses/",
            "outage_acknowledgements": self.base + "outage-acknowledgements/",
            "terms": self.base + "terms/",
            "sites": self.base + "sites/",
            "trash": self.base + "trash/regions/",
            "location": region + "location-change-requests/",
            "email": region + "reminders/",
            "hidden_email": self.region_path(self.second) + "reminders/",
            "candidates": self.plant_path + "outage-candidates/",
            "outages": self.plant_path + "outages/",
            "production": self.plant_path + "production/?start_date=2026-11-09&end_date=2026-11-09",
            "source": self.plant_path + "production-source/",
            "forecast": self.plant_path + "forecast/?date=2026-11-09",
            "comparison": self.plant_path + "performance/",
        }

    def route_reads(self) -> dict[str, tuple[str, ...]]:
        paths = self.paths()
        plant = self.plant_path
        job = plant + f"production/imports/{self.import_id}/"
        return {
            TENANT + "change-requests/": (paths["pending"], paths["history"], paths["mine"]),
            TENANT + "change-requests/<int:request_id>/": (paths["proposal"], paths["decided"]),
            TENANT + "invitations/": (paths["invitations"],),
            TENANT + "members/": (paths["members"],),
            TENANT + "unreachable-addresses/": (paths["unreachable"],),
            TENANT + "outage-acknowledgements/": (
                paths["outage_acknowledgements"] + "?scope=pending",
                paths["outage_acknowledgements"] + "?scope=all",
            ),
            TENANT + "portfolio.csv": (self.base + "portfolio.csv?date=2026-11-09",),
            TENANT + "portfolio.xlsx": (self.base + "portfolio.xlsx?date=2026-11-09",),
            TENANT + "registered-plants/": (self.base + "registered-plants/?name=solar",),
            TENANT + "sites/": (paths["sites"],),
            TENANT + "trash/regions/": (paths["trash"],),
            REGION + "location-change-requests/": (paths["location"],),
            REGION + "plants/": (self.region_path(self.plant) + "plants/",),
            REGION + "reminders/": (paths["email"], paths["hidden_email"]),
            PLANT + "code/": (plant + "code/",),
            PLANT + "panel-care/": (plant + "panel-care/",),
            PLANT + "inverters/": (plant + "inverters/",),
            PLANT + "days/": (plant + "days/",),
            PLANT + "export/": (plant + "export/",),
            PLANT + "filed-plan/": (plant + "filed-plan/?date=2026-11-09",),
            PLANT + "forecast/": (paths["forecast"],),
            PLANT + "forecast/export/": (plant + "forecast/export/?date=2026-11-09",),
            PLANT + "forecast/return-hours/": (plant + "forecast/return-hours/?date=2026-11-09",),
            PLANT + "outage-candidates/": (paths["candidates"],),
            PLANT + "outages/": (paths["outages"],),
            PLANT + "outages/<int:incident_id>/acknowledgements/": (
                self.plant_path + f"outages/{self.outage.pk}/acknowledgements/",
            ),
            PLANT + "performance/": (paths["comparison"],),
            PLANT + "performance/export/": (plant + "performance/export/",),
            PLANT + "error-cost/": (plant + "error-cost/",),
            PLANT + "error-cost/export/": (plant + "error-cost/export/",),
            PLANT + "production-source/": (paths["source"],),
            PLANT + "production/": (paths["production"],),
            PLANT + "production/imports/": (plant + "production/imports/",),
            PLANT + "production/imports/<int:job_id>/": (job,),
            PLANT + "production/imports/<int:job_id>/refused.xlsx": (job + "refused.xlsx",),
        }


def client_for(user: User) -> Client:
    client = Client()
    client.force_login(user)
    return client


def _region(tenant: Tenant, admin: User, name: str, latitude: float) -> Region:
    return submit_region(Member(admin), tenant.pk, name=name, latitude=latitude, longitude=29)


def _reminders(case: RequestCase, second: Plant, viewer: Membership, label: str) -> None:
    recipient = address(DISTRIBUTION, label)
    schedule = ReminderSchedule.objects.create(
        region=case.system.region,
        enabled=True,
        include_workspace_members=True,
        hide_recipients=False,
        language="tr",
        effective_from=NOW - timedelta(days=1),
        configured_by=case.system.member,
        revision=1,
    )
    ReminderRecipient.objects.create(schedule=schedule, address=recipient, key=recipient, role="cc")
    ReminderMemberRole.objects.create(schedule=schedule, membership=viewer, role="bcc")
    delivery = NotificationDelivery.objects.create(
        schedule=schedule,
        scheduled_for=NOW - timedelta(hours=6),
        available_at=NOW - timedelta(hours=6),
        preparation_deadline=NOW - timedelta(hours=5),
        transmit_started_at=NOW - timedelta(hours=6),
        sent_at=NOW - timedelta(hours=6),
        status="sent",
        region_revision=case.system.region.revision,
        language="tr",
    )
    DeliveryRecipient.objects.create(delivery=delivery, address=recipient, key=recipient, role="to")
    hidden = ReminderSchedule.objects.create(
        region_id=second.region_id,
        enabled=True,
        hide_recipients=True,
        effective_from=NOW,
        configured_by=case.system.member,
        revision=1,
    )
    ReminderRecipient.objects.create(schedule=hidden, address=recipient, key=recipient)


def workspace_screens(monkeypatch: pytest.MonkeyPatch, *, label: str = "") -> WorkspaceScreens:
    case = make_request_case(monkeypatch, label=label)
    system, plant = case.system, case.plant
    viewer_address = address(VIEWER, label)
    case.proposer.email = viewer_address
    case.proposer.save(update_fields=["email"])
    EmailAddress.objects.create(
        user=case.proposer, email=viewer_address, verified=True, primary=True
    )
    viewer = Membership.objects.get(tenant=system.tenant, user=case.proposer)
    second_region = _region(system.tenant, system.member, labelled("Second site", label), 41)
    second = create_plant(
        Member(system.member),
        system.tenant.pk,
        second_region.pk,
        PlantParameters(
            name=labelled("Second plant", label),
            production_start=plant_today(),
        ),
        Values(10, 10, mounting_type="fixed"),
    )
    proposal = production_request(case)
    decided = reject_request(
        Member(system.member),
        system.tenant.pk,
        incident_request(case).pk,
        reason=labelled("Scheduled work", label),
    )
    start = NOW - timedelta(hours=4)
    finish = NOW - timedelta(hours=3)
    outage = create_incident(
        *case.scope(system.member),
        **(
            incident_values()
            | {"title": labelled(OUTAGE_TITLE, label), "starts_at": start, "ends_at": finish}
        ),
    )
    candidate = OutageCandidate.objects.create(
        plant=plant,
        kind="full_stop",
        status="ongoing",
        priority="yellow",
        starts_at=start,
        observed_through=finish,
        actual_mwh=1,
        expected_mwh=10,
        severity=0.9,
        evidence={"compared_hours": 1, "expected_lower_mwh": 7},
        evidence_start=start,
        evidence_end=finish,
        evaluated_at=NOW,
        algorithm_version="fixture",
        tracked_from=start,
        tracked_through=finish,
    )
    configuration = plant.current_configuration
    assert configuration is not None
    ProductionObservation.objects.create(
        plant=plant,
        configuration=configuration,
        measurement_basis=configuration.measurement_basis,
        starts_at=start,
        ends_at=finish,
        energy_mwh=7.25,
        source="Manual",
        recorded_by=system.member,
    )
    EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=781,
        eic=f"40W{plant.pk:012d}A",
        name="EPİAŞ",
        connected_by=system.admin,
    )
    location = RegionLocationChangeRequest.objects.create(
        region=system.region,
        requested_by=system.member,
        base_revision=system.region.revision,
        latitude=40.1,
        longitude=29.1,
        timezone="Europe/Istanbul",
        status="rejected",
        reviewed_by=system.admin,
        reviewed_at=NOW,
        decision_reason=labelled(LOCATION_NOTE, label),
    )
    _reminders(case, second, viewer, label)
    invitation = WorkspaceInvitation.objects.create(
        tenant=system.tenant,
        created_by=system.member,
        email=address("invited-maintainer", label),
        expires_at=NOW + timedelta(days=3),
    )
    trash = _region(system.tenant, system.member, labelled("Retired site", label), 40.5)
    trash.deleted_at = NOW - timedelta(days=1)
    trash.save(update_fields=["deleted_at"])
    job, created = upload(
        Member(system.member),
        system.tenant.pk,
        plant.region_id,
        plant.pk,
        SimpleUploadedFile("meter.csv", b"Start,End,MW\n2026-11-09 11:00,2026-11-09 12:00,bad\n"),
    )
    assert created
    deliver_production_import(job.pk, admit_background=lambda *_: True, mark_served=lambda *_: None)
    return WorkspaceScreens(
        system,
        system.tenant,
        system.member,
        case.proposer,
        plant,
        second,
        proposal,
        decided,
        outage,
        candidate,
        invitation,
        trash,
        location,
        job.pk,
    )
