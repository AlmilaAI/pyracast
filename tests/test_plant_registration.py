import json
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.accounts.models import Membership, SupportChange, Tenant, WorkspaceRole
from pyracast.forecast_method.contract import DatedLayout
from pyracast.forecast_method.method import DEFAULT_TRACKER
from pyracast.metering.models import PlantCodeProposal
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.plants.capacity import capacity_rows, current_capacity
from pyracast.plants.layout import layout_refusal
from pyracast.plants.models import (
    MethodIssue,
    Plant,
    PlantCapacity,
    PlantCapacityArray,
    PlantCapacityRow,
    PlantMethodFacts,
    PlantRegime,
    PlantRegimeEvidence,
    PlantRegimeRow,
    PlantSubmission,
)
from pyracast.plants.regime import plant_regime
from pyracast.regions.models import Region
from pyracast.regions.operations import submit_region
from tests.support.api import verified_admin
from tests.support.approvals import approve_region
from tests.support.domain import NOW
from tests.support.forecast_replay import prepare_recorded_issue
from tests.support.hosted_weather import POINT
from tests.support.method_issues import HISTORY_FROM, fake_version
from tests.support.morning import AFTER, HOUR, REFERENCE, TICK, TODAY, TOMORROW, Morning
from tests.support.morning import morning as morning
from tests.support.plant_api import layout_codes
from tests.support.support_visits import editing_on, operator_in_visit, support_headers

pytestmark = pytest.mark.django_db(transaction=True)


def _tenant_clients(prefix: str) -> tuple[Tenant, User, Client, User, Client]:
    tenant = Tenant.objects.create(name=f"{prefix} Energy")
    admin = User.objects.create(username=f"{prefix}-admin", email=f"{prefix}-admin@example.test")
    viewer = User.objects.create(username=f"{prefix}-viewer", email=f"{prefix}-viewer@example.test")
    Membership.objects.create(tenant=tenant, user=admin, role=WorkspaceRole.ADMIN)
    Membership.objects.create(tenant=tenant, user=viewer, role=WorkspaceRole.VIEWER)
    admin_client = Client()
    admin_client.force_login(admin)
    viewer_client = Client()
    viewer_client.force_login(viewer)
    return tenant, admin, admin_client, viewer, viewer_client


def _registration_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "name": "Steppe Solar",
        "latitude": 38.5,
        "longitude": 32.5,
        "mount_card": "tracker",
        "licence_choice": "licensed",
        "seller": "self",
        "dc_capacity_mw": 12.0,
        "permitted_power_mw": 10.0,
        "production_start": "2025-10-01",
        "site_equipment": "none",
    }
    payload.update(overrides)
    return payload


def _row_counts(tenant: Tenant) -> dict[str, int]:
    return {
        "regions": Region.objects.filter(tenant=tenant).count(),
        "plants": Plant.objects.filter(region__tenant=tenant).count(),
        "submissions": PlantSubmission.objects.filter(plant__region__tenant=tenant).count(),
        "capacities": PlantCapacity.objects.filter(plant__region__tenant=tenant).count(),
        "capacity_rows": PlantCapacityRow.objects.filter(
            capacity__plant__region__tenant=tenant
        ).count(),
        "arrays": PlantCapacityArray.objects.filter(
            row__capacity__plant__region__tenant=tenant
        ).count(),
        "regimes": PlantRegime.objects.filter(plant__region__tenant=tenant).count(),
        "regime_rows": PlantRegimeRow.objects.filter(regime__plant__region__tenant=tenant).count(),
        "code_proposals": PlantCodeProposal.objects.filter(plant__region__tenant=tenant).count(),
    }


def test_registration_is_one_atomic_transaction(monkeypatch: pytest.MonkeyPatch) -> None:
    tenant, admin, client, _, _ = _tenant_clients("atomic")
    sites_url = f"/api/tenants/{tenant.pk}/sites/"

    # (a) Valid control payload succeeds and writes every record.
    ok = client.post(
        sites_url,
        json.dumps(_registration_payload(name="Control Tracker", latitude=38.1, longitude=32.1)),
        content_type="application/json",
    )
    assert ok.status_code == 201, ok.content
    assert _row_counts(tenant) == {
        "regions": 1,
        "plants": 1,
        "submissions": 1,
        "capacities": 1,
        "capacity_rows": 1,
        "arrays": 1,
        "regimes": 1,
        "regime_rows": 1,
        "code_proposals": 0,
    }
    baseline_counts = _row_counts(tenant)

    # (b) Refused variants return HTTP 400 on the exact refused field key and write zero rows.
    refused_cases: list[tuple[dict[str, Any], str]] = [
        ({"seller": "incumbent_supplier"}, "seller"),
        ({"seller": None, "seller_other": "Someone"}, "seller_other"),
        ({"seller": "other", "seller_other": "   "}, "seller_other"),
        (
            {
                "licence_choice": "unlicensed_all_grid",
                "seller": "incumbent_supplier",
            },
            "seller",
        ),
        (
            {
                "licence_choice": "unlicensed_own_site",
                "seller": None,
                "zero_export_device": "no",
                "eic": "48W0000000001234",
            },
            "eic",
        ),
        ({"permitted_power_mw": 0}, "permitted_power_mw"),
    ]
    for index, (overrides, expected_field) in enumerate(refused_cases, start=1):
        res = client.post(
            sites_url,
            json.dumps(
                _registration_payload(
                    name=f"Refused {index}",
                    latitude=38.2 + index * 0.05,
                    longitude=32.2,
                    **overrides,
                )
            ),
            content_type="application/json",
        )
        assert res.status_code == 400, (expected_field, res.content)
        fields = res.json().get("fields", {})
        assert expected_field in fields, (expected_field, res.json())
        assert _row_counts(tenant) == baseline_counts

    # (c) Failure inside declare_initial_regime rolls back region, plant, submission and capacity.
    reached = False

    def boom(*args: Any, **kwargs: Any) -> Any:
        nonlocal reached
        reached = True
        raise RuntimeError("injected regime failure")

    monkeypatch.setattr("pyracast.plants.operations.declare_initial_regime", boom)
    crash_client = Client(raise_request_exception=False)
    crash_client.force_login(admin)
    crashed = crash_client.post(
        sites_url,
        json.dumps(_registration_payload(name="Rollback Site", latitude=39.4, longitude=33.4)),
        content_type="application/json",
    )
    assert crashed.status_code == 500
    assert reached is True
    assert _row_counts(tenant) == baseline_counts
    monkeypatch.undo()

    # Repeat (a), (b) and (c) on a stored site without a plant: POST /regions/{id}/plants/.
    stored_region = submit_region(
        WorkspaceMember(admin), tenant.pk, name="Stored Site", latitude=39.8, longitude=33.8
    )
    plants_url = f"/api/tenants/{tenant.pk}/regions/{stored_region.pk}/plants/"
    before_stored = _row_counts(tenant)

    def stored_payload(**overrides: Any) -> dict[str, Any]:
        payload = _registration_payload(**overrides)
        payload.pop("latitude", None)
        payload.pop("longitude", None)
        return payload

    for overrides, expected_field in refused_cases:
        res = client.post(
            plants_url,
            json.dumps(stored_payload(**overrides)),
            content_type="application/json",
        )
        assert res.status_code == 400, (expected_field, res.content)
        assert expected_field in res.json().get("fields", {}), (expected_field, res.json())
        assert _row_counts(tenant) == before_stored

    reached = False
    monkeypatch.setattr("pyracast.plants.operations.declare_initial_regime", boom)
    crashed_stored = crash_client.post(
        plants_url,
        json.dumps(stored_payload(name="Rollback Stored")),
        content_type="application/json",
    )
    assert crashed_stored.status_code == 500
    assert reached is True
    assert _row_counts(tenant) == before_stored
    monkeypatch.undo()

    ok_stored = client.post(
        plants_url,
        json.dumps(stored_payload(name="Stored Plant Complete")),
        content_type="application/json",
    )
    assert ok_stored.status_code == 201, ok_stored.content
    assert ok_stored.json()["region_id"] == stored_region.pk
    assert ok_stored.json()["parameters"]["measurement_basis"] == "net_export"
    assert _row_counts(tenant)["plants"] == before_stored["plants"] + 1
    assert _row_counts(tenant)["regime_rows"] == before_stored["regime_rows"] + 1


@pytest.mark.parametrize("card", ["tracker", "dual_axis"])
def test_registered_tracker_matches_method_serving_and_outputs(morning: Morning, card: str) -> None:
    tenant, _, client, _, _ = _tenant_clients("tracker-parity")
    sites_url = f"/api/tenants/{tenant.pk}/sites/"
    # Register a licensed tracker with the same initial capacities & location as morning.plant.
    res = client.post(
        sites_url,
        json.dumps(
            _registration_payload(
                name="Registered Tracker",
                mount_card=card,
                latitude=POINT.latitude,
                longitude=POINT.longitude,
                dc_capacity_mw=100.0,
                permitted_power_mw=76.0,
                production_start=HISTORY_FROM.isoformat(),
                site_equipment="none",
            )
        ),
        content_type="application/json",
    )
    assert res.status_code == 201, res.content
    site_body = res.json()
    params = site_body["plant"]["parameters"]
    assert params["measurement_basis"] == "net_export"
    assert layout_codes(params) == []
    assert "forecast_available" not in params

    region = Region.objects.get(pk=site_body["id"])
    plant = Plant.objects.get(region=region)
    read_back = client.get(f"/api/tenants/{tenant.pk}/regions/{region.pk}/plants/").json()[
        "results"
    ][0]
    assert read_back["parameters"]["measurement_basis"] == "net_export"
    assert layout_codes(read_back["parameters"]) == []
    assert "forecast_available" not in read_back["parameters"]

    rows = capacity_rows(current_capacity(plant.pk))
    assert layout_refusal(rows, "net_export") is None

    # Approve and enroll the newly registered tracker alongside morning.plant.
    PlantRegimeEvidence.objects.create(
        plant=plant,
        kind="epdk_licence",
        reference="EU-PARITY-1",
        note="",
        checked_by=morning.system.admin,
        checked_at=REFERENCE - HOUR,
    )
    approve_region(
        morning.system.admin,
        region.pk,
        REFERENCE - HOUR,
        verified_market_code=False,
    )
    plant.refresh_from_db()
    PlantMethodFacts.objects.create(
        latitude=POINT.latitude,
        longitude=POINT.longitude,
        plant=plant,
        revision=1,
        altitude_m=morning.facts.altitude_m,
        history_from=HISTORY_FROM,
        recorded_at=REFERENCE - HOUR,
        actor=morning.system.admin,
        reason="Match baseline tracker facts",
    )

    morning.now = REFERENCE - HOUR
    morning.hold_previous()
    fake_version(morning.monkeypatch)
    morning.cycle(REFERENCE + TICK, deliver=False)
    for job in (morning.job(),):
        deliver_method_issue(job.pk)
    from pyracast.method_forecasts.models import MethodSlotJob

    registered_job = MethodSlotJob.objects.get(plant=plant, slot_at=REFERENCE)
    deliver_method_issue(registered_job.pk)

    registered_issues = list(MethodIssue.objects.filter(plant=plant).order_by("target_date"))
    assert [(row.target_date, row.version, row.status) for row in registered_issues] == [
        (TODAY, "open-blend-v7", "issued"),
        (TOMORROW, "open-blend-v7", "issued"),
        (AFTER, "open-blend-v7", "issued"),
    ]
    prepared = prepare_recorded_issue(registered_issues[1])
    if card == "tracker":
        assert prepared.inputs.plant.layouts_by_date == (
            DatedLayout(HISTORY_FROM, (DEFAULT_TRACKER,)),
        )
    else:
        assert params["mounting_type"] == card
        for issue in registered_issues:
            assert issue.inputs["calculation"] == {"corrected": False}
            assert "centre_runs" not in issue.inputs
            assert issue.diagnostics["correction_withheld"] == "dual_axis"
            assert "reserve_for" not in issue.diagnostics


def test_registration_power_device_basis_seller_and_equipment_matrix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    tenant, _, client, _, _ = _tenant_clients("matrix")
    preview_url = f"/api/tenants/{tenant.pk}/sites/preview/"
    sites_url = f"/api/tenants/{tenant.pk}/sites/"

    # All licence/power/device combinations on a declared-direction roof plant.
    matrix: list[dict[str, Any]] = [
        {
            "licence_choice": "licensed",
            "seller": "self",
            "permitted_power_mw": 5.0,
            "zero_export_device": None,
            "basis": "net_export",
            "ac": None,
            "ac_assumed": False,
            "limit": 5.0,
            "consumer": None,
            "stored_seller": "self",
            "seller_source": "declared",
            "not_known": ["market_code"],
        },
        {
            "licence_choice": "licensed",
            "seller": "self",
            "permitted_power_mw": None,
            "zero_export_device": None,
            "basis": "net_export",
            "ac": None,
            "ac_assumed": False,
            "limit": None,
            "consumer": None,
            "stored_seller": "self",
            "seller_source": "declared",
            "not_known": ["export_limit", "market_code"],
        },
        {
            "licence_choice": "licensed",
            "seller": None,
            "permitted_power_mw": 5.0,
            "zero_export_device": None,
            "basis": "net_export",
            "ac": None,
            "ac_assumed": False,
            "limit": 5.0,
            "consumer": None,
            "stored_seller": "self",
            "seller_source": "assumed",
            "not_known": ["market_code"],
        },
        {
            "licence_choice": "unlicensed_all_grid",
            "seller": None,
            "permitted_power_mw": 5.0,
            "zero_export_device": None,
            "basis": "net_export",
            "ac": None,
            "ac_assumed": False,
            "limit": 5.0,
            "consumer": False,
            "stored_seller": "incumbent_supplier",
            "seller_source": "assumed",
            "not_known": [],
        },
        {
            "licence_choice": "unlicensed_all_grid",
            "seller": None,
            "permitted_power_mw": None,
            "zero_export_device": None,
            "basis": "net_export",
            "ac": None,
            "ac_assumed": False,
            "limit": None,
            "consumer": False,
            "stored_seller": "incumbent_supplier",
            "seller_source": "assumed",
            "not_known": ["export_limit"],
        },
        {
            "licence_choice": "unlicensed_own_site",
            "seller": None,
            "permitted_power_mw": 2.0,
            "zero_export_device": "no",
            "basis": "ac_generation",
            "ac": 2.0,
            "ac_assumed": True,
            "limit": None,
            "consumer": True,
            "stored_seller": "incumbent_supplier",
            "seller_source": "assumed",
            "not_known": [],
        },
        {
            "licence_choice": "unlicensed_own_site",
            "seller": None,
            "permitted_power_mw": 2.0,
            "zero_export_device": "yes",
            "basis": "ac_generation",
            "ac": 2.0,
            "ac_assumed": True,
            "limit": 0.0,
            "consumer": True,
            "stored_seller": "none",
            "seller_source": "assumed",
            "not_known": [],
        },
        {
            "licence_choice": "unlicensed_own_site",
            "seller": None,
            "permitted_power_mw": 2.0,
            "zero_export_device": "not_sure",
            "basis": "ac_generation",
            "ac": 2.0,
            "ac_assumed": True,
            "limit": None,
            "consumer": True,
            "stored_seller": "incumbent_supplier",
            "seller_source": "assumed",
            "not_known": [],
        },
        {
            "licence_choice": "unlicensed_own_site",
            "seller": None,
            "permitted_power_mw": None,
            "zero_export_device": "no",
            "basis": "ac_generation",
            "ac": None,
            "ac_assumed": False,
            "limit": None,
            "consumer": True,
            "stored_seller": "incumbent_supplier",
            "seller_source": "assumed",
            "not_known": ["inverter_capacity"],
        },
        {
            "licence_choice": "unlicensed_own_site",
            "seller": None,
            "permitted_power_mw": None,
            "zero_export_device": "yes",
            "basis": "ac_generation",
            "ac": None,
            "ac_assumed": False,
            "limit": 0.0,
            "consumer": True,
            "stored_seller": "none",
            "seller_source": "assumed",
            "not_known": ["inverter_capacity"],
        },
        {
            "licence_choice": "unlicensed_own_site",
            "seller": None,
            "permitted_power_mw": None,
            "zero_export_device": "not_sure",
            "basis": "ac_generation",
            "ac": None,
            "ac_assumed": False,
            "limit": None,
            "consumer": True,
            "stored_seller": "incumbent_supplier",
            "seller_source": "assumed",
            "not_known": ["inverter_capacity"],
        },
    ]

    for idx, case in enumerate(matrix, start=1):
        payload = _registration_payload(
            name=f"Matrix {idx}",
            latitude=37.0 + idx * 0.05,
            longitude=31.0,
            mount_card="roof",
            direction="south",
            licence_choice=case["licence_choice"],
            seller=case["seller"],
            dc_capacity_mw=6.0,
            permitted_power_mw=case["permitted_power_mw"],
            zero_export_device=case["zero_export_device"],
            site_equipment="none",
        )
        preview = client.post(preview_url, json.dumps(payload), content_type="application/json")
        assert preview.status_code == 200, (idx, preview.content)
        p_body = preview.json()
        assert "forecast_available" not in p_body
        assert p_body["measurement_basis"] == case["basis"]
        assert p_body["measurement_basis_source"] == "assumed"
        assert p_body["inverter_capacity_mw"] == case["ac"]
        assert p_body["export_limit_mw"] == case["limit"]
        assert p_body["seller"] == case["stored_seller"]
        assert p_body["seller_source"] == case["seller_source"]
        assert sorted(p_body["not_known"]) == sorted(case["not_known"])

        created = client.post(sites_url, json.dumps(payload), content_type="application/json")
        assert created.status_code == 201, (idx, created.content)
        site_body = created.json()
        plant_params = site_body["plant"]["parameters"]
        assert "forecast_available" not in plant_params
        assert plant_params["measurement_basis"] == case["basis"]

        plant = Plant.objects.get(region_id=site_body["id"])
        rows = capacity_rows(current_capacity(plant.pk))
        expected_refusal = layout_refusal(rows, case["basis"])
        expected_reason = expected_refusal.value if expected_refusal is not None else None
        expected_codes = []
        if case["basis"] == "ac_generation" and case["ac"] is None:
            expected_codes.append("missing_inverter_capacity")
        if case["basis"] == "net_export" and case["limit"] is None:
            expected_codes.append("export_limit_not_known")
        if case["limit"] == 0:
            expected_codes.append("export_limit_zero")
        primary = expected_codes[0] if expected_codes else None
        assert expected_reason == (
            "unsupported_export_limit"
            if primary and primary.startswith("export_limit")
            else primary
        )
        assert layout_codes(p_body) == layout_codes(plant_params) == expected_codes

        row = rows[0]
        assert row.inverter_capacity_mw == case["ac"]
        assert (row.provenance.get("inverter_capacity_mw") == "assumed") is case["ac_assumed"]
        assert row.export_limit_mw == case["limit"]
        assert "export_limit_mw" not in row.provenance

        regime = plant_regime(plant)
        assert regime is not None
        reg_row = regime[1][0]
        assert reg_row.feeds_consumer_at_connection_point is case["consumer"]
        assert reg_row.seller == case["stored_seller"]
        assert reg_row.field_sources["seller"] == case["seller_source"]

    # (e) permitted_power_mw = 0 is always refused on permitted_power_mw.
    zero_refused = client.post(
        sites_url,
        json.dumps(
            _registration_payload(
                name="Zero Power",
                latitude=38.9,
                longitude=31.9,
                permitted_power_mw=0,
            )
        ),
        content_type="application/json",
    )
    assert zero_refused.status_code == 400
    assert "permitted_power_mw" in zero_refused.json().get("fields", {})

    # (f) unlicensed payload passing seller is refused on seller.
    seller_refused = client.post(
        sites_url,
        json.dumps(
            _registration_payload(
                name="Unlicensed Seller",
                latitude=38.95,
                longitude=31.95,
                licence_choice="unlicensed_all_grid",
                seller="incumbent_supplier",
            )
        ),
        content_type="application/json",
    )
    assert seller_refused.status_code == 400
    assert "seller" in seller_refused.json().get("fields", {})

    # (g) All four site_equipment values on both net_export and ac_generation.
    equipment_expectations = (
        ("none", False, False, None, None),
        (
            "storage",
            True,
            False,
            "unsupported_site_equipment",
            "unsupported_site_equipment",
        ),
        (
            "other_generation",
            False,
            True,
            "unsupported_site_equipment",
            None,
        ),
        (
            "both",
            True,
            True,
            "unsupported_site_equipment",
            "unsupported_site_equipment",
        ),
    )
    for idx, (equip, exp_storage, exp_other, net_reason, ac_reason) in enumerate(
        equipment_expectations, start=1
    ):
        net_res = client.post(
            sites_url,
            json.dumps(
                _registration_payload(
                    name=f"Equip Net {equip}",
                    latitude=39.0 + idx * 0.05,
                    longitude=34.0,
                    mount_card="tracker",
                    licence_choice="licensed",
                    seller="self",
                    site_equipment=equip,
                )
            ),
            content_type="application/json",
        )
        assert net_res.status_code == 201, net_res.content
        net_plant = Plant.objects.get(region_id=net_res.json()["id"])
        net_rows = capacity_rows(current_capacity(net_plant.pk))
        assert net_rows[0].storage.present is exp_storage
        assert net_rows[0].other_generation.present is exp_other
        net_expected = layout_refusal(net_rows, "net_export")
        assert (net_expected.value if net_expected is not None else None) == net_reason
        assert layout_codes(net_res.json()["plant"]["parameters"]) == (
            [net_reason] if net_reason else []
        )

        ac_res = client.post(
            sites_url,
            json.dumps(
                _registration_payload(
                    name=f"Equip AC {equip}",
                    latitude=39.0 + idx * 0.05,
                    longitude=34.5,
                    mount_card="roof",
                    direction="south",
                    licence_choice="unlicensed_own_site",
                    seller=None,
                    permitted_power_mw=2.0,
                    zero_export_device="no",
                    site_equipment=equip,
                )
            ),
            content_type="application/json",
        )
        assert ac_res.status_code == 201, ac_res.content
        ac_plant = Plant.objects.get(region_id=ac_res.json()["id"])
        ac_rows = capacity_rows(current_capacity(ac_plant.pk))
        assert ac_rows[0].storage.present is exp_storage
        assert ac_rows[0].other_generation.present is exp_other
        ac_expected = layout_refusal(ac_rows, "ac_generation")
        assert (ac_expected.value if ac_expected is not None else None) == ac_reason
        assert layout_codes(ac_res.json()["plant"]["parameters"]) == (
            [ac_reason] if ac_reason else []
        )

    # (h) Licensed seller = "other" stores seller_other.
    other_seller = client.post(
        sites_url,
        json.dumps(
            _registration_payload(
                name="Other Seller Plant",
                latitude=39.5,
                longitude=34.8,
                seller="other",
                seller_other="Regional bilateral buyer",
            )
        ),
        content_type="application/json",
    )
    assert other_seller.status_code == 201, other_seller.content
    os_plant = Plant.objects.get(region_id=other_seller.json()["id"])
    os_regime = plant_regime(os_plant)
    assert os_regime is not None
    assert os_regime[1][0].seller == "other"
    assert os_regime[1][0].seller_other == "Regional bilateral buyer"

    # (i) "Something else" mount: pending refusal first, then approved in plants_not_forecast_yet.
    other_mount = client.post(
        sites_url,
        json.dumps(
            _registration_payload(
                name="Floating Test Plant",
                latitude=39.6,
                longitude=34.9,
                mount_card="other",
                mount_other="Floating bifacial pontoons",
            )
        ),
        content_type="application/json",
    )
    assert other_mount.status_code == 201, other_mount.content
    om_body = other_mount.json()
    om_plant = Plant.objects.get(region_id=om_body["id"])
    om_rows = capacity_rows(current_capacity(om_plant.pk))
    assert om_rows[0].arrays[0].other_description == "Floating bifacial pontoons"
    assert layout_codes(om_body["plant"]["parameters"]) == ["unsupported_mounting"]

    admin_client, operator = verified_admin()
    PlantRegimeEvidence.objects.create(
        plant=om_plant,
        kind="epdk_licence",
        reference="EU-OTHER-1",
        note="",
        checked_by=operator,
        checked_at=NOW,
    )
    approve_region(operator, om_body["id"], NOW, verified_market_code=False)
    report = delivery_health(NOW)
    assert report.counts["plants_not_forecast_yet"] >= 1
    listing = admin_client.get("/admin/plants/", {"issue": "plants_not_forecast_yet"})
    assert listing.status_code == 200
    assert "Floating Test Plant" in listing.content.decode()
    assert "Floating bifacial pontoons" in listing.content.decode()


def test_preview_policy_isolation_and_no_submission_throttle() -> None:
    tenant_a, _, admin_a, _, viewer_a = _tenant_clients("preview-a")
    tenant_b, _, admin_b, _, _ = _tenant_clients("preview-b")
    preview_url = f"/api/tenants/{tenant_a.pk}/sites/preview/"
    sites_url = f"/api/tenants/{tenant_a.pk}/sites/"
    payload = _registration_payload(
        mount_card="dual_axis", name="Preview Check", latitude=38.4, longitude=32.4
    )

    # (a) Cross-workspace user gets 403 membership_required on preview and send.
    for url in (preview_url, sites_url):
        res = admin_b.post(url, json.dumps(payload), content_type="application/json")
        assert (res.status_code, res.json()["code"]) == (403, "membership_required")

    # (b) Workspace viewer gets 200 on preview and 403 workspace_admin_required on send.
    viewer_preview = viewer_a.post(
        preview_url, json.dumps(payload), content_type="application/json"
    )
    assert viewer_preview.status_code == 200, viewer_preview.content
    preview = viewer_preview.json()
    assert preview["dual_axis_max_tilt"] == 60
    (array,) = preview["arrays"]
    assert array["mount"] == "dual_axis"
    assert array["field_sources"] == dict.fromkeys(
        ("placement", "thermal_class", "gamma_pdc"), "assumed"
    )
    assert all(
        array[key] is None
        for key in ("tilt", "azimuth", "axis_azimuth", "gcr", "max_angle", "backtrack")
    )
    for field, value in (
        ("direction", "east"),
        ("mount_other", "Extra"),
        ("array_overrides", [{"position": 1, "tilt": 30}]),
    ):
        invalid = admin_a.post(
            preview_url, payload | {field: value}, content_type="application/json"
        )
        assert invalid.status_code == 400
        assert field in invalid.json()["fields"]
    viewer_send = viewer_a.post(sites_url, json.dumps(payload), content_type="application/json")
    assert (viewer_send.status_code, viewer_send.json()["code"]) == (
        403,
        "workspace_admin_required",
    )

    # (c) Platform admin outside visit -> 403; visit read-only -> 403 support_read_only;
    #     visit editing on -> 200 preview (0 SupportChange) and 201 send.
    outside_admin_client, _ = verified_admin()
    outside = outside_admin_client.post(
        preview_url, json.dumps(payload), content_type="application/json"
    )
    assert (outside.status_code, outside.json()["code"]) == (403, "membership_required")

    visit_client, visit = operator_in_visit(tenant_a)
    headers = support_headers(visit_client, visit)
    for url in (preview_url, sites_url):
        ro = visit_client.post(
            url, json.dumps(payload), content_type="application/json", headers=headers
        )
        assert (ro.status_code, ro.json()["code"]) == (403, "support_read_only")

    editing_on(visit_client, visit)
    before_changes = SupportChange.objects.filter(visit=visit).count()
    ed_preview = visit_client.post(
        preview_url, json.dumps(payload), content_type="application/json", headers=headers
    )
    assert ed_preview.status_code == 200, ed_preview.content
    assert SupportChange.objects.filter(visit=visit).count() == before_changes

    ed_send = visit_client.post(
        sites_url,
        json.dumps(_registration_payload(name="Support Created", latitude=38.6, longitude=32.6)),
        content_type="application/json",
        headers=headers,
    )
    assert ed_send.status_code == 201, ed_send.content

    # (d) 35 consecutive preview calls do not hit the 30/hour submission throttle.
    for _ in range(35):
        r = admin_a.post(preview_url, json.dumps(payload), content_type="application/json")
        assert r.status_code == 200

    # (e) Preview JSON contains field_sources, measurement_basis, forecast_reasons
    #     and zero "provenance" or internal weather/method names.
    text = viewer_preview.content.decode()
    body = viewer_preview.json()
    assert "field_sources" in body["arrays"][0]
    assert "measurement_basis" in body
    assert "forecast_reasons" in body
    assert "forecast_available" not in body
    assert "provenance" not in text
    for forbidden in ("open_blend", "open-blend", "solcast", "ecmwf", "icon_global", "gfs"):
        assert forbidden not in text.lower()
    assert tenant_b.pk != tenant_a.pk


def test_unknown_export_limit_completed_in_settings_clears_refusal() -> None:
    tenant, _, client, _, _ = _tenant_clients("settings-limit")
    sites_url = f"/api/tenants/{tenant.pk}/sites/"

    # (a) Licensed tracker registered with permitted_power_mw=None -> unsupported_export_limit;
    #     completing with positive export_limit_mw=2.0 in Settings clears refusal.
    created = client.post(
        sites_url,
        json.dumps(
            _registration_payload(
                name="Unknown Limit Tracker",
                latitude=38.3,
                longitude=32.3,
                permitted_power_mw=None,
            )
        ),
        content_type="application/json",
    )
    assert created.status_code == 201, created.content
    site_body = created.json()
    plant_id = site_body["plant"]["id"]
    region_id = site_body["id"]
    assert layout_codes(site_body["plant"]["parameters"]) == ["export_limit_not_known"]
    assert "forecast_available" not in site_body["plant"]["parameters"]

    cap_url = f"/api/tenants/{tenant.pk}/regions/{region_id}/plants/{plant_id}/capacity/"
    corrected = client.post(
        cap_url,
        json.dumps(
            {
                "operation": "correct",
                "revision": 1,
                "entry": 1,
                "first_day": "2025-10-01",
                "dc_capacity_mw": 12.0,
                "export_limit_mw": 2.0,
                "inverter_station_count": None,
            }
        ),
        content_type="application/json",
    )
    assert corrected.status_code == 200, corrected.content
    c_body = corrected.json()
    assert layout_codes(c_body["parameters"]) == []
    assert "forecast_available" not in c_body["parameters"]
    assert c_body["capacity"]["rows"][0]["export_limit_mw"] == 2.0
    assert "export_limit_mw" not in c_body["capacity"]["rows"][0]["field_sources"]

    # Refuses setting export_limit_mw back to 0 or None from workspace.
    for bad_limit in (0, None):
        refused = client.post(
            cap_url,
            json.dumps(
                {
                    "operation": "correct",
                    "revision": 2,
                    "entry": 1,
                    "first_day": "2025-10-01",
                    "dc_capacity_mw": 12.0,
                    "export_limit_mw": bad_limit,
                    "inverter_station_count": None,
                }
            ),
            content_type="application/json",
        )
        assert refused.status_code == 400, (bad_limit, refused.content)

    # (b) A limit typed for an own site stands beside the inverter power assumed from the agreement.
    own_site = client.post(
        sites_url,
        json.dumps(
            _registration_payload(
                name="Own Site Roof",
                latitude=38.35,
                longitude=32.35,
                mount_card="roof",
                direction="south",
                licence_choice="unlicensed_own_site",
                seller=None,
                dc_capacity_mw=1.5,
                permitted_power_mw=1.2,
                zero_export_device="no",
                site_equipment="none",
            )
        ),
        content_type="application/json",
    )
    assert own_site.status_code == 201, own_site.content
    os_body = own_site.json()
    os_plant_id = os_body["plant"]["id"]
    os_region_id = os_body["id"]
    assert layout_codes(os_body["plant"]["parameters"]) == []
    row0 = os_body["plant"]["capacity"]["rows"][0]
    assert row0["export_limit_mw"] is None
    assert row0["inverter_capacity_mw"] == 1.2
    assert row0["field_sources"]["inverter_capacity_mw"] == "assumed"

    os_cap_url = f"/api/tenants/{tenant.pk}/regions/{os_region_id}/plants/{os_plant_id}/capacity/"
    lowered = client.post(
        os_cap_url,
        json.dumps(
            {
                "operation": "correct",
                "revision": 1,
                "entry": 1,
                "first_day": "2025-10-01",
                "dc_capacity_mw": 1.5,
                "export_limit_mw": 1.0,
                "inverter_station_count": None,
            }
        ),
        content_type="application/json",
    )
    assert lowered.status_code == 200, lowered.content
    l_body = lowered.json()
    assert layout_codes(l_body["parameters"]) == ["export_limit_below_inverter_capacity"]
    assert l_body["capacity"]["rows"][0]["inverter_capacity_mw"] == 1.2
    assert "export_limit_mw" not in l_body["capacity"]["rows"][0]["field_sources"]
    assert l_body["capacity"]["rows"][0]["field_sources"]["inverter_capacity_mw"] == "assumed"

    os_plant_url = f"/api/tenants/{tenant.pk}/regions/{os_region_id}/plants/{os_plant_id}/"
    ac_updated = client.put(
        os_plant_url,
        json.dumps(
            {
                "name": "Own Site Roof",
                "production_start": "2025-10-01",
                "measurement_basis": "ac_generation",
                "inverter_capacity_mw": 1.1,
                "expected_revision": l_body["parameters_revision"],
            }
        ),
        content_type="application/json",
    )
    assert ac_updated.status_code == 200, ac_updated.content
    a_body = ac_updated.json()
    assert a_body["capacity"]["rows"][0]["inverter_capacity_mw"] == 1.1
    assert "inverter_capacity_mw" not in a_body["capacity"]["rows"][0]["field_sources"]
    assert "export_limit_mw" not in a_body["capacity"]["rows"][0]["field_sources"]


@pytest.mark.django_db
def test_register_plant_succeeds_without_post_create_callback() -> None:
    from datetime import date

    from pyracast.plants.models import SellerKind
    from pyracast.plants.registration import register_plant
    from pyracast.plants.registration_rules import (
        MountCard,
        RegistrationAnswers,
        RegistrationLicenceChoice,
        SiteEquipmentChoice,
    )

    tenant, user, _, _, _ = _tenant_clients("direct")
    access = WorkspaceMember(user=user)
    plant = register_plant(
        access,
        tenant.pk,
        RegistrationAnswers(
            name="Direct Register",
            mount_card=MountCard.TRACKER,
            licence_choice=RegistrationLicenceChoice.LICENSED,
            seller=SellerKind.SELF,
            dc_capacity_mw=10.0,
            permitted_power_mw=8.0,
            production_start=date(2025, 10, 1),
            site_equipment=SiteEquipmentChoice.NONE,
        ),
        location={"latitude": 37.5, "longitude": 32.5},
    )
    assert plant.name == "Direct Register"
    assert plant.region.name == "Direct Register"


@pytest.mark.django_db
def test_seller_other_over_200_characters_is_refused_without_writing() -> None:
    tenant, _, client, _, _ = _tenant_clients("sellerlen")
    payload = _registration_payload(
        name="Long Seller",
        latitude=38.45,
        longitude=32.45,
        licence_choice="licensed",
        seller="other",
        seller_other="x" * 201,
    )
    preview = client.post(
        f"/api/tenants/{tenant.pk}/sites/preview/",
        json.dumps(payload),
        content_type="application/json",
    )
    assert preview.status_code == 400
    assert "seller_other" in preview.json()["fields"]

    created = client.post(
        f"/api/tenants/{tenant.pk}/sites/",
        json.dumps(payload),
        content_type="application/json",
    )
    assert created.status_code == 400
    assert "seller_other" in created.json()["fields"]
    assert not Region.objects.filter(tenant=tenant).exists()
    assert not Plant.objects.filter(region__tenant=tenant).exists()

    # Exact 200 characters is accepted on preview and creation.
    ok_payload = {**payload, "seller_other": "x" * 200}
    ok_preview = client.post(
        f"/api/tenants/{tenant.pk}/sites/preview/",
        json.dumps(ok_payload),
        content_type="application/json",
    )
    assert ok_preview.status_code == 200
    ok_created = client.post(
        f"/api/tenants/{tenant.pk}/sites/",
        json.dumps(ok_payload),
        content_type="application/json",
    )
    assert ok_created.status_code == 201
    assert ok_created.json()["plant"]["regime"]["rows"][0]["seller_other"] == "x" * 200


@pytest.mark.parametrize(
    ("answers", "limit_mw", "agreement_mw"),
    [
        (
            {"permitted_power_mw": 5.0},
            5.0,
            None,
        ),
        (
            {
                "licence_choice": "unlicensed_own_site",
                "seller": None,
                "permitted_power_mw": 8.0,
                "zero_export_device": "no",
            },
            None,
            8.0,
        ),
        (
            {
                "licence_choice": "unlicensed_own_site",
                "seller": None,
                "permitted_power_mw": 5.0,
                "zero_export_device": "no",
            },
            None,
            5.0,
        ),
        (
            {
                "licence_choice": "unlicensed_own_site",
                "seller": None,
                "permitted_power_mw": None,
                "zero_export_device": "not_sure",
            },
            None,
            None,
        ),
    ],
)
def test_registration_records_the_inverter_power_the_plant_gives(
    monkeypatch: pytest.MonkeyPatch,
    answers: dict[str, Any],
    limit_mw: float | None,
    agreement_mw: float | None,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    tenant, _, client, _, _ = _tenant_clients("inverter")
    payload = json.dumps(
        _registration_payload(dc_capacity_mw=9.0, inverter_capacity_mw=6.0, **answers)
    )

    preview = client.post(
        f"/api/tenants/{tenant.pk}/sites/preview/", payload, content_type="application/json"
    ).json()
    assert preview["inverter_capacity_mw"] == 6.0
    assert preview["inverter_capacity_source"] == "declared"
    assert "inverter_capacity" not in preview["not_known"]
    assert layout_codes(preview) == []

    created = client.post(
        f"/api/tenants/{tenant.pk}/sites/", payload, content_type="application/json"
    )
    assert created.status_code == 201, created.content
    plant = Plant.objects.get(region_id=created.json()["id"])
    row = capacity_rows(current_capacity(plant.pk))[0]
    assert row.inverter_capacity_mw == 6.0
    assert "inverter_capacity_mw" not in row.provenance
    assert row.export_limit_mw == limit_mw
    regime = plant_regime(plant)
    assert regime is not None
    assert regime[1][0].connection_power_mw == agreement_mw


FACTORY_ROOF: dict[str, Any] = {
    "name": "Factory roof",
    "mount_card": "roof",
    "direction": "south",
    "licence_choice": "unlicensed_own_site",
    "seller": None,
    "dc_capacity_mw": 14.6,
    "permitted_power_mw": 11.0,
}


@pytest.mark.parametrize("answer", ["no", "not_sure"])
@pytest.mark.parametrize("corrected_in", ["registration", "settings"])
def test_a_roof_with_more_inverter_power_than_its_agreement_can_be_forecast(
    monkeypatch: pytest.MonkeyPatch, answer: str, corrected_in: str
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    tenant, _, client, _, _ = _tenant_clients("roof")
    answers = {**FACTORY_ROOF, "zero_export_device": answer}
    if corrected_in == "registration":
        answers["inverter_capacity_mw"] = 11.304
    created = client.post(
        f"/api/tenants/{tenant.pk}/sites/",
        json.dumps(_registration_payload(**answers)),
        content_type="application/json",
    )
    assert created.status_code == 201, created.content
    region_id, plant_id = created.json()["id"], created.json()["plant"]["id"]
    if corrected_in == "settings":
        corrected = client.put(
            f"/api/tenants/{tenant.pk}/regions/{region_id}/plants/{plant_id}/",
            json.dumps(
                {
                    "name": "Factory roof",
                    "production_start": "2025-10-01",
                    "measurement_basis": "ac_generation",
                    "inverter_capacity_mw": 11.304,
                    "expected_revision": created.json()["plant"]["parameters_revision"],
                }
            ),
            content_type="application/json",
        )
        assert corrected.status_code == 200, corrected.content

    plant = Plant.objects.get(pk=plant_id)
    rows = capacity_rows(current_capacity(plant.pk))
    assert [(row.inverter_capacity_mw, row.export_limit_mw) for row in rows] == [(11.304, None)]
    assert layout_refusal(rows, "ac_generation") is None
    regime = plant_regime(plant)
    assert regime is not None
    assert regime[1][0].connection_power_mw == 11.0


def test_only_a_factory_can_clear_a_grid_limit_that_no_device_applies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    tenant, _, client, _, _ = _tenant_clients("limit")

    def registered(**answers: Any) -> dict[str, Any]:
        created = client.post(
            f"/api/tenants/{tenant.pk}/sites/",
            json.dumps(_registration_payload(**answers)),
            content_type="application/json",
        )
        assert created.status_code == 201, created.content
        return dict(created.json())

    def limited(site: dict[str, Any], limit: float | None, revision: int) -> Any:
        return client.post(
            f"/api/tenants/{tenant.pk}/regions/{site['id']}/plants/{site['plant']['id']}/capacity/",
            json.dumps(
                {
                    "operation": "correct",
                    "revision": revision,
                    "entry": 1,
                    "first_day": "2025-10-01",
                    "dc_capacity_mw": 14.6,
                    "export_limit_mw": limit,
                    "inverter_station_count": None,
                }
            ),
            content_type="application/json",
        )

    factory = registered(**FACTORY_ROOF, zero_export_device="no", inverter_capacity_mw=11.304)
    stated = limited(factory, 9.0, 1)
    assert layout_codes(stated.json()["parameters"]) == ["export_limit_below_inverter_capacity"]
    assert stated.json()["parameters"]["forecast_reasons"][0]["actor"] == "workspace_admin"
    assert limited(factory, 0.0, 2).status_code == 400
    cleared = limited(factory, None, 2)
    assert cleared.status_code == 200, cleared.content
    assert cleared.json()["capacity"]["rows"][0]["export_limit_mw"] is None
    assert layout_codes(cleared.json()["parameters"]) == []

    blocked = registered(
        **{**FACTORY_ROOF, "name": "Blocked roof", "latitude": 38.7}, zero_export_device="yes"
    )
    for limit in (None, 9.0):
        assert limited(blocked, limit, 1).status_code == 400

    unsure = registered(
        **{**FACTORY_ROOF, "name": "Unsure roof", "latitude": 38.9}, zero_export_device="no"
    )
    raised = limited(unsure, 12.0, 1).json()["capacity"]["rows"][0]
    assert raised["inverter_capacity_mw"] == 12.0
    lowered = limited(unsure, None, 2).json()["capacity"]["rows"][0]
    assert (lowered["inverter_capacity_mw"], lowered["export_limit_mw"]) == (11.0, None)
    assert lowered["field_sources"]["inverter_capacity_mw"] == "assumed"

    licensed = registered(
        name="Licensed plant", latitude=39.1, dc_capacity_mw=14.6, inverter_capacity_mw=11.304
    )
    plant = licensed["plant"]
    moved = client.put(
        f"/api/tenants/{tenant.pk}/regions/{licensed['id']}/plants/{plant['id']}/",
        json.dumps(
            {
                "name": "Licensed plant",
                "production_start": "2025-10-01",
                "measurement_basis": "ac_generation",
                "expected_revision": plant["parameters_revision"],
            }
        ),
        content_type="application/json",
    )
    assert moved.status_code == 200, moved.content
    (below,) = [r for r in moved.json()["parameters"]["forecast_reasons"] if r["first_day"]]
    assert (below["code"], below["actor"]) == ("export_limit_below_inverter_capacity", "none")
    metered_at_grid = registered(name="Licensed", latitude=39.3)
    for site in (licensed, metered_at_grid):
        assert limited(site, None, 1).status_code == 400


def test_registration_refuses_an_inverter_power_of_zero() -> None:
    tenant, _, client, _, _ = _tenant_clients("inverter-zero")
    refused = client.post(
        f"/api/tenants/{tenant.pk}/sites/preview/",
        json.dumps(_registration_payload(inverter_capacity_mw=0)),
        content_type="application/json",
    )
    assert refused.status_code == 400
    assert "inverter_capacity_mw" in refused.json()["fields"]
