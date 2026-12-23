import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.db import IntegrityError, connection, transaction
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.background.deadlines import DISPATCH_POLL_SECONDS, PUBLISH_BATCH
from pyracast.change_requests.models import ChangeRequest
from pyracast.change_requests.operations import approve_request, submit_production
from pyracast.change_requests.queries import request_detail
from pyracast.epias import AUTH_URL, BASE_URL, TIMEZONE, EpiasClient, EpiasError, EpiasPlant
from pyracast.errors import DomainError, ForbiddenError
from pyracast.forecasts.validation import validate_binding
from pyracast.incidents.detection_state import (
    DetectionDataStatus,
    OutageDetectionScan,
    OutageReferenceDecision,
    OutageReferenceSource,
    detection_status,
)
from pyracast.incidents.models import (
    OutageCandidate,
    OutageCandidateKind,
    OutageCandidateStatus,
    OutagePriority,
    OutageReviewStatus,
)
from pyracast.irradiance import local_day_bounds
from pyracast.metering.code_state import (
    StalePlantCodeError,
    plant_code_state,
    reviewed_market_code,
    workspace_code_state,
)
from pyracast.metering.directory_models import DirectoryRefresh, DirectoryScope
from pyracast.metering.directory_reconcile import (
    _apply_connection,
    _apply_proposal,
    reconcile_market_directory,
)
from pyracast.metering.models import (
    EicVerification,
    EpiasCollectionJob,
    EpiasConnection,
    EpiasConnectionRevision,
    EpiasJobStatus,
    EpiasSnapshot,
    EpiasSourceKind,
    OfficialScheduleBasis,
    OfficialScheduleHour,
    OfficialScheduleMapping,
    OfficialScheduleSource,
    PlantCodeProposal,
)
from pyracast.metering.official_schedules import (
    official_schedule_configured,
    official_schedule_hours,
    official_schedule_spans,
)
from pyracast.metering.operations import retry_eic_lookup
from pyracast.metering.plant_codes import connect_proposal
from pyracast.orchestration.onboarding import reconcile_eic_lookup, reconcile_production
from pyracast.orchestration.waiting_steps import WaitingStep, waiting_steps
from pyracast.plants.activation import activate_calibration
from pyracast.plants.approval import decide_review, resubmit_region
from pyracast.plants.capacity import Values
from pyracast.plants.measurements import (
    production_identity_at,
    production_identity_current,
    select_plant_meter,
)
from pyracast.plants.models import (
    MeasurementBasis,
    Plant,
    PlantConfiguration,
    PlantEvent,
    ProductionObservation,
)
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.performance import plant_production_comparison
from pyracast.plants.plan_source import OfficialPlanRead
from pyracast.plants.production import production_history
from pyracast.plants.production_changes import ProductionChange, change_production
from pyracast.regions.models import Region
from pyracast.regions.operations import (
    approve_location_change,
    request_location_change,
    require_available_location,
)
from pyracast.trash import purge_expired, restore_region, trash_region
from tests.support.admin_setup import form_fields
from tests.support.api import verified_admin
from tests.support.approvals import approve_region
from tests.support.concurrency import behind_open_transaction
from tests.support.domain import NOW, FakeAdapter, System, make_system
from tests.support.epias import PASSWORD, TICKET, USERNAME
from tests.support.market_directory import UNRELATED, check_proposal, publish
from tests.support.meter_periods import Meter, attach, detach, release, seed_revision
from tests.support.metering import NEXT_NIGHT, connect, connected
from tests.support.official_schedule import record_basis, stored_snapshot
from tests.support.plant_operations import make_plant, ready_run, saved_actuals
from tests.support.support_visits import (
    changes,
    editing_on,
    open_path,
    operator_in_visit,
    operator_session,
    support_headers,
)

pytestmark = pytest.mark.django_db(transaction=True)

CODE_A = "40W0000000000014"
CODE_B = "40W000000000123R"
CODE_C = "40W000000000788C"
MISTYPED_CODE = "40W0000000000015"
PLANT_A = EpiasPlant(71, CODE_A, "Alpha Solar GES", "ALPHA")
PLANT_A_ST = EpiasPlant(911, CODE_A, "Alpha Solar GES", "ALPHA")
PLANT_B = EpiasPlant(82, CODE_B, "Beta Solar GES", "BETA")
PLANT_B_ST = EpiasPlant(922, CODE_B, "Beta Solar GES", "BETA")
PLANT_C = EpiasPlant(93, CODE_C, "Gamma Solar GES", "GAMMA")
START = date(2025, 10, 23)
OFFICIAL_PLAN_READ = OfficialPlanRead(
    official_schedule_configured, official_schedule_hours, official_schedule_spans
)
EIC_VECTORS = json.loads(
    (
        Path(__file__).resolve().parents[1] / "web" / "tests" / "support" / "eic-cases.json"
    ).read_text(encoding="utf-8")
)
REFUSAL_TEXTS = {
    "length": "Enter 16 characters.",
    "characters": "Use only letters A-Z, digits or hyphens.",
    "shape": "This code looks mistyped. Check each character.",
    "mistyped": "This code looks mistyped. Check each character.",
}


@dataclass
class MarketStub:
    realtime: tuple[EpiasPlant, ...] = (PLANT_A, PLANT_B, PLANT_C)
    settlement: tuple[EpiasPlant, ...] = (PLANT_A_ST, PLANT_B_ST)
    calls: list[str] = field(default_factory=list)
    on_realtime: Callable[[], None] | None = None

    def client(self) -> EpiasClient:
        def handle(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if url == AUTH_URL:
                return httpx.Response(201, text=TICKET)
            if url == f"{BASE_URL}/powerplant-list":
                self.calls.append("realtime_directory")
                if self.on_realtime is not None:
                    self.on_realtime()
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {
                                "id": row.id,
                                "eic": row.eic,
                                "name": row.name,
                                "shortName": row.short_name,
                            }
                            for row in self.realtime or (UNRELATED,)
                        ]
                    },
                )
            if url == f"{BASE_URL}/injection-quantity-powerplant-list":
                self.calls.append("settlement_directory")
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {
                                "id": row.id,
                                "eic": row.eic,
                                "name": row.name,
                                "shortName": row.short_name,
                            }
                            for row in self.settlement or (UNRELATED,)
                        ]
                    },
                )
            raise AssertionError(f"Unexpected EPİAŞ HTTP request: {request.method} {url}")

        return EpiasClient(
            httpx.Client(transport=httpx.MockTransport(handle)),
            username=USERNAME,
            password=PASSWORD,
        )


def _attr(obj: Any, name: str) -> Any:
    return getattr(obj, name)


def _current_cfg(plant: Plant) -> PlantConfiguration:
    cfg_id = plant.current_configuration_id
    assert cfg_id is not None
    return PlantConfiguration.objects.get(pk=cfg_id)


def _plant_url(system: System, plant: Plant) -> str:
    return f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/"


def _code_url(system: System, plant: Plant) -> str:
    return f"{_plant_url(system, plant)}code/"


def _console_url(plant: Plant) -> str:
    return reverse("admin:workspace_plant", args=(plant.region_id,))


def _login(user: User) -> Client:
    client = Client()
    client.force_login(user)
    return client


def _get_code(client: Client, system: System, plant: Plant, **extra: Any) -> dict[str, Any]:
    response = client.get(_code_url(system, plant), **extra)
    assert response.status_code == 200, response.content
    return dict(response.json())


def _post_code(
    client: Client,
    system: System,
    plant: Plant,
    payload: dict[str, Any],
    *,
    headers: dict[str, str] | None = None,
) -> Any:
    return client.post(
        _code_url(system, plant),
        payload,
        content_type="application/json",
        headers=headers or {},
    )


def _run_lookup(proposal_id: int, stub: MarketStub, *, now: datetime = NOW) -> None:
    check_proposal(proposal_id, client=stub.client(), now=now)


def _connect_via_api(
    client: Client,
    system: System,
    plant: Plant,
    code: str,
    stub: MarketStub,
    *,
    now: datetime = NOW,
) -> dict[str, Any]:
    state = _get_code(client, system, plant)
    proposed = _post_code(
        client,
        system,
        plant,
        {"operation": "propose", "code": code, "expected_version": state["version"]},
    )
    assert proposed.status_code == 200, proposed.content
    proposal_id = proposed.json()["proposal"]["id"]
    _run_lookup(proposal_id, stub, now=now)
    found = _get_code(client, system, plant)
    assert found["proposal"]["state"] == "found", found
    done = _post_code(
        client,
        system,
        plant,
        {
            "operation": "connect",
            "proposal_id": proposal_id,
            "expected_version": found["version"],
        },
    )
    assert done.status_code == 200, done.content
    accepted = done.json()
    assert accepted["proposal"]["state"] == "accepted"
    assert not accepted["proposal"]["awaits_approval"]
    assert proposal_id in reconcile_production()
    live = _get_code(client, system, plant)
    assert live["connection"]["state"] == "connected"
    return live


def _put_details(
    client: Client,
    system: System,
    plant: Plant,
    *,
    name: str | None = None,
    mounting_type: str = "fixed",
    expected_revision: int | None = None,
    extra: dict[str, Any] | None = None,
) -> Any:
    plant.refresh_from_db()
    body: dict[str, Any] = {
        "name": name or plant.name,
        "mounting_type": mounting_type,
        "production_start": START.isoformat(),
        "measurement_basis": MeasurementBasis.NET_EXPORT,
        "expected_revision": expected_revision or plant.parameters_revision,
        **(extra or {}),
    }
    return client.put(_plant_url(system, plant), body, content_type="application/json")


def _record_meter_day(
    connection_row: EpiasConnection,
    configuration: PlantConfiguration,
    day: date,
    noon_mwh: float,
    *,
    source_kind: str = EpiasSourceKind.REALTIME_GENERATION,
    provider_id: int | None = None,
    now: datetime = NOW,
) -> EpiasSnapshot:
    pid = (
        provider_id
        if provider_id is not None
        else (
            connection_row.settlement_plant_id
            if source_kind == EpiasSourceKind.SETTLEMENT_INJECTION
            else connection_row.provider_plant_id
        )
    )
    assert pid is not None
    provider_plant = {"id": pid, "eic": connection_row.eic}
    stamp = now + timedelta(minutes=1)
    job = EpiasCollectionJob.objects.create(
        connection=connection_row,
        plant_id=connection_row.plant_id,
        configuration=configuration,
        connection_revision=connection_row.revision,
        provider_plant=provider_plant,
        target_date=day,
        source_kind=source_kind,
        scheduled_for=stamp,
        available_at=stamp,
        status=EpiasJobStatus.SUCCEEDED,
    )
    start, _ = local_day_bounds(day, TIMEZONE.key)
    readings = [
        {
            "period_start": (start + timedelta(hours=h)).isoformat(),
            "period_end": (start + timedelta(hours=h + 1)).isoformat(),
            "total_mwh": noon_mwh if h == 12 else 0.0,
            "sun_mwh": noon_mwh if h == 12 else 0.0,
        }
        for h in range(24)
    ]
    return EpiasSnapshot.objects.create(
        job=job,
        attempt=1,
        connection=connection_row,
        configuration=configuration,
        target_date=day,
        source_kind=source_kind,
        provider_plant=provider_plant,
        collected_at=now,
        available_at=now,
        raw_payload={"items": []},
        readings=readings,
        content_sha256="a" * 64,
        complete=True,
    )


def _console_post(client: Client, url: str, fields: dict[str, str], **extra: Any) -> Any:
    return client.post(url, {**fields, **extra})


def _make_other_workspace(label: str) -> tuple[System, Plant]:
    system = make_system(approved=True, label=label)
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(
            production_start=START,
            name=f"{label} plant",
        ),
        Values(100, 130, START),
    )
    return system, plant


def _create_observation(**values: Any) -> ProductionObservation:
    if "measurement_basis" not in values:
        config = values.get("configuration")
        values["measurement_basis"] = (
            config.measurement_basis if config is not None else "net_export"
        )
    return ProductionObservation.objects.create(**values)


def test_p1_put_refuses_eic_without_changing_plant(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    client = _login(system.member)
    before_config = plant.current_configuration_id
    before_rev = plant.parameters_revision

    response = _put_details(client, system, plant, extra={"eic": CODE_B})

    assert response.status_code == 400
    plant.refresh_from_db()
    assert plant.current_configuration_id == before_config
    assert plant.parameters_revision == before_rev


def test_p1_ordinary_saves_and_approvals_preserve_open_proposal_lease_and_verification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    stub = MarketStub(realtime=(PLANT_A,), settlement=(PLANT_A_ST,))
    system, plant = make_plant(monkeypatch)
    admin_client = _login(system.member)
    _connect_via_api(admin_client, system, plant, CODE_A, stub)
    plant.refresh_from_db()
    conn_before = EpiasConnection.objects.get(plant=plant)

    visit_client, visit = operator_in_visit(system.tenant)
    editing_on(visit_client, visit)
    headers = support_headers(visit_client, visit)
    state = _get_code(visit_client, system, plant, headers=headers)
    proposed = _post_code(
        visit_client,
        system,
        plant,
        {"operation": "propose", "code": CODE_B, "expected_version": state["version"]},
        headers=headers,
    )
    assert proposed.status_code == 200, proposed.content
    proposal_id = proposed.json()["proposal"]["id"]
    _run_lookup(proposal_id, stub)

    # Queue a real console verification on not-found proposal B and attach a lease.
    console_client, _ = verified_admin()
    page = console_client.get(_console_url(plant))
    queued = _console_post(
        console_client,
        _console_url(plant),
        form_fields(page.content, "epias_connect"),
        **{"epias-provider_plant_id": str(PLANT_B.id)},
    )
    assert queued.status_code == 302, queued.content
    proposals = PlantCodeProposal.objects
    lease = uuid4()
    expires = NOW + timedelta(minutes=10)
    refresh = DirectoryRefresh.objects.create(
        scope="realtime",
        requested_at=NOW,
        available_at=NOW,
        status="running",
        lease_token=lease,
        lease_expires_at=expires,
    )
    verification = EicVerification.objects.get(lookup_id=proposal_id)

    # Rename: 200, one rename event, no configuration, proposal/lease/verification intact.
    cfg_before = plant.current_configuration_id
    renamed = _put_details(admin_client, system, plant, name="Renamed solar plant")
    assert renamed.status_code == 200, renamed.content
    plant.refresh_from_db()
    assert plant.current_configuration_id == cfg_before
    assert PlantEvent.objects.filter(plant=plant, action="plant_renamed").count() == 1
    row = proposals.get(pk=proposal_id)
    assert row.retired_at is None
    assert DirectoryRefresh.objects.get(pk=refresh.pk).lease_token == lease
    assert EicVerification.objects.filter(pk=verification.pk).exists()

    # Physical edit on approved plant: new configuration carries eic and code_run; B survives.
    edited = _put_details(
        admin_client,
        system,
        plant,
        mounting_type="tracking",
        extra={
            "measurement_basis": MeasurementBasis.AC_GENERATION,
            "inverter_capacity_mw": 100,
        },
    )
    assert edited.status_code == 200, edited.content
    plant.refresh_from_db()
    assert plant.current_configuration_id != cfg_before
    cfg = _current_cfg(plant)
    assert cfg.eic == CODE_A
    assert _attr(cfg, "code_run") == 1
    row.refresh_from_db()
    assert row.retired_at is None
    assert DirectoryRefresh.objects.get(pk=refresh.pk).lease_token == lease
    assert EicVerification.objects.filter(pk=verification.pk).exists()
    conn_after = EpiasConnection.objects.get(plant=plant)
    assert (conn_after.revision, conn_after.reconnect_required) == (
        conn_before.revision,
        conn_before.reconnect_required,
    )

    # Capacity save: configuration unchanged; B and verification survive.
    cap_resp = admin_client.post(
        f"{_plant_url(system, plant)}capacity/",
        {
            "operation": "add",
            "revision": 1,
            "first_day": (NOW.date() - timedelta(days=1)).isoformat(),
            "dc_capacity_mw": 140,
            "export_limit_mw": 110,
        },
        content_type="application/json",
    )
    assert cap_resp.status_code == 200, cap_resp.content
    plant.refresh_from_db()
    assert plant.current_configuration_id == cfg.pk
    row.refresh_from_db()
    assert row.retired_at is None
    assert DirectoryRefresh.objects.get(pk=refresh.pk).lease_token == lease
    assert EicVerification.objects.filter(pk=verification.pk).exists()

    # Region re-approval after location move carries eic and code_run; B survives.
    system.region.refresh_from_db()
    move = request_location_change(
        Member(system.member),
        system.region.pk,
        system.tenant.pk,
        latitude=40.5,
        longitude=29.5,
        expected_revision=system.region.revision,
    )
    approve_location_change(
        system.admin,
        move.pk,
        expected_revision=system.region.revision,
        expected_status=system.region.status,
    )
    system.region.refresh_from_db()
    approve_region(system.admin, system.region.pk, None, NOW, verified_market_code=False)
    plant.refresh_from_db()
    cfg_reapproved = _current_cfg(plant)
    assert cfg_reapproved.pk != cfg.pk
    assert (cfg_reapproved.eic, _attr(cfg_reapproved, "code_run")) == (CODE_A, 1)
    row.refresh_from_db()
    assert row.retired_at is None
    assert DirectoryRefresh.objects.get(pk=refresh.pk).lease_token == lease
    assert EicVerification.objects.filter(pk=verification.pk).exists()

    # Initial approval of a pending plant with active lease on proposal B.
    pending_sys = make_system(approved=False, label="pending-p1")
    pending_client = _login(pending_sys.member)
    pending_plant = create_plant(
        Member(pending_sys.member),
        pending_sys.tenant.pk,
        pending_sys.region.pk,
        PlantParameters(production_start=START, name="Pending P1"),
        Values(100, 130, START),
    )
    p_state = _get_code(pending_client, pending_sys, pending_plant)
    p_prop = _post_code(
        pending_client,
        pending_sys,
        pending_plant,
        {"operation": "propose", "code": CODE_B, "expected_version": p_state["version"]},
    )
    assert p_prop.status_code == 200, p_prop.content
    p_id = p_prop.json()["proposal"]["id"]
    p_lease = uuid4()
    settlement = DirectoryRefresh.objects.create(
        scope="settlement",
        requested_at=NOW,
        available_at=NOW,
        status="running",
        lease_token=p_lease,
        lease_expires_at=expires,
    )
    validate_binding(
        pending_sys.admin, pending_sys.binding.pk, FakeAdapter(), NOW - timedelta(hours=1)
    )
    approve_region(
        pending_sys.admin,
        pending_sys.region.pk,
        pending_sys.binding.pk,
        NOW,
        verified_market_code=False,
    )
    pending_plant.refresh_from_db()
    assert pending_plant.current_configuration is not None
    assert (
        pending_plant.current_configuration.eic,
        _attr(pending_plant.current_configuration, "code_run"),
    ) == ("", 0)
    p_row = proposals.get(pk=p_id)
    assert p_row.retired_at is None
    assert DirectoryRefresh.objects.get(pk=settlement.pk).lease_token == p_lease


def test_p2_code_only_actions_make_no_configuration_and_keep_every_fact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    stub = MarketStub(realtime=(PLANT_A, PLANT_B), settlement=(PLANT_A_ST,))
    system, plant = make_plant(monkeypatch)
    client = _login(system.member)
    viewer = User.objects.create_user(username="p2-viewer", email="p2-viewer@example.com")
    EmailAddress.objects.create(user=viewer, email=viewer.email, verified=True, primary=True)
    Membership.objects.create(user=viewer, tenant=system.tenant, role=WorkspaceRole.VIEWER)

    assert _put_details(client, system, plant, extra={"eic": CODE_C}).status_code == 400

    _connect_via_api(client, system, plant, CODE_A, stub)
    stub.calls.clear()
    plant.refresh_from_db()
    config = _current_cfg(plant)
    conn = EpiasConnection.objects.get(plant=plant)
    rev_row = EpiasConnectionRevision.objects.get(connection=conn, revision=conn.revision)

    day = date(2026, 11, 5)
    saved_actuals(system, day)
    day_start, _ = local_day_bounds(day, TIMEZONE.key)
    noon, noon_end = day_start + timedelta(hours=12), day_start + timedelta(hours=13)
    change_production(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        configuration_id=config.pk,
        unit="MWh",
        changes=[ProductionChange(noon, noon_end, None, "set", Decimal("5.0"))],
    )
    req = submit_production(
        Member(viewer),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        configuration_id=config.pk,
        unit="MWh",
        changes=[
            ProductionChange(
                noon + timedelta(hours=1),
                noon_end + timedelta(hours=1),
                None,
                "set",
                Decimal("4.0"),
            )
        ],
        reason="Meter check",
        idempotency_key=uuid4(),
    )
    cal_run = ready_run(system, plant)
    activate_calibration(
        Platform(system.admin),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        calibration_id=cal_run.pk,
    )
    ref = OutageReferenceDecision.objects.create(
        configuration=config,
        meter_identity=rev_row,
        source=OutageReferenceSource.SOLCAST,
        evidence={"days": 30},
    )
    scan = OutageDetectionScan.objects.create(
        plant=plant,
        configuration=config,
        next_scan_at=NOW,
        data_status=DetectionDataStatus.AVAILABLE,
        checkpoint={"meter_identity": rev_row.pk},
    )
    candidate = OutageCandidate.objects.create(
        plant=plant,
        kind=OutageCandidateKind.SHORT_STOP,
        status=OutageCandidateStatus.RECOVERED,
        priority=OutagePriority.RED,
        starts_at=noon,
        ends_at=noon_end,
        observed_through=noon_end,
        actual_mwh=0.0,
        expected_mwh=5.0,
        severity=1.0,
        evidence={},
        evidence_start=noon,
        evidence_end=noon_end,
        evaluated_at=NOW,
        algorithm_version="v1",
        tracked_from=noon,
        tracked_through=noon_end,
        review_status=OutageReviewStatus.REJECTED,
        reviewed_by=system.member,
        reviewed_at=NOW,
    )
    mapping = OfficialScheduleMapping.objects.create(
        plant=plant,
        starts_on=day,
        source=OfficialScheduleSource.EPIAS_PMS,
        connection_revision=rev_row,
        verified_revision=rev_row,
        plant_eic=CODE_A,
        pms_plant_id=PLANT_A.id,
    )
    record_basis(
        OfficialScheduleBasis.objects.create(
            mapping=mapping,
            starts_on=day,
            measurement_basis=MeasurementBasis.NET_EXPORT,
            confirmed_by=system.admin,
            confirmed_at=NOW,
        )
    )
    plan_snap = stored_snapshot(mapping, day, NOW)
    OfficialScheduleHour.objects.create(snapshot=plan_snap, interval_start=noon, planned_mwh=8)

    open_jobs_before = list(
        EpiasCollectionJob.objects.filter(connection=conn, status=EpiasJobStatus.PENDING)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    before_plan = [
        (h.start, h.planned_energy_mwh, h.actual_energy_mwh)
        for h in plant_production_comparison(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            start_date=day,
            end_date=day,
            official_plan_read=OFFICIAL_PLAN_READ,
        )
        .days[0]
        .hours
        if h.planned_energy_mwh is not None
    ]
    assert before_plan == [(noon.astimezone(UTC), Decimal("8"), Decimal("5"))]

    for code in (CODE_C, CODE_B):
        st = _get_code(client, system, plant)
        prop = _post_code(
            client,
            system,
            plant,
            {"operation": "propose", "code": code, "expected_version": st["version"]},
        )
        assert prop.status_code == 200, prop.content
        pid = prop.json()["proposal"]["id"]
        _run_lookup(pid, stub)
        after = _get_code(client, system, plant)
        assert after["proposal"]["state"] == ("not_found" if code == CODE_C else "found")
        withdrawn = _post_code(
            client,
            system,
            plant,
            {"operation": "withdraw", "proposal_id": pid, "expected_version": after["version"]},
        )
        assert withdrawn.status_code == 200, withdrawn.content

    plant.refresh_from_db()
    conn.refresh_from_db()
    scan.refresh_from_db()
    candidate.refresh_from_db()
    assert plant.current_configuration_id == config.pk
    assert plant.parameters_revision == 1
    assert (conn.enabled, conn.revision, conn.eic) == (True, 1, CODE_A)
    assert (
        list(
            EpiasCollectionJob.objects.filter(connection=conn, status=EpiasJobStatus.PENDING)
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        == open_jobs_before
    )
    assert not EpiasCollectionJob.objects.filter(
        connection=conn, status=EpiasJobStatus.SUPERSEDED
    ).exists()
    assert production_identity_current(cal_run)
    assert OutageReferenceDecision.objects.filter(pk=ref.pk).exists()
    assert detection_status(plant)["data_status"] == DetectionDataStatus.AVAILABLE
    assert candidate.review_status == OutageReviewStatus.REJECTED
    assert candidate.retired_at is None
    assert stub.calls == ["realtime_directory", "realtime_directory", "settlement_directory"]
    after_plan = [
        (h.start, h.planned_energy_mwh, h.actual_energy_mwh)
        for h in plant_production_comparison(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            start_date=day,
            end_date=day,
            official_plan_read=OFFICIAL_PLAN_READ,
        )
        .days[0]
        .hours
        if h.planned_energy_mwh is not None
    ]
    assert after_plan == before_plan
    fp = request_detail(Member(system.member), system.tenant.pk, req.pk)["review_fingerprint"]
    approve_request(Member(system.member), system.tenant.pk, req.pk, review_fingerprint=fp)
    assert ChangeRequest.objects.get(pk=req.pk).status == "approved"


def test_p3_first_code_connects_only_after_explicit_connect_of_shown_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    stub = MarketStub()
    system, plant = make_plant(monkeypatch, eic=CODE_A)
    client = _login(system.member)

    lookup_id = PlantCodeProposal.objects.open().get(plant=plant).pk
    check_proposal(lookup_id, client=stub.client())
    reconcile_production()
    assert not EpiasConnection.objects.filter(plant=plant, enabled=True).exists()

    found = _get_code(client, system, plant)
    assert found["proposal"] == {
        "id": lookup_id,
        "code": CODE_A,
        "state": "found",
        "registered_name": PLANT_A.name,
    }
    checking = _post_code(
        client,
        system,
        plant,
        {"operation": "propose", "code": CODE_B, "expected_version": found["version"]},
    )
    assert checking.status_code == 200
    checking_body = checking.json()
    refused = _post_code(
        client,
        system,
        plant,
        {
            "operation": "connect",
            "proposal_id": checking_body["proposal"]["id"],
            "expected_version": checking_body["version"],
        },
    )
    assert refused.status_code == 409
    assert not EpiasConnection.objects.filter(plant=plant).exists()

    prop_a = _post_code(
        client,
        system,
        plant,
        {"operation": "propose", "code": CODE_A, "expected_version": checking_body["version"]},
    )
    assert prop_a.status_code == 200
    pid_a = prop_a.json()["proposal"]["id"]
    _run_lookup(pid_a, stub)
    reconcile_production()
    assert not EpiasConnection.objects.filter(plant=plant).exists()

    ready = _get_code(client, system, plant)
    cfg_before = plant.current_configuration_id
    connected_resp = _post_code(
        client,
        system,
        plant,
        {"operation": "connect", "proposal_id": pid_a, "expected_version": ready["version"]},
    )
    assert connected_resp.status_code == 200, connected_resp.content
    assert connected_resp.json()["proposal"]["state"] == "accepted"
    assert reconcile_production() == [pid_a]
    plant.refresh_from_db()
    conn = EpiasConnection.objects.get(plant=plant)
    assert (conn.enabled, conn.revision, conn.eic, conn.name) == (True, 1, CODE_A, PLANT_A.name)
    assert plant.current_configuration_id == cfg_before
    assert cfg_before is not None
    cfg = PlantConfiguration.objects.get(pk=cfg_before)
    assert (cfg.eic, _attr(cfg, "code_run")) == (CODE_A, 1)
    epias_ev = PlantEvent.objects.get(plant=plant, action="epias_connected")
    assert epias_ev.details["origin"] == "system"
    code_ev = PlantEvent.objects.get(plant=plant, action="plant_code_changed")
    assert code_ev.details["previous_code"] == ""
    assert code_ev.details["configuration_id"] is None
    assert code_ev.details["accepted_by"] == system.member.pk
    assert code_ev.details["accepted_origin"] == "workspace"


def test_p3_deferred_connect_deferred_switch_and_r6_version_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    stub = MarketStub()
    sys1 = make_system(approved=False, label="p3-pending")
    c1 = _login(sys1.member)
    p1 = create_plant(
        Member(sys1.member),
        sys1.tenant.pk,
        sys1.region.pk,
        PlantParameters(production_start=START, name="Pending"),
        Values(100, 130, START),
    )
    st = _get_code(c1, sys1, p1)
    prop = _post_code(
        c1, sys1, p1, {"operation": "propose", "code": CODE_A, "expected_version": st["version"]}
    )
    pid = prop.json()["proposal"]["id"]
    _run_lookup(pid, stub)
    found = _get_code(c1, sys1, p1)
    acc = _post_code(
        c1,
        sys1,
        p1,
        {"operation": "connect", "proposal_id": pid, "expected_version": found["version"]},
    )
    assert acc.status_code == 200
    assert acc.json()["proposal"]["state"] == "accepted"
    assert acc.json()["proposal"]["awaits_approval"] is True
    assert not EpiasConnection.objects.filter(plant=p1).exists()

    validate_binding(sys1.admin, sys1.binding.pk, FakeAdapter(), NOW - timedelta(hours=1))
    approve_region(sys1.admin, sys1.region.pk, sys1.binding.pk, NOW, verified_market_code=False)
    reconcile_production()
    conn1 = EpiasConnection.objects.get(plant=p1)
    assert conn1.enabled
    assert conn1.eic == CODE_A
    ev1 = PlantEvent.objects.get(plant=p1, action="plant_code_changed")
    assert ev1.actor_id is None
    assert ev1.details["origin"] == "system"
    assert ev1.details["accepted_by"] == sys1.member.pk
    assert ev1.details["accepted_origin"] == "workspace"

    # Deferred switch (D1): plant with A connected in review -> accept B -> approve -> new config.
    sys1.region.refresh_from_db()
    move = request_location_change(
        Member(sys1.member),
        sys1.region.pk,
        sys1.tenant.pk,
        latitude=40.6,
        longitude=29.6,
        expected_revision=sys1.region.revision,
    )
    approve_location_change(
        sys1.admin,
        move.pk,
        expected_revision=sys1.region.revision,
        expected_status=sys1.region.status,
    )
    sys1.region.refresh_from_db()
    st2 = _get_code(c1, sys1, p1)
    prop_b = _post_code(
        c1, sys1, p1, {"operation": "propose", "code": CODE_B, "expected_version": st2["version"]}
    )
    pid_b = prop_b.json()["proposal"]["id"]
    _run_lookup(pid_b, stub)
    found_b = _get_code(c1, sys1, p1)
    acc_b = _post_code(
        c1,
        sys1,
        p1,
        {"operation": "connect", "proposal_id": pid_b, "expected_version": found_b["version"]},
    )
    assert acc_b.status_code == 200
    assert acc_b.json()["proposal"]["state"] == "accepted"
    approve_region(sys1.admin, sys1.region.pk, None, NOW, verified_market_code=False)
    reconcile_production()
    p1.refresh_from_db()
    cfg_b = _current_cfg(p1)
    assert (cfg_b.eic, _attr(cfg_b, "code_run"), cfg_b.created_by_id) == (
        CODE_B,
        2,
        sys1.member.pk,
    )
    cfg_ev = PlantEvent.objects.filter(plant=p1, action="configuration_created").latest("pk")
    assert cfg_ev.actor_id is None
    assert cfg_ev.details["changed_fields"] == ["eic"]
    epias_b = PlantEvent.objects.filter(plant=p1, action="epias_connected").latest("pk")
    assert epias_b.actor_id is None
    assert epias_b.details["origin"] == "system"
    code_b_ev = PlantEvent.objects.filter(plant=p1, action="plant_code_changed").latest("pk")
    assert code_b_ev.actor_id is None
    assert code_b_ev.details["accepted_by"] == sys1.member.pk
    assert code_b_ev.details["configuration_id"] == cfg_b.pk

    # R6: in review with B connected, accept C, console disconnects B -> approval clears acceptance.
    sys1.region.refresh_from_db()
    move2 = request_location_change(
        Member(sys1.member),
        sys1.region.pk,
        sys1.tenant.pk,
        latitude=40.7,
        longitude=29.7,
        expected_revision=sys1.region.revision,
    )
    approve_location_change(
        sys1.admin,
        move2.pk,
        expected_revision=sys1.region.revision,
        expected_status=sys1.region.status,
    )
    sys1.region.refresh_from_db()
    st3 = _get_code(c1, sys1, p1)
    prop_c = _post_code(
        c1, sys1, p1, {"operation": "propose", "code": CODE_C, "expected_version": st3["version"]}
    )
    pid_c = prop_c.json()["proposal"]["id"]
    _run_lookup(pid_c, stub)
    found_c = _get_code(c1, sys1, p1)
    acc_c = _post_code(
        c1,
        sys1,
        p1,
        {"operation": "connect", "proposal_id": pid_c, "expected_version": found_c["version"]},
    )
    assert acc_c.json()["proposal"]["state"] == "accepted"

    console_client, _ = verified_admin()
    page = console_client.get(_console_url(p1))
    disc = _console_post(
        console_client, _console_url(p1), form_fields(page.content, "epias_disconnect")
    )
    assert disc.status_code == 302
    epias_count_before = PlantEvent.objects.filter(plant=p1, action="epias_connected").count()
    approve_region(sys1.admin, sys1.region.pk, None, NOW, verified_market_code=False)
    cfg_after_approve = Plant.objects.get(pk=p1.pk).current_configuration_id
    reconcile_production()
    assert PlantEvent.objects.filter(plant=p1, action="epias_connected").count() == (
        epias_count_before
    )
    assert Plant.objects.get(pk=p1.pk).current_configuration_id == cfg_after_approve
    after_r6 = _get_code(c1, sys1, p1)
    assert after_r6["connection"]["state"] == "held"
    assert after_r6["proposal"]["state"] == "found"
    fresh_switch = _post_code(
        c1,
        sys1,
        p1,
        {"operation": "connect", "proposal_id": pid_c, "expected_version": after_r6["version"]},
    )
    assert fresh_switch.status_code == 200
    assert reconcile_production() == [pid_c]
    assert EpiasConnection.objects.get(plant=p1).eic == CODE_C


def test_p4_renumbered_realtime_id_keeps_calibration_evidence_and_hides_old_readings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    stub = MarketStub(realtime=(PLANT_A,), settlement=(PLANT_A_ST,))
    system, plant = make_plant(monkeypatch)
    conn = connect(plant, system.admin, client=stub.client(), identity=PLANT_A)
    config = _current_cfg(plant)
    mon = date(2026, 11, 2)
    saved_actuals(system, mon)
    snap = _record_meter_day(conn, config, mon, 10.0)
    cal_run = ready_run(system, plant)
    cal_run.production_snapshot_ids = [snap.pk]
    cal_run.save(update_fields=("production_snapshot_ids",))
    activate_calibration(
        Platform(system.admin),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        calibration_id=cal_run.pk,
    )
    assert production_identity_current(cal_run)

    renumbered = EpiasPlant(171, CODE_A, PLANT_A.name, "A2")
    stub.realtime = (renumbered,)
    connect(plant, system.admin, client=stub.client(), identity=renumbered)
    assert production_identity_current(cal_run)
    mon_start, mon_end = local_day_bounds(mon, TIMEZONE.key)
    rows, _ = select_plant_meter(plant, mon_start, mon_end, NOW)
    assert rows == []


@pytest.mark.parametrize("kind", ["realtime", "settlement"])
def test_p4_renumbered_id_reconnect_live_and_e1_invisibility(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    stub = MarketStub()
    system, plant = make_plant(monkeypatch)
    client = _login(system.member)
    viewer = User.objects.create_user(username=f"p4v-{kind}", email=f"p4v-{kind}@example.com")
    EmailAddress.objects.create(user=viewer, email=viewer.email, verified=True, primary=True)
    Membership.objects.create(user=viewer, tenant=system.tenant, role=WorkspaceRole.VIEWER)

    _connect_via_api(client, system, plant, CODE_A, stub)
    plant.refresh_from_db()
    config = _current_cfg(plant)
    conn = EpiasConnection.objects.get(plant=plant)
    mon, tue = date(2026, 11, 2), date(2026, 11, 3)
    mon_snap = _record_meter_day(conn, config, mon, 10.0)
    _record_meter_day(conn, config, tue, 10.0)
    tue_13 = local_day_bounds(tue, TIMEZONE.key)[0] + timedelta(hours=13)
    change_production(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        configuration_id=config.pk,
        unit="MWh",
        changes=[
            ProductionChange(tue_13, tue_13 + timedelta(hours=1), None, "set", Decimal("6.0"))
        ],
    )
    req = submit_production(
        Member(viewer),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        configuration_id=config.pk,
        unit="MWh",
        changes=[
            ProductionChange(
                tue_13 + timedelta(hours=1),
                tue_13 + timedelta(hours=2),
                None,
                "set",
                Decimal("4.0"),
            )
        ],
        reason="Meter check",
        idempotency_key=uuid4(),
    )
    cal_run = ready_run(system, plant)
    cal_run.production_snapshot_ids = [mon_snap.pk]
    cal_run.save(update_fields=("production_snapshot_ids",))
    activate_calibration(
        Platform(system.admin),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        calibration_id=cal_run.pk,
    )
    saved_actuals(system, mon)
    saved_actuals(system, tue)
    assert production_identity_current(cal_run)

    new_rt = EpiasPlant(171 if kind == "realtime" else PLANT_A.id, CODE_A, PLANT_A.name, "A2")
    new_st = EpiasPlant(1911 if kind == "settlement" else PLANT_A_ST.id, CODE_A, PLANT_A.name, "A2")
    stub.realtime = (new_rt,)
    stub.settlement = (new_st,)
    stub.calls.clear()

    console_client, _ = verified_admin()
    page = console_client.get(_console_url(plant))
    recheck = _console_post(
        console_client, _console_url(plant), form_fields(page.content, "epias_reconnect")
    )
    assert recheck.status_code == 302, recheck.content
    conn.refresh_from_db()
    assert conn.enabled is True
    assert not PlantEvent.objects.filter(plant=plant, action="epias_disconnected").exists()

    hidden_proposal = PlantCodeProposal.objects.get(plant=plant, retired_at__isnull=True)
    ws_checking = _get_code(client, system, plant)
    assert ws_checking["connection"]["state"] == "connected"
    assert ws_checking["proposal"] == {"state": "none"}
    site = client.get(f"/api/tenants/{system.tenant.pk}/sites/").json()["results"][0]
    assert all(
        reason["remedy"] != "market_code_checking"
        for reason in site["plant"]["parameters"]["forecast_reasons"]
    )
    assert (
        _post_code(
            client,
            system,
            plant,
            {
                "operation": "withdraw",
                "proposal_id": hidden_proposal.pk,
                "expected_version": ws_checking["version"],
            },
        ).status_code
        == 404
    )
    assert (
        _post_code(
            client,
            system,
            plant,
            {
                "operation": "connect",
                "proposal_id": hidden_proposal.pk,
                "expected_version": ws_checking["version"],
            },
        ).status_code
        == 404
    )
    noop = _post_code(
        client,
        system,
        plant,
        {"operation": "propose", "code": CODE_A, "expected_version": ws_checking["version"]},
    )
    assert noop.status_code == 200
    assert PlantCodeProposal.objects.get(pk=hidden_proposal.pk).retired_at is None

    hidden_proposal = PlantCodeProposal.objects.select_related("verification").get(
        pk=hidden_proposal.pk
    )
    client_stub = stub.client()
    for scope in DirectoryScope:
        assert publish(scope, client_stub, NOW).status == "succeeded"
    _apply_proposal(hidden_proposal)
    assert stub.calls == ["realtime_directory", "settlement_directory"]

    ws_after = _get_code(client, system, plant)
    assert ws_after["proposal"] == {"state": "none"}
    assert (
        _post_code(
            client,
            system,
            plant,
            {
                "operation": "withdraw",
                "proposal_id": hidden_proposal.pk,
                "expected_version": ws_after["version"],
            },
        ).status_code
        == 404
    )

    review_page = console_client.get(_console_url(plant))
    body = review_page.content.decode()
    assert PLANT_A.name in body
    assert str(new_rt.id) in body
    assert str(new_st.id) in body
    connect_resp = _console_post(
        console_client,
        _console_url(plant),
        form_fields(review_page.content, "epias_connect_proposal"),
    )
    assert connect_resp.status_code == 302, connect_resp.content

    plant.refresh_from_db()
    conn.refresh_from_db()
    rev2 = EpiasConnectionRevision.objects.get(connection=conn, revision=conn.revision)
    assert plant.current_configuration_id == config.pk
    assert rev2.meter_period_start == rev2.revision
    assert _attr(rev2, "code_run_start") == 1
    assert production_identity_current(cal_run)
    assert production_identity_at(cal_run, NOW)
    tue_start, tue_end = local_day_bounds(tue, TIMEZONE.key)
    rows, _ = select_plant_meter(plant, tue_start, tue_end, NOW)
    assert [(r.starts_at, r.energy_mwh) for r in rows] == [(tue_13, 6.0)]
    hist = production_history(plant, start_date=tue, end_date=tue)
    assert hist["intervals"][12]["effective"] is None
    assert hist["intervals"][13]["effective"]["energy_mwh"] == 6.0
    fp = request_detail(Member(system.member), system.tenant.pk, req.pk)["review_fingerprint"]
    approve_request(Member(system.member), system.tenant.pk, req.pk, review_fingerprint=fp)
    assert ChangeRequest.objects.get(pk=req.pk).status == "approved"


def test_p4_non_contradicting_enabled_recheck_retires_and_enriches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    stub = MarketStub(realtime=(PLANT_A,), settlement=())
    system, plant = make_plant(monkeypatch)
    client = _login(system.member)
    _connect_via_api(client, system, plant, CODE_A, stub)
    conn = EpiasConnection.objects.get(plant=plant)
    assert conn.settlement_plant_id is None
    console_client, _ = verified_admin()

    page = console_client.get(_console_url(plant))
    assert (
        _console_post(
            console_client, _console_url(plant), form_fields(page.content, "epias_reconnect")
        ).status_code
        == 302
    )
    prop1 = PlantCodeProposal.objects.get(plant=plant, retired_at__isnull=True)
    _run_lookup(prop1.pk, stub)
    prop1.refresh_from_db()
    assert prop1.resolution == "superseded"
    conn.refresh_from_db()
    assert (conn.revision, conn.settlement_plant_id) == (1, None)

    stub.settlement = (PLANT_A_ST,)
    later = NOW + timedelta(minutes=5)
    monkeypatch.setattr(timezone, "now", lambda: later)
    page2 = console_client.get(_console_url(plant))
    assert (
        _console_post(
            console_client, _console_url(plant), form_fields(page2.content, "epias_reconnect")
        ).status_code
        == 302
    )
    prop2 = PlantCodeProposal.objects.get(plant=plant, retired_at__isnull=True)
    _run_lookup(prop2.pk, stub, now=later)
    prop2.refresh_from_db()
    assert prop2.resolution == "superseded"
    conn_reloaded = EpiasConnection.objects.get(pk=conn.pk)
    assert (conn_reloaded.revision, conn_reloaded.settlement_plant_id) == (1, PLANT_A_ST.id)
    assert conn_reloaded.settlement_checked_at == later
    assert EpiasCollectionJob.objects.filter(
        connection=conn, source_kind=EpiasSourceKind.SETTLEMENT_INJECTION
    ).exists()


def test_p4_switch_aba_isolates_readings_and_keeps_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    stub = MarketStub()
    system, plant = make_plant(monkeypatch)
    client = _login(system.member)
    viewer = User.objects.create_user(username="p4-viewer", email="p4-viewer@example.com")
    EmailAddress.objects.create(user=viewer, email=viewer.email, verified=True, primary=True)
    Membership.objects.create(user=viewer, tenant=system.tenant, role=WorkspaceRole.VIEWER)

    _connect_via_api(client, system, plant, CODE_A, stub)
    plant.refresh_from_db()
    cfg_a = _current_cfg(plant)
    conn = EpiasConnection.objects.get(plant=plant)
    mon, tue = date(2026, 11, 2), date(2026, 11, 3)
    snap_a = _record_meter_day(conn, cfg_a, mon, 10.0)
    _record_meter_day(conn, cfg_a, tue, 10.0)
    tue_noon = local_day_bounds(tue, TIMEZONE.key)[0] + timedelta(hours=12)
    typed = tue_noon - timedelta(hours=1)
    change_production(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        configuration_id=cfg_a.pk,
        unit="MWh",
        changes=[ProductionChange(typed, typed + timedelta(hours=1), None, "set", Decimal("9.0"))],
    )
    cal_a = ready_run(system, plant)
    cal_a.production_snapshot_ids = [snap_a.pk]
    cal_a.save(update_fields=("production_snapshot_ids",))
    activate_calibration(
        Platform(system.admin),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        calibration_id=cal_a.pk,
    )
    saved_actuals(system, mon)
    saved_actuals(system, tue)

    _connect_via_api(client, system, plant, CODE_B, stub)
    plant.refresh_from_db()
    cfg_b = _current_cfg(plant)
    conn.refresh_from_db()
    assert cfg_b.pk != cfg_a.pk
    assert (cfg_b.eic, _attr(cfg_b, "code_run")) == (CODE_B, 2)
    assert not production_identity_current(cal_a)
    cfg_ev = PlantEvent.objects.filter(plant=plant, action="configuration_created").latest("pk")
    assert cfg_ev.details["changed_fields"] == ["eic"]

    _record_meter_day(conn, cfg_b, tue, 3.0)
    mon_start, _ = local_day_bounds(mon, TIMEZONE.key)
    _, tue_end = local_day_bounds(tue, TIMEZONE.key)
    meter_rows, _ = select_plant_meter(plant, mon_start, tue_end, NOW)
    assert all(r.starts_at >= local_day_bounds(tue, TIMEZONE.key)[0] for r in meter_rows)
    assert next(r.energy_mwh for r in meter_rows if r.starts_at == tue_noon) == 3.0
    assert next(r.energy_mwh for r in meter_rows if r.starts_at == typed) == 9.0
    for user in (system.member, viewer):
        comp = plant_production_comparison(
            Member(user),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            start_date=tue,
            end_date=tue,
            official_plan_read=OFFICIAL_PLAN_READ,
        )
        assert sum(
            (h.actual_energy_mwh for h in comp.days[0].hours if h.actual_energy_mwh is not None),
            Decimal(0),
        ) == Decimal("12")

    change_production(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        configuration_id=cfg_b.pk,
        unit="MWh",
        changes=[ProductionChange(typed, typed + timedelta(hours=1), None, "set", Decimal("3.5"))],
    )
    assert (
        ProductionObservation.objects.filter(plant=plant, starts_at=typed, is_current=True).count()
        == 2
    )

    _connect_via_api(client, system, plant, CODE_A, stub)
    plant.refresh_from_db()
    cfg_a2 = _current_cfg(plant)
    assert cfg_a2.pk != cfg_b.pk
    assert (cfg_a2.eic, _attr(cfg_a2, "code_run")) == (CODE_A, 3)
    assert not production_identity_current(cal_a)
    assert not production_identity_at(cal_a, NOW)
    rows_a2, _ = select_plant_meter(plant, mon_start, tue_end, NOW)
    assert [(r.starts_at, r.energy_mwh) for r in rows_a2] == [(typed, 3.5)]
    change_production(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        configuration_id=cfg_a2.pk,
        unit="MWh",
        changes=[ProductionChange(typed, typed + timedelta(hours=1), None, "set", Decimal("7.0"))],
    )
    assert (
        ProductionObservation.objects.filter(plant=plant, starts_at=typed, is_current=True).count()
        == 3
    )


def test_p5_stale_versions_races_replays_and_missing_bindings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    stub = MarketStub()
    system, plant = make_plant(monkeypatch)
    admin_client = _login(system.member)
    visit_client, visit = operator_in_visit(system.tenant)
    editing_on(visit_client, visit)
    headers = support_headers(visit_client, visit)

    for bad in (
        {"operation": "propose", "code": CODE_A},
        {"operation": "propose", "expected_version": "a" * 64},
        {"operation": "withdraw", "expected_version": "a" * 64},
        {"operation": "connect", "expected_version": "a" * 64},
        {"operation": "remove", "expected_version": "a" * 64},
    ):
        assert _post_code(admin_client, system, plant, bad).status_code == 400

    st0 = _get_code(admin_client, system, plant)
    p1 = _post_code(
        admin_client,
        system,
        plant,
        {"operation": "propose", "code": CODE_A, "expected_version": st0["version"]},
    )
    assert p1.status_code == 200
    replay_p1 = _post_code(
        admin_client,
        system,
        plant,
        {"operation": "propose", "code": CODE_A, "expected_version": st0["version"]},
    )
    assert replay_p1.status_code == 200
    assert PlantEvent.objects.filter(plant=plant, action="plant_code_proposed").count() == 1

    stale_visit = _post_code(
        visit_client,
        system,
        plant,
        {"operation": "propose", "code": CODE_B, "expected_version": st0["version"]},
        headers=headers,
    )
    assert stale_visit.status_code == 409
    assert stale_visit.json()["code"] == "plant_code_changed"
    assert (
        stale_visit.json()["message"]
        == "The EIC code details changed. Check them before continuing."
    )
    assert not changes().objects.exists()

    pid_a = p1.json()["proposal"]["id"]
    _run_lookup(pid_a, stub)
    found_a = _get_code(admin_client, system, plant)
    c1 = _post_code(
        admin_client,
        system,
        plant,
        {"operation": "connect", "proposal_id": pid_a, "expected_version": found_a["version"]},
    )
    assert c1.status_code == 200
    assert reconcile_production() == [pid_a]
    c1_replay = _post_code(
        admin_client,
        system,
        plant,
        {"operation": "connect", "proposal_id": pid_a, "expected_version": found_a["version"]},
    )
    assert c1_replay.status_code == 200
    assert EpiasConnection.objects.get(plant=plant).revision == 1
    assert PlantEvent.objects.filter(plant=plant, action="plant_code_changed").count() == 1

    st_conn = _get_code(admin_client, system, plant)
    prop_b = _post_code(
        visit_client,
        system,
        plant,
        {"operation": "propose", "code": CODE_B, "expected_version": st_conn["version"]},
        headers=headers,
    )
    assert prop_b.status_code == 200
    stale_rem = _post_code(
        admin_client,
        system,
        plant,
        {"operation": "remove", "code": CODE_A, "expected_version": st_conn["version"]},
    )
    assert stale_rem.status_code == 409
    assert _get_code(admin_client, system, plant)["proposal"]["code"] == CODE_B

    pid_b = prop_b.json()["proposal"]["id"]
    _run_lookup(pid_b, stub)
    found_b = _get_code(admin_client, system, plant)
    sw = _post_code(
        admin_client,
        system,
        plant,
        {"operation": "connect", "proposal_id": pid_b, "expected_version": found_b["version"]},
    )
    assert sw.status_code == 200
    assert reconcile_production() == [pid_b]
    late_withdraw = _post_code(
        visit_client,
        system,
        plant,
        {"operation": "withdraw", "proposal_id": pid_b, "expected_version": found_b["version"]},
        headers=headers,
    )
    assert late_withdraw.status_code == 409

    _connect_via_api(admin_client, system, plant, CODE_A, stub)
    old_connect = _post_code(
        admin_client,
        system,
        plant,
        {"operation": "connect", "proposal_id": pid_a, "expected_version": found_a["version"]},
    )
    assert old_connect.status_code == 409

    st_w = _get_code(admin_client, system, plant)
    pc = _post_code(
        admin_client,
        system,
        plant,
        {"operation": "propose", "code": CODE_C, "expected_version": st_w["version"]},
    )
    pid_c = pc.json()["proposal"]["id"]
    w1 = _post_code(
        admin_client,
        system,
        plant,
        {"operation": "withdraw", "proposal_id": pid_c, "expected_version": pc.json()["version"]},
    )
    assert w1.status_code == 200
    w2 = _post_code(
        admin_client,
        system,
        plant,
        {"operation": "withdraw", "proposal_id": pid_c, "expected_version": pc.json()["version"]},
    )
    assert w2.status_code == 200
    assert (
        PlantEvent.objects.filter(plant=plant, action="plant_code_proposal_withdrawn").count() == 1
    )


def test_p5_console_action_prepared_before_disconnect_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    _, plant, _ = connected(monkeypatch)
    console_client, _ = verified_admin()
    url = _console_url(plant)

    page_before = console_client.get(url)
    disconnect_fields = form_fields(page_before.content, "epias_disconnect")
    stale_fields = {**disconnect_fields, "action": "epias_reconnect"}
    assert console_client.post(url, disconnect_fields).status_code == 302

    refused = console_client.post(url, stale_fields)
    assert refused.status_code == 400
    assert not EicVerification.objects.exists()


def test_p7_roles_visits_demotion_suspension_and_tenant_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    stub = MarketStub()
    system, plant = make_plant(monkeypatch)
    admin_client = _login(system.member)
    viewer = User.objects.create_user(username="p7-viewer", email="p7-viewer@example.com")
    EmailAddress.objects.create(user=viewer, email=viewer.email, verified=True, primary=True)
    Membership.objects.create(user=viewer, tenant=system.tenant, role=WorkspaceRole.VIEWER)
    viewer_client = _login(viewer)

    _connect_via_api(admin_client, system, plant, CODE_A, stub)
    assert viewer_client.get(_code_url(system, plant)).status_code == 403
    assert _post_code(viewer_client, system, plant, {}).status_code == 403
    plants_resp = viewer_client.get(
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/"
    )
    assert plants_resp.status_code == 200
    assert plants_resp.json()["results"][0]["market_code"] == {
        "code": CODE_A,
        "registered_name": PLANT_A.name,
    }

    visit_client, visit = operator_in_visit(system.tenant)
    ro_headers = support_headers(visit_client, visit)
    assert visit_client.get(_code_url(system, plant), headers=ro_headers).status_code == 200
    assert visit_client.head(_code_url(system, plant), headers=ro_headers).status_code == 200
    ro_post = _post_code(
        visit_client,
        system,
        plant,
        {
            "operation": "propose",
            "code": CODE_B,
            "expected_version": _get_code(visit_client, system, plant, headers=ro_headers)[
                "version"
            ],
        },
        headers=ro_headers,
    )
    assert ro_post.status_code == 403
    assert ro_post.json()["code"] == "support_read_only"

    editing_on(visit_client, visit)
    ed_headers = support_headers(visit_client, visit)
    st = _get_code(visit_client, system, plant, headers=ed_headers)
    mistyped = _post_code(
        visit_client,
        system,
        plant,
        {"operation": "propose", "code": MISTYPED_CODE, "expected_version": st["version"]},
        headers=ed_headers,
    )
    assert mistyped.status_code == 400
    prop = _post_code(
        visit_client,
        system,
        plant,
        {"operation": "propose", "code": CODE_B, "expected_version": st["version"]},
        headers=ed_headers,
    )
    assert prop.status_code == 200
    assert changes().objects.count() == 1

    other_sys, other_plant = _make_other_workspace("p7-other")
    other_client = _login(other_sys.member)
    pid_b = prop.json()["proposal"]["id"]
    assert (
        _post_code(
            other_client,
            other_sys,
            other_plant,
            {"operation": "withdraw", "proposal_id": pid_b, "expected_version": "0" * 64},
        ).status_code
        == 404
    )
    assert (
        other_client.get(
            f"/api/tenants/{other_sys.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/code/"
        ).status_code
        == 404
    )
    assert PlantCodeProposal.objects.get(pk=pid_b).retired_at is None

    _run_lookup(pid_b, stub)
    found = _get_code(admin_client, system, plant)
    Membership.objects.filter(user=system.member, tenant=system.tenant).update(
        role=WorkspaceRole.VIEWER
    )
    demoted = _post_code(
        admin_client,
        system,
        plant,
        {"operation": "connect", "proposal_id": pid_b, "expected_version": found["version"]},
    )
    assert demoted.status_code == 403
    assert EpiasConnection.objects.get(plant=plant).eic == CODE_A

    Membership.objects.filter(user=system.member, tenant=system.tenant).update(
        role=WorkspaceRole.ADMIN
    )
    Region.objects.filter(pk=system.region.pk).update(status="suspended")
    suspended = _post_code(
        admin_client,
        system,
        plant,
        {"operation": "connect", "proposal_id": pid_b, "expected_version": found["version"]},
    )
    assert suspended.status_code == 400
    assert suspended.json()["code"] == "plant_edit_blocked"


def test_p7_console_platform_limits_and_e2_enabled_recheck_rules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    stub = MarketStub()
    system, plant = make_plant(monkeypatch)
    ws_client = _login(system.member)
    console_client, _ = verified_admin()
    url = _console_url(plant)

    _connect_via_api(ws_client, system, plant, CODE_A, stub)

    page = console_client.get(url)
    propose_fields = form_fields(page.content, "epias_propose")
    ordinary = _console_post(console_client, url, propose_fields, **{"epias_propose-eic": CODE_B})
    assert ordinary.status_code == 400
    assert not PlantCodeProposal.objects.filter(plant=plant, retired_at__isnull=True).exists()

    unconfirmed = _console_post(
        console_client, url, propose_fields, **{"epias_propose-eic": MISTYPED_CODE}
    )
    assert unconfirmed.status_code == 400
    assert b"epias_propose-eic_confirmed_as_registered" in unconfirmed.content
    confirmed = _console_post(
        console_client,
        url,
        propose_fields,
        **{
            "epias_propose-eic": MISTYPED_CODE,
            "epias_propose-eic_confirmed_as_registered": "on",
        },
    )
    assert confirmed.status_code == 302, confirmed.content
    ev = PlantEvent.objects.filter(plant=plant, action="plant_code_proposed").latest("pk")
    assert ev.details["eic_confirmed_as_registered"] is True

    # Confirm ruling 2 (platform-origin open proposal): Check again retires it replaced.
    page_with_pa_prop = console_client.get(url)
    pa_prop = PlantCodeProposal.objects.get(plant=plant, retired_at__isnull=True)
    recheck_ok = _console_post(
        console_client, url, form_fields(page_with_pa_prop.content, "epias_reconnect")
    )
    assert recheck_ok.status_code == 302, recheck_ok.content
    pa_prop.refresh_from_db()
    assert pa_prop.resolution == "replaced"
    _run_lookup(PlantCodeProposal.objects.get(plant=plant, retired_at__isnull=True).pk, stub)

    # Confirm ruling 2 (workspace, support_visit, blank origin): Check again refused with E2 text.
    expected_e2_msg = (
        "Withdraw the open proposal for another code in a support visit "
        "before checking this connection again."
    )
    for origin_case in ("workspace", "support_visit", "migrated"):
        st = _get_code(ws_client, system, plant)
        if origin_case == "support_visit":
            vc, visit = operator_in_visit(system.tenant)
            editing_on(vc, visit)
            vh = support_headers(vc, visit)
            pr = _post_code(
                vc,
                system,
                plant,
                {"operation": "propose", "code": CODE_B, "expected_version": st["version"]},
                headers=vh,
            )
            assert pr.status_code == 200
            pid = pr.json()["proposal"]["id"]
        else:
            pr = _post_code(
                ws_client,
                system,
                plant,
                {"operation": "propose", "code": CODE_B, "expected_version": st["version"]},
            )
            assert pr.status_code == 200
            pid = pr.json()["proposal"]["id"]
            if origin_case == "migrated":
                PlantCodeProposal.objects.filter(pk=pid).update(
                    proposed_by=None, proposed_at=None, origin=""
                )
        review_page = console_client.get(url)
        assert expected_e2_msg in review_page.content.decode()
        assert b'value="epias_reconnect"' not in review_page.content
        assert b'value="epias_remove_code"' not in review_page.content
        version = form_fields(review_page.content, "epias_disconnect")["epias-expected_version"]
        refused = console_client.post(
            url, {"action": "epias_reconnect", "epias-expected_version": version}
        )
        assert refused.status_code == 400
        assert expected_e2_msg in refused.content.decode()
        assert PlantCodeProposal.objects.get(pk=pid).retired_at is None
        st_clean = _get_code(ws_client, system, plant)
        assert (
            _post_code(
                ws_client,
                system,
                plant,
                {
                    "operation": "withdraw",
                    "proposal_id": pid,
                    "expected_version": st_clean["version"],
                },
            ).status_code
            == 200
        )

    # Console does not offer ordinary Connect on a plain found proposal and refuses direct POST.
    st_f = _get_code(ws_client, system, plant)
    pf = _post_code(
        ws_client,
        system,
        plant,
        {"operation": "propose", "code": CODE_B, "expected_version": st_f["version"]},
    )
    pid_f = pf.json()["proposal"]["id"]
    _run_lookup(pid_f, stub)
    found_page = console_client.get(url)
    assert b'value="epias_connect_proposal"' not in found_page.content
    ver_f = form_fields(found_page.content, "epias_disconnect")["epias-expected_version"]
    refused_connect = console_client.post(
        url,
        {
            "action": "epias_connect_proposal",
            "epias-proposal_id": str(pid_f),
            "epias-expected_version": ver_f,
        },
    )
    assert refused_connect.status_code == 400
    assert EpiasConnection.objects.get(plant=plant).eic == CODE_A
    st_fw = _get_code(ws_client, system, plant)
    assert (
        _post_code(
            ws_client,
            system,
            plant,
            {"operation": "withdraw", "proposal_id": pid_f, "expected_version": st_fw["version"]},
        ).status_code
        == 200
    )

    # Accepted switch in review also blocks Check again on enabled A, leaving acceptance untouched.
    system.region.refresh_from_db()
    move = request_location_change(
        Member(system.member),
        system.region.pk,
        system.tenant.pk,
        latitude=40.8,
        longitude=29.8,
        expected_revision=system.region.revision,
    )
    approve_location_change(
        system.admin,
        move.pk,
        expected_revision=system.region.revision,
        expected_status=system.region.status,
    )
    st_acc = _get_code(ws_client, system, plant)
    p_acc = _post_code(
        ws_client,
        system,
        plant,
        {"operation": "propose", "code": CODE_B, "expected_version": st_acc["version"]},
    )
    pid_acc = p_acc.json()["proposal"]["id"]
    _run_lookup(pid_acc, stub)
    f_acc = _get_code(ws_client, system, plant)
    assert (
        _post_code(
            ws_client,
            system,
            plant,
            {"operation": "connect", "proposal_id": pid_acc, "expected_version": f_acc["version"]},
        ).status_code
        == 200
    )
    acc_page = console_client.get(url)
    ver_acc = form_fields(acc_page.content, "epias_disconnect")["epias-expected_version"]
    assert (
        console_client.post(
            url, {"action": "epias_reconnect", "epias-expected_version": ver_acc}
        ).status_code
        == 400
    )
    assert PlantCodeProposal.objects.get(pk=pid_acc).accepted_at is not None

    # Unnamed result: every Connect 409 / refused, console offers Retry only.
    approve_region(system.admin, system.region.pk, None, NOW, verified_market_code=False)
    st_uw = _get_code(ws_client, system, plant)
    _post_code(
        ws_client,
        system,
        plant,
        {"operation": "withdraw", "proposal_id": pid_acc, "expected_version": st_uw["version"]},
    )
    st_u = _get_code(ws_client, system, plant)
    pu = _post_code(
        ws_client,
        system,
        plant,
        {"operation": "propose", "code": CODE_B, "expected_version": st_u["version"]},
    )
    pid_u = pu.json()["proposal"]["id"]
    _run_lookup(pid_u, MarketStub(realtime=(EpiasPlant(PLANT_B.id, CODE_B, "", "B"),)))
    u_state = _get_code(ws_client, system, plant)
    assert u_state["proposal"] == {"id": pid_u, "code": CODE_B, "state": "needs_review"}
    assert (
        _post_code(
            ws_client,
            system,
            plant,
            {"operation": "connect", "proposal_id": pid_u, "expected_version": u_state["version"]},
        ).status_code
        == 409
    )
    u_page = console_client.get(url)
    assert b'value="epias_retry"' in u_page.content
    assert b'value="epias_connect_proposal"' not in u_page.content


def test_a_shared_code_shows_only_the_locally_matched_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    sentinel_plant = "Sentinel Workspace Two Plant"
    sentinel_registered = "Sentinel Registered Solar"
    stub = MarketStub(
        realtime=(EpiasPlant(71, CODE_A, sentinel_registered, "SENT"),),
        settlement=(PLANT_A_ST,),
    )
    sys1, plant1 = make_plant(monkeypatch, label="ws1")
    sys2, plant2 = _make_other_workspace("ws2")
    plant2.name = sentinel_plant
    plant2.save(update_fields=("name",))
    _connect_via_api(_login(sys2.member), sys2, plant2, CODE_A, stub)

    c1 = _login(sys1.member)
    st = _get_code(c1, sys1, plant1)
    prop = _post_code(
        c1,
        sys1,
        plant1,
        {"operation": "propose", "code": CODE_A, "expected_version": st["version"]},
    )
    pid = prop.json()["proposal"]["id"]
    _run_lookup(pid, MarketStub())

    get_resp = c1.get(_code_url(sys1, plant1))
    assert get_resp.status_code == 200
    body = get_resp.json()
    assert body["proposal"] == {
        "id": pid,
        "code": CODE_A,
        "state": "found",
        "registered_name": PLANT_A.name,
    }
    sites = c1.get(f"/api/tenants/{sys1.tenant.pk}/sites/").json()["results"]
    assert len(sites) == 1
    reasons = sites[0]["plant"]["parameters"]["forecast_reasons"]
    assert any(
        r["remedy"] == "market_code_connect" and r["actor"] == "workspace_admin" for r in reasons
    )
    assert not any(value in str(reasons) for value in (CODE_A, sentinel_registered, sentinel_plant))
    conflict = _post_code(
        c1,
        sys1,
        plant1,
        {"operation": "connect", "proposal_id": pid, "expected_version": st["version"]},
    )
    assert conflict.status_code == 409
    assert conflict.json()["current"] == body
    confirmed = _post_code(
        c1,
        sys1,
        plant1,
        {"operation": "connect", "proposal_id": pid, "expected_version": body["version"]},
    )
    assert confirmed.status_code == 200
    assert confirmed.json()["proposal"]["state"] == "accepted"
    for reply in (get_resp, conflict, confirmed):
        assert sentinel_plant not in reply.content.decode()
        assert sentinel_registered not in reply.content.decode()


def test_p8_put_with_other_code_refused_and_keeps_operator_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system, plant, _ = connected(monkeypatch)
    client = _login(system.member)
    console_client, _ = verified_admin()
    url = _console_url(plant)
    assert (
        console_client.post(
            url, form_fields(console_client.get(url).content, "epias_disconnect")
        ).status_code
        == 302
    )
    assert EpiasConnection.objects.get(plant=plant).reconnect_required is True

    response = _put_details(client, system, plant, extra={"eic": CODE_B})
    assert response.status_code == 400
    assert EpiasConnection.objects.get(plant=plant).reconnect_required is True


def test_p8_stop_by_pyracast_fixtures(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    code_d = "40X000000000002P"
    code_e = "40V000000000001I"
    stub = MarketStub(
        realtime=(
            PLANT_A,
            PLANT_B,
            PLANT_C,
            EpiasPlant(94, code_d, "Delta Solar GES", "DELTA"),
            EpiasPlant(95, code_e, "Epsilon Solar GES", "EPS"),
        )
    )
    console_client, _ = verified_admin()

    sys1, p1 = make_plant(monkeypatch, label="p8-f1")
    c1 = _login(sys1.member)
    _connect_via_api(c1, sys1, p1, CODE_A, stub)
    url1 = _console_url(p1)
    page = console_client.get(url1)
    assert (
        _console_post(
            console_client, url1, form_fields(page.content, "epias_disconnect")
        ).status_code
        == 302
    )
    held_state = _get_code(c1, sys1, p1)
    assert held_state["connection"]["state"] == "held"
    reasons = c1.get(f"/api/tenants/{sys1.tenant.pk}/sites/").json()["results"][0]["plant"][
        "parameters"
    ]["forecast_reasons"]
    assert any(
        r["remedy"] == "market_code_held" and r["actor"] == "platform_admin" for r in reasons
    )
    refused_a = _post_code(
        c1,
        sys1,
        p1,
        {"operation": "propose", "code": CODE_A, "expected_version": held_state["version"]},
    )
    assert refused_a.status_code == 400
    assert "Pyracast stopped this code's connection." in refused_a.json()["fields"]["code"]
    assert _put_details(c1, sys1, p1, name="Renamed held").status_code == 200
    assert EpiasConnection.objects.get(plant=p1).reconnect_required is True

    prop_b = _post_code(
        c1,
        sys1,
        p1,
        {"operation": "propose", "code": CODE_B, "expected_version": held_state["version"]},
    )
    pid_b = prop_b.json()["proposal"]["id"]
    page_held = console_client.get(url1)
    assert (
        _console_post(
            console_client, url1, form_fields(page_held.content, "epias_reconnect")
        ).status_code
        == 302
    )
    assert PlantCodeProposal.objects.get(pk=pid_b).resolution == "replaced"
    manual_prop = PlantCodeProposal.objects.get(plant=p1, retired_at__isnull=True)
    _run_lookup(manual_prop.pk, stub)
    page_ready = console_client.get(url1)
    assert PLANT_A.name in page_ready.content.decode()
    assert (
        _console_post(
            console_client, url1, form_fields(page_ready.content, "epias_connect_proposal")
        ).status_code
        == 302
    )
    assert EpiasConnection.objects.get(plant=p1).enabled is True

    sys2, p2 = make_plant(monkeypatch, label="p8-f2")
    c2 = _login(sys2.member)
    _connect_via_api(c2, sys2, p2, CODE_C, stub)
    url2 = _console_url(p2)
    assert (
        _console_post(
            console_client, url2, form_fields(console_client.get(url2).content, "epias_disconnect")
        ).status_code
        == 302
    )
    _connect_via_api(c2, sys2, p2, CODE_B, stub)
    st2 = _get_code(c2, sys2, p2)
    prop_f2 = _post_code(
        c2,
        sys2,
        p2,
        {"operation": "propose", "code": CODE_C, "expected_version": st2["version"]},
    )
    assert prop_f2.status_code == 200
    _run_lookup(prop_f2.json()["proposal"]["id"], stub)

    sys3, p3 = make_plant(monkeypatch, label="p8-f3")
    c3 = _login(sys3.member)
    _connect_via_api(c3, sys3, p3, code_d, stub)
    url3 = _console_url(p3)
    assert (
        _console_post(
            console_client, url3, form_fields(console_client.get(url3).content, "epias_disconnect")
        ).status_code
        == 302
    )
    assert (
        _console_post(
            console_client, url3, form_fields(console_client.get(url3).content, "epias_remove_code")
        ).status_code
        == 302
    )
    assert EpiasConnection.objects.get(plant=p3).reconnect_required is False
    st3 = _get_code(c3, sys3, p3)
    assert (
        _post_code(
            c3,
            sys3,
            p3,
            {"operation": "propose", "code": code_d, "expected_version": st3["version"]},
        ).status_code
        == 400
    )

    sys4, p4 = make_plant(monkeypatch, label="p8-f4")
    c4 = _login(sys4.member)
    _connect_via_api(c4, sys4, p4, code_e, stub)
    url4 = _console_url(p4)
    assert (
        _console_post(
            console_client, url4, form_fields(console_client.get(url4).content, "epias_disconnect")
        ).status_code
        == 302
    )
    trash_region(Member(sys4.member), sys4.tenant.pk, sys4.region.pk)
    restore_region(Member(sys4.member), sys4.tenant.pk, sys4.region.pk)
    st4 = _get_code(c4, sys4, p4)
    assert st4["proposal"] == {"state": "none"}
    assert (
        _post_code(
            c4,
            sys4,
            p4,
            {"operation": "propose", "code": code_e, "expected_version": st4["version"]},
        ).status_code
        == 400
    )


def test_a_plant_has_one_connection_with_a_canonical_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    sys1, p1 = make_plant(monkeypatch, label="p9-1")
    sys2, p2 = _make_other_workspace("p9-2")

    for bad_code in ("40w0000000000014", "40W000000000001"):
        with pytest.raises(IntegrityError), transaction.atomic():
            EpiasConnection.objects.create(
                plant=p1,
                provider_plant_id=1,
                eic=bad_code,
                name="Bad",
                connected_by=sys1.admin,
            )

    c1 = EpiasConnection.objects.create(
        plant=p1,
        provider_plant_id=1,
        eic=CODE_A,
        name="First",
        enabled=True,
        connected_by=sys1.admin,
    )
    with pytest.raises(IntegrityError), transaction.atomic():
        EpiasConnection.objects.create(
            plant=p1,
            provider_plant_id=2,
            eic=CODE_A,
            name="Second",
            enabled=True,
            connected_by=sys2.admin,
        )
    c2 = EpiasConnection.objects.create(
        plant=p2,
        provider_plant_id=2,
        eic=CODE_A,
        name="Second",
        enabled=True,
        connected_by=sys2.admin,
    )
    assert EpiasConnection.objects.filter(eic=CODE_A, enabled=True).count() == 2
    for meter in (c1, c2):
        EpiasConnection.objects.filter(pk=meter.pk).update(enabled=False, reconnect_required=True)
    assert EpiasConnection.objects.filter(eic=CODE_A, reconnect_required=True).count() == 2


def test_a_released_code_is_available_to_both_workspaces_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    a, b = _applicant("first"), _applicant("second")
    a.match()
    b.match()
    left, right = a.state(), b.state()
    assert left["proposal"]["state"] == "found"
    assert right["proposal"]["state"] == "found"
    first, second = behind_open_transaction(
        lambda: a.post("connect", left),
        lambda: b.post("connect", right),
        expect_waiter="returns",
    )
    assert (first.status_code, second.status_code) == (200, 200)
    assert b.post("connect", right).json() == second.json()
    assert reconcile_production() == [left["proposal"]["id"], right["proposal"]["id"]]
    live = b.state()
    assert live["connection"]["state"] == "connected"
    assert a.post("remove", a.state()).status_code == 200
    assert b.state() == live
    assert b.post("connect", right).json() == live
    assert reconcile_production() == []
    assert b.post("remove", b.state()).status_code == 200
    assert EpiasConnectionRevision.objects.filter(eic=CODE_A).count() == 2
    assert a.match()["proposal"]["state"] == "found"


def test_p10_put_blank_eic_refused_and_makes_no_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system, plant, _ = connected(monkeypatch)
    client = _login(system.member)
    cfg_before = plant.current_configuration_id

    response = _put_details(client, system, plant, extra={"eic": ""})
    assert response.status_code == 400
    plant.refresh_from_db()
    assert plant.current_configuration_id == cfg_before


def test_p10_remove_then_connect_same_or_other_code_including_confirmed_mistyped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    mistyped_plant = EpiasPlant(77, MISTYPED_CODE, "Mistyped Solar", "MIST")
    stub = MarketStub(realtime=(PLANT_A, PLANT_B, mistyped_plant), settlement=(PLANT_A_ST,))
    system, plant = make_plant(monkeypatch)
    client = _login(system.member)
    _connect_via_api(client, system, plant, CODE_A, stub)
    cfg_before = plant.current_configuration_id

    st = _get_code(client, system, plant)
    rem = _post_code(
        client,
        system,
        plant,
        {"operation": "remove", "code": CODE_A, "expected_version": st["version"]},
    )
    assert rem.status_code == 200, rem.content
    plant.refresh_from_db()
    assert plant.current_configuration_id == cfg_before
    assert cfg_before is not None
    assert PlantConfiguration.objects.get(pk=cfg_before).eic == CODE_A
    disc = PlantEvent.objects.get(plant=plant, action="epias_disconnected")
    assert (disc.details["cause"], disc.details["origin"]) == ("code_removed", "workspace")
    assert PlantEvent.objects.filter(plant=plant, action="plant_code_removed").count() == 1

    _connect_via_api(client, system, plant, CODE_A, stub)
    plant.refresh_from_db()
    assert plant.current_configuration_id == cfg_before

    st2 = _get_code(client, system, plant)
    assert (
        _post_code(
            client,
            system,
            plant,
            {"operation": "remove", "code": CODE_A, "expected_version": st2["version"]},
        ).status_code
        == 200
    )
    _connect_via_api(client, system, plant, CODE_B, stub)
    plant.refresh_from_db()
    cfg_b = _current_cfg(plant)
    assert cfg_b.pk != cfg_before
    assert (cfg_b.eic, _attr(cfg_b, "code_run")) == (CODE_B, 3)

    console_client, _ = verified_admin()
    url = _console_url(plant)
    pf = form_fields(console_client.get(url).content, "epias_propose")
    assert (
        _console_post(
            console_client,
            url,
            pf,
            **{
                "epias_propose-eic": MISTYPED_CODE,
                "epias_propose-eic_confirmed_as_registered": "on",
            },
        ).status_code
        == 302
    )
    _run_lookup(PlantCodeProposal.objects.get(plant=plant, retired_at__isnull=True).pk, stub)
    st_m = _get_code(client, system, plant)
    assert (
        _post_code(
            client,
            system,
            plant,
            {
                "operation": "connect",
                "proposal_id": st_m["proposal"]["id"],
                "expected_version": st_m["version"],
            },
        ).status_code
        == 200
    )
    assert reconcile_production() == [st_m["proposal"]["id"]]
    cfg_m = Plant.objects.get(pk=plant.pk).current_configuration_id
    st_m2 = _get_code(client, system, plant)
    assert (
        _post_code(
            client,
            system,
            plant,
            {"operation": "remove", "code": MISTYPED_CODE, "expected_version": st_m2["version"]},
        ).status_code
        == 200
    )
    _connect_via_api(client, system, plant, MISTYPED_CODE, stub)
    assert Plant.objects.get(pk=plant.pk).current_configuration_id == cfg_m


def test_p11_restore_does_not_reconnect_without_registry_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    stub = MarketStub(realtime=(PLANT_A,), settlement=(PLANT_A_ST,))
    system, plant = make_plant(monkeypatch, eic=CODE_A)
    lookup_id = PlantCodeProposal.objects.open().get(plant=plant).pk
    check_proposal(lookup_id, client=stub.client())
    connect(plant, system.admin, client=stub.client(), identity=PLANT_A)

    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    restore_region(Member(system.member), system.tenant.pk, system.region.pk)
    reconcile_production()

    assert not EpiasConnection.objects.get(plant=plant).enabled


def test_p11_bin_restore_handover_mistyped_and_purge(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    mistyped_plant = EpiasPlant(77, MISTYPED_CODE, "Mistyped Solar", "MIST")
    stub = MarketStub(realtime=(PLANT_A, PLANT_B, mistyped_plant), settlement=(PLANT_A_ST,))
    system, plant = make_plant(monkeypatch, label="p11-1")
    client = _login(system.member)
    _connect_via_api(client, system, plant, CODE_A, stub)
    orig_proposal = PlantCodeProposal.objects.get(plant=plant, resolution="connected")
    cfg_orig = plant.current_configuration_id

    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    conn = EpiasConnection.objects.get(plant=plant)
    assert (conn.enabled, conn.reconnect_required) == (False, True)
    restore_region(Member(system.member), system.tenant.pk, system.region.pk)
    reconcile_production()
    assert not EpiasConnection.objects.get(plant=plant).enabled
    restored_state = _get_code(client, system, plant)
    assert restored_state["proposal"]["state"] == "checking"

    stub.calls.clear()
    _run_lookup(restored_state["proposal"]["id"], stub)
    assert stub.calls == ["realtime_directory", "settlement_directory"]
    acc_state = _get_code(client, system, plant)
    assert acc_state["proposal"]["state"] == "accepted"
    assert acc_state["proposal"]["awaits_approval"] is False
    reconcile_production()
    plant.refresh_from_db()
    assert EpiasConnection.objects.get(plant=plant).enabled is True
    assert plant.current_configuration_id == cfg_orig
    ev = PlantEvent.objects.filter(plant=plant, action="plant_code_changed").latest("pk")
    assert ev.actor_id is None
    assert ev.details["accepted_by"] == system.member.pk
    assert ev.details["restored_from"] == orig_proposal.pk

    original = CodeApplicant(system, plant, client)
    assert original.post("remove", original.state()).status_code == 200
    region2 = Region.objects.create(
        tenant=system.tenant,
        name="Sibling",
        latitude=41.0,
        longitude=30.0,
        timezone=TIMEZONE.key,
        status="approved",
        revision=1,
        approved_revision=1,
        approved_at=NOW,
    )
    plant2 = create_plant(
        Member(system.member),
        system.tenant.pk,
        region2.pk,
        PlantParameters(production_start=START, name="Sibling"),
        Values(100, 130, START),
    )
    sys_sib = System(
        system.member, system.admin, system.tenant, region2, system.account, system.binding
    )
    _connect_via_api(client, sys_sib, plant2, CODE_A, stub)
    st_sib = _get_code(client, sys_sib, plant2)
    assert (
        _post_code(
            client,
            sys_sib,
            plant2,
            {"operation": "remove", "code": CODE_A, "expected_version": st_sib["version"]},
        ).status_code
        == 200
    )
    _connect_via_api(client, system, plant, CODE_A, stub)
    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    restore_region(Member(system.member), system.tenant.pk, system.region.pk)
    handover_prop_id = _get_code(client, system, plant)["proposal"]["id"]
    _run_lookup(handover_prop_id, stub)
    reconcile_production()
    plant.refresh_from_db()
    cfg_handover = _current_cfg(plant)
    assert cfg_handover.pk == cfg_orig
    assert cfg_handover.created_by_id == system.member.pk
    assert (cfg_handover.eic, _attr(cfg_handover, "code_run")) == (CODE_A, 1)
    ev_h = PlantEvent.objects.filter(plant=plant, action="plant_code_changed").latest("pk")
    assert ev_h.actor_id is None
    assert ev_h.details["origin"] == "system"
    assert ev_h.details["accepted_by"] == system.member.pk
    assert ev_h.details["restored_from"] is not None

    # R7: bin -> restore -> Cancel -> bin -> restore: second restore proposes nothing.
    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    restore_region(Member(system.member), system.tenant.pk, system.region.pk)
    st_r = _get_code(client, system, plant)
    assert (
        _post_code(
            client,
            system,
            plant,
            {
                "operation": "withdraw",
                "proposal_id": st_r["proposal"]["id"],
                "expected_version": st_r["version"],
            },
        ).status_code
        == 200
    )
    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    restore_region(Member(system.member), system.tenant.pk, system.region.pk)
    assert _get_code(client, system, plant)["proposal"] == {"state": "none"}

    # Code removed before bin -> restore proposes nothing.
    _connect_via_api(client, system, plant, CODE_A, stub)
    st_rem = _get_code(client, system, plant)
    assert (
        _post_code(
            client,
            system,
            plant,
            {"operation": "remove", "code": CODE_A, "expected_version": st_rem["version"]},
        ).status_code
        == 200
    )
    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    restore_region(Member(system.member), system.tenant.pk, system.region.pk)
    assert _get_code(client, system, plant)["proposal"] == {"state": "none"}

    # Changed registered name at restore -> found, waits for Connect.
    _connect_via_api(client, system, plant, CODE_A, stub)
    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    restore_region(Member(system.member), system.tenant.pk, system.region.pk)
    stub.realtime = (EpiasPlant(PLANT_A.id, CODE_A, "Renamed In Registry", "REN"),)
    _run_lookup(_get_code(client, system, plant)["proposal"]["id"], stub)
    reconcile_production()
    assert not EpiasConnection.objects.get(plant=plant).enabled
    st_renamed = _get_code(client, system, plant)
    assert st_renamed["proposal"]["state"] == "found"
    _post_code(
        client,
        system,
        plant,
        {
            "operation": "withdraw",
            "proposal_id": st_renamed["proposal"]["id"],
            "expected_version": st_renamed["version"],
        },
    )

    # Migrated connection (no recorded acceptance) -> restore -> found, waits for Connect (O3).
    stub.realtime = (PLANT_A, mistyped_plant)
    _connect_via_api(client, system, plant, CODE_A, stub)
    for previous in PlantCodeProposal.objects.filter(plant=plant, resolution="connected"):
        previous.clear_acceptance()
    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    restore_region(Member(system.member), system.tenant.pk, system.region.pk)
    _run_lookup(_get_code(client, system, plant)["proposal"]["id"], stub)
    reconcile_production()
    assert not EpiasConnection.objects.get(plant=plant).enabled
    st_mig = _get_code(client, system, plant)
    assert st_mig["proposal"]["state"] == "found"
    _post_code(
        client,
        system,
        plant,
        {
            "operation": "withdraw",
            "proposal_id": st_mig["proposal"]["id"],
            "expected_version": st_mig["version"],
        },
    )

    _connect_via_api(client, system, plant, CODE_A, stub)
    _bin_applicant(original)
    sibling = CodeApplicant(sys_sib, plant2, client)
    match = sibling.match()
    assert sibling.post("connect", match).status_code == 200
    assert reconcile_production() == [match["proposal"]["id"]]
    _restore_applicant(original)
    _run_lookup(original.state()["proposal"]["id"], stub)
    assert original.state()["proposal"]["state"] == "accepted"
    assert WaitingStep.PLANT_CODE_UNRESOLVED not in waiting_steps(NOW).get(system.region.pk, ())
    assert sibling.post("remove", sibling.state()).status_code == 200

    # Confirmed MISTYPED restore (D9) and leaf-first purge of restored_from chain.
    console_client, _ = verified_admin()
    url = _console_url(plant)
    pf = form_fields(console_client.get(url).content, "epias_propose")
    assert (
        _console_post(
            console_client,
            url,
            pf,
            **{
                "epias_propose-eic": MISTYPED_CODE,
                "epias_propose-eic_confirmed_as_registered": "on",
            },
        ).status_code
        == 302
    )
    _run_lookup(PlantCodeProposal.objects.get(plant=plant, retired_at__isnull=True).pk, stub)
    st_m = _get_code(client, system, plant)
    assert (
        _post_code(
            client,
            system,
            plant,
            {
                "operation": "connect",
                "proposal_id": st_m["proposal"]["id"],
                "expected_version": st_m["version"],
            },
        ).status_code
        == 200
    )
    assert reconcile_production() == [st_m["proposal"]["id"]]
    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    restore_region(Member(system.member), system.tenant.pk, system.region.pk)
    assert _get_code(client, system, plant)["proposal"]["code"] == MISTYPED_CODE

    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    assert PlantCodeProposal.objects.filter(plant=plant, restored_from__isnull=False).exists()
    purge_expired(NOW + timedelta(days=31))
    assert not Plant.objects.filter(pk=plant.pk).exists()


@pytest.mark.parametrize("case", EIC_VECTORS, ids=[c["why"] for c in EIC_VECTORS])
def test_p17_shared_eic_vectors_at_propose(
    monkeypatch: pytest.MonkeyPatch, case: dict[str, Any]
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system, plant = make_plant(monkeypatch)
    client = _login(system.member)
    get_resp = client.get(_code_url(system, plant))
    assert get_resp.status_code == 200, get_resp.content
    version = get_resp.json()["version"]

    resp = _post_code(
        client,
        system,
        plant,
        {"operation": "propose", "code": case["entered"], "expected_version": version},
    )
    if case["result"] == "accepted":
        assert resp.status_code == 200, resp.content
        assert resp.json()["proposal"]["code"] == case["code"]
    else:
        assert resp.status_code == 400, resp.content
        assert resp.json()["fields"]["code"] == REFUSAL_TEXTS[case["result"]]


def test_p21_database_constraints_and_triggers_for_code_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system, plant = make_plant(monkeypatch)
    config = _current_cfg(plant)
    start = datetime(2026, 11, 5, 9, 0, tzinfo=UTC)
    end = start + timedelta(hours=1)

    obs0 = _create_observation(
        plant=plant,
        configuration=config,
        starts_at=start,
        ends_at=end,
        energy_mwh=1.0,
        source="operator",
        recorded_by=system.member,
    )
    with pytest.raises(IntegrityError), transaction.atomic():
        _create_observation(
            plant=plant,
            configuration=config,
            starts_at=start,
            ends_at=end,
            energy_mwh=2.0,
            source="operator",
            recorded_by=system.member,
            code_run=0,
        )
    with pytest.raises(IntegrityError), transaction.atomic():
        _create_observation(
            plant=plant,
            configuration=config,
            starts_at=start,
            ends_at=start + timedelta(minutes=30),
            energy_mwh=0.5,
            source="operator",
            recorded_by=system.member,
            code_run=0,
        )
    _create_observation(
        plant=plant,
        configuration=config,
        starts_at=start,
        ends_at=end,
        energy_mwh=3.0,
        source="operator",
        recorded_by=system.member,
        code_run=1,
    )
    with transaction.atomic():
        ProductionObservation.objects.filter(pk=obs0.pk).update(is_current=False)
        with pytest.raises(IntegrityError):
            _create_observation(
                plant=plant,
                configuration=config,
                starts_at=start,
                ends_at=end,
                energy_mwh=4.0,
                source="operator",
                recorded_by=system.member,
                supersedes=obs0,
                code_run=2,
            )

    conn = EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=PLANT_A.id,
        eic=CODE_A,
        name=PLANT_A.name,
        connected_by=system.admin,
    )
    seed_revision(
        connection=conn,
        revision=1,
        provider_plant_id=PLANT_A.id,
        eic=CODE_A,
        connected_at=NOW,
        meter_period_start=1,
        code_run_start=1,
    )
    EpiasConnection.objects.filter(pk=conn.pk).update(revision=2)
    with pytest.raises(IntegrityError), transaction.atomic():
        seed_revision(
            connection=conn,
            revision=2,
            provider_plant_id=PLANT_A.id + 1,
            eic=CODE_A,
            connected_at=NOW,
            meter_period_start=2,
            code_run_start=2,
        )
    seed_revision(
        connection=conn,
        revision=2,
        provider_plant_id=PLANT_A.id + 1,
        eic=CODE_A,
        connected_at=NOW,
        meter_period_start=2,
        code_run_start=1,
    )
    EpiasConnection.objects.filter(pk=conn.pk).update(revision=3)
    with pytest.raises(IntegrityError), transaction.atomic():
        seed_revision(
            connection=conn,
            revision=3,
            provider_plant_id=PLANT_B.id,
            eic=CODE_B,
            connected_at=NOW,
            meter_period_start=3,
            code_run_start=1,
        )


@pytest.mark.parametrize("start", [NOW.date(), START])
def test_forecast_distinguishes_acceptance_connection_and_collection(
    monkeypatch: pytest.MonkeyPatch, start: date
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system = make_system(approved=False)
    client = _login(system.member)
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=start, name="Tracker"),
        Values(100, 130, start, mounting_type="tracking"),
    )
    viewer = User.objects.create(username="read-only")
    Membership.objects.create(user=viewer, tenant=system.tenant, role=WorkspaceRole.VIEWER)
    read = _login(viewer)

    def reasons() -> list[tuple[str, str | None]]:
        response = read.get(f"/api/tenants/{system.tenant.pk}/sites/")
        assert response.status_code == 200
        rows = response.json()["results"][0]["plant"]["parameters"].get("forecast_reasons", [])
        assert CODE_A not in str(rows)
        assert PLANT_A.name not in str(rows)
        return [(r["code"], r["remedy"]) for r in rows]

    review = ("in_review", None)
    state = _get_code(client, system, plant)
    missing = _post_code(
        client,
        system,
        plant,
        {"operation": "propose", "code": CODE_C, "expected_version": state["version"]},
    ).json()["proposal"]
    _run_lookup(missing["id"], MarketStub(realtime=(PLANT_A,)))
    assert reasons() == [("no_production_data", "market_code_correct"), review]
    state = _get_code(client, system, plant)
    proposal = _post_code(
        client,
        system,
        plant,
        {"operation": "propose", "code": CODE_A, "expected_version": state["version"]},
    ).json()["proposal"]
    assert reasons() == [review, ("no_production_data", "market_code_checking")]
    _run_lookup(proposal["id"], MarketStub())
    assert reasons() == [("no_production_data", "market_code_connect"), review]
    found = _get_code(client, system, plant)
    accepted = _post_code(
        client,
        system,
        plant,
        {
            "operation": "connect",
            "proposal_id": proposal["id"],
            "expected_version": found["version"],
        },
    )
    assert accepted.json()["proposal"]["state"] == "accepted"
    assert reasons() == [review]
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), NOW - timedelta(hours=1))
    approve_region(
        system.admin, system.region.pk, system.binding.pk, NOW, verified_market_code=False
    )
    weather = ("waiting_for_weather_data", None)
    assert reasons() == [("no_production_data", "market_code_connecting"), weather]
    console, _ = verified_admin()
    assert (
        b"No production data yet (connecting market code)."
        in console.get("/admin/plants/?issue=plants_not_forecast_yet").content
    )
    assert reconcile_production() == [proposal["id"]]
    jobs = EpiasCollectionJob.objects.filter(plant=plant)
    if start == NOW.date():
        assert jobs.count() == 0
        assert reasons() == [("no_production_data", "awaiting_market_readings"), weather]
    else:
        assert jobs.exists()
        assert reasons() == [weather]
    assert (
        read.get(f"/api/tenants/{system.tenant.pk}/sites/").json()["results"][0]["plant"][
            "market_code"
        ]["code"]
        == CODE_A
    )


@dataclass(frozen=True)
class CodeApplicant:
    system: System
    plant: Plant
    client: Client

    def state(self) -> dict[str, Any]:
        return _get_code(self.client, self.system, self.plant)

    def post(self, operation: str, state: dict[str, Any]) -> Any:
        target = (
            {"code": CODE_A}
            if operation in ("propose", "remove")
            else {"proposal_id": state["proposal"]["id"]}
        )
        return _post_code(
            self.client,
            self.system,
            self.plant,
            {"operation": operation, "expected_version": state["version"], **target},
        )

    def match(self) -> dict[str, Any]:
        response = self.post("propose", self.state())
        assert response.status_code == 200
        _run_lookup(response.json()["proposal"]["id"], MarketStub())
        return self.state()


def _applicant(label: str, *, pending: bool = False) -> CodeApplicant:
    if pending:
        system = make_system(label=label)
        system.binding.delete()
        plant = create_plant(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            PlantParameters(production_start=START, name=label),
            Values(100, 130, START),
        )
    else:
        system, plant = _make_other_workspace(label)
    return CodeApplicant(system, plant, _login(system.member))


@pytest.mark.parametrize("other", ["proposal", "released", "owner"])
def test_match_version_is_independent_of_other_plants(
    monkeypatch: pytest.MonkeyPatch, other: str
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    a, b = _applicant("north"), _applicant("south")
    found = a.match()
    assert found["proposal"]["state"] == "found"
    if other == "proposal":
        b.match()
    else:
        attach(monkeypatch, b.plant, b.system.admin, NOW, Meter(PLANT_A.id, code=CODE_A))
        if other == "released":
            release(monkeypatch, b.plant, b.system.admin, NOW)
    current = a.state()
    reply = a.post("connect", found)
    assert current == found
    assert reply.status_code == 200
    assert reply.json()["proposal"]["state"] == "accepted"
    assert reconcile_production() == [found["proposal"]["id"]]
    assert a.state()["connection"]["state"] == "connected"


@pytest.mark.parametrize("other", ["earlier", "later", "released", "local-id", "local-name"])
def test_deferred_confirmation_follows_local_match_evidence(
    monkeypatch: pytest.MonkeyPatch, other: str
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    a = _applicant("north", pending=True)
    b = _applicant("south", pending=other != "released")
    if other == "earlier":
        assert b.match()["proposal"]["state"] == "found"
    found = a.match()
    assert found["proposal"]["state"] == "found"
    accepted = a.post("connect", found).json()
    assert accepted["proposal"]["state"] == "accepted"
    proposal = PlantCodeProposal.objects.get(pk=found["proposal"]["id"])

    def check_acceptance() -> None:
        assert a.state() == accepted
        assert _decision(a.plant)[3] == found["version"]
        assert reviewed_market_code(a.plant)
        proposal.refresh_from_db()
        assert (
            proposal.accepted_by_id,
            proposal.accepted_origin,
            proposal.accepted_at,
            proposal.accepted_version,
        ) == (a.system.member.pk, "workspace", NOW, found["version"])

    if other == "later":
        b.match()
    elif other == "released":
        attach(monkeypatch, b.plant, b.system.admin, NOW, Meter(PLANT_A.id, code=CODE_A))
        release(monkeypatch, b.plant, b.system.admin, NOW)
    check_acceptance()
    if other in ("earlier", "later"):
        system = b.system
        assert b.state()["proposal"]["state"] == "found"
        assert b.post("withdraw", b.state()).status_code == 200
        check_acceptance()
        assert b.match()["proposal"]["state"] == "found"
        region = system.region
        assert decide_review(system.admin, region.pk, "reject", reason="Location")
        check_acceptance()
        assert resubmit_region(
            Member(system.member), system.tenant.pk, region.pk, expected_revision=region.revision
        )
        change = request_location_change(
            Member(system.member),
            region.pk,
            system.tenant.pk,
            latitude=41,
            longitude=29,
            expected_revision=region.revision,
        )
        approve_location_change(system.admin, change.pk, expected_revision=region.revision)
        check_acceptance()
        approve_region(
            system.admin, region.pk, None, NOW, verified_market_code=reviewed_market_code(b.plant)
        )
        check_acceptance()
        assert decide_review(system.admin, region.pk, "suspend", reason="Recheck")
        check_acceptance()
        approve_region(system.admin, region.pk, None, NOW, verified_market_code=False)
        assert b.state()["proposal"]["state"] == "found"
        check_acceptance()
    approve_region(
        a.system.admin,
        a.system.region.pk,
        None,
        NOW,
        verified_market_code=reviewed_market_code(a.plant),
    )
    if other.startswith("local-"):
        if other == "local-id":
            proposal.provider_plant_id = PLANT_A.id + 1
        else:
            proposal.epias_name = "Corrected plant"
        proposal.save()
        assert reconcile_production() == []
        proposal.refresh_from_db()
        assert proposal.resolution == "replaced"
        assert proposal.accepted_version == found["version"]
        assert _decision(a.plant)[:4] == (None, "", None, "")
        assert not EpiasConnection.objects.filter(plant=a.plant).exists()
    else:
        assert reconcile_production() == [proposal.pk]
        assert EpiasConnection.objects.get(plant=a.plant, enabled=True).eic == CODE_A
        proposal.refresh_from_db()
        assert (
            proposal.accepted_by_id,
            proposal.accepted_origin,
            proposal.accepted_at,
            proposal.accepted_version,
        ) == (a.system.member.pk, "workspace", NOW, found["version"])


def test_purging_a_former_holder_preserves_the_open_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    b = _applicant("south")
    match = b.match()
    assert b.post("connect", match).json()["proposal"]["state"] == "accepted"
    assert reconcile_production() == [match["proposal"]["id"]]
    assert b.post("remove", b.state()).status_code == 200
    revisions = EpiasConnectionRevision.objects.filter(eic=CODE_A)
    assert revisions.exists()
    a = _applicant("north", pending=True)
    before = a.match()
    verified = reviewed_market_code(a.plant)
    trash_region(Member(b.system.member), b.system.tenant.pk, b.system.region.pk)
    assert purge_expired(NOW + timedelta(days=31)) == {"regions": 1, "plants": 1}
    assert not revisions.exists()
    assert a.state() == before
    assert before["proposal"]["state"] == "found"
    assert verified
    assert reviewed_market_code(a.plant)
    assert a.post("connect", before).json()["proposal"]["state"] == "accepted"
    approve_region(
        a.system.admin,
        a.system.region.pk,
        None,
        NOW,
        verified_market_code=reviewed_market_code(a.plant),
    )
    assert reconcile_production() == [before["proposal"]["id"]]


def test_concurrent_workspace_confirmations_connect_both_plants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    a, b = _applicant("north"), _applicant("south")
    initial_a, initial_b = a.state(), b.state()
    first, second = behind_open_transaction(
        lambda: a.post("propose", initial_a),
        lambda: b.post("propose", initial_b),
        expect_waiter="returns",
    )
    for response in (first, second):
        assert response.status_code == 200
        _run_lookup(response.json()["proposal"]["id"], MarketStub())
    left, right = a.state(), b.state()
    replies = behind_open_transaction(
        lambda: a.post("connect", left), lambda: b.post("connect", right)
    )
    for response in replies:
        assert response.status_code == 200
        assert response.json()["proposal"]["state"] == "accepted"
    assert (a.system.region.latitude, a.system.region.longitude) == (
        b.system.region.latitude,
        b.system.region.longitude,
    )
    assert reconcile_production() == [left["proposal"]["id"], right["proposal"]["id"]]
    for applicant in (a, b):
        meter = EpiasConnection.objects.get(plant=applicant.plant, eic=CODE_A, enabled=True)
        assert EpiasCollectionJob.objects.filter(plant=applicant.plant, connection=meter).exists()
        assert applicant.state()["connection"]["state"] == "connected"


def _approve_applicant(a: CodeApplicant) -> None:
    approve_region(
        a.system.admin,
        a.plant.region_id,
        None,
        NOW,
        verified_market_code=reviewed_market_code(a.plant),
    )
    a.plant.refresh_from_db()


def _bin_applicant(a: CodeApplicant) -> None:
    trash_region(Member(a.system.member), a.system.tenant.pk, a.plant.region_id)


def _restore_applicant(a: CodeApplicant) -> None:
    restore_region(Member(a.system.member), a.system.tenant.pk, a.plant.region_id)


def _decision(plant: Plant) -> tuple[object, ...]:
    return (
        PlantCodeProposal.objects.open()
        .values_list(
            "accepted_by_id", "accepted_origin", "accepted_at", "accepted_version", "available_at"
        )
        .get(plant=plant)
    )


def _match_code(a: CodeApplicant, code: str, stub: MarketStub) -> dict[str, Any]:
    response = _post_code(
        a.client,
        a.system,
        a.plant,
        {"operation": "propose", "code": code, "expected_version": a.state()["version"]},
    )
    assert response.status_code == 200
    _run_lookup(response.json()["proposal"]["id"], stub)
    return a.state()


def _confirm_snapshot(a: CodeApplicant, found: dict[str, Any]) -> tuple[object, ...]:
    state = a.state()
    stale = a.post("connect", {**found, "version": "0" * 64})
    response = a.post("connect", found)
    result = (
        state,
        stale.status_code,
        stale.json(),
        response.status_code,
        response.json(),
        reviewed_market_code(a.plant),
        waiting_steps(NOW).get(a.plant.region_id, ()),
    )
    PlantCodeProposal.objects.open().get(plant=a.plant).clear_acceptance()
    return result


def test_an_open_approval_and_confirmation_survive_another_plants_purge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    a, b = _applicant("north", pending=True), _applicant("south", pending=True)
    admin, _ = verified_admin()
    url = _console_url(a.plant)
    found = a.match()
    fields = form_fields(admin.get(url).content, "approve")
    steps = waiting_steps(NOW).get(a.plant.region_id, ())
    matched = b.match()
    assert b.post("connect", matched).status_code == 200
    _approve_applicant(b)
    assert reconcile_production() == [matched["proposal"]["id"]]
    assert b.state()["connection"]["state"] == "connected"
    _bin_applicant(b)
    _restore_applicant(b)
    _bin_applicant(b)
    assert purge_expired(NOW + timedelta(days=31))["plants"] == 1

    assert a.state() == found
    assert form_fields(admin.get(url).content, "approve") == fields
    assert waiting_steps(NOW).get(a.plant.region_id, ()) == steps
    assert admin.post(url, fields | {"action": "approve"}).status_code == 302
    assert a.post("connect", found).status_code == 200
    assert reconcile_production() == [found["proposal"]["id"]]
    assert a.state()["connection"]["state"] == "connected"


def test_code_wait_preserves_the_local_match_and_approval_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    a, b = _applicant("north", pending=True), _applicant("south", pending=True)
    found = a.match()
    baseline = _confirm_snapshot(a, found)
    assert baseline[1] == 409
    assert baseline[3] == 200
    assert baseline[5] is not None
    assert WaitingStep.PLANT_CODE_UNRESOLVED not in waiting_steps(NOW).get(a.plant.region_id, ())
    _approve_applicant(b)
    attach(monkeypatch, b.plant, b.system.admin, NOW, Meter(PLANT_A.id, code=CODE_A))
    assert _confirm_snapshot(a, found) == baseline
    assert decide_review(b.system.admin, b.plant.region_id, "suspend", reason="Review")
    assert _confirm_snapshot(a, found) == baseline
    _approve_applicant(b)
    detach(monkeypatch, b.plant, b.system.admin, NOW)
    assert _confirm_snapshot(a, found) == baseline
    _bin_applicant(b)
    assert _confirm_snapshot(a, found) == baseline
    _restore_applicant(b)
    assert _confirm_snapshot(a, found) == baseline
    from pyracast.metering.plant_codes import remove_code

    remove_code(
        Platform(b.system.admin),
        b.system.tenant.pk,
        b.plant.region_id,
        b.plant.pk,
        CODE_A,
        plant_code_state(b.plant).version,
    )
    assert _confirm_snapshot(a, found) == baseline
    _bin_applicant(b)
    assert purge_expired(NOW + timedelta(days=31))["plants"] == 1
    assert _confirm_snapshot(a, found) == baseline


@pytest.mark.parametrize("held", [False, True])
@pytest.mark.parametrize("switch", [False, True])
def test_code_wait_records_before_activation_and_replays_only_the_same_decision(
    monkeypatch: pytest.MonkeyPatch, held: bool, switch: bool
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    a, b = _applicant("north"), _applicant("south")
    if switch:
        attach(monkeypatch, a.plant, a.system.admin, NOW, Meter(PLANT_B.id, code=CODE_B))
    found = a.match()
    if held:
        attach(monkeypatch, b.plant, b.system.admin, NOW, Meter(PLANT_A.id, code=CODE_A))
    initial = list(EpiasConnection.objects.values().order_by("pk"))
    with CaptureQueriesContext(connection) as queries:
        response = a.post("connect", found)
    assert response.status_code == 200
    accepted = response.json()
    assert accepted["proposal"] == {
        **found["proposal"],
        "state": "accepted",
        "awaits_approval": False,
    }
    assert accepted["connection"] == found["connection"]
    assert not any("pg_advisory_xact_lock" in q["sql"] for q in queries)
    assert list(EpiasConnection.objects.values().order_by("pk")) == initial
    proposal_id = found["proposal"]["id"]
    decision = _decision(a.plant)
    assert decision == (a.system.member.pk, "workspace", NOW, found["version"], NOW)
    replay = a.post("connect", found)
    assert replay.status_code == 200
    assert replay.json() == accepted
    assert _decision(a.plant) == decision
    assert DISPATCH_POLL_SECONDS == 30
    if held:
        assert a.state() == accepted
        assert _decision(a.plant) == decision
        assert list(EpiasConnection.objects.values().order_by("pk")) == initial
    assert reconcile_production() == [proposal_id]
    assert reconcile_production() == []
    live = a.state()
    assert live["connection"] == {
        "state": "connected",
        "code": CODE_A,
        "registered_name": PLANT_A.name,
        "revision": 1 + int(switch),
    }
    replay = a.post("connect", found)
    assert replay.status_code == 200
    assert replay.json() == live
    assert a.post("connect", {**found, "version": "0" * 64}).status_code == 409
    assert (
        PlantEvent.objects.filter(
            plant=a.plant, action="plant_code_changed", details__proposal_id=proposal_id
        ).count()
        == 1
    )
    assert (
        EpiasConnectionRevision.objects.filter(connection__plant=a.plant, eic=CODE_A).count() == 1
    )


@pytest.mark.parametrize("approved_first", [False, True])
def test_code_wait_survives_succession_and_a_holders_lifecycle(
    monkeypatch: pytest.MonkeyPatch, approved_first: bool
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    a, b = _applicant("north", pending=True), _applicant("south", pending=True)
    found = a.match()
    assert a.post("connect", found).json()["proposal"]["awaits_approval"]
    decision = _decision(a.plant)
    if approved_first:
        _approve_applicant(a)
    _approve_applicant(b)
    attach(monkeypatch, b.plant, b.system.admin, NOW, Meter(PLANT_A.id, code=CODE_A))
    if not approved_first:
        _approve_applicant(a)
    assert _decision(a.plant) == decision
    Membership.objects.filter(tenant=a.system.tenant, user=a.system.member).update(
        role=WorkspaceRole.VIEWER
    )
    Membership.objects.create(
        tenant=a.system.tenant, user=b.system.member, role=WorkspaceRole.ADMIN
    )
    assert a.post("connect", found).status_code == 403
    assert decide_review(b.system.admin, b.plant.region_id, "suspend", reason="Review")
    assert reconcile_production() == [found["proposal"]["id"]]

    def successor_state() -> dict[str, Any]:
        return _get_code(b.client, a.system, a.plant)

    live = successor_state()
    assert live["connection"]["state"] == "connected"
    _approve_applicant(b)
    _bin_applicant(b)
    assert reconcile_production() == []
    assert successor_state() == live
    _restore_applicant(b)
    assert reconcile_production() == []
    assert successor_state() == live
    _bin_applicant(b)
    assert purge_expired(NOW + timedelta(days=31))["plants"] == 1
    assert successor_state() == live
    assert reconcile_production() == []
    event = PlantEvent.objects.get(plant=a.plant, action="plant_code_changed")
    assert (event.details["accepted_by"], event.details["accepted_origin"]) == decision[:2]


@pytest.mark.parametrize("return_to_original", [False, True])
def test_a_restoring_plant_keeps_local_intent_while_others_connect(
    monkeypatch: pytest.MonkeyPatch, return_to_original: bool
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    a, b, c = _applicant("north"), _applicant("south", pending=True), _applicant("east")
    assert b.post("connect", b.match()).status_code == 200
    _approve_applicant(b)
    other = c.match()
    PlantCodeProposal.objects.filter(plant=c.plant).update(operator_verified=True)
    meter = attach(monkeypatch, a.plant, a.system.admin, NOW, Meter(PLANT_A.id, code=CODE_A))
    _bin_applicant(a)
    meter.refresh_from_db()
    assert (meter.enabled, meter.reconnect_required, meter.disconnect_cause) == (False, True, "bin")
    assert not EpiasCollectionJob.objects.filter(
        connection=meter, status__in=("pending", "running")
    ).exists()
    waiting = PlantCodeProposal.objects.open().get(plant=b.plant)
    assert reconcile_production() == [waiting.pk]
    connect_proposal(
        Platform(c.system.admin),
        c.system.tenant.pk,
        c.plant.region_id,
        c.plant.pk,
        other["proposal"]["id"],
        plant_code_state(c.plant).version,
    )
    live = b.state(), c.state()
    assert all(state["connection"]["state"] == "connected" for state in live)
    _restore_applicant(a)
    assert a.state()["connection"] == {"state": "none"}
    assert (
        a.client.get(_plant_url(a.system, a.plant).removesuffix(f"{a.plant.pk}/")).json()[
            "results"
        ][0]["market_code"]
        is None
    )
    tried = _match_code(a, CODE_B, MarketStub(realtime=(PLANT_A,)))
    assert tried["proposal"]["state"] == "not_found"
    assert reconcile_production() == []
    meter.refresh_from_db()
    assert meter.reconnect_required
    assert meter.eic == CODE_A
    if return_to_original:
        tried = a.match()
        assert tried["proposal"]["state"] == "found"
        assert reconcile_production() == []
        meter.refresh_from_db()
        assert meter.reconnect_required
        assert meter.eic == CODE_A
    assert a.post("withdraw", tried).status_code == 200
    meter = EpiasConnection.objects.get(pk=meter.pk)
    assert not meter.reconnect_required
    assert meter.disconnect_cause == "code_removed"
    cut = PlantEvent.objects.filter(plant=a.plant, action="epias_disconnected").order_by("pk")
    assert [event.details["cause"] for event in cut] == ["bin", "code_removed"]
    assert (b.state(), c.state()) == live
    assert reconcile_production() == []


def _stored_confirmation(system: System, plant: Plant, code: str = CODE_A) -> PlantCodeProposal:
    identity = PLANT_A if code == CODE_A else PLANT_B
    if not DirectoryRefresh.objects.exists():
        for scope in DirectoryScope:
            publish(scope, MarketStub(settlement=(UNRELATED,)).client(), NOW)
    proposal = PlantCodeProposal.objects.create(
        plant=plant,
        eic=code,
        provider_plant_id=identity.id,
        epias_name=identity.name,
        proposed_by=system.member,
        proposed_at=NOW,
        origin="workspace",
        outcome="matched",
        looked_up_at=NOW,
        available_at=NOW,
    )
    proposal.freeze_offer()
    proposal.save()
    connect_proposal(
        Member(system.member),
        system.tenant.pk,
        plant.region_id,
        plant.pk,
        proposal.pk,
        workspace_code_state(plant).version,
    )
    proposal.refresh_from_db()
    return proposal


def test_renamed_directory_matches_do_not_delay_a_later_confirmation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    for index in range(300):
        _stored_confirmation(*_make_other_workspace(f"older-{index}"))
    ready = _stored_confirmation(*_make_other_workspace("ready"), CODE_B)
    renamed = EpiasPlant(PLANT_A.id, CODE_A, "Renamed", "Renamed")
    directory = MarketStub(realtime=(renamed, PLANT_B), settlement=(UNRELATED,))
    later = NOW + timedelta(hours=1)
    monkeypatch.setattr(timezone, "now", lambda: later)
    for scope in DirectoryScope:
        assert publish(scope, directory.client(), later).status == "succeeded"
    reconcile_market_directory(later)
    assert (
        PlantCodeProposal.objects.open().filter(eic=CODE_A, accepted_at=NOW).count() > PUBLISH_BATCH
    )
    assert reconcile_production() == [ready.pk]
    assert EpiasConnection.objects.get().plant_id == ready.plant_id


def test_code_wait_skips_a_whole_batch_without_backoff_or_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    from pyracast.background.clock import Clock
    from pyracast.metering.acquisition import claim_requirement
    from pyracast.metering.market_admission import reserve
    from pyracast.metering.market_priority import METER
    from pyracast.metering.models import MeterRequirement
    from pyracast.metering.scheduler import enqueue_due_epias_jobs

    system, plant = _make_other_workspace("eligible")
    regions = Region.objects.bulk_create(
        [
            Region(
                tenant=system.tenant,
                name=f"Pending {index}",
                latitude=39,
                longitude=28 + index / 1000,
                timezone="Europe/Istanbul",
            )
            for index in range(300)
        ]
    )
    pending = Plant.objects.bulk_create(
        [Plant(region=region, name=region.name) for region in regions]
    )
    PlantCodeProposal.objects.bulk_create(
        [
            PlantCodeProposal(
                plant=target,
                eic=CODE_A,
                available_at=NOW,
                outcome="matched",
                provider_plant_id=PLANT_A.id,
                epias_name=PLANT_A.name,
                offer_realtime_id=PLANT_A.id,
                offer_registered_name=PLANT_A.name,
                accepted_by=system.member,
                accepted_at=NOW,
                accepted_origin="workspace",
                accepted_version="a" * 64,
                accepted_eic=CODE_A,
                accepted_realtime_id=PLANT_A.id,
                accepted_registered_name=PLANT_A.name,
            )
            for target in pending
        ]
    )
    eligible = _stored_confirmation(system, plant)
    b = _applicant("south")
    attach(monkeypatch, b.plant, b.system.admin, NOW, Meter(PLANT_A.id, code=CODE_A))
    waiting = PlantCodeProposal.objects.open().exclude(pk=eligible.pk).order_by("pk")
    before = list(waiting.values())
    assert len(before) == 300 > PUBLISH_BATCH
    caplog.clear()
    assert reconcile_production() == [eligible.pk]
    assert list(waiting.values()) == before
    assert "meter_identity_reconciliation_failed" not in caplog.text
    monkeypatch.setattr(timezone, "now", lambda: NEXT_NIGHT)
    enqueue_due_epias_jobs(now=NEXT_NIGHT)
    chosen = reserve(NEXT_NIGHT)
    assert chosen is not None
    assert chosen[0] == METER
    urgent = MeterRequirement.objects.select_related("period__collection").get(pk=chosen[1])
    assert urgent.retry_until is not None
    assert urgent.retry_until > NEXT_NIGHT
    assert urgent.period.collection.source_kind == EpiasSourceKind.REALTIME_GENERATION
    assert urgent.period.period_start == NEXT_NIGHT.astimezone(TIMEZONE).date() - timedelta(days=1)
    assert claim_requirement(urgent.pk, Clock(NEXT_NIGHT)) is not None


@pytest.mark.parametrize("change", ["disconnect", "settlement", "candidates"])
def test_code_wait_ends_on_material_local_connection_changes(
    monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    a = _applicant("north")
    meter = attach(monkeypatch, a.plant, a.system.admin, NOW, Meter(PLANT_A.id, code=CODE_A))
    proposal = _stored_confirmation(a.system, a.plant, CODE_B)
    if change == "disconnect":
        detach(monkeypatch, a.plant, a.system.admin, NOW)
    else:
        EpiasConnection.objects.filter(pk=meter.pk).update(settlement_checked_at=None)
        EpiasCollectionJob.objects.filter(connection=meter).update(status="succeeded")
        matches: tuple[EpiasPlant, ...] = (PLANT_A_ST,)
        if change == "candidates":
            matches += (EpiasPlant(912, CODE_A, "Another", "ANN"),)
        directory = MarketStub(settlement=matches)
        monkeypatch.setattr("pyracast.metering.market_directory.get_epias_client", directory.client)
        night = NEXT_NIGHT + timedelta(hours=1)
        monkeypatch.setattr(timezone, "now", lambda: night)
        for scope in DirectoryScope:
            publish(scope, directory.client(), night)
        reconcile_market_directory(night)
        meter.refresh_from_db()
        assert meter.settlement_plant_id == (911 if change == "settlement" else None)
        assert len(meter.settlement_candidates) == (2 if change == "candidates" else 0)
    if change == "disconnect":
        assert _decision(a.plant) == (None, "", None, "", proposal.available_at)
    else:
        assert _decision(a.plant) == (
            a.system.member.pk,
            "workspace",
            NOW,
            proposal.accepted_version,
            proposal.available_at,
        )
        assert reconcile_production() == [proposal.pk]


@pytest.mark.parametrize("miss_first", [False, True])
def test_code_wait_does_not_revive_an_earlier_restore_decision(
    monkeypatch: pytest.MonkeyPatch, miss_first: bool
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    a = _applicant("north")
    connect(a.plant, a.system.admin, MarketStub().client(), identity=PLANT_A)
    _bin_applicant(a)
    _restore_applicant(a)
    proposal_id = a.state()["proposal"]["id"]
    _run_lookup(proposal_id, MarketStub(realtime=() if miss_first else (PLANT_A,)))
    assert a.state()["proposal"]["state"] == ("not_found" if miss_first else "accepted")
    if not miss_first:
        assert retry_eic_lookup(
            a.plant.pk,
            access=Platform(a.system.admin),
            proposal_id=proposal_id,
            expected_version=plant_code_state(a.plant).version,
        )
        _run_lookup(proposal_id, MarketStub(realtime=(EpiasPlant(71, CODE_A, "Changed", "NEW"),)))
        assert _decision(a.plant)[2] is None
        assert PlantCodeProposal.objects.get(pk=proposal_id).resolution == "replaced"
        proposal_id = a.state()["proposal"]["id"]
    assert retry_eic_lookup(
        a.plant.pk,
        access=Platform(a.system.admin),
        proposal_id=proposal_id,
        expected_version=plant_code_state(a.plant).version,
    )
    _run_lookup(proposal_id, MarketStub())
    assert a.state()["proposal"]["state"] == "found"
    assert _decision(a.plant)[2] is None
    assert reconcile_production() == []


def test_reconciliation_does_not_wait_for_another_plants_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    a, b = _applicant("north"), _applicant("south")
    proposal = _stored_confirmation(a.system, a.plant)
    decision = _decision(a.plant)
    configuration = PlantConfiguration.objects.values().get(plant=a.plant)
    events = list(PlantEvent.objects.filter(plant=a.plant).values())
    _, activated = behind_open_transaction(
        lambda: EpiasConnection.objects.create(
            plant=b.plant,
            provider_plant_id=PLANT_A.id,
            eic=CODE_A,
            name=PLANT_A.name,
            connected_by=b.system.admin,
        ),
        lambda: reconcile_eic_lookup(proposal.pk),
        expect_waiter="returns",
    )
    assert activated
    proposal.refresh_from_db()
    assert proposal.accepted_version == decision[3]
    assert PlantConfiguration.objects.values().get(plant=a.plant) != configuration
    assert PlantEvent.objects.filter(plant=a.plant).count() > len(events)
    assert EpiasConnectionRevision.objects.filter(connection__plant=a.plant).count() == 1
    assert EpiasCollectionJob.objects.filter(plant=a.plant).exists()
    assert set(EpiasConnection.objects.filter(eic=CODE_A).values_list("plant_id", flat=True)) == {
        a.plant.pk,
        b.plant.pk,
    }


def test_code_wait_does_not_block_on_platform_activation_or_lose_a_confirmation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    a, b = _applicant("north"), _applicant("south")
    left, right = a.match(), b.match()
    PlantCodeProposal.objects.filter(plant=b.plant).update(operator_verified=True)
    version = plant_code_state(b.plant).version
    _, reply = behind_open_transaction(
        lambda: connect_proposal(
            Platform(b.system.admin),
            b.system.tenant.pk,
            b.plant.region_id,
            b.plant.pk,
            right["proposal"]["id"],
            version,
        ),
        lambda: a.post("connect", left),
        expect_waiter="returns",
    )
    assert reply.status_code == 200
    assert reply.json()["proposal"]["state"] == "accepted"
    proposal_id = left["proposal"]["id"]
    decision = _decision(a.plant)
    _bin_applicant(b)
    _, changed = behind_open_transaction(
        lambda: _restore_applicant(b),
        lambda: reconcile_eic_lookup(proposal_id),
        expect_waiter="returns",
    )
    assert changed
    _bin_applicant(b)
    _, reconciled = behind_open_transaction(
        lambda: purge_expired(NOW + timedelta(days=31)), reconcile_production
    )
    assert reconciled == []
    assert PlantCodeProposal.objects.get(pk=proposal_id).accepted_version == decision[3]
    assert EpiasConnection.objects.get(eic=CODE_A).plant_id == a.plant.pk
    assert EpiasConnectionRevision.objects.filter(connection__plant=a.plant).count() == 1


def test_reconciling_the_same_proposal_concurrently_activates_it_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    a = _applicant("north")
    proposal_id = _stored_confirmation(a.system, a.plant).pk
    first, second = behind_open_transaction(
        lambda: reconcile_eic_lookup(proposal_id), lambda: reconcile_eic_lookup(proposal_id)
    )
    assert first
    assert not second
    assert EpiasConnection.objects.get(eic=CODE_A).plant_id == a.plant.pk
    assert EpiasConnectionRevision.objects.filter(connection__plant=a.plant).count() == 1


def test_code_wait_serializes_withdrawal_against_confirmation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    a = _applicant("north")
    found = a.match()
    confirmation, withdrawal = behind_open_transaction(
        lambda: a.post("connect", found), lambda: a.post("withdraw", found)
    )
    assert confirmation.status_code == 200
    assert withdrawal.status_code == 409
    assert withdrawal.json()["current"] == confirmation.json()
    assert a.state()["proposal"]["state"] == "accepted"
    assert a.post("withdraw", a.state()).status_code == 200
    assert reconcile_production() == []
    assert not EpiasConnection.objects.filter(plant=a.plant).exists()


def test_code_wait_checks_membership_and_visit_before_reading_a_proposal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    a, b = _applicant("north"), _applicant("south")
    Membership.objects.create(
        user=a.system.member, tenant=b.system.tenant, role=WorkspaceRole.VIEWER
    )
    left, right = a.match(), b.match()
    foreign = right["proposal"]["id"]
    events = PlantEvent.objects.count()
    assert a.post("connect", {**left, "proposal": right["proposal"]}).status_code == 404
    assert a.client.get(_code_url(b.system, b.plant)).status_code == 403
    with pytest.raises(DomainError) as duplicate:
        require_available_location(a.system.tenant.pk, 40, 29)
    assert duplicate.value.details == {"region_id": a.plant.region_id}
    with CaptureQueriesContext(connection) as queries, pytest.raises(ForbiddenError):
        connect_proposal(
            Member(a.system.member),
            b.system.tenant.pk,
            b.plant.region_id,
            b.plant.pk,
            foreign,
            right["version"],
        )
    assert not any("metering_plantcodeproposal" in q["sql"] for q in queries)
    support, visit = operator_in_visit(a.system.tenant)
    editing_on(support, visit)
    headers = support_headers(support, visit)
    payload = {
        "operation": "connect",
        "proposal_id": left["proposal"]["id"],
        "expected_version": left["version"],
    }
    second = operator_session(visit.user)
    switched, refused = behind_open_transaction(
        lambda: second.post(open_path(b.system.tenant), {"reason": "Check location"}),
        lambda: _post_code(support, a.system, a.plant, payload, headers=headers),
    )
    assert switched.status_code == 303
    assert refused.status_code == 403
    assert _post_code(support, a.system, a.plant, payload, headers=headers).status_code == 403
    assert not changes().objects.exists()
    assert PlantEvent.objects.count() == events
    assert a.state() == left
    assert b.state() == right


def test_code_wait_preserves_stored_consent_and_leaves_unconfirmed_matches_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    a, b = _applicant("north", pending=True), _applicant("live")
    open_match, cleared, changed = _applicant("open"), _applicant("cleared"), _applicant("changed")
    found = a.match()
    stored = _visible_version(found)
    assert found["version"] == stored
    assert a.post("connect", found).status_code == 200
    _approve_applicant(a)
    pending = open_match.match()
    unconfirmed = _stored_confirmation(cleared.system, cleared.plant)
    unconfirmed.clear_acceptance()
    stale = _stored_confirmation(changed.system, changed.plant, CODE_B)
    PlantCodeProposal.objects.filter(pk=stale.pk).update(epias_name="Changed")
    attach(monkeypatch, b.plant, b.system.admin, NOW, Meter(PLANT_A.id, code=CODE_A))
    live = b.state()
    assert _decision(a.plant)[3] == stored
    assert open_match.state() == pending
    assert reconcile_production() == [found["proposal"]["id"]]
    assert PlantCodeProposal.objects.get(pk=found["proposal"]["id"]).accepted_version == stored
    for applicant in (open_match, cleared, changed):
        assert _decision(applicant.plant)[:4] == (None, "", None, "")
    assert b.state() == live
    assert set(EpiasConnection.objects.values_list("plant_id", flat=True)) == {
        a.plant.pk,
        b.plant.pk,
    }


def test_activation_propagates_unrelated_database_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    a = _applicant("north")
    proposal = _stored_confirmation(a.system, a.plant)
    decision = _decision(a.plant)

    def duplicate_proposal(**kwargs: Any) -> None:
        proposal.save(force_insert=True)

    monkeypatch.setattr("pyracast.metering.plant_codes.record_plant_event", duplicate_proposal)
    with pytest.raises(IntegrityError, match="duplicate key"):
        reconcile_eic_lookup(proposal.pk)
    assert _decision(a.plant) == decision
    assert not EpiasConnection.objects.filter(plant=a.plant).exists()


def test_identical_directory_retry_preserves_the_confirmation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    a = _applicant("north")
    found = a.match()
    proposal_id = found["proposal"]["id"]
    confirmed = a.post("connect", found).json()
    decision = _decision(a.plant)
    assert retry_eic_lookup(
        a.plant.pk,
        access=Platform(a.system.admin),
        proposal_id=proposal_id,
        expected_version=plant_code_state(a.plant).version,
    )
    _run_lookup(proposal_id, MarketStub())
    assert _decision(a.plant) == decision
    assert a.state() == confirmed
    assert reconcile_production() == [proposal_id]


def test_revalidation_and_renumbering_belong_to_each_reader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    a, b = _applicant("north"), _applicant("south")
    left, right = a.match(), b.match()
    assert a.post("connect", left).status_code == 200
    assert reconcile_production() == [left["proposal"]["id"]]
    assert b.state() == right
    assert b.post("connect", right).status_code == 200
    assert reconcile_production() == [right["proposal"]["id"]]
    south = b.state()
    for reader in (a, b):
        connect(
            reader.plant,
            reader.system.admin,
            Meter(171, PLANT_A_ST.id, CODE_A),
            identity=EpiasPlant(171, CODE_A, "Solar plant", "Solar"),
        )
        assert list(
            EpiasConnectionRevision.objects.filter(connection__plant=reader.plant)
            .order_by("revision")
            .values_list("meter_period_start", "code_run_start")
        ) == [(1, 1), (2, 1)]
        if reader is a:
            assert b.state() == south
    detach(monkeypatch, a.plant, a.system.admin, NOW)
    held = a.state()
    assert held["connection"]["state"] == "held"
    assert b.state()["connection"]["state"] == "connected"
    _bin_applicant(b)
    _restore_applicant(b)
    assert a.state() == held


def _visible_version(state: dict[str, Any]) -> str:
    visible = {key: state[key] for key in ("connection", "proposal")}
    return hashlib.sha256(
        json.dumps(visible, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def test_workspace_version_ignores_private_changes_and_tracks_awaits_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    a = _applicant("north")
    meter = attach(monkeypatch, a.plant, a.system.admin, NOW, Meter(82, code=CODE_B))
    found = a.match()
    old = plant_code_state(a.plant).version
    candidates = [{"directory": "settlement", "id": sid, "name": "Private"} for sid in (82, 83)]
    EpiasConnection.objects.filter(pk=meter.pk).update(settlement_candidates=candidates)
    assert a.state() == found
    assert found["version"] == _visible_version(found)
    operator = plant_code_state(a.plant).version
    assert operator != old
    assert operator != found["version"]
    assert a.post("connect", {**found, "version": operator}).status_code == 409
    with pytest.raises(StalePlantCodeError):
        retry_eic_lookup(
            a.plant.pk,
            access=Platform(a.system.admin),
            proposal_id=found["proposal"]["id"],
            expected_version=found["version"],
        )
    accepted = a.post("connect", found).json()
    EpiasConnection.objects.filter(pk=meter.pk).update(
        settlement_candidates=[], settlement_plant_id=83
    )
    assert a.state() == accepted
    assert a.post("connect", found).json() == accepted
    assert reconcile_production() == [found["proposal"]["id"]]
    pending = _applicant("pending", pending=True)
    before = pending.post("connect", pending.match()).json()
    assert before["proposal"]["awaits_approval"]
    _approve_applicant(pending)
    after = pending.state()
    assert not after["proposal"]["awaits_approval"]
    assert before["version"] != after["version"] == _visible_version(after)


def _retry_match(a: CodeApplicant, reply: MarketStub) -> None:
    pk = a.state()["proposal"]["id"]
    assert retry_eic_lookup(
        a.plant.pk,
        access=Platform(a.system.admin),
        proposal_id=pk,
        expected_version=plant_code_state(a.plant).version,
    )
    _run_lookup(pk, reply, now=timezone.now())


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (MarketStub(realtime=()), ("not_found", None, None, "", [])),
        (
            MarketStub(realtime=(PLANT_A, EpiasPlant(72, CODE_A, "Other", "NEW"))),
            (
                "ambiguous",
                None,
                None,
                "",
                [
                    {"directory": "realtime", "id": 71, "name": PLANT_A.name},
                    {"directory": "realtime", "id": 72, "name": "Other"},
                ],
            ),
        ),
        (
            MarketStub(settlement=(PLANT_A_ST, EpiasPlant(912, CODE_A, "Other", "NEW"))),
            (
                "ambiguous",
                71,
                None,
                PLANT_A.name,
                [
                    {"directory": "settlement", "id": 911, "name": PLANT_A.name},
                    {"directory": "settlement", "id": 912, "name": "Other"},
                ],
            ),
        ),
    ],
    ids=["not_listed", "two_realtime", "two_settlement"],
)
def test_an_unmatched_answer_replaces_the_earlier_match(
    monkeypatch: pytest.MonkeyPatch, reply: MarketStub, expected: tuple[object, ...]
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    a = _applicant("north")
    a.match()
    _retry_match(a, reply)
    current = PlantCodeProposal.objects.open().get(plant=a.plant)
    assert (
        current.outcome,
        current.provider_plant_id,
        current.settlement_plant_id,
        current.epias_name,
        current.candidates,
    ) == expected


def test_same_name_id_swap_away_and_back_retires_proposal_and_refuses_old_submission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    a = _applicant("north")
    original = a.match()
    changed = EpiasPlant(72, CODE_A, PLANT_A.name, "NEW")
    for reply in (
        MarketStub(realtime=(changed,)),
        MarketStub(realtime=(PLANT_A, changed)),
        MarketStub(realtime=()),
        MarketStub(realtime=(EpiasPlant(71, CODE_A, "", "X"),)),
        MarketStub(settlement=(EpiasPlant(912, CODE_A, "Changed", "X"),)),
    ):
        before = a.state()
        _retry_match(a, reply)
        if any(not item.name.strip() for item in reply.realtime):
            replaced = PlantCodeProposal.objects.open().get(plant=a.plant)
            assert (replaced.outcome, replaced.epias_name, replaced.offer_realtime_id) == (
                "matched",
                "",
                None,
            )
        other = a.state()
        assert before["proposal"]["id"] != other["proposal"]["id"]
        assert PlantCodeProposal.objects.get(pk=before["proposal"]["id"]).resolution == "replaced"
        _retry_match(a, MarketStub())
        current = a.state()
        assert current["proposal"]["state"] == "found"
        assert current["proposal"]["id"] != original["proposal"]["id"]
        stale = a.post("connect", original)
        assert stale.status_code == 409
        assert stale.json()["current"] == current
        assert "realtime_id" not in stale.content.decode()
    huge = EpiasPlant(2**31 + 7, CODE_A, "A" * 300, "A")
    _retry_match(
        a, MarketStub(realtime=(huge,), settlement=(EpiasPlant(2**63 - 1, CODE_A, "A", "A"),))
    )
    latest = a.state()
    assert a.post("connect", latest).status_code == 200
    assert reconcile_production() == [latest["proposal"]["id"]]
    retired = PlantCodeProposal.objects.get(pk=latest["proposal"]["id"])
    assert retired.accepted_registered_name == retired.offer_registered_name == huge.name
    assert retired.accepted_realtime_id == retired.offer_realtime_id == huge.id
    assert retired.accepted_settlement_id == retired.offer_settlement_id == 2**63 - 1
    assert retired.accepted_eic == CODE_A
    assert retired.accepted_version == latest["version"]


def test_confirmation_replay_before_and_after_approval_after_connection_and_refusals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    a = _applicant("north", pending=True)
    found = a.match()
    for approved in (False, True):
        if approved:
            _approve_applicant(a)
        for _ in range(2):
            reply = a.post("connect", found)
            assert reply.status_code == 200
            assert reply.json()["proposal"]["awaits_approval"] is not approved
    pk = found["proposal"]["id"]
    assert reconcile_production() == [pk]
    assert a.post("connect", found).status_code == 200
    assert a.post("connect", {**found, "version": "f" * 64}).status_code == 409
    with pytest.raises(StalePlantCodeError):
        connect_proposal(
            Platform(a.system.admin),
            a.system.tenant.pk,
            a.plant.region_id,
            a.plant.pk,
            pk,
            found["version"],
        )
    other = _match_code(a, CODE_B, MarketStub())
    assert a.post("connect", found).status_code == 409
    assert a.post("connect", {**other, "version": found["version"]}).status_code == 409
    assert a.post("connect", other).status_code == 200
    assert reconcile_production() == [other["proposal"]["id"]]
    assert a.post("connect", found).status_code == 409
    Membership.objects.filter(user=a.system.member, tenant=a.system.tenant).update(
        role=WorkspaceRole.VIEWER
    )
    with CaptureQueriesContext(connection) as queries:
        assert a.post("connect", other).status_code == 403
    assert not any("metering_plantcodeproposal" in q["sql"] for q in queries)


def test_accepted_proposal_survives_retry_failure_and_settlement_enrichment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    a = _applicant("north")
    first = _match_code(a, CODE_A, MarketStub(settlement=()))
    assert a.post("connect", first).status_code == 200
    pk = first["proposal"]["id"]
    decision = _decision(a.plant)

    def unavailable() -> None:
        raise EpiasError("epias_request_failed", retryable=False)

    _retry_match(a, MarketStub(on_realtime=unavailable))
    assert PlantCodeProposal.objects.get(pk=pk).outcome == "pending"
    assert DirectoryRefresh.objects.filter(scope=DirectoryScope.REALTIME, status="failed").exists()
    assert _decision(a.plant) == decision
    monkeypatch.setattr("pyracast.orchestration.onboarding.PUBLISH_BATCH", 1)
    b = _stored_confirmation(*_make_other_workspace("ready"), CODE_B)
    assert reconcile_production() == [b.pk]
    assert _decision(a.plant) == decision
    later = NOW + timedelta(hours=1)
    monkeypatch.setattr(timezone, "now", lambda: later)
    _run_lookup(pk, MarketStub(settlement=(EpiasPlant(81, CODE_A, "One", "S"),)), now=later)
    _retry_match(a, MarketStub(settlement=()))
    assert _decision(a.plant)[:4] == decision[:4]
    row = PlantCodeProposal.objects.get(pk=pk)
    assert row.accepted_settlement_id is None
    assert row.offer_settlement_id == row.settlement_plant_id == 81
    assert reconcile_production() == [pk]
    assert EpiasConnection.objects.get(plant=a.plant).settlement_plant_id == 81


def test_a_removed_connection_cannot_overrule_a_new_settlement_match_on_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.meter_periods import settlement_collection_eligible
    from pyracast.metering.models import EpiasMeterEvidence
    from pyracast.metering.scheduler import enqueue_due_epias_jobs, enqueue_settlement_backfill

    monkeypatch.setattr(timezone, "now", lambda: NOW)
    a = _applicant("north")
    meter = attach(monkeypatch, a.plant, a.system.admin, NOW, Meter(71, 81, CODE_A))
    assert a.post("remove", a.state()).status_code == 200
    settlement = EpiasPlant(82, CODE_A, "New", "S")
    answer = MarketStub(settlement=(settlement,))
    found = _match_code(a, CODE_A, answer)
    assert a.post("connect", found).status_code == 200
    confirmed = a.state()
    assert confirmed["proposal"]["state"] == "accepted"
    _retry_match(a, answer)
    assert a.state() == confirmed
    _retry_match(a, MarketStub(settlement=()))
    assert a.state() == confirmed
    assert reconcile_production() == [found["proposal"]["id"]]
    meter.refresh_from_db()
    assert (meter.revision, meter.settlement_plant_id) == (2, 82)
    revision = EpiasConnectionRevision.objects.get(connection=meter, revision=2)
    assert (revision.meter_period_start, revision.code_run_start) == (2, 1)
    opening = EpiasMeterEvidence.objects.get(connection_revision=revision)
    assert (
        opening.entry_kind,
        opening.source,
        opening.outcome,
        opening.settlement_plant_id,
        opening.local_replacement_reason,
    ) == ("opening", "activation", "absent", 82, "settlement_changed")
    assert not settlement_collection_eligible(meter)
    settlement_jobs = EpiasCollectionJob.objects.filter(
        connection=meter, connection_revision=2, source_kind=EpiasSourceKind.SETTLEMENT_INJECTION
    )
    assert not settlement_jobs.exists()
    assert enqueue_settlement_backfill(meter, NOW) == []

    later = NOW + timedelta(hours=7)
    monkeypatch.setattr(timezone, "now", lambda: later)
    _publish_directory_pair(MarketStub(settlement=()).client(), later)
    meter.refresh_from_db()
    assert not settlement_collection_eligible(meter)
    assert not settlement_jobs.exists()

    monkeypatch.setattr(timezone, "now", lambda: NEXT_NIGHT)
    enqueue_due_epias_jobs(now=NEXT_NIGHT)
    assert not settlement_jobs.exists()
    assert EpiasCollectionJob.objects.filter(
        connection=meter, connection_revision=2, source_kind=EpiasSourceKind.REALTIME_GENERATION
    ).exists()

    _confirm_settlement_directory(monkeypatch, meter, settlement)
    meter.refresh_from_db()
    assert (meter.revision, meter.settlement_plant_id) == (2, 82)
    assert list(
        EpiasConnectionRevision.objects.filter(connection=meter)
        .order_by("revision")
        .values_list("revision", "meter_period_start", "code_run_start")
    ) == [(1, 1, 1), (2, 2, 1)]
    established = (
        EpiasMeterEvidence.objects.filter(connection_revision=revision).order_by("pk").last()
    )
    assert established is not None
    assert (
        established.entry_kind,
        established.source,
        established.outcome,
        established.settlement_plant_id,
    ) == ("update", "scheduled_settlement", "established", 82)
    assert settlement_collection_eligible(meter)
    assert settlement_jobs.exists()
    assert set(settlement_jobs.values_list("provider_plant__id", flat=True)) == {82}


@pytest.mark.parametrize("route", ["removed", "reserved", "same"])
def test_settlement_id_is_not_borrowed_across_realtime_ids_on_removed_or_restored_connection(
    monkeypatch: pytest.MonkeyPatch,
    route: str,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    a = _applicant("north")
    meter = attach(monkeypatch, a.plant, a.system.admin, NOW, Meter(71, 81, CODE_A))
    identity = EpiasPlant(71 if route == "same" else 92, CODE_A, meter.name, "Solar")
    lookup = MarketStub(realtime=(identity,), settlement=())
    if route == "removed":
        assert a.post("remove", a.state()).status_code == 200
        match = _match_code(a, CODE_A, lookup)
        assert a.post("connect", match).status_code == 200
    else:
        _bin_applicant(a)
        _restore_applicant(a)
        _run_lookup(a.state()["proposal"]["id"], lookup)
    row = PlantCodeProposal.objects.open().get(plant=a.plant)
    if route == "reserved":
        assert a.state()["proposal"]["state"] == "needs_review"
        assert row.accepted_at is None
        connect_proposal(
            Platform(a.system.admin),
            a.system.tenant.pk,
            a.plant.region_id,
            a.plant.pk,
            row.pk,
            plant_code_state(a.plant).version,
        )
    else:
        if route == "same":
            assert row.accepted_at == NOW
            assert row.accepted_version == ""
            assert a.post("connect", {**a.state(), "version": "a" * 64}).status_code == 409
        assert reconcile_production() == [row.pk]
    meter.refresh_from_db()
    assert meter.settlement_plant_id == (81 if route == "same" else None)
    revision = EpiasConnectionRevision.objects.get(connection=meter, revision=meter.revision)
    assert revision.provider_plant_id == identity.id


def test_a_reserved_meter_with_an_earlier_connected_decision_restores_without_a_receipt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    a = _applicant("north")
    found = a.match()
    assert a.post("connect", found).status_code == 200
    pk = found["proposal"]["id"]
    assert reconcile_production() == [pk]
    PlantCodeProposal.objects.filter(pk=pk).update(
        offer_realtime_id=None,
        offer_settlement_id=None,
        offer_registered_name="",
        accepted_eic="",
        accepted_realtime_id=None,
        accepted_settlement_id=None,
        accepted_registered_name="",
    )
    _bin_applicant(a)
    _restore_applicant(a)
    _run_lookup(a.state()["proposal"]["id"], MarketStub(settlement=()))
    restored = PlantCodeProposal.objects.open().get(plant=a.plant)
    assert restored.restored_from_id == pk
    assert restored.accepted_at == NOW
    assert restored.accepted_by == a.system.member
    assert restored.accepted_registered_name == PLANT_A.name
    assert restored.accepted_settlement_id == restored.offer_settlement_id == PLANT_A_ST.id
    assert restored.accepted_version == ""
    assert a.post("connect", found).status_code == 409
    assert reconcile_production() == [restored.pk]
    assert PlantCodeProposal.objects.get(pk=pk).accepted_version == found["version"]


def test_conflicting_settlement_for_the_same_meter_requires_a_new_decision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    a = _applicant("north")
    meter = attach(monkeypatch, a.plant, a.system.admin, NOW, Meter(PLANT_A.id, code=CODE_A))
    proposal = _stored_confirmation(a.system, a.plant)
    assert retry_eic_lookup(
        a.plant.pk,
        access=Platform(a.system.admin),
        proposal_id=proposal.pk,
        expected_version=plant_code_state(a.plant).version,
    )
    market_client = MarketStub().client()
    for scope in DirectoryScope:
        assert publish(scope, market_client, NOW).status == "succeeded"
    _apply_proposal(PlantCodeProposal.objects.get(pk=proposal.pk))
    proposal.refresh_from_db()
    assert proposal.offer_settlement_id == PLANT_A_ST.id
    assert proposal.accepted_at == NOW
    EpiasConnection.objects.filter(pk=meter.pk).update(settlement_checked_at=None)
    EpiasCollectionJob.objects.filter(connection=meter).update(status="succeeded")
    other = MarketStub(settlement=(EpiasPlant(912, CODE_A, "Another", "ANN"),))
    night = NEXT_NIGHT + timedelta(hours=1)
    with monkeypatch.context() as patch:
        patch.setattr(timezone, "now", lambda: night)
        for scope in DirectoryScope:
            assert publish(scope, other.client(), night).status == "succeeded"
        _apply_connection(meter)
    proposal = PlantCodeProposal.objects.get(pk=proposal.pk)
    assert proposal.accepted_at is None
    assert (
        proposal.accepted_eic
        == proposal.accepted_registered_name
        == proposal.accepted_version
        == ""
    )
    assert a.state()["proposal"]["state"] == "needs_review"
    assert reconcile_production() == []
    _retry_match(a, MarketStub())
    assert a.state()["proposal"]["id"] != proposal.pk
    assert a.state()["proposal"]["state"] == "needs_review"


def test_an_unnamed_stored_match_is_replaced_before_activation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    a = _applicant("north")
    proposal = _stored_confirmation(a.system, a.plant)
    PlantCodeProposal.objects.filter(pk=proposal.pk).update(epias_name="")
    assert a.state()["proposal"]["state"] == "needs_review"
    assert reconcile_production() == []
    proposal.refresh_from_db()
    assert proposal.resolution == "replaced"
    assert proposal.accepted_registered_name == PLANT_A.name
    current = PlantCodeProposal.objects.open().get(plant=a.plant)
    assert current.pk != proposal.pk
    assert current.offer_realtime_id is None
    assert current.accepted_at is None
    assert a.state()["proposal"]["state"] == "needs_review"
    assert not EpiasConnection.objects.filter(plant=a.plant).exists()


def test_an_operator_hold_discovered_at_activation_blocks_the_same_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    a = _applicant("north")
    meter = attach(monkeypatch, a.plant, a.system.admin, NOW, Meter(PLANT_A.id, code=CODE_A))
    proposal = _stored_confirmation(a.system, a.plant)
    EpiasConnection.objects.filter(pk=meter.pk).update(
        enabled=False, reconnect_required=True, disconnect_cause="operator"
    )
    assert reconcile_production() == []
    proposal.refresh_from_db()
    assert proposal.accepted_at is None
    assert a.state()["proposal"]["state"] == "needs_review"
    assert a.state()["connection"]["state"] == "held"


def test_restore_checks_the_original_settlement_even_when_the_reservation_has_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    a = _applicant("north")
    found = a.match()
    assert a.post("connect", found).status_code == 200
    assert reconcile_production() == [found["proposal"]["id"]]
    _bin_applicant(a)
    EpiasConnection.objects.filter(plant=a.plant).update(settlement_plant_id=None)
    _restore_applicant(a)
    other = MarketStub(settlement=(EpiasPlant(912, CODE_A, "Other", "S"),))
    _run_lookup(a.state()["proposal"]["id"], other)
    current = PlantCodeProposal.objects.open().get(plant=a.plant)
    assert current.accepted_at is None
    assert current.offer_settlement_id == 912
    assert a.state()["proposal"]["state"] == "found"
    assert reconcile_production() == []


def _live_applicant(monkeypatch: pytest.MonkeyPatch) -> CodeApplicant:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    a = _applicant("north")
    connect(a.plant, a.system.admin, MarketStub().client(), identity=PLANT_A)
    return a


def _restore_again(a: CodeApplicant) -> PlantCodeProposal:
    _bin_applicant(a)
    has_open_proposal = PlantCodeProposal.objects.open().filter(plant=a.plant).exists()
    assert not has_open_proposal
    assert not EicVerification.objects.filter(lookup__plant=a.plant).exists()
    _restore_applicant(a)
    return PlantCodeProposal.objects.open().get(plant=a.plant)


def _collected_plant_id(meter: EpiasConnection, kind: EpiasSourceKind) -> int:
    job = EpiasCollectionJob.objects.filter(
        connection=meter, connection_revision=meter.revision, source_kind=kind
    ).earliest("pk")
    plant_id: int = job.provider_plant["id"]
    return plant_id


def _publish_directory_pair(client: EpiasClient, now: datetime) -> None:
    from pyracast.metering.market_admission import reserve
    from pyracast.metering.market_directory import (
        request_directory_refresh,
        run_market_directory_refresh,
    )
    from pyracast.metering.market_priority import DIRECTORY

    request_directory_refresh(DirectoryScope, now)
    scopes: list[DirectoryScope] = []
    for _ in DirectoryScope:
        work = reserve(now, DIRECTORY)
        assert work is not None
        assert work[0] == DIRECTORY
        refresh = DirectoryRefresh.objects.get(pk=work[1])
        assert run_market_directory_refresh(
            refresh.pk, client=client, now=now, require_reservation=True
        )
        refresh.refresh_from_db()
        assert refresh.status == "succeeded"
        scopes.append(DirectoryScope(refresh.scope))
    assert set(scopes) == {DirectoryScope.REALTIME, DirectoryScope.SETTLEMENT}
    reconcile_market_directory(now)


def _confirm_settlement_directory(
    monkeypatch: pytest.MonkeyPatch, meter: EpiasConnection, settlement: EpiasPlant
) -> None:
    night = NEXT_NIGHT + timedelta(days=1)
    client = MarketStub(settlement=(settlement,)).client()
    with monkeypatch.context() as patch:
        patch.setattr(timezone, "now", lambda: night)
        _publish_directory_pair(client, night)


def test_restore_keeps_the_reviewed_settlement_id_and_waits_for_the_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    a = _applicant("north")
    found = a.match()
    assert a.post("connect", found).status_code == 200
    _retry_match(a, MarketStub(settlement=()))
    assert reconcile_production() == [found["proposal"]["id"]]
    meter = EpiasConnection.objects.get(plant=a.plant)
    source = PlantCodeProposal.objects.get(plant=a.plant, connected_revision=meter.revision)
    assert source.settlement_plant_id is None
    assert source.offer_settlement_id == source.accepted_settlement_id == PLANT_A_ST.id
    restored = _restore_again(a)
    _run_lookup(restored.pk, MarketStub(settlement=()))
    restored.refresh_from_db()
    assert restored.accepted_settlement_id == PLANT_A_ST.id
    assert restored.accepted_by_id == source.accepted_by_id
    assert restored.accepted_version == ""
    assert reconcile_production() == [restored.pk]
    meter.refresh_from_db()
    assert meter.settlement_plant_id == PLANT_A_ST.id
    assert not EpiasCollectionJob.objects.filter(
        connection=meter,
        connection_revision=meter.revision,
        source_kind=EpiasSourceKind.SETTLEMENT_INJECTION,
    ).exists()
    assert _collected_plant_id(meter, EpiasSourceKind.REALTIME_GENERATION) == PLANT_A.id
    _confirm_settlement_directory(monkeypatch, meter, PLANT_A_ST)
    assert _collected_plant_id(meter, EpiasSourceKind.SETTLEMENT_INJECTION) == PLANT_A_ST.id


@pytest.mark.parametrize("confirmed_again", [False, True])
def test_only_a_returned_settlement_match_starts_collection_after_a_retry(
    monkeypatch: pytest.MonkeyPatch, confirmed_again: bool
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    a = _applicant("north")
    found = _match_code(a, CODE_A, MarketStub(settlement=()))
    assert a.post("connect", found).status_code == 200
    _retry_match(a, MarketStub())
    _retry_match(a, MarketStub(settlement=()))
    if confirmed_again:
        _retry_match(a, MarketStub())
    assert reconcile_production() == [found["proposal"]["id"]]
    meter = EpiasConnection.objects.get(plant=a.plant)
    if not confirmed_again:
        assert meter.settlement_plant_id == PLANT_A_ST.id
        assert not EpiasCollectionJob.objects.filter(
            connection=meter,
            connection_revision=meter.revision,
            source_kind=EpiasSourceKind.SETTLEMENT_INJECTION,
        ).exists()
        _confirm_settlement_directory(monkeypatch, meter, PLANT_A_ST)
    assert _collected_plant_id(meter, EpiasSourceKind.SETTLEMENT_INJECTION) == PLANT_A_ST.id
    again = _restore_again(a)
    _run_lookup(again.pk, MarketStub(settlement=()))
    assert a.state()["proposal"]["state"] == "accepted"
    assert reconcile_production() == [again.pk]


@pytest.mark.parametrize("field", ["accepted_registered_name", "epias_name"])
def test_reconfirming_a_replacement_keeps_the_last_directory_evidence(
    monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    a = _applicant("north")
    found = a.match()
    accepted = a.post("connect", found)
    assert accepted.status_code == 200
    _retry_match(a, MarketStub(settlement=()))
    original = found["proposal"]["id"]
    PlantCodeProposal.objects.filter(pk=original).update(**{field: "Another name"})

    activated = reconcile_production()
    assert activated == []
    replacement = a.state()
    assert replacement["proposal"]["id"] != original
    assert replacement["proposal"]["state"] == "found"
    confirmed = a.post("connect", replacement)
    assert confirmed.status_code == 200
    if field == "epias_name":
        renamed = MarketStub(
            realtime=(EpiasPlant(PLANT_A.id, CODE_A, "Another name", "ALPHA"),),
            settlement=(),
        )
        assert publish(DirectoryScope.REALTIME, renamed.client(), NOW).status == "succeeded"
    activated = reconcile_production()
    assert activated == [replacement["proposal"]["id"]]

    meter = EpiasConnection.objects.get(plant=a.plant)
    assert meter.settlement_plant_id == PLANT_A_ST.id
    assert not EpiasCollectionJob.objects.filter(
        connection=meter,
        connection_revision=meter.revision,
        source_kind=EpiasSourceKind.SETTLEMENT_INJECTION,
    ).exists()
    assert _collected_plant_id(meter, EpiasSourceKind.REALTIME_GENERATION) == PLANT_A.id
    _confirm_settlement_directory(monkeypatch, meter, PLANT_A_ST)
    assert _collected_plant_id(meter, EpiasSourceKind.SETTLEMENT_INJECTION) == PLANT_A_ST.id


@pytest.mark.parametrize("path", ["activate", "directory", "confirm"])
def test_a_carried_confirmation_must_still_match_its_source(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    a = _live_applicant(monkeypatch)
    restored = _restore_again(a)
    _run_lookup(restored.pk, MarketStub())
    assert a.state()["proposal"]["state"] == "accepted"
    assert restored.restored_from_id is not None
    PlantCodeProposal.objects.filter(pk=restored.restored_from_id).update(accepted_origin="system")
    if path == "directory":
        _apply_proposal(restored)
    elif path == "confirm":
        assert a.post("connect", a.state()).status_code == 409
    else:
        assert reconcile_production() == []
    restored.refresh_from_db()
    assert restored.accepted_at is None
    assert restored.retired_at is None
    assert a.state()["proposal"]["state"] == "found"
    assert not EpiasConnection.objects.get(plant=a.plant).enabled
    assert a.post("connect", a.state()).status_code == 200
    assert reconcile_production() == [restored.pk]


@pytest.mark.parametrize(
    "stage",
    [
        "live_bin",
        "pre_trashed_chain",
        "pre_restored_chain",
        "pre_restored_not_found",
        "pre_restored_ambiguous",
        "unaccepted_bin",
        "unaccepted_lookup",
        "cycle",
        "drifted_parent",
        "invalid_root_origin",
    ],
)
def test_laundering_foreign_restored_consent_through_bin_and_restore_never_activates(
    monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    from pyracast.regions.models import AuditAction, AuditEvent

    monkeypatch.setattr(timezone, "now", lambda: NOW)
    a = _applicant("north")
    b = _applicant("south")
    foreign = _match_code(b, CODE_A, MarketStub())
    assert b.post("connect", foreign).status_code == 200
    PlantCodeProposal.objects.filter(pk=foreign["proposal"]["id"]).update(
        retired_at=NOW, resolution="superseded"
    )
    first = _match_code(a, CODE_A, MarketStub())
    assert a.post("connect", first).status_code == 200
    if stage == "drifted_parent":
        PlantCodeProposal.objects.filter(pk=first["proposal"]["id"]).update(
            retired_at=NOW, resolution="superseded", offer_settlement_id=999
        )
        second = _match_code(a, CODE_A, MarketStub())
        assert a.post("connect", second).status_code == 200
        local_id = second["proposal"]["id"]
        parent_id = first["proposal"]["id"]
    else:
        local_id = first["proposal"]["id"]
        parent_id = local_id if stage == "cycle" else foreign["proposal"]["id"]
    if stage == "live_bin":
        PlantCodeProposal.objects.filter(pk=local_id).update(
            accepted_version="", accepted_receipt_digest=None, restored_from_id=parent_id
        )
    _bin_applicant(a)
    if stage == "live_bin":
        assert PlantCodeProposal.objects.get(pk=local_id).restored_from_id is None
    elif stage == "invalid_root_origin":
        PlantCodeProposal.objects.filter(pk=local_id).update(accepted_origin="system")
    elif stage not in (
        "pre_restored_chain",
        "pre_restored_not_found",
        "pre_restored_ambiguous",
        "unaccepted_bin",
        "unaccepted_lookup",
    ):
        PlantCodeProposal.objects.filter(pk=local_id).update(
            accepted_version="", accepted_receipt_digest=None, restored_from_id=parent_id
        )
        AuditEvent.objects.filter(
            region_id=a.plant.region_id, action=AuditAction.REGION_TRASHED
        ).update(
            details={
                "interrupted_proposal_id": local_id,
                "acceptance_source_id": local_id,
            }
        )
    _restore_applicant(a)
    restored = PlantCodeProposal.objects.open().get(plant=a.plant)
    if stage in ("pre_restored_chain", "pre_restored_not_found", "pre_restored_ambiguous"):
        PlantCodeProposal.objects.filter(pk=local_id).update(
            accepted_version="", accepted_receipt_digest=None, restored_from_id=parent_id
        )
        PlantCodeProposal.objects.filter(pk=restored.pk).update(restored_from_id=local_id)
        restored.refresh_from_db()
    elif stage == "unaccepted_lookup":
        PlantCodeProposal.objects.filter(pk=restored.pk).update(restored_from_id=parent_id)
        restored.refresh_from_db()
    elif stage == "unaccepted_bin":
        PlantCodeProposal.objects.filter(pk=restored.pk).update(restored_from_id=parent_id)
        _bin_applicant(a)
        restored.refresh_from_db()
        assert restored.restored_from_id is None
        _restore_applicant(a)
        restored = PlantCodeProposal.objects.open().get(plant=a.plant)
    if stage == "pre_restored_not_found":
        stub = MarketStub(realtime=())
        expected_state = "not_found"
    elif stage == "pre_restored_ambiguous":
        stub = MarketStub(realtime=(PLANT_A, EpiasPlant(171, CODE_A, "Duplicate Solar GES", "DUP")))
        expected_state = "needs_review"
    else:
        stub = MarketStub()
        expected_state = "found"
    _run_lookup(restored.pk, stub)
    restored.refresh_from_db()
    assert restored.accepted_at is None
    assert a.state()["proposal"]["state"] == expected_state
    assert reconcile_production() == []
    assert not EpiasConnection.objects.filter(plant=a.plant).exists()
    if stage in (
        "live_bin",
        "pre_trashed_chain",
        "pre_restored_chain",
        "pre_restored_not_found",
        "pre_restored_ambiguous",
        "unaccepted_bin",
        "unaccepted_lookup",
    ):
        _bin_applicant(b)
        assert purge_expired(NOW + timedelta(days=31)) == {"regions": 1, "plants": 1}
        assert not Plant.objects.filter(pk=b.plant.pk).exists()
        assert not PlantCodeProposal.objects.filter(pk=foreign["proposal"]["id"]).exists()
    if stage not in ("unaccepted_bin", "unaccepted_lookup", "invalid_root_origin"):
        local = PlantCodeProposal.objects.get(pk=local_id)
        assert local.accepted_at is None
        assert local.accepted_receipt_digest is None
        assert local.restored_from_id is None
    else:
        assert restored.restored_from_id is None


def test_replacing_a_connected_code_with_retained_settlement_evidence_activates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.models import EpiasMeterEvidence

    monkeypatch.setattr(timezone, "now", lambda: NOW)
    a = _live_applicant(monkeypatch)
    found = _match_code(a, CODE_B, MarketStub())
    assert a.post("connect", found).status_code == 200
    _retry_match(a, MarketStub(settlement=()))
    assert reconcile_production() == [found["proposal"]["id"]]
    meter = EpiasConnection.objects.get(plant=a.plant)
    assert (meter.revision, meter.eic, meter.settlement_plant_id) == (2, CODE_B, PLANT_B_ST.id)
    opening = EpiasMeterEvidence.objects.get(connection=meter, connection_revision__revision=2)
    assert (
        opening.entry_kind,
        opening.outcome,
        opening.settlement_plant_id,
        opening.local_replacement_reason,
    ) == ("opening", "absent", PLANT_B_ST.id, "eic_changed")


def test_interrupted_consent_requires_the_recorded_source_at_activation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.regions.models import AuditAction, AuditEvent

    a = _live_applicant(monkeypatch)
    found = _match_code(a, CODE_B, MarketStub())
    assert a.post("connect", found).status_code == 200
    restored = _restore_again(a)
    _run_lookup(restored.pk, MarketStub())
    assert a.state()["proposal"]["state"] == "accepted"
    AuditEvent.objects.filter(
        region_id=a.plant.region_id, action=AuditAction.REGION_TRASHED
    ).update(
        details={"interrupted_proposal_id": restored.restored_from_id, "acceptance_source_id": None}
    )
    assert reconcile_production() == []
    restored.refresh_from_db()
    assert restored.accepted_at is None
    assert restored.retired_at is None


def test_connect_accepted_proposal_preserves_consent_during_a_genuine_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.plant_codes import connect_accepted_proposal

    monkeypatch.setattr(timezone, "now", lambda: NOW)
    a = _applicant("north")
    found = _match_code(a, CODE_A, MarketStub())
    assert a.post("connect", found).status_code == 200
    proposal_id = found["proposal"]["id"]
    assert retry_eic_lookup(
        a.plant.pk,
        access=Platform(a.system.admin),
        proposal_id=proposal_id,
        expected_version=plant_code_state(a.plant).version,
    )
    assert connect_accepted_proposal(proposal_id) is False
    proposal = PlantCodeProposal.objects.get(pk=proposal_id)
    assert proposal.accepted_at == NOW
    assert proposal.outcome == "pending"
    assert proposal.realtime_edition_id is None


@pytest.mark.parametrize("change", ["revision", "resolution", "identity", "legacy_superseded"])
def test_first_lookup_after_restore_requires_the_original_confirmation_evidence(
    monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    a = _live_applicant(monkeypatch)
    if change != "revision":
        found = _match_code(a, CODE_B, MarketStub())
        assert a.post("connect", found).status_code == 200
    restored = _restore_again(a)
    assert restored.restored_from_id is not None
    source = PlantCodeProposal.objects.get(pk=restored.restored_from_id)
    if change == "revision":
        assert source.connected_revision is not None
        source.connected_revision += 1
    elif change == "resolution":
        source.resolution = "replaced"
    elif change == "legacy_superseded":
        source.accepted_eic = ""
        source.accepted_realtime_id = None
        source.accepted_settlement_id = None
        source.accepted_registered_name = ""
    else:
        source.accepted_registered_name = "Another name"
    source.save()

    _run_lookup(restored.pk, MarketStub())
    restored.refresh_from_db()
    assert restored.accepted_at is None
    assert a.state()["proposal"]["state"] == "found"
    assert reconcile_production() == []


@pytest.mark.parametrize("stage", ["before_lookup", "after_match", "after_acceptance"])
def test_bin_and_restore_preserves_unresolved_replacement_without_reviving_earlier_code(
    monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    a = _live_applicant(monkeypatch)
    if stage == "before_lookup":
        response = _post_code(
            a.client,
            a.system,
            a.plant,
            {"operation": "propose", "code": CODE_B, "expected_version": a.state()["version"]},
        )
        assert response.status_code == 200
    else:
        found = _match_code(a, CODE_B, MarketStub())
        if stage == "after_acceptance":
            assert a.post("connect", found).status_code == 200
    previous = PlantCodeProposal.objects.open().get(plant=a.plant)
    restored = _restore_again(a)
    assert restored.eic == CODE_B
    assert restored.pk != previous.pk
    meter = EpiasConnection.objects.get(plant=a.plant)
    assert (meter.eic, meter.enabled, meter.reconnect_required) == (CODE_A, False, True)
    assert a.state()["connection"] == {"state": "none"}
    assert reconcile_production() == []
    _run_lookup(restored.pk, MarketStub())
    assert _decision(a.plant)[:3] == (
        previous.accepted_by_id,
        previous.accepted_origin,
        previous.accepted_at,
    )
    if stage == "after_acceptance":
        assert reconcile_production() == [restored.pk]
        meter.refresh_from_db()
        assert (meter.eic, meter.enabled, meter.reconnect_required) == (CODE_B, True, False)
    else:
        assert a.state()["proposal"]["state"] == "found"
        assert reconcile_production() == []


@pytest.mark.parametrize("cause", ["operator", "code_removed"])
def test_bin_and_restore_preserves_replacement_over_operator_hold_and_removed_code(
    monkeypatch: pytest.MonkeyPatch, cause: str
) -> None:
    a = _live_applicant(monkeypatch)
    if cause == "operator":
        detach(monkeypatch, a.plant, a.system.admin, NOW)
    else:
        assert a.post("remove", a.state()).status_code == 200
    _match_code(a, CODE_B, MarketStub())
    restored = _restore_again(a)
    assert (restored.eic, restored.restored_from_id) == (CODE_B, None)
    meter = EpiasConnection.objects.get(plant=a.plant)
    assert (meter.enabled, meter.disconnect_cause, meter.reconnect_required) == (
        False,
        cause,
        cause == "operator",
    )
    _run_lookup(restored.pk, MarketStub())
    assert a.state()["proposal"]["state"] == "found"
    assert reconcile_production() == []


def test_bin_and_restore_preserves_admitted_mistyped_replacement_without_new_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.plant_codes import propose_code, require_acceptable_new_code

    a = _live_applicant(monkeypatch)
    propose_code(
        Platform(a.system.admin),
        a.system.tenant.pk,
        a.plant.region_id,
        a.plant.pk,
        MISTYPED_CODE,
        plant_code_state(a.plant).version,
        confirmed_as_registered=True,
    )
    _bin_applicant(a)
    assert require_acceptable_new_code(
        MISTYPED_CODE, own_connection_code=CODE_A, admitted_code=MISTYPED_CODE
    ) == (MISTYPED_CODE, False)
    _restore_applicant(a)
    restored = PlantCodeProposal.objects.open().get(plant=a.plant)
    assert (restored.eic, restored.restored_from_id) == (MISTYPED_CODE, None)
    event = PlantEvent.objects.filter(plant=a.plant, action="plant_code_proposed").latest("pk")
    assert event.details["proposal_id"] == restored.pk
    assert event.details["eic_confirmed_as_registered"] is False


def _terminal_lookup_failure() -> None:
    from pyracast.epias import EpiasError

    raise EpiasError("epias_response_changed", retryable=False)


@pytest.mark.parametrize(
    "result",
    [
        "not_found",
        "changed_realtime_id",
        "changed_name",
        "changed_settlement",
        "ambiguous_realtime",
        "ambiguous_settlement",
        "terminal_failure",
    ],
)
def test_adverse_first_restore_result_ends_carry_across_subsequent_bin_and_restore(
    monkeypatch: pytest.MonkeyPatch, result: str
) -> None:
    a = _live_applicant(monkeypatch)
    changed = EpiasPlant(73, CODE_A, PLANT_A.name, "A")
    settlement = EpiasPlant(913, CODE_A, PLANT_A.name, "A")
    first = _restore_again(a)
    directory = {
        "not_found": MarketStub(realtime=()),
        "changed_realtime_id": MarketStub(realtime=(changed,)),
        "changed_name": MarketStub(realtime=(EpiasPlant(71, CODE_A, "Changed", "C"),)),
        "changed_settlement": MarketStub(settlement=(settlement,)),
        "ambiguous_realtime": MarketStub(realtime=(PLANT_A, changed)),
        "ambiguous_settlement": MarketStub(settlement=(PLANT_A_ST, settlement)),
        "terminal_failure": MarketStub(on_realtime=_terminal_lookup_failure),
    }[result]
    _run_lookup(first.pk, directory)
    first.refresh_from_db()
    if result == "terminal_failure":
        assert DirectoryRefresh.objects.filter(
            scope=DirectoryScope.REALTIME, status="failed"
        ).exists()
        assert first.outcome == "pending"
        assert first.looked_up_at is None
        assert first.accepted_at is None
        second = _restore_again(a)
        later = NOW + timedelta(hours=1)
        monkeypatch.setattr(timezone, "now", lambda: later)
        _run_lookup(second.pk, MarketStub(), now=later)
        assert a.state()["proposal"]["state"] == "accepted"
        assert reconcile_production() == [second.pk]
        return
    assert first.looked_up_at is not None
    assert first.accepted_at is None
    second = _restore_again(a)
    _run_lookup(second.pk, MarketStub())
    assert a.state()["proposal"]["state"] == "found"
    assert _decision(a.plant)[2] is None
    assert reconcile_production() == []
    assert a.post("connect", a.state()).status_code == 200
    assert _decision(a.plant)[0] == a.system.member.pk
    assert reconcile_production() == [second.pk]


@pytest.mark.parametrize(
    "stage", ["before_lookup", "matched", "retry", "missing_settlement", "conflict"]
)
def test_uninterrupted_double_bin_preserves_valid_carry_and_known_settlement(
    monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    a = _live_applicant(monkeypatch)
    found = _match_code(a, CODE_B, MarketStub())
    assert a.post("connect", found).status_code == 200
    decision = _decision(a.plant)[:3]
    first = _restore_again(a)
    assert first.eic == CODE_B
    if stage != "before_lookup":
        directory = MarketStub() if stage in ("matched", "retry") else MarketStub(settlement=())
        _run_lookup(first.pk, directory)
        assert _decision(a.plant)[:3] == decision
    if stage == "retry":
        assert retry_eic_lookup(
            a.plant.pk,
            access=Platform(a.system.admin),
            proposal_id=first.pk,
            expected_version=plant_code_state(a.plant).version,
        )
    second = _restore_again(a)
    assert second.eic == CODE_B
    publish(DirectoryScope.REALTIME, MarketStub(realtime=()).client(), NOW)
    _apply_proposal(first)
    current = PlantCodeProposal.objects.open().get(plant=a.plant)
    assert current.pk == second.pk
    final = (
        MarketStub(settlement=(EpiasPlant(999, CODE_B, PLANT_B.name, "B"),))
        if stage == "conflict"
        else MarketStub()
    )
    _run_lookup(second.pk, final)
    if stage == "conflict":
        assert _decision(a.plant)[2] is None
        assert reconcile_production() == []
    else:
        assert _decision(a.plant)[:3] == decision
        assert reconcile_production() == [second.pk]


def test_existing_connection_states_preserve_intent_and_restrictions_across_restore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.regions.models import AuditAction, AuditEvent

    a = _live_applicant(monkeypatch)
    assert a.state()["connection"]["state"] == "connected"
    _bin_applicant(a)
    events = AuditEvent.objects.filter(region=a.plant.region, action=AuditAction.REGION_TRASHED)
    events.update(details={})
    _restore_applicant(a)
    first = PlantCodeProposal.objects.open().get(plant=a.plant)
    assert first.restored_from_id is not None
    _run_lookup(first.pk, MarketStub(realtime=()))
    _bin_applicant(a)
    events.update(details={})
    _restore_applicant(a)
    again = PlantCodeProposal.objects.open().get(plant=a.plant)
    assert again.restored_from_id is None
    _run_lookup(again.pk, MarketStub())
    assert a.state()["proposal"]["state"] == "found"
    _bin_applicant(a)
    events.update(details={})
    EpiasConnection.objects.filter(plant=a.plant).update(reconnect_required=False)
    _restore_applicant(a)
    has_open_proposal = PlantCodeProposal.objects.open().filter(plant=a.plant).exists()
    assert not has_open_proposal
    assert a.match()["proposal"]["state"] == "found"


@pytest.mark.parametrize(
    "interruption", ["withdrawal", "operator_check", "pending", "matched", "retry"]
)
def test_a_reserved_code_keeps_an_uninterrupted_decision_and_cancels_obsolete_work(
    monkeypatch: pytest.MonkeyPatch, interruption: str
) -> None:
    from pyracast.metering.operations import reconnect_epias
    from pyracast.regions.models import AuditAction, AuditEvent

    a = _live_applicant(monkeypatch)
    original = PlantCodeProposal.objects.get(plant=a.plant, resolution="connected")
    if interruption == "withdrawal":
        found = _match_code(a, CODE_B, MarketStub())
        assert a.post("withdraw", found).status_code == 200
    elif interruption == "operator_check":
        assert reconnect_epias(
            a.plant.pk,
            access=Platform(a.system.admin),
            expected_version=plant_code_state(a.plant).version,
        )
        assert EicVerification.objects.filter(lookup__plant=a.plant).exists()
    else:
        first = _restore_again(a)
        if interruption != "pending":
            _run_lookup(first.pk, MarketStub())
        if interruption == "retry":
            assert retry_eic_lookup(
                a.plant.pk,
                access=Platform(a.system.admin),
                proposal_id=first.pk,
                expected_version=plant_code_state(a.plant).version,
            )
    current = _restore_again(a)
    if interruption in ("withdrawal", "operator_check"):
        event = AuditEvent.objects.filter(
            region_id=a.plant.region_id, action=AuditAction.REGION_TRASHED
        ).latest("pk")
        assert event.details == {
            "interrupted_proposal_id": None,
            "acceptance_source_id": original.pk,
        }
    _run_lookup(current.pk, MarketStub())
    assert _decision(a.plant)[:3] == (
        original.accepted_by_id,
        original.accepted_origin,
        original.accepted_at,
    )
    assert reconcile_production() == [current.pk]


@pytest.mark.parametrize("released", [False, True])
def test_restoring_an_operator_stop_never_uses_a_reconnect_check_as_consent(
    monkeypatch: pytest.MonkeyPatch,
    released: bool,
) -> None:
    from pyracast.metering.operations import reconnect_epias

    a = _live_applicant(monkeypatch)
    detach(monkeypatch, a.plant, a.system.admin, NOW)
    if released:
        EpiasConnection.objects.filter(plant=a.plant).update(reconnect_required=False)
    else:
        assert reconnect_epias(
            a.plant.pk,
            access=Platform(a.system.admin),
            expected_version=plant_code_state(a.plant).version,
        )
    _bin_applicant(a)
    _restore_applicant(a)
    has_open_proposal = PlantCodeProposal.objects.open().filter(plant=a.plant).exists()
    assert not has_open_proposal
    assert not EicVerification.objects.filter(lookup__plant=a.plant).exists()
    assert a.post("propose", a.state()).status_code == 400
    assert not EpiasConnection.objects.get(plant=a.plant).enabled


@pytest.mark.parametrize("change", ["other_plant", "other_code", "stale_match", "already_open"])
def test_restoration_requires_local_proposal_and_confirmation_evidence(
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    from pyracast.regions.models import AuditAction, AuditEvent

    a = _live_applicant(monkeypatch)
    if change == "already_open":
        active = _stored_confirmation(a.system, a.plant, CODE_B)
        PlantCodeProposal.objects.filter(pk=active.pk).update(retired_at=NOW, resolution="replaced")
    found = _match_code(a, CODE_B, MarketStub())
    assert a.post("connect", found).status_code == 200
    if change == "stale_match":
        PlantCodeProposal.objects.open().filter(plant=a.plant).update(epias_name="Another name")
    _bin_applicant(a)
    event = AuditEvent.objects.get(region_id=a.plant.region_id, action=AuditAction.REGION_TRASHED)
    if change == "other_plant":
        b = _applicant("south")
        other = _stored_confirmation(b.system, b.plant, CODE_B)
        _bin_applicant(b)
        event.details["interrupted_proposal_id"] = other.pk
    elif change == "other_code":
        event.details["acceptance_source_id"] = PlantCodeProposal.objects.get(
            plant=a.plant, resolution="connected"
        ).pk
    elif change == "already_open":
        PlantCodeProposal.objects.filter(pk=active.pk).update(retired_at=None, resolution="")
    event.save(update_fields=["details"])
    _restore_applicant(a)
    proposals = PlantCodeProposal.objects.open().filter(plant=a.plant)
    if change == "other_plant":
        assert not proposals.exists()
    elif change == "already_open":
        assert proposals.get().pk == active.pk
    else:
        restored = proposals.get()
        assert (restored.eic, restored.restored_from_id) == (CODE_B, None)


def test_an_old_lookup_cannot_overwrite_a_correction_after_two_restorations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    a = _live_applicant(monkeypatch)
    response = _post_code(
        a.client,
        a.system,
        a.plant,
        {"operation": "propose", "code": CODE_B, "expected_version": a.state()["version"]},
    )
    assert response.status_code == 200
    old = PlantCodeProposal.objects.open().get(plant=a.plant)

    def restore_twice() -> None:
        assert (
            DirectoryRefresh.objects.get(
                scope=DirectoryScope.REALTIME, status="running"
            ).lease_token
            is not None
        )
        first = _restore_again(a)
        second = _restore_again(a)
        assert (first.eic, second.eic) == (CODE_B, CODE_B)
        assert first.pk != second.pk

    publish(DirectoryScope.REALTIME, MarketStub(on_realtime=restore_twice).client(), NOW)
    publish(DirectoryScope.SETTLEMENT, MarketStub().client(), NOW)
    _apply_proposal(old)
    old.refresh_from_db()
    assert (old.looked_up_at, old.resolution) == (None, "superseded")
    current = PlantCodeProposal.objects.open().get(plant=a.plant)
    assert (current.eic, current.looked_up_at, current.restored_from_id) == (CODE_B, None, None)
    _run_lookup(current.pk, MarketStub())
    assert a.state()["proposal"]["state"] == "found"
    assert reconcile_production() == []


def test_an_uninterrupted_replacement_can_return_without_a_known_settlement_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    a = _live_applicant(monkeypatch)
    found = _match_code(a, CODE_B, MarketStub(settlement=()))
    assert a.post("connect", found).status_code == 200
    decision = _decision(a.plant)[:3]
    first = _restore_again(a)
    _run_lookup(first.pk, MarketStub(settlement=()))
    second = _restore_again(a)
    assert second.restored_from_id == first.pk
    _run_lookup(second.pk, MarketStub())
    assert _decision(a.plant)[:3] == decision
    assert reconcile_production() == [second.pk]


@pytest.mark.parametrize("change", ["revision", "name", "operator_hold"])
@pytest.mark.parametrize("stage", ["activate", "bin"])
def test_confirmed_replacement_survives_live_connection_changes(
    monkeypatch: pytest.MonkeyPatch,
    change: str,
    stage: str,
) -> None:
    a = _live_applicant(monkeypatch)
    found = _match_code(a, CODE_B, MarketStub())
    assert a.post("connect", found).status_code == 200
    meter = EpiasConnection.objects.get(plant=a.plant)
    later = NOW + timedelta(seconds=1)
    monkeypatch.setattr(timezone, "now", lambda: later)
    if change == "revision":
        EpiasConnection.objects.filter(pk=meter.pk).update(revision=2, settlement_plant_id=912)
        meter.refresh_from_db()
        seed_revision(
            connection=meter,
            revision=2,
            meter_period_start=2,
            code_run_start=1,
            provider_plant_id=meter.provider_plant_id,
            eic=meter.eic,
            connected_at=later,
        )
    elif change == "name":
        EpiasConnection.objects.filter(pk=meter.pk).update(name="Alpha Solar Renamed")
    else:
        EpiasConnection.objects.filter(pk=meter.pk).update(
            enabled=False, reconnect_required=True, disconnect_cause="operator"
        )
    if stage == "activate":
        assert reconcile_production() == [found["proposal"]["id"]]
    else:
        restored = _restore_again(a)
        assert restored.restored_from_id == found["proposal"]["id"]
        _run_lookup(restored.pk, MarketStub())
        assert a.state()["proposal"]["state"] == "accepted"
        assert reconcile_production() == [restored.pk]
    meter.refresh_from_db()
    assert (meter.enabled, meter.eic) == (True, CODE_B)


@pytest.mark.parametrize(
    "invalid",
    [
        "id",
        "code",
        "registered_name",
        "origin_live",
        "id_live",
        "code_live",
        "registered_name_live",
    ],
)
@pytest.mark.parametrize("stage", ["activate", "bin"])
def test_receipt_with_different_displayed_proposal_or_origin_is_cleared(
    monkeypatch: pytest.MonkeyPatch,
    invalid: str,
    stage: str,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    live = invalid.endswith("_live")
    a = _live_applicant(monkeypatch) if live else _applicant("north")
    found = _match_code(a, CODE_B if live else CODE_A, MarketStub())
    assert a.post("connect", found).status_code == 200
    if invalid == "origin_live":
        PlantCodeProposal.objects.filter(pk=found["proposal"]["id"]).update(
            accepted_origin="system"
        )
    else:
        field = invalid.removesuffix("_live")
        altered = {
            "connection": found["connection"],
            "proposal": {
                **found["proposal"],
                field: {
                    "id": found["proposal"]["id"] + 1,
                    "code": CODE_A if live else CODE_B,
                    "registered_name": "Different Solar GES",
                }[field],
            },
        }
        PlantCodeProposal.objects.filter(pk=found["proposal"]["id"]).update(
            accepted_version=_visible_version(altered)
        )
    if stage == "activate":
        assert reconcile_production() == []
        proposal = PlantCodeProposal.objects.open().get(plant=a.plant)
        assert proposal.pk == found["proposal"]["id"]
        assert proposal.accepted_at is None
        assert proposal.accepted_receipt_digest is None
        assert a.state()["proposal"]["state"] == "found"
        if live:
            assert EpiasConnection.objects.get(plant=a.plant).eic == CODE_A
        else:
            assert not EpiasConnection.objects.filter(plant=a.plant).exists()
    else:
        restored = _restore_again(a)
        assert restored.restored_from_id is None
        _run_lookup(restored.pk, MarketStub())
        restored.refresh_from_db()
        assert restored.accepted_at is None
        assert a.state()["proposal"]["state"] == "found"
        assert reconcile_production() == []


@pytest.mark.parametrize("stage", ["activate", "bin"])
def test_rejecting_foreign_consent_allows_the_source_plant_to_be_purged(
    monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    a, b = _applicant("north"), _applicant("south")
    foreign = _stored_confirmation(b.system, b.plant)
    _bin_applicant(b)
    local = _stored_confirmation(a.system, a.plant)
    PlantCodeProposal.objects.filter(pk=local.pk).update(
        accepted_version="", accepted_receipt_digest=None, restored_from=foreign
    )
    if stage == "activate":
        assert reconcile_production() == []
    else:
        _bin_applicant(a)
        _restore_applicant(a)
    assert purge_expired(NOW + timedelta(days=31)) == {"regions": 1, "plants": 1}
    assert not PlantCodeProposal.objects.filter(pk=foreign.pk).exists()
    local.refresh_from_db()
    assert local.accepted_at is None
    assert local.accepted_receipt_digest is None
    assert local.restored_from_id is None
    assert not EpiasConnection.objects.filter(plant=a.plant).exists()


@pytest.mark.parametrize("root_kind", ["superseded", "connected"])
@pytest.mark.parametrize("stage", ["restore", "carry", "revalidate"])
def test_restoration_rejects_post_binning_altered_root_receipt(
    monkeypatch: pytest.MonkeyPatch,
    root_kind: str,
    stage: str,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    b = _applicant("south")
    other = _match_code(b, CODE_B if root_kind == "superseded" else CODE_A, MarketStub())
    assert b.post("connect", other).status_code == 200
    other_version = PlantCodeProposal.objects.get(pk=other["proposal"]["id"]).accepted_version
    PlantCodeProposal.objects.filter(pk=other["proposal"]["id"]).update(
        retired_at=NOW, resolution="superseded"
    )

    if root_kind == "superseded":
        a = _live_applicant(monkeypatch)
        found = _match_code(a, CODE_B, MarketStub())
        assert a.post("connect", found).status_code == 200
        root_id = found["proposal"]["id"]
    else:
        a = _applicant("north")
        found = a.match()
        assert a.post("connect", found).status_code == 200
        root_id = found["proposal"]["id"]
        assert reconcile_production() == [root_id]

    _bin_applicant(a)
    if stage == "restore":
        PlantCodeProposal.objects.filter(pk=root_id).update(accepted_version=other_version)
    _restore_applicant(a)
    restored = PlantCodeProposal.objects.open().get(plant=a.plant)
    if stage == "carry":
        assert restored.restored_from_id == root_id
        PlantCodeProposal.objects.filter(pk=root_id).update(accepted_version=other_version)
    _run_lookup(restored.pk, MarketStub())
    if stage == "revalidate":
        restored.refresh_from_db()
        assert restored.accepted_at is not None
        assert restored.accepted_version == ""
        PlantCodeProposal.objects.filter(pk=root_id).update(accepted_version=other_version)
    assert reconcile_production() == []
    restored.refresh_from_db()
    assert restored.accepted_at is None
    assert restored.accepted_receipt_digest is None
    assert a.state()["proposal"]["state"] == "found"
    meter = EpiasConnection.objects.get(plant=a.plant)
    assert not meter.enabled
    assert meter.eic == CODE_A
