import json
from datetime import date, timedelta
from typing import Any

import psycopg
import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.db import connection
from django.db.models import JSONField, Value
from django.test import Client
from django.utils import timezone
from django.utils.translation import override

from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.metering.code_state import (
    AcceptedProposal,
    CheckingProposal,
    FoundProposal,
    NeedsReviewProposal,
    NotFoundProposal,
    acceptance_matches,
    receipt_digest,
    reviewed_market_code,
    workspace_code_state,
)
from pyracast.metering.directory_models import DirectoryHead, DirectoryScope
from pyracast.metering.directory_reconcile import (
    reconcile_market_directory,
    reconcile_pending_proposals,
)
from pyracast.metering.models import EpiasConnection
from pyracast.metering.plant_code_models import (
    LookupOutcome,
    PlantCodeProposal,
    ProposalOrigin,
    ProposalResolution,
)
from pyracast.metering.plant_codes import propose_code
from pyracast.method_forecasts.readiness import (
    ProductionDataRemedy,
    plant_forecast_reasons,
)
from pyracast.orchestration.dispatcher import MarketTurns, _publish_between_cycles
from pyracast.orchestration.onboarding import reconcile_production
from pyracast.plants.models import Plant
from pyracast.plants.regime import plant_regime, record_regime_evidence
from pyracast.platform_admin import plant_list
from pyracast.platform_admin.production_review import production_review
from pyracast.regions.models import Region
from pyracast.trash import restore_region, trash_region
from tests.support.approvals import approve_region
from tests.support.domain import NOW, System, make_system
from tests.support.market_directory import hold_directory

HAMAL_EIC = "40W0000000123055"
MARDIN_EIC = "40W0000000137661"
VIRANSEHIR_EIC = "40W0000050050039"
OZE_STORAGE_EIC = "40W000005013262Q"
INTEPE_WIND_EIC = "40W000000000502J"


def _client(user: User) -> Client:
    client = Client()
    client.force_login(user)
    return client


def _site_payload(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "name": "Hamal GES",
        "latitude": 39.0938,
        "longitude": 37.3327,
        "mount_card": "ground_fixed",
        "direction": "south",
        "licence_choice": "licensed",
        "seller": "aggregator",
        "eic": HAMAL_EIC,
        "eic_registered_name": "HAMAL GES",
        "scheme": "yekdem",
        "scheme_ends_on": "2028-12-31",
        "dc_capacity_mw": 10.9,
        "permitted_power_mw": 9.0,
        "production_start": "2018-08-01",
        "site_equipment": "none",
    }
    return base | overrides


def _post_site(system: System, payload: dict[str, Any], user: User | None = None) -> Any:
    return _client(user or system.member).post(
        f"/api/tenants/{system.tenant.pk}/sites/",
        data=json.dumps(payload),
        content_type="application/json",
    )


@pytest.mark.django_db(transaction=True)
def test_agreement_completes_on_found_with_space_normalization_and_settings_receipt() -> None:
    now = timezone.now()
    hold_directory([("HAMAL GES", "HAMAL", HAMAL_EIC)], DirectoryScope.REALTIME)
    hold_directory([("HAMAL GES", "HAMAL", HAMAL_EIC)], DirectoryScope.SETTLEMENT)
    system = make_system()

    response = _post_site(system, _site_payload(eic_registered_name="  HAMAL   GES  "))
    assert response.status_code == 201, response.content
    plant = Plant.objects.select_related("region").get(pk=response.json()["plant"]["id"])

    # Right after press, before the background check runs: stored as agreement, not accepted yet.
    proposal = PlantCodeProposal.objects.open().get(plant=plant)
    assert proposal.outcome == LookupOutcome.PENDING
    assert proposal.accepted_at is None
    assert proposal.agreed_by_id == system.member.pk
    assert proposal.agreed_at == proposal.proposed_at
    assert proposal.agreed_origin == ProposalOrigin.WORKSPACE
    assert proposal.agreed_registered_name == "HAMAL   GES"

    checking_state = workspace_code_state(plant)
    assert isinstance(checking_state.proposal, CheckingProposal)
    assert checking_state.proposal.agreed_registered_name == "HAMAL   GES"

    # Both plant page readiness and admin approval page say nothing more is asked of the person.
    readiness = plant_forecast_reasons(plant, now=now)
    assert any(
        reason.remedy == ProductionDataRemedy.MARKET_CODE_CHECKING_AGREED for reason in readiness
    )
    admin_review = production_review(plant, now)
    assert "HAMAL   GES" in admin_review.state
    assert "nothing more is asked" in admin_review.state

    # Between-cycle check completes acceptance with press time, person and Settings receipt.
    later = now + timedelta(minutes=2)
    reconcile_pending_proposals(later)

    proposal.refresh_from_db()
    assert proposal.outcome == LookupOutcome.MATCHED
    assert proposal.epias_name == "HAMAL GES"
    assert proposal.accepted_by_id == system.member.pk
    assert proposal.accepted_at == proposal.agreed_at
    assert proposal.accepted_at != later
    assert proposal.accepted_origin == ProposalOrigin.WORKSPACE
    assert len(proposal.accepted_version) == 64
    assert proposal.accepted_receipt_digest is not None
    assert acceptance_matches(plant, None, proposal) is True

    found_equivalent = FoundProposal(
        id=proposal.pk,
        code=proposal.eic,
        registered_name=proposal.epias_name,
        realtime_id=proposal.provider_plant_id or 0,
        settlement_id=proposal.settlement_plant_id,
    )
    assert proposal.accepted_receipt_digest == receipt_digest(
        proposal.accepted_version, found_equivalent
    )

    state = workspace_code_state(plant)
    assert isinstance(state.proposal, AcceptedProposal)
    assert state.proposal.code == HAMAL_EIC
    assert state.proposal.registered_name == "HAMAL GES"
    assert state.proposal.awaits_approval is True

    loaded_regime = plant_regime(plant)
    assert loaded_regime is not None
    _, rows = loaded_regime
    assert len(rows) == 1
    assert rows[0].scheme == "yekdem"
    assert rows[0].scheme_ends_on == date(2028, 12, 31)
    assert rows[0].field_sources["scheme"] == "declared"
    assert rows[0].field_sources["scheme_ends_on"] == "declared"


@pytest.mark.django_db(transaction=True)
def test_a_known_solar_site_excludes_early_hours_after_meter_approval(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.method_forecasts.operator import reconcile_method_facts
    from pyracast.plants.capacity import capacity_rows
    from tests.support.api import verified_admin
    from tests.support.meter_periods import job_for, snapshot_of
    from tests.support.method_issues import capacity_of
    from tests.support.morning_history import (
        DAY,
        HOUR,
        REFERENCE,
        TODAY,
        TOMORROW,
        run_morning_schedule,
        seed_weather_history,
        solar_transport,
    )
    from tests.support.provisional_measurements import hourly_readings

    now = REFERENCE - 3 * HOUR
    monkeypatch.setattr(timezone, "now", lambda: now)
    solar_transport(monkeypatch, settings)
    for scope in (DirectoryScope.REALTIME, DirectoryScope.SETTLEMENT):
        hold_directory([("HAMAL GES", "HAMAL", HAMAL_EIC)], scope)
    system = make_system()
    response = _post_site(system, _site_payload())
    assert response.status_code == 201
    plant = Plant.objects.select_related("region").get(pk=response.json()["plant"]["id"])
    now += timedelta(minutes=2)
    reconcile_pending_proposals(now)
    assert approve_region(
        system.admin, plant.region_id, now, verified_market_code=reviewed_market_code(plant)
    )
    assert reconcile_production()
    plant.refresh_from_db()
    source = EpiasConnection.objects.get(plant=plant, enabled=True)
    configuration = plant.current_configuration
    assert configuration is not None
    (row,) = capacity_rows(capacity_of(plant))
    assert row.storage.present is False
    assert row.other_generation.present is False
    seed_weather_history(
        plant.region.latitude, plant.region.longitude, TODAY - 30 * DAY, TODAY - DAY, fetched_at=now
    )
    assert reconcile_method_facts(now)
    december = TODAY.replace(day=1)
    settled: list[str | None] = [*["0"] * 9, "1", "3", "5", "7", "5", "3", "1", *["0"] * 8]
    early = [*settled[1:], "0"]
    for age in range(1, 21):
        day = TODAY - age * DAY
        job = job_for(source, configuration, "realtime_generation", day, now)
        snapshot_of(job, day, now, readings=hourly_readings(early, day))
        if day < december:
            job = job_for(source, configuration, "settlement_injection", day, now)
            snapshot_of(job, day, now, readings=hourly_readings(settled, day))
    run_morning_schedule(plant, monkeypatch)
    issue = plant.methodissue_set.get(target_date=TOMORROW)
    assert issue.status == "issued"
    pin = issue.inputs["provisional_clock"]
    assert pin["connection"] == source.pk
    assert pin["since"] == december.isoformat()
    assert len(pin["applied"]) == 9
    client, _ = verified_admin()
    url = "/admin/plants/?issue=provisional_clock"
    assert b"?issue=provisional_clock" in client.get("/admin/plants/").content
    (listed,) = client.get(url).context["plants"]
    assert listed.id == plant.region_id
    assert listed.issue_reasons == ("Provisional readings excluded since 1 Dec 2026.",)

    treatments = ("as_read", "settled_terms", "clock_only", "left_out")
    pin = {key: value for key, value in pin.items() if key != "since"} | {
        "days": {f"2026-12-0{n}": treatment for n, treatment in enumerate(treatments, 1)}
    }
    stored = Value({"clock": pin}, output_field=JSONField())
    monkeypatch.setattr(plant_list, "current_clock_pin", lambda *_: stored)
    (listed,) = client.get(url).context["plants"]
    assert listed.issue_reasons == ("Provisional readings of 2 days read in settled terms.",)
    with override("tr"):
        assert plant_list._clock_reasons(timezone.now())[plant.region_id] == (
            "2 günün geçici üretimi kesinleşen üretime göre düzeltilerek kullanılıyor.",  # noqa: RUF001 -- Turkish copy.
        )


@pytest.mark.django_db(transaction=True)
def test_other_name_leaves_proposal_as_found_for_settings() -> None:
    now = timezone.now()
    hold_directory([("HAMAL RENAMED GES", "HAMAL", HAMAL_EIC)], DirectoryScope.REALTIME)
    hold_directory([("HAMAL RENAMED GES", "HAMAL", HAMAL_EIC)], DirectoryScope.SETTLEMENT)
    system = make_system()

    response = _post_site(system, _site_payload())
    assert response.status_code == 201, response.content
    plant = Plant.objects.get(pk=response.json()["plant"]["id"])

    reconcile_market_directory(now + timedelta(seconds=5))

    proposal = PlantCodeProposal.objects.open().get(plant=plant)
    assert proposal.outcome == LookupOutcome.MATCHED
    assert proposal.accepted_at is None
    assert proposal.accepted_receipt_digest is None
    state = workspace_code_state(plant)
    assert isinstance(state.proposal, FoundProposal)
    assert state.proposal.registered_name == "HAMAL RENAMED GES"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("realtime_rows", "settlement_rows", "expected_state"),
    [
        (
            [("HAMAL GES", "HAMAL", HAMAL_EIC), ("HAMAL GES", "HAMAL 2", HAMAL_EIC)],
            [("HAMAL GES", "HAMAL", HAMAL_EIC)],
            NeedsReviewProposal,
        ),
        (
            [("HAMAL GES", "HAMAL", HAMAL_EIC)],
            [("HAMAL GES", "HAMAL", HAMAL_EIC), ("HAMAL GES", "HAMAL 2", HAMAL_EIC)],
            NeedsReviewProposal,
        ),
        (
            [("OTHER GES", "OTH", MARDIN_EIC)],
            [("OTHER GES", "OTH", MARDIN_EIC)],
            NotFoundProposal,
        ),
    ],
)
def test_two_entries_or_not_found_never_completes_agreement(
    realtime_rows: list[tuple[str, str, str]],
    settlement_rows: list[tuple[str, str, str]],
    expected_state: type[NeedsReviewProposal | NotFoundProposal],
) -> None:
    system = make_system()
    response = _post_site(system, _site_payload())
    assert response.status_code == 201, response.content
    plant = Plant.objects.get(pk=response.json()["plant"]["id"])

    # Directories acquired after the proposal prove absence for the not_found case too.
    hold_directory(realtime_rows, DirectoryScope.REALTIME)
    hold_directory(settlement_rows, DirectoryScope.SETTLEMENT)
    reconcile_market_directory(timezone.now() + timedelta(seconds=1))

    proposal = PlantCodeProposal.objects.open().get(plant=plant)
    assert proposal.accepted_at is None
    assert proposal.accepted_receipt_digest is None
    assert isinstance(workspace_code_state(plant).proposal, expected_state)


@pytest.mark.django_db(transaction=True)
def test_code_changed_before_check_never_inherits_agreement() -> None:
    now = timezone.now()
    hold_directory(
        [("HAMAL GES", "HAMAL", HAMAL_EIC), ("RA GÜNEŞ MARDİN GES", "MARDIN", MARDIN_EIC)],
        DirectoryScope.REALTIME,
    )
    hold_directory(
        [("HAMAL GES", "HAMAL", HAMAL_EIC), ("RA GÜNEŞ MARDİN GES", "MARDIN", MARDIN_EIC)],
        DirectoryScope.SETTLEMENT,
    )
    system = make_system()

    response = _post_site(system, _site_payload())
    assert response.status_code == 201, response.content
    plant = Plant.objects.select_related("region").get(pk=response.json()["plant"]["id"])
    first = PlantCodeProposal.objects.open().get(plant=plant)
    assert first.agreed_registered_name == "HAMAL GES"

    # Admin changes code in Settings before the background check runs.
    current = workspace_code_state(plant)
    propose_code(
        Member(system.member),
        system.tenant.pk,
        plant.region_id,
        plant.pk,
        MARDIN_EIC,
        current.version,
    )
    first.refresh_from_db()
    assert first.resolution == ProposalResolution.REPLACED

    second = PlantCodeProposal.objects.open().get(plant=plant)
    assert second.eic == MARDIN_EIC
    assert second.agreed_by_id is None
    assert second.agreed_at is None
    assert second.agreed_registered_name == ""

    reconcile_market_directory(now + timedelta(seconds=5))
    second.refresh_from_db()
    assert second.outcome == LookupOutcome.MATCHED
    assert second.accepted_at is None
    assert isinstance(workspace_code_state(plant).proposal, FoundProposal)


@pytest.mark.django_db(transaction=True)
def test_check_before_and_after_approval_both_connect_cleanly() -> None:
    now = timezone.now()
    hold_directory(
        [("HAMAL GES", "HAMAL", HAMAL_EIC), ("RA GÜNEŞ MARDİN GES", "MARDIN", MARDIN_EIC)],
        DirectoryScope.REALTIME,
    )
    hold_directory(
        [("HAMAL GES", "HAMAL", HAMAL_EIC), ("RA GÜNEŞ MARDİN GES", "MARDIN", MARDIN_EIC)],
        DirectoryScope.SETTLEMENT,
    )
    system = make_system()
    operator = User.objects.create_superuser(username="op_order_check")

    # Order 1: check runs BEFORE approval.
    r1 = _post_site(system, _site_payload())
    assert r1.status_code == 201, r1.content
    plant1 = Plant.objects.select_related("region").get(pk=r1.json()["plant"]["id"])
    reconcile_pending_proposals(now + timedelta(seconds=2))
    verified1 = reviewed_market_code(plant1)
    assert verified1 is not None
    assert verified1.proposal_state == "accepted"
    approved1 = approve_region(
        operator, plant1.region_id, timezone.now(), verified_market_code=verified1
    )
    assert approved1
    reconciled1 = reconcile_production()
    assert reconciled1
    conn1 = EpiasConnection.objects.get(plant=plant1)
    assert conn1.enabled is True
    assert conn1.eic == HAMAL_EIC
    assert not PlantCodeProposal.objects.open().filter(plant=plant1).exists()

    # Order 2: approval runs BEFORE the check completes.
    r2 = _post_site(
        system,
        _site_payload(
            name="Mardin GES",
            latitude=37.2699,
            longitude=40.7519,
            eic=MARDIN_EIC,
            eic_registered_name="RA GÜNEŞ MARDİN GES",
        ),
    )
    assert r2.status_code == 201, r2.content
    plant2 = Plant.objects.select_related("region").get(pk=r2.json()["plant"]["id"])
    proposal2 = PlantCodeProposal.objects.open().get(plant=plant2)
    assert proposal2.outcome == LookupOutcome.PENDING
    assert reviewed_market_code(plant2) is None
    record_regime_evidence(
        operator,
        plant2.pk,
        kind="epdk_licence",
        reference="EÜ/1234",
        note="Verified licence document",
    )
    approved2 = approve_region(
        operator, plant2.region_id, timezone.now(), verified_market_code=None
    )
    assert approved2
    # Now the background check and activation run after approval.
    reconcile_pending_proposals(now + timedelta(seconds=4))
    reconciled2 = reconcile_production()
    assert reconciled2
    proposal2.refresh_from_db()
    assert proposal2.resolution == ProposalResolution.CONNECTED
    assert proposal2.accepted_by_id == system.member.pk
    assert proposal2.accepted_at == proposal2.agreed_at
    conn2 = EpiasConnection.objects.get(plant=plant2)
    assert conn2.enabled is True
    assert conn2.eic == MARDIN_EIC


@pytest.mark.django_db(transaction=True)
def test_registration_does_not_wait_while_directory_list_is_being_written() -> None:
    now = timezone.now()
    hold_directory([("HAMAL GES", "HAMAL", HAMAL_EIC)], DirectoryScope.REALTIME)
    hold_directory([("HAMAL GES", "HAMAL", HAMAL_EIC)], DirectoryScope.SETTLEMENT)
    system = make_system()
    assert DirectoryHead.objects.filter(scope=DirectoryScope.REALTIME).exists()

    params = connection.get_connection_params()
    locker = psycopg.connect(**params)
    try:
        with locker.cursor() as cursor:
            # Hold the exact exclusive lock that directory publication takes while writing rows.
            cursor.execute("SELECT scope FROM metering_directoryhead ORDER BY scope FOR UPDATE")
            cursor.fetchall()
            # Registration must succeed immediately without touching directory locks.
            with connection.cursor() as app_cursor:
                app_cursor.execute("SET LOCAL lock_timeout = '300ms'")
            response = _post_site(system, _site_payload())
            assert response.status_code == 201, response.content
            plant = Plant.objects.get(pk=response.json()["plant"]["id"])
            proposal = PlantCodeProposal.objects.open().get(plant=plant)
            assert proposal.outcome == LookupOutcome.PENDING
            assert proposal.agreed_registered_name == "HAMAL GES"
        locker.rollback()
    finally:
        locker.close()

    # Once the write lock is released, the background check completes the agreement.
    reconcile_pending_proposals(now + timedelta(seconds=2))
    proposal.refresh_from_db()
    assert proposal.accepted_at == proposal.agreed_at
    assert isinstance(workspace_code_state(plant).proposal, AcceptedProposal)


@pytest.mark.django_db(transaction=True)
def test_platform_user_never_creates_agreement() -> None:
    system = make_system()
    operator = User.objects.create_superuser(username="platform_no_agree")
    response = _post_site(system, _site_payload(eic="", eic_registered_name=""))
    assert response.status_code == 201, response.content
    plant = Plant.objects.select_related("region").get(pk=response.json()["plant"]["id"])

    propose_code(
        Platform(operator),
        system.tenant.pk,
        plant.region_id,
        plant.pk,
        HAMAL_EIC,
        confirm_registered_name="HAMAL GES",
        from_creation=True,
    )
    proposal = PlantCodeProposal.objects.open().get(plant=plant)
    assert proposal.agreed_by_id is None
    assert proposal.agreed_at is None
    assert proposal.agreed_origin == ""
    assert proposal.agreed_registered_name == ""


@pytest.mark.django_db(transaction=True)
def test_restored_plant_never_inherits_unverified_agreement() -> None:
    hold_directory([("HAMAL GES", "HAMAL", HAMAL_EIC)], DirectoryScope.REALTIME)
    hold_directory([("HAMAL GES", "HAMAL", HAMAL_EIC)], DirectoryScope.SETTLEMENT)
    system = make_system()

    response = _post_site(system, _site_payload())
    assert response.status_code == 201, response.content
    plant = Plant.objects.select_related("region").get(pk=response.json()["plant"]["id"])
    original = PlantCodeProposal.objects.open().get(plant=plant)
    assert original.agreed_registered_name == "HAMAL GES"

    trash_region(Member(system.member), system.tenant.pk, plant.region_id)
    restore_region(Member(system.member), system.tenant.pk, plant.region_id)

    # Restored plant never carries an unconfirmed pre-check agreement.
    restored_proposal = PlantCodeProposal.objects.open().filter(plant=plant).first()
    if restored_proposal is not None:
        assert restored_proposal.agreed_by_id is None
        assert restored_proposal.agreed_at is None
        assert restored_proposal.agreed_registered_name == ""


@pytest.mark.django_db(transaction=True)
def test_between_cycle_tick_resolves_pending_proposal_without_slow_round() -> None:
    from unittest.mock import MagicMock

    hold_directory([("HAMAL GES", "HAMAL", HAMAL_EIC)], DirectoryScope.REALTIME)
    hold_directory([("HAMAL GES", "HAMAL", HAMAL_EIC)], DirectoryScope.SETTLEMENT)
    system = make_system()

    response = _post_site(system, _site_payload())
    assert response.status_code == 201, response.content
    plant = Plant.objects.get(pk=response.json()["plant"]["id"])
    assert isinstance(workspace_code_state(plant).proposal, CheckingProposal)

    actors = {
        "send_outbound_mail": MagicMock(),
        "send_outreach_mail": MagicMock(),
        "update_forecast_forward": MagicMock(),
        "collect_epias": MagicMock(),
        "refresh_market_directory": MagicMock(),
    }
    _publish_between_cycles(actors, MagicMock(), MarketTurns(actors, failed=False))
    assert isinstance(workspace_code_state(plant).proposal, AcceptedProposal)


@pytest.mark.django_db(transaction=True)
def test_code_reuse_in_workspace_keeps_separate_receipts_and_duplicate_place_rolls_back() -> None:
    now = timezone.now()
    hold_directory([("HAMAL GES", "HAMAL", HAMAL_EIC)], DirectoryScope.REALTIME)
    hold_directory([("HAMAL GES", "HAMAL", HAMAL_EIC)], DirectoryScope.SETTLEMENT)
    system = make_system()

    first = _post_site(system, _site_payload())
    assert first.status_code == 201, first.content
    first_plant = Plant.objects.get(pk=first.json()["plant"]["id"])
    reconcile_pending_proposals(now + timedelta(seconds=1))
    first_proposal = PlantCodeProposal.objects.open().get(plant=first_plant)
    assert first_proposal.accepted_at is not None

    duplicate_place = _post_site(system, _site_payload(name="Hamal Duplicate"))
    assert duplicate_place.status_code == 400
    assert duplicate_place.json()["code"] == "location_already_exists"
    assert PlantCodeProposal.objects.filter(eic=HAMAL_EIC).count() == 1

    second = _post_site(
        system,
        _site_payload(name="Hamal Block 2", latitude=39.2, longitude=37.4),
    )
    assert second.status_code == 201, second.content
    second_plant = Plant.objects.get(pk=second.json()["plant"]["id"])
    reconcile_pending_proposals(now + timedelta(seconds=2))
    second_proposal = PlantCodeProposal.objects.open().get(plant=second_plant)
    assert second_proposal.pk != first_proposal.pk
    assert second_proposal.accepted_at is not None
    assert acceptance_matches(second_plant, None, second_proposal) is True
    first_proposal.refresh_from_db()
    assert acceptance_matches(first_plant, None, first_proposal) is True


@pytest.mark.django_db(transaction=True)
def test_viewer_refused_and_search_exposes_site_equipment_without_tenant_leak() -> None:
    hold_directory(
        [
            ("HAMAL GES", "HAMAL", HAMAL_EIC),
            ("OZE DEPOLAMALI GES", "OZE", OZE_STORAGE_EIC),
            ("İNTEPE RES", "INTEPE", INTEPE_WIND_EIC),
        ],
        DirectoryScope.REALTIME,
    )
    workspace_a = make_system(label="alpha")
    workspace_b = make_system(label="beta")

    viewer = User.objects.create_user(username="viewer_eic3")
    Membership.objects.create(user=viewer, tenant=workspace_a.tenant, role=WorkspaceRole.VIEWER)

    assert (
        _client(viewer)
        .get(f"/api/tenants/{workspace_a.tenant.pk}/registered-plants/", {"name": HAMAL_EIC})
        .status_code
        == 403
    )
    assert _post_site(workspace_a, _site_payload(), user=viewer).status_code == 403
    assert not Region.objects.filter(tenant=workspace_a.tenant, name="Hamal GES").exists()

    created_b = _post_site(
        workspace_b,
        _site_payload(
            name="Private Secret Plant Name",
            dc_capacity_mw=77.7,
            permitted_power_mw=55.5,
        ),
    )
    assert created_b.status_code == 201, created_b.content

    by_code = _client(workspace_a.member).get(
        f"/api/tenants/{workspace_a.tenant.pk}/registered-plants/", {"name": HAMAL_EIC}
    )
    assert by_code.status_code == 200
    [hit] = by_code.json()["plants"]
    assert hit["known_facts"]["name"] == "Hamal GES"
    assert hit["known_facts"]["site_equipment"] == "none"
    assert "Private Secret" not in by_code.content.decode()

    storage_res = _client(workspace_a.member).get(
        f"/api/tenants/{workspace_a.tenant.pk}/registered-plants/", {"name": OZE_STORAGE_EIC}
    )
    assert storage_res.status_code == 200
    assert storage_res.json()["plants"][0]["known_facts"]["site_equipment"] is None

    wind_res = _client(workspace_a.member).get(
        f"/api/tenants/{workspace_a.tenant.pk}/registered-plants/", {"name": INTEPE_WIND_EIC}
    )
    assert wind_res.status_code == 200
    assert wind_res.json()["plants"][0]["known_facts"]["site_equipment"] == "other_generation"

    by_private_name = _client(workspace_a.member).get(
        f"/api/tenants/{workspace_a.tenant.pk}/registered-plants/", {"name": "Private Secret"}
    )
    assert by_private_name.status_code == 200
    assert by_private_name.json()["plants"] == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("patch", "bad_field"),
    [
        ({"scheme": "market", "scheme_ends_on": "2028-12-31"}, "scheme_ends_on"),
        ({"scheme": "unlicensed_purchase", "scheme_ends_on": None}, "scheme"),
        ({"eic": "", "eic_registered_name": "HAMAL GES"}, "eic_registered_name"),
        (
            {
                "licence_choice": "unlicensed_all_grid",
                "seller": None,
                "eic": "",
                "eic_registered_name": "HAMAL GES",
                "scheme": None,
                "scheme_ends_on": None,
            },
            "eic_registered_name",
        ),
    ],
)
def test_scheme_and_registered_name_rules_are_enforced(
    patch: dict[str, Any], bad_field: str
) -> None:
    system = make_system()
    response = _post_site(system, _site_payload(**patch))
    assert response.status_code == 400
    assert bad_field in response.json()["fields"]


@pytest.mark.django_db(transaction=True)
def test_registration_allows_omitting_scheme_when_unknown() -> None:
    hold_directory([("G4-VİRANŞEHİR-8 GES", "G4V8", VIRANSEHIR_EIC)], DirectoryScope.REALTIME)
    system = make_system()
    response = _post_site(
        system,
        _site_payload(
            name="G4-Viranşehir-8 GES",
            latitude=37.3968,
            longitude=39.9351,
            mount_card="tracker",
            direction=None,
            seller="self",
            eic=VIRANSEHIR_EIC,
            eic_registered_name="G4-VİRANŞEHİR-8 GES",
            scheme=None,
            scheme_ends_on=None,
            dc_capacity_mw=65.0,
            permitted_power_mw=50.0,
            production_start="2025-02-17",
        ),
    )
    assert response.status_code == 201, response.content
    plant = Plant.objects.get(pk=response.json()["plant"]["id"])
    loaded = plant_regime(plant)
    assert loaded is not None
    _, rows = loaded
    assert rows[0].scheme is None
    assert rows[0].scheme_ends_on is None


@pytest.mark.django_db(transaction=True)
def test_proposal_insert_without_agreed_columns_uses_database_defaults() -> None:
    system = make_system()
    response = _post_site(system, _site_payload(eic="", eic_registered_name=""))
    assert response.status_code == 201, response.content
    plant = Plant.objects.get(pk=response.json()["plant"]["id"])
    now = timezone.now()
    with connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO metering_plantcodeproposal (
                plant_id,
                eic,
                proposed_by_id,
                proposed_at,
                origin,
                accepted_by_id,
                accepted_at,
                accepted_origin,
                accepted_version,
                accepted_receipt_digest,
                offer_realtime_id,
                offer_settlement_id,
                offer_registered_name,
                accepted_eic,
                accepted_realtime_id,
                accepted_settlement_id,
                accepted_registered_name,
                restored_from_id,
                operator_verified,
                resolution,
                connected_revision,
                outcome,
                provider_plant_id,
                settlement_plant_id,
                epias_name,
                candidates,
                available_at,
                realtime_edition_id,
                settlement_edition_id,
                requested_at,
                looked_up_at,
                retired_at,
                manual_only,
                manual_error,
                manual_candidates
            ) VALUES (
                %s, %s, %s, %s, %s,
                NULL, NULL, '', '', NULL,
                NULL, NULL, '', '', NULL, NULL, '',
                NULL, FALSE, '', NULL, %s,
                NULL, NULL, '', '[]'::jsonb, %s,
                NULL, NULL, %s, NULL, NULL,
                FALSE, '', '[]'::jsonb
            )
            RETURNING id
            """,
            [
                plant.pk,
                HAMAL_EIC,
                system.member.pk,
                now,
                ProposalOrigin.WORKSPACE,
                LookupOutcome.PENDING,
                now,
                now,
            ],
        )
        row = cursor.fetchone()
    assert row is not None
    proposal = PlantCodeProposal.objects.get(pk=row[0])
    assert proposal.agreed_at is None
    assert proposal.agreed_by_id is None
    assert proposal.agreed_origin == ""
    assert proposal.agreed_registered_name == ""


@pytest.mark.django_db(transaction=True)
def test_console_plant_page_renders_while_agreed_code_is_checking() -> None:
    from allauth.account.internal.flows.login import record_authentication
    from allauth.mfa.models import Authenticator
    from django.test import RequestFactory

    from tests.support.step_up import stamped

    system = make_system()
    response = _post_site(system, _site_payload())
    assert response.status_code == 201, response.content
    region_id = response.json()["id"]

    client = _client(system.admin)
    authenticator = Authenticator.objects.create(user=system.admin, type="totp", data={})
    request = RequestFactory().get("/admin/")
    request.user = system.admin
    request.session = client.session
    record_authentication(request, system.admin, method="mfa", type="totp", id=authenticator.pk)
    stamped(request, system.admin)
    request.session.save()

    page = client.get(f"/admin/plants/{region_id}/")
    assert page.status_code == 200
    assert "HAMAL GES" in page.content.decode()

    plant = Plant.objects.get(pk=response.json()["plant"]["id"])
    record_regime_evidence(
        system.admin,
        plant.pk,
        kind="epdk_licence",
        reference="EÜ/12345",
        note="Verified before market check.",
    )
    approved = approve_region(system.admin, region_id, timezone.now(), verified_market_code=None)
    assert approved

    approved_page = client.get(f"/admin/plants/{region_id}/")
    assert approved_page.status_code == 200
    assert "No production data yet (checking agreed market code)." in approved_page.content.decode()


@pytest.mark.django_db(transaction=True)
def test_between_cycle_tick_dispatches_directory_refresh_when_list_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import MagicMock

    # The list waits out the morning, so the hour the suite runs at must not decide.
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system = make_system()
    response = _post_site(system, _site_payload())
    assert response.status_code == 201, response.content
    plant = Plant.objects.get(pk=response.json()["plant"]["id"])
    assert isinstance(workspace_code_state(plant).proposal, CheckingProposal)

    refresh_actor = MagicMock()
    actors = {
        "send_outbound_mail": MagicMock(),
        "send_outreach_mail": MagicMock(),
        "update_forecast_forward": MagicMock(),
        "collect_epias": MagicMock(),
        "refresh_market_directory": refresh_actor,
    }
    _publish_between_cycles(actors, MagicMock(), MarketTurns(actors, failed=False))
    assert refresh_actor.send.call_count == 1
    assert isinstance(workspace_code_state(plant).proposal, CheckingProposal)


@pytest.mark.django_db(transaction=True)
def test_reconcile_pending_proposals_raises_when_proposal_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.background.failures import ItemsFailedError
    from pyracast.metering import directory_reconcile

    hold_directory([("HAMAL GES", "HAMAL", HAMAL_EIC)], DirectoryScope.REALTIME)
    hold_directory([("HAMAL GES", "HAMAL", HAMAL_EIC)], DirectoryScope.SETTLEMENT)
    system = make_system()
    response = _post_site(system, _site_payload())
    assert response.status_code == 201, response.content

    def _boom(*_args: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(directory_reconcile, "_apply_proposal", _boom)
    with pytest.raises(ItemsFailedError) as exc_info:
        reconcile_pending_proposals(timezone.now() + timedelta(seconds=1))
    assert exc_info.value.count == 1


@pytest.mark.django_db(transaction=True)
def test_search_with_spaced_short_name_matches_name_without_code_match() -> None:
    hold_directory([("G 1 GES", "G1", HAMAL_EIC)], DirectoryScope.REALTIME)
    system = make_system()

    response = _client(system.member).get(
        f"/api/tenants/{system.tenant.pk}/registered-plants/",
        {"name": "G 1"},
    )
    assert response.status_code == 200
    assert [row["code"] for row in response.json()["plants"]] == [HAMAL_EIC]


@pytest.mark.django_db(transaction=True)
def test_held_connection_prevents_auto_acceptance_of_agreed_proposal() -> None:
    now = timezone.now()
    hold_directory([("HAMAL GES", "HAMAL", HAMAL_EIC)], DirectoryScope.REALTIME)
    hold_directory([("HAMAL GES", "HAMAL", HAMAL_EIC)], DirectoryScope.SETTLEMENT)
    system = make_system()

    response = _post_site(system, _site_payload())
    assert response.status_code == 201, response.content
    plant = Plant.objects.get(pk=response.json()["plant"]["id"])
    from pyracast.plants.events import DisconnectCause

    EpiasConnection.objects.create(
        plant=plant,
        eic=HAMAL_EIC,
        name="HAMAL GES",
        provider_plant_id=999999,
        enabled=False,
        disconnect_cause=DisconnectCause.OPERATOR,
    )

    reconcile_pending_proposals(now + timedelta(seconds=2))
    proposal = PlantCodeProposal.objects.open().get(plant=plant)
    assert proposal.accepted_at is None
    assert isinstance(workspace_code_state(plant).proposal, NeedsReviewProposal)


@pytest.mark.django_db(transaction=True)
def test_initial_regime_domain_rules_reject_invalid_scheme_and_end_date() -> None:
    from pyracast.errors import DomainError
    from pyracast.plants.models import LicenceKind, SchemeKind, SellerKind
    from pyracast.plants.regime import InitialRegime, check_initial_regime

    with pytest.raises(DomainError) as bad_scheme:
        check_initial_regime(
            InitialRegime(
                licence_kind=LicenceKind.LICENSED,
                seller=SellerKind.SELF,
                scheme=SchemeKind.UNLICENSED_PURCHASE,
            )
        )
    assert bad_scheme.value.field == "scheme"

    with pytest.raises(DomainError) as bad_end:
        check_initial_regime(
            InitialRegime(
                licence_kind=LicenceKind.LICENSED,
                seller=SellerKind.SELF,
                scheme=SchemeKind.MARKET,
                scheme_ends_on=date(2028, 12, 31),
            )
        )
    assert bad_end.value.field == "scheme_ends_on"
