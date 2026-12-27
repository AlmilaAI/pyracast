import json
from datetime import date
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.test import Client

from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.forecast_method.method import OPEN_BLEND_V2_MOUNT, OPEN_BLEND_V2_TRACKER
from pyracast.plants.models import (
    MethodIssueStatus,
    MountKind,
    Plant,
    PlantCapacityRow,
    PlantRegimeRow,
)
from pyracast.regions.models import Region
from tests.support.plant_api import layout_codes

pytestmark = pytest.mark.django_db(transaction=True)

TODAY = date(2026, 12, 10)


def _workspace_admin() -> tuple[Tenant, User, Client]:
    tenant = Tenant.objects.create(name="Rules Solar")
    user = User.objects.create(username="rules-admin", email="rules-admin@example.test")
    Membership.objects.create(tenant=tenant, user=user, role=WorkspaceRole.ADMIN)
    client = Client()
    client.force_login(user)
    return tenant, user, client


def _preview_payload(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "name": "South Solar",
        "latitude": 36.0,
        "longitude": 30.0,
        "mount_card": "ground_fixed",
        "direction": "south",
        "licence_choice": "licensed",
        "seller": "self",
        "dc_capacity_mw": 12.0,
        "permitted_power_mw": 10.0,
        "production_start": "2025-10-01",
        "site_equipment": "none",
    }
    base.update(overrides)
    return base


def test_preview_directions_match_fixed_ground_azimuths_in_selection_order() -> None:
    tenant, _, client = _workspace_admin()
    url = f"/api/tenants/{tenant.pk}/sites/preview/"

    def preview(direction: str) -> dict[str, Any]:
        response = client.post(
            url, _preview_payload(direction=direction), content_type="application/json"
        )
        assert response.status_code == 200, response.content
        return dict(response.json())

    directions = preview("south")["directions"]
    assert [item["direction"] for item in directions] == [
        "south",
        "south_east",
        "south_west",
        "east",
        "west",
        "north_east",
        "north_west",
        "north",
    ]
    for item in directions:
        assert preview(item["direction"])["arrays"][0]["azimuth"] == item["azimuth"]


def test_preview_answers_the_assumed_inverter_power_beside_a_declared_one() -> None:
    tenant, _, client = _workspace_admin()
    url = f"/api/tenants/{tenant.pk}/sites/preview/"
    own_site = _preview_payload(
        licence_choice="unlicensed_own_site",
        zero_export_device="no",
        seller=None,
        permitted_power_mw=4.0,
        inverter_capacity_mw=4.5,
    )

    response = client.post(url, own_site, content_type="application/json")
    assert response.status_code == 200, response.content
    assert response.json()["inverter_capacity_mw"] == 4.5
    assert response.json()["assumed_inverter_capacity_mw"] == 4.0

    response = client.post(url, _preview_payload(), content_type="application/json")
    assert response.json()["assumed_inverter_capacity_mw"] is None


def test_mount_card_rules_and_overrides() -> None:
    tenant, _, client = _workspace_admin()
    preview_url = f"/api/tenants/{tenant.pk}/sites/preview/"
    sites_url = f"/api/tenants/{tenant.pk}/sites/"

    def post_preview(**overrides: Any) -> Any:
        return client.post(
            preview_url,
            json.dumps(_preview_payload(**overrides)),
            content_type="application/json",
        )

    # Optimal ground tilt applies only to southern and undeclared directions.
    for direction in ("south", "south_east", "south_west", "not_sure", "several_directions"):
        res_36 = post_preview(mount_card="ground_fixed", direction=direction, latitude=36.0)
        assert res_36.status_code == 200, (direction, res_36.content)
        body_36 = res_36.json()
        assert len(body_36["arrays"]) == 1
        arr = body_36["arrays"][0]
        assert arr["placement"] == "ground"
        assert "placement" not in arr["field_sources"]
        assert arr["mount"] == "fixed"
        assert arr["tilt"] == 30.0
        assert arr["field_sources"]["tilt"] == "assumed"
        if direction in ("not_sure", "several_directions"):
            assert arr["azimuth"] == 180.0
            assert arr["field_sources"]["azimuth"] == "assumed"
            assert layout_codes(body_36) == ["undeclared_array_direction"]
        else:
            assert "azimuth" not in arr["field_sources"]
            assert layout_codes(body_36) == []

        res_42 = post_preview(
            mount_card="ground_fixed", direction=direction, latitude=42.0, longitude=35.0
        )
        assert res_42.status_code == 200, (direction, res_42.content)
        assert res_42.json()["arrays"][0]["tilt"] == 32.0

    # Non-southern declared directions and east-west on land take assumed tilt 10.0.
    for direction in ("east", "west", "north_east", "north_west", "north", "east_west"):
        res = post_preview(mount_card="ground_fixed", direction=direction, latitude=36.0)
        assert res.status_code == 200, (direction, res.content)
        arrays = res.json()["arrays"]
        assert all(a["tilt"] == 10.0 and a["field_sources"]["tilt"] == "assumed" for a in arrays)

    # Roof east-west produces two 50% arrays with semi_integrated ventilation and 10 deg tilt.
    roof_ew = post_preview(mount_card="roof", direction="east_west", latitude=36.0)
    assert roof_ew.status_code == 200, roof_ew.content
    ew_body = roof_ew.json()
    assert len(ew_body["arrays"]) == 2
    assert [a["azimuth"] for a in ew_body["arrays"]] == [90.0, 270.0]
    for arr in ew_body["arrays"]:
        assert arr["dc_share"] == "0.500000"
        assert arr["field_sources"]["dc_share"] == "assumed"
        assert arr["placement"] == "roof"
        assert "placement" not in arr["field_sources"]
        assert arr["mount"] == "fixed"
        assert arr["tilt"] == 10.0
        assert arr["field_sources"]["tilt"] == "assumed"
        assert "azimuth" not in arr["field_sources"]
        assert arr["thermal_class"] == "semi_integrated"
        assert arr["field_sources"]["thermal_class"] == "assumed"
        assert arr["gamma_pdc"] == -0.0035
        assert arr["field_sources"]["gamma_pdc"] == "assumed"
    assert layout_codes(ew_body) == []

    # Tracker matches OPEN_BLEND_V2_TRACKER with all tracker parameters assumed and eligible.
    tracker = post_preview(mount_card="tracker", direction=None)
    assert tracker.status_code == 200, tracker.content
    tracker_body = tracker.json()
    assert len(tracker_body["arrays"]) == 1
    t_arr = tracker_body["arrays"][0]
    assert t_arr["mount"] == MountKind.SINGLE_AXIS
    assert t_arr["placement"] == "ground"
    assert t_arr["axis_azimuth"] == OPEN_BLEND_V2_MOUNT.axis_azimuth
    assert t_arr["gcr"] == OPEN_BLEND_V2_MOUNT.gcr
    assert t_arr["max_angle"] == OPEN_BLEND_V2_MOUNT.max_angle
    assert t_arr["backtrack"] == OPEN_BLEND_V2_MOUNT.backtrack
    assert t_arr["gamma_pdc"] == OPEN_BLEND_V2_TRACKER.gamma_pdc
    assert t_arr["thermal_class"] == "freestanding"
    for key in (
        "placement",
        "axis_azimuth",
        "gcr",
        "max_angle",
        "backtrack",
        "gamma_pdc",
        "thermal_class",
    ):
        assert t_arr["field_sources"][key] == "assumed"
    assert layout_codes(tracker_body) == []

    # Tracker array_overrides are refused with HTTP 400 on array_overrides and write nothing.
    tracker_override_preview = post_preview(
        mount_card="tracker",
        direction=None,
        array_overrides=[{"position": 1, "max_angle": 60.0}],
    )
    assert tracker_override_preview.status_code == 400
    assert "array_overrides" in tracker_override_preview.json().get("fields", {})

    tracker_override_site = client.post(
        sites_url,
        json.dumps(
            _preview_payload(
                mount_card="tracker",
                direction=None,
                array_overrides=[{"position": 1, "max_angle": 60.0}],
            )
        ),
        content_type="application/json",
    )
    assert tracker_override_site.status_code == 400
    assert "array_overrides" in tracker_override_site.json().get("fields", {})
    assert not Region.objects.filter(tenant=tenant).exists()
    assert not Plant.objects.filter(region__tenant=tenant).exists()
    assert not PlantCapacityRow.objects.filter(capacity__plant__region__tenant=tenant).exists()
    assert not PlantRegimeRow.objects.filter(regime__plant__region__tenant=tenant).exists()

    # Something else mount writes one MountKind.OTHER array with unsupported_mounting.
    other = post_preview(
        mount_card="other",
        direction=None,
        mount_other="  Floating bifacial  ",
    )
    assert other.status_code == 200, other.content
    other_body = other.json()
    assert len(other_body["arrays"]) == 1
    o_arr = other_body["arrays"][0]
    assert o_arr["mount"] == MountKind.OTHER
    assert o_arr["other_description"] == "Floating bifacial"
    assert o_arr["dc_share"] == "1.000000"
    assert o_arr["tilt"] is None
    assert o_arr["azimuth"] is None
    assert o_arr["gamma_pdc"] is None
    assert o_arr["thermal_class"] is None
    assert o_arr["field_sources"] == {"placement": "assumed"}
    assert layout_codes(other_body) == ["unsupported_mounting"]

    # Overriding roof tilt and assumed azimuth clears both assumed marks and restores eligibility.
    overridden = post_preview(
        mount_card="roof",
        direction="not_sure",
        array_overrides=[{"position": 1, "tilt": 18.0, "azimuth": 135.0}],
    )
    assert overridden.status_code == 200, overridden.content
    ov_body = overridden.json()
    ov_arr = ov_body["arrays"][0]
    assert ov_arr["tilt"] == 18.0
    assert ov_arr["azimuth"] == 135.0
    assert "tilt" not in ov_arr["field_sources"]
    assert "azimuth" not in ov_arr["field_sources"]
    assert layout_codes(ov_body) == []

    # Invalid fixed/roof override bounds, tracker-only keys, and unknown positions return HTTP 400.
    for bad_override in (
        [{"position": 1, "tilt": 95.0}],
        [{"position": 1, "gcr": 0.5}],
        [{"position": 9, "tilt": 20.0}],
    ):
        refused = post_preview(mount_card="roof", direction="south", array_overrides=bad_override)
        assert refused.status_code == 400, (bad_override, refused.content)


def test_pure_registration_rules_and_edge_validations() -> None:
    from dataclasses import replace
    from decimal import Decimal

    from django.contrib.auth.models import User

    from pyracast.accounts.authorization import Member
    from pyracast.errors import DomainError
    from pyracast.plants.capacity import Values
    from pyracast.plants.models import ArrayPlacement, ThermalClass
    from pyracast.plants.registration import register_plant
    from pyracast.plants.registration_rules import (
        ArrayOverride,
        MountCard,
        PanelDirection,
        RegistrationAnswers,
        RegistrationLicenceChoice,
        RegistrationWarning,
        SiteEquipmentChoice,
        apply_array_overrides,
        build_registration,
        equipment_presence,
        optimal_ground_tilt,
        prefill_ground_fixed,
        prefill_other,
        prefill_roof,
        prefill_tracker,
    )

    assert optimal_ground_tilt(36.0) == 30.0
    assert optimal_ground_tilt(42.0) == 32.0
    with pytest.raises(DomainError):
        optimal_ground_tilt(-5.0)
    with pytest.raises(DomainError):
        optimal_ground_tilt(95.0)

    assert equipment_presence(SiteEquipmentChoice.NONE) == (False, False)
    assert equipment_presence(SiteEquipmentChoice.STORAGE) == (True, False)
    assert equipment_presence(SiteEquipmentChoice.OTHER_GENERATION) == (False, True)
    assert equipment_presence(SiteEquipmentChoice.BOTH) == (True, True)
    with pytest.raises(DomainError):
        equipment_presence("unknown")

    with pytest.raises(DomainError):
        prefill_roof("invalid", 38.0)
    with pytest.raises(DomainError):
        prefill_ground_fixed("invalid", 38.0)
    with pytest.raises(DomainError):
        prefill_other("   ")

    roof_ew = prefill_roof(PanelDirection.EAST_WEST, 38.0)
    assert len(roof_ew) == 2
    adjusted = apply_array_overrides(
        roof_ew,
        [
            ArrayOverride(
                position=1,
                dc_share=Decimal("0.600000"),
                placement=ArrayPlacement.GROUND,
                tilt=15.0,
                azimuth=100.0,
                gamma_pdc=-0.004,
                thermal_class=ThermalClass.INSULATED,
            ),
            ArrayOverride(position=2, dc_share=Decimal("0.400000")),
        ],
    )
    assert adjusted[0].dc_share == Decimal("0.600000")
    assert adjusted[0].placement == ArrayPlacement.GROUND
    assert adjusted[0].thermal_class == ThermalClass.INSULATED
    assert adjusted[0].provenance == {}

    # Override error branches
    for bad in (
        [ArrayOverride(position=1, dc_share=Decimal("0.700000"))],
        [ArrayOverride(position=1, dc_share=Decimal("0.000000"))],
        [ArrayOverride(position=1, placement="floating")],
        [ArrayOverride(position=1, tilt=-1.0)],
        [ArrayOverride(position=1, azimuth=360.0)],
        [ArrayOverride(position=1, gamma_pdc=0.0)],
        [ArrayOverride(position=1, thermal_class="unknown")],
        [ArrayOverride(position=1, tilt=10.0), ArrayOverride(position=1, tilt=12.0)],
    ):
        with pytest.raises(DomainError):
            apply_array_overrides(roof_ew, bad)

    with pytest.raises(DomainError):
        apply_array_overrides(prefill_tracker(38.0), [ArrayOverride(position=1, tilt=15.0)])

    base_answers = RegistrationAnswers(
        name="Test",
        mount_card=MountCard.TRACKER,
        licence_choice=RegistrationLicenceChoice.LICENSED,
        seller="self",
        dc_capacity_mw=1200.0,
        permitted_power_mw=1300.0,
        production_start=date(2025, 10, 1),
        site_equipment=SiteEquipmentChoice.NONE,
    )
    built = build_registration(base_answers, latitude=38.0, today=TODAY)
    assert RegistrationWarning.DC_CAPACITY_HIGH in built.warnings
    assert RegistrationWarning.EXPORT_LIMIT_ABOVE_PANELS in built.warnings
    for licence, dc_mw, warned in (
        (RegistrationLicenceChoice.LICENSED, 1000.0, False),
        (RegistrationLicenceChoice.LICENSED, 900.0, False),
        (RegistrationLicenceChoice.UNLICENSED_ALL_GRID, 900.0, True),
        (RegistrationLicenceChoice.UNLICENSED_ALL_GRID, 25.0, False),
    ):
        sized = replace(
            base_answers,
            licence_choice=licence,
            seller="self" if licence == RegistrationLicenceChoice.LICENSED else None,
            dc_capacity_mw=dc_mw,
            permitted_power_mw=None,
        )
        warnings = build_registration(sized, latitude=38.0, today=TODAY).warnings
        assert (RegistrationWarning.DC_CAPACITY_HIGH in warnings) is warned
    from pyracast.method_forecasts.readiness import (
        PlantReadinessInput,
        forecast_reasons_for_state,
        registration_forecast_reasons,
    )
    from pyracast.plants.layout import layout_refusal

    assert not any(
        r.first_day for r in registration_forecast_reasons(built, timezone_name="Europe/Istanbul")
    )

    multi_refusal = build_registration(
        RegistrationAnswers(
            name="Unknown Roof",
            mount_card=MountCard.ROOF,
            direction=PanelDirection.NOT_SURE,
            licence_choice=RegistrationLicenceChoice.UNLICENSED_OWN_SITE,
            dc_capacity_mw=1.2,
            permitted_power_mw=None,
            zero_export_device="no",
            production_start=date(2025, 10, 1),
            site_equipment=SiteEquipmentChoice.STORAGE,
        ),
        latitude=38.0,
        today=TODAY,
    )
    assert (
        layout_refusal((multi_refusal.candidate_row,), multi_refusal.measurement_basis)
        == MethodIssueStatus.UNDECLARED_ARRAY_DIRECTION
    )
    assert [
        r.code
        for r in registration_forecast_reasons(multi_refusal, timezone_name="Europe/Istanbul")
    ] == [
        "missing_inverter_capacity",
        "undeclared_array_direction",
        "no_production_data",
        "unsupported_site_equipment",
    ]

    net_multi = build_registration(
        RegistrationAnswers(
            name="Other Net",
            mount_card=MountCard.OTHER,
            mount_other="Floating array",
            licence_choice=RegistrationLicenceChoice.LICENSED,
            seller="self",
            dc_capacity_mw=5.0,
            permitted_power_mw=None,
            production_start=date(2025, 10, 1),
            site_equipment=SiteEquipmentChoice.BOTH,
        ),
        latitude=38.0,
        today=TODAY,
    )
    assert [
        r.code for r in registration_forecast_reasons(net_multi, timezone_name="Europe/Istanbul")
    ] == [
        "export_limit_not_known",
        "no_production_data",
        "unsupported_mounting",
        "unsupported_site_equipment",
    ]

    ac_zero = build_registration(
        RegistrationAnswers(
            name="Zero Export Roof",
            mount_card=MountCard.ROOF,
            direction=PanelDirection.NOT_SURE,
            licence_choice=RegistrationLicenceChoice.UNLICENSED_OWN_SITE,
            dc_capacity_mw=1.2,
            permitted_power_mw=None,
            zero_export_device="yes",
            production_start=date(2025, 10, 1),
            site_equipment=SiteEquipmentChoice.NONE,
        ),
        latitude=38.0,
        today=TODAY,
    )
    assert [
        r.code for r in registration_forecast_reasons(ac_zero, timezone_name="Europe/Istanbul")
    ] == [
        "missing_inverter_capacity",
        "undeclared_array_direction",
        "no_production_data",
        "export_limit_zero",
    ]

    assert (
        forecast_reasons_for_state(
            PlantReadinessInput(
                timezone_name="Europe/Istanbul", measurement_basis="net_export", rows=()
            )
        )
        == ()
    )

    # Cross-field refusal checks
    invalid_variants: list[dict[str, Any]] = [
        dict(mount_card="bogus"),
        dict(licence_choice="bogus"),
        dict(dc_capacity_mw=0.0),
        dict(permitted_power_mw=0.0),
        dict(production_start=date(2027, 1, 1)),
        dict(mount_card=MountCard.ROOF, direction=None),
        dict(mount_card=MountCard.ROOF, direction=PanelDirection.SOUTH, mount_other="extra"),
        dict(mount_card=MountCard.TRACKER, direction=PanelDirection.SOUTH),
        dict(mount_card=MountCard.TRACKER, mount_other="extra"),
        dict(
            mount_card=MountCard.TRACKER,
            array_overrides=(ArrayOverride(position=1, tilt=10.0),),
        ),
        dict(mount_card=MountCard.OTHER, direction=PanelDirection.SOUTH, mount_other="x"),
        dict(
            mount_card=MountCard.OTHER,
            mount_other="x",
            array_overrides=(ArrayOverride(position=1, tilt=10.0),),
        ),
        dict(zero_export_device="no"),
        dict(seller="self", seller_other="unexpected"),
        dict(
            licence_choice=RegistrationLicenceChoice.UNLICENSED_ALL_GRID,
            seller=None,
            seller_other="nope",
        ),
        dict(
            licence_choice=RegistrationLicenceChoice.UNLICENSED_ALL_GRID,
            seller=None,
            zero_export_device="no",
        ),
        dict(
            licence_choice=RegistrationLicenceChoice.UNLICENSED_OWN_SITE,
            seller=None,
            zero_export_device=None,
        ),
    ]
    for changes in invalid_variants:
        with pytest.raises(DomainError):
            build_registration(replace(base_answers, **changes), latitude=38.0, today=TODAY)

    # Empty arrays or missing mounting rejected by Values; check_initial_regime seller_other rules.
    from pyracast.plants.regime import InitialRegime, check_initial_regime

    with pytest.raises(DomainError):
        Values(export_limit_mw=1.0, dc_capacity_mw=2.0, mounting_type=None, arrays=())
    with pytest.raises(DomainError):
        Values(export_limit_mw=1.0, dc_capacity_mw=2.0, mounting_type=None, arrays=None)
    with pytest.raises(DomainError):
        check_initial_regime(
            InitialRegime(licence_kind="licensed", seller="other", seller_other="   ")
        )
    with pytest.raises(DomainError):
        check_initial_regime(
            InitialRegime(licence_kind="licensed", seller="self", seller_other="unexpected")
        )
    with pytest.raises(ValueError, match="Specify exactly one"):
        register_plant(Member(User(pk=1)), 1, base_answers)
    with pytest.raises(ValueError, match="Specify exactly one"):
        register_plant(
            Member(User(pk=1)),
            1,
            base_answers,
            location={"latitude": 38.0, "longitude": 32.0},
            region_id=1,
        )
