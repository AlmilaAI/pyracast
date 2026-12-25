from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.mail import EmailMultiAlternatives
from django.db import IntegrityError, transaction
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.models import (
    Membership,
    OutboundMail,
    OutboundMailKind,
    Tenant,
    WorkspaceRole,
)
from pyracast.background.deadlines import LEASE
from pyracast.method_forecasts.background_admission import ready_production_imports
from pyracast.method_forecasts.background_candidates import has_background_candidates
from pyracast.method_forecasts.capacity_save import save_capacity
from pyracast.notifications.event_messages import compose_event_mail
from pyracast.orchestration.delivery_health import Window, check, listed
from pyracast.plants.capacity import DeclareLayout, capacity_rows, current_capacity
from pyracast.plants.models import (
    Plant,
    PlantEvent,
    PlantRegimeEvidence,
    PlantSubmission,
    ProductionImportJob,
    ProductionObservation,
)
from pyracast.plants.operations import revise_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.production_import_jobs import expire_abandoned_production_imports
from pyracast.plants.production_import_runtime import deliver_production_import
from pyracast.plants.production_import_writes import Changes, Chunk, commit_chunk
from pyracast.regions.models import RegionStatus
from pyracast.regions.operations import correct_location
from pyracast.trash import trash_region
from pyracast.update_clock import QUIET_AFTER, QUIET_BEFORE
from tests.support.admin_setup import form_fields
from tests.support.api import verified_admin
from tests.support.delivery_health import answering_broker
from tests.support.domain import NOW, declared_start
from tests.support.refused_tables import application_role as application_role
from tests.support.refused_tables import locked, revoked

pytestmark = pytest.mark.django_db(transaction=True)

HOUR = timedelta(hours=1)
NOON = datetime(2026, 11, 1, 12, tzinfo=ZoneInfo("Europe/Istanbul"))
ASKED = ("production_file", "workspace_admin")
RECEIVED = ("production_file_received", "none")
IMPORT_TABLES = "plants_productionimport"


def power_file(*megawatts: float, step: timedelta = HOUR) -> bytes:
    lines = ["Start,End,MW"]
    for i, value in enumerate(megawatts):
        start = NOON + i * step
        lines.append(f"{start.isoformat()},{(start + HOUR).isoformat()},{value}")
    return "\n".join(lines).encode()


FILE = power_file(4, 8, 5)


class Applicant:
    """The administrator of a workspace whose unlicensed plant waits for its first approval."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, name: str = "Sun") -> None:
        self.now = NOW
        monkeypatch.setattr(timezone, "now", lambda: self.now)
        answering_broker(monkeypatch)
        self.tenant = Tenant.objects.create(name=name)
        self.member = User.objects.create_user(username=name, email=f"{name}@example.com")
        EmailAddress.objects.create(
            user=self.member, email=self.member.email, primary=True, verified=True
        )
        Membership.objects.create(user=self.member, tenant=self.tenant, role=WorkspaceRole.ADMIN)
        self.client = Client()
        self.client.force_login(self.member)
        self.console, self.operator = verified_admin()
        self.plant = self.register()

    def register(self, latitude: float = 39) -> Plant:
        answer = self.client.post(
            f"/api/tenants/{self.tenant.pk}/sites/",
            {
                "name": f"Plant {latitude}",
                "latitude": latitude,
                "longitude": 35,
                "mount_card": "tracker",
                "licence_choice": "unlicensed_own_site",
                "zero_export_device": "not_sure",
                "dc_capacity_mw": 12,
                "permitted_power_mw": 10,
                "production_start": "2025-10-01",
                "site_equipment": "none",
            },
            content_type="application/json",
        )
        assert answer.status_code == 201, answer.content
        return Plant.objects.get(region__tenant=self.tenant, region__latitude=latitude)

    def imports(self, plant: Plant | None = None) -> str:
        plant = plant or self.plant
        return (
            f"/api/tenants/{self.tenant.pk}/regions/{plant.region_id}"
            f"/plants/{plant.pk}/production/imports/"
        )

    def upload(self, data: bytes = FILE, plant: Plant | None = None) -> Any:
        return self.client.post(
            self.imports(plant), {"file": SimpleUploadedFile("history.csv", data)}
        )

    def act(self, action: str, **values: Any) -> dict[str, Any]:
        job = self.job()
        answer = self.client.post(
            f"{self.imports()}{job.pk}/{action}/",
            {"review_version": job.review_version, **values},
            content_type="application/json",
        )
        assert answer.status_code == 200, answer.content
        return dict(answer.json())

    def job(self) -> ProductionImportJob:
        return ProductionImportJob.objects.filter(plant=self.plant).latest("pk")

    def work(self) -> str:
        """Runs the worker on what the dispatcher finds ready, until nothing is."""
        for _ in range(9):
            ready = ready_production_imports(self.now).values_list("pk", flat=True).first()
            if ready is None:
                return self.job().status
            deliver_production_import(
                ready, admit_background=lambda *_: True, mark_served=lambda *_: None
            )
        raise AssertionError("An import does not end.")

    def confirm(self, data: bytes = FILE, **values: Any) -> None:
        assert self.upload(data).status_code == 201
        assert self.work() == "review", self.job().review
        self.act("confirm", **values)
        assert self.work() == "queued"

    def evidence(self) -> None:
        PlantRegimeEvidence.objects.create(
            plant=self.plant,
            kind="epdk_licence",
            reference="DOC",
            checked_by=self.operator,
            checked_at=NOW,
        )

    def approval(self) -> tuple[str, dict[str, str]]:
        self.evidence()
        url = reverse("admin:workspace_plant", args=(self.plant.region_id,))
        return url, {
            **form_fields(self.console.get(url).content, "approve"),
            "action": "approve",
        }

    def approve(self) -> None:
        url, form = self.approval()
        assert self.console.post(url, form).status_code == 302
        self.plant.refresh_from_db()
        self.plant.region.refresh_from_db()
        assert self.plant.region.status == RegionStatus.APPROVED

    def send_back_to_review(self) -> None:
        change_place(self)
        self.plant.region.refresh_from_db()
        assert self.plant.region.status == RegionStatus.PENDING

    def asked(self) -> tuple[str, str]:
        answer = self.client.get(f"/api/tenants/{self.tenant.pk}/sites/")
        reasons = next(
            site["plant"]["parameters"]["forecast_reasons"]
            for site in answer.json()["results"]
            if site["id"] == self.plant.region_id
        )
        reason = next(r for r in reasons if r["code"] == "no_production_data")
        assert reason["after_approval"] == bool(
            self.plant.current_configuration_id
            and self.plant.region.status != RegionStatus.APPROVED
        )
        return reason["remedy"], reason["actor"]

    def saved(self) -> list[float]:
        rows = ProductionObservation.objects.filter(plant=self.plant).order_by("starts_at")
        return [float(row.energy_mwh) for row in rows]

    def overdue(self) -> int:
        return listed(
            check("overdue_production_imports"), Window(self.now, timedelta(minutes=5))
        ).count()

    def approval_mail(self) -> str:
        mail = compose_event_mail(OutboundMail.objects.get(kind=OutboundMailKind.PLANT_APPROVED))
        assert isinstance(mail, EmailMultiAlternatives)
        return str(mail.body)

    def correct_power(self, megawatts: float) -> None:
        capacity = current_capacity(self.plant.pk)
        (row,) = capacity_rows(capacity)
        save_capacity(
            Platform(self.operator),
            self.tenant.pk,
            self.plant.region_id,
            self.plant.pk,
            capacity.revision,
            DeclareLayout(
                entry=row.entry,
                arrays=row.arrays,
                export_limit_mw=row.export_limit_mw,
                inverter_capacity_mw=megawatts,
                stations=row.stations,
                storage=row.storage,
                other_generation=row.other_generation,
                provenance=row.provenance,
            ),
        )


@pytest.fixture
def applicant(monkeypatch: pytest.MonkeyPatch) -> Applicant:
    return Applicant(monkeypatch)


def test_a_file_confirmed_during_the_review_is_saved_by_the_approval_alone(
    applicant: Applicant,
) -> None:
    assert applicant.asked() == ASKED
    heading = "Time,Power (MW)"
    rows = b"2026-11-01 12:00,4\n2026-11-01 13:00,8\n2026-11-01 14:00,5\n"
    assert applicant.upload(heading.encode() + b"\n" + rows).status_code == 201
    assert applicant.work() == "review"
    assert applicant.job().review["questions"] == ["timestamp_edge"]
    applicant.act("answers", timestamp_edge="start")
    assert applicant.work() == "review"
    assert applicant.asked() == ASKED
    applicant.act("confirm")
    assert applicant.asked() == RECEIVED

    applicant.now += timedelta(days=2)
    assert applicant.work() == "queued"
    assert not has_background_candidates(applicant.now)
    assert applicant.overdue() == 0
    assert applicant.saved() == []
    assert not PlantEvent.objects.filter(action="production_imported").exists()

    applicant.approve()
    assert applicant.overdue() == 0
    assert applicant.asked() == RECEIVED
    text = applicant.approval_mail()
    assert "Upload" not in text
    assert "There is nothing for you to do." in text
    assert applicant.work() == "succeeded"
    assert applicant.saved() == [4, 8, 5]
    job = applicant.job()
    assert job.configuration_id == applicant.plant.current_configuration_id
    assert job.file_bytes is None


def test_an_approved_plant_whose_file_is_not_read_raises_the_alarm(applicant: Applicant) -> None:
    applicant.confirm()
    applicant.now += timedelta(days=2)
    applicant.approve()
    applicant.now += QUIET_BEFORE + QUIET_AFTER + LEASE
    assert applicant.overdue() == 0
    applicant.now += HOUR
    assert applicant.overdue() == 1


def test_the_approval_mail_asks_for_a_file_that_nobody_confirmed(applicant: Applicant) -> None:
    applicant.upload()
    assert applicant.work() == "review"
    applicant.approve()
    assert "Upload your past production file." in applicant.approval_mail()
    applicant.act("confirm")
    assert applicant.asked() == RECEIVED
    assert applicant.work() == "succeeded"
    assert applicant.saved() == [4, 8, 5]


def change_power(applicant: Applicant) -> None:
    applicant.correct_power(11)


def change_meter_point(applicant: Applicant) -> None:
    plant = applicant.plant
    revise_plant(
        Member(applicant.member),
        applicant.tenant.pk,
        plant.region_id,
        plant.pk,
        PlantParameters(
            name=plant.name,
            production_start=declared_start(plant),
            measurement_basis="net_export",
        ),
    )


def change_place(applicant: Applicant) -> None:
    correct_location(
        Platform(applicant.operator),
        applicant.plant.region_id,
        expected_revision=applicant.plant.region.revision,
        latitude=39.2,
        longitude=35.1,
        reason="The pin was beside the plant.",
    )


@pytest.mark.parametrize("change", [change_power, change_meter_point, change_place])
def test_a_change_that_leaves_the_rows_alone_does_not_ask_again(
    applicant: Applicant, change: Any
) -> None:
    applicant.confirm()
    change(applicant)
    applicant.approve()
    assert applicant.work() == "succeeded"
    assert applicant.saved() == [4, 8, 5]
    configuration = applicant.plant.current_configuration
    assert configuration is not None
    assert applicant.job().measurement_basis == configuration.measurement_basis


def test_more_refused_rows_than_confirmed_wait_for_the_person(applicant: Applicant) -> None:
    applicant.confirm(power_file(4, 4, 8, 4, 4, 4, step=timedelta(days=1)))
    confirmed = applicant.job().review_version
    applicant.correct_power(6)
    applicant.approve()
    assert applicant.work() == "review"
    job = applicant.job()
    assert (job.review["refused"], job.review_version) == (1, confirmed + 1)
    assert job.expires_at == NOW + timedelta(days=30)
    assert applicant.asked() == ASKED
    assert applicant.saved() == []
    applicant.act("confirm")
    assert applicant.work() == "succeeded"
    assert applicant.saved() == [4] * 5


def test_another_unit_than_the_confirmed_one_waits_for_the_person(applicant: Applicant) -> None:
    applicant.correct_power(0.4)
    lines = ["Start,End,Production"]
    for i, value in enumerate([160, 320, 200]):
        start = NOON + i * HOUR / 4
        lines.append(f"{start.isoformat()},{(start + HOUR / 4).isoformat()},{value}")
    applicant.confirm("\n".join(lines).encode())
    assert applicant.job().file_unit == "kW"
    applicant.correct_power(10)
    applicant.approve()
    assert applicant.work() == "review"
    assert applicant.job().file_unit == "kWh"
    assert applicant.saved() == []


def test_readings_of_light_alone_stay_the_choice_after_the_approval(applicant: Applicant) -> None:
    heading = "Start,End,Power (MW),Irradiance (W/m2)"
    lines = [heading]
    for i, (power, light) in enumerate([(4, 400), (8, 700), (5, 500)]):
        start = NOON + i * HOUR
        lines.append(f"{start.isoformat()},{(start + HOUR).isoformat()},{power},{light}")
    applicant.confirm("\n".join(lines).encode(), sensors_only=True)
    applicant.approve()
    assert applicant.work() == "succeeded"
    assert applicant.saved() == []
    assert applicant.job().progress["sensor_readings"] == 3


def test_a_refused_plant_keeps_its_file_and_takes_no_other(applicant: Applicant) -> None:
    applicant.confirm()
    region = applicant.plant.region
    decision = reverse("admin:workspace_decision", args=(region.pk,))
    applicant.console.post(
        decision,
        {
            "expected_revision": region.revision,
            "expected_status": region.status,
            "action": "reject",
            "decision_reason": "The paper is missing.",
        },
    )
    region.refresh_from_db()
    assert region.status == RegionStatus.REJECTED
    refused = applicant.upload(power_file(1, 2, 3))
    assert (refused.status_code, refused.json()["code"]) == (409, "configuration_unavailable")
    assert applicant.work() == "queued"
    resubmit = f"/api/tenants/{applicant.tenant.pk}/regions/{region.pk}/resubmit/"
    answer = applicant.client.post(
        resubmit, {"expected_revision": region.revision}, content_type="application/json"
    )
    assert answer.status_code == 200, answer.content
    applicant.approve()
    assert applicant.work() == "succeeded"
    assert applicant.saved() == [4, 8, 5]


def test_a_deleted_plant_ends_its_waiting_file(applicant: Applicant) -> None:
    applicant.confirm()
    trash_region(Member(applicant.member), applicant.tenant.pk, applicant.plant.region_id)
    job = applicant.job()
    assert (job.status, job.file_bytes) == ("cancelled", None)


def test_a_waiting_file_can_be_cancelled(applicant: Applicant) -> None:
    applicant.confirm()
    assert applicant.act("cancel")["status"] == "cancelled"
    assert applicant.job().file_bytes is None
    assert applicant.asked() == ASKED


def test_a_confirmed_file_waits_thirty_days_and_an_open_review_one(applicant: Applicant) -> None:
    applicant.upload()
    assert applicant.work() == "review"
    assert applicant.job().expires_at == NOW + timedelta(days=1)
    applicant.act("confirm")
    limit = NOW + timedelta(days=30)
    assert expire_abandoned_production_imports(limit - HOUR, 10) == 0
    assert expire_abandoned_production_imports(limit, 10) == 1
    job = applicant.job()
    assert (job.status, job.file_bytes) == ("expired", None)


def test_a_file_confirmed_long_ago_still_has_a_day_after_the_approval(
    applicant: Applicant,
) -> None:
    applicant.confirm()
    applicant.correct_power(6)
    applicant.now += timedelta(days=29, hours=23)
    applicant.approve()
    assert applicant.work() == "review"
    assert applicant.job().expires_at == applicant.now + timedelta(days=1)


def test_a_workspace_holds_five_waiting_files(applicant: Applicant) -> None:
    others = [applicant.register(38 + i / 10) for i in range(5)]
    for plant in others:
        assert applicant.upload(plant=plant).status_code == 201
    sixth = applicant.upload()
    assert (sixth.status_code, sixth.json()["code"]) == (409, "production_import_waiting_limit")
    assert "Five production files already wait for approval" in sixth.json()["message"]
    assert applicant.upload(plant=others[0]).status_code == 200
    trash_region(Member(applicant.member), applicant.tenant.pk, others[0].region_id)
    assert applicant.upload().status_code == 201


def test_only_the_workspace_administrator_sees_a_waiting_file(
    applicant: Applicant, monkeypatch: pytest.MonkeyPatch
) -> None:
    applicant.confirm()
    viewer = User.objects.create_user(username="viewer")
    Membership.objects.create(user=viewer, tenant=applicant.tenant, role=WorkspaceRole.VIEWER)
    stranger = Applicant(monkeypatch, "Other").member
    for user in (viewer, stranger):
        client = Client()
        client.force_login(user)
        file = {"file": SimpleUploadedFile("history.csv", FILE)}
        assert client.get(applicant.imports()).status_code == 403
        assert client.post(applicant.imports(), file).status_code == 403


def test_a_plant_back_in_review_takes_no_file(applicant: Applicant) -> None:
    applicant.approve()
    applicant.send_back_to_review()
    assert applicant.asked() == ASKED
    refused = applicant.upload()
    assert (refused.status_code, refused.json()["code"]) == (409, "configuration_unavailable")


def test_a_plant_without_technical_details_takes_no_file(applicant: Applicant) -> None:
    PlantSubmission.objects.filter(plant=applicant.plant).delete()
    refused = applicant.upload()
    assert (refused.status_code, refused.json()["code"]) == (409, "configuration_unavailable")
    assert not ProductionImportJob.objects.exists()


def test_a_file_sent_to_the_worker_waits_when_its_plant_goes_back_to_review(
    applicant: Applicant,
) -> None:
    applicant.confirm()
    applicant.approve()
    (sent,) = ready_production_imports(applicant.now).values_list("pk", flat=True)
    applicant.send_back_to_review()
    deliver_production_import(sent, admit_background=lambda *_: True, mark_served=lambda *_: None)
    job = applicant.job()
    assert (job.status, job.configuration_id, job.lease_token) == ("queued", None, None)
    assert applicant.asked() == RECEIVED
    applicant.approve()
    assert applicant.work() == "succeeded"
    assert applicant.saved() == [4, 8, 5]


@pytest.mark.parametrize("fault", [locked, revoked])
def test_no_error_of_a_file_stops_an_approval(
    application_role: None, applicant: Applicant, fault: Any
) -> None:
    applicant.confirm()
    url, form = applicant.approval()
    with fault(IMPORT_TABLES):
        assert applicant.console.post(url, form).status_code == 302
        applicant.plant.region.refresh_from_db()
        assert applicant.plant.region.status == RegionStatus.APPROVED
    assert applicant.work() == "succeeded"
    assert applicant.saved() == [4, 8, 5]


def test_values_are_never_written_without_approved_details(applicant: Applicant) -> None:
    applicant.confirm()
    with pytest.raises(IntegrityError, match="productionimportjob_conf_chk"), transaction.atomic():
        ProductionImportJob.objects.filter(plant=applicant.plant).update(
            status="writing", lease_token=applicant.job().import_key, lease_expires_at=NOW
        )
    with pytest.raises(ValueError, match="approved technical details"):
        commit_chunk(applicant.job(), Chunk([], 0, {}), Changes())
# Run once beside this change.
