from datetime import date
from decimal import Decimal

import pytest
from django.urls import reverse

from pyracast.accounts.authorization import Member, Platform
from pyracast.db import provenance_check
from pyracast.epias import EpiasCall, EpiasError
from pyracast.errors import DomainError
from pyracast.forecast_method.contract import PlantFacts, Site
from pyracast.metering.plausibility import refuse_implausible_energy
from pyracast.method_forecasts.capacity_save import revise_plant_declaration, save_capacity
from pyracast.method_forecasts.inputs import WeatherSite, _plant_in_service
from pyracast.openmeteo.access import Mode
from pyracast.plants.capacity import (
    Add,
    CapacityArray,
    CapacityConflictError,
    CapacityStation,
    Correct,
    DeclareLayout,
    Delete,
    OtherGenerationSpec,
    Row,
    StorageSpec,
    Values,
    assumed_array_for_mounting,
    capacity_rows,
    check_rows,
    current_capacity,
    declare_capacity,
    reconcile_station_ac,
    record_capacity,
)
from pyracast.plants.layout import (
    layout_refusal,
    method_serves_plant,
    simple_assumed_mounting,
    unserved_plant_ids,
    unserved_region_ids,
)
from pyracast.plants.models import (
    CapacityOrigin,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    MountKind,
    Plant,
    PlantCapacity,
    PlantCapacityArray,
    PlantCapacityRow,
)
from pyracast.plants.parameters import declared_parameters
from pyracast.plants.serializers import PlantOutput
from pyracast.regions.models import RegionStatus
from pyracast.regions.templatetags.capacity_format import layout_summary
from tests.support.admin_setup import submitted_plant
from tests.support.api import verified_admin
from tests.support.domain import NOW, make_system
from tests.support.method_issues import enroll
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)


def _base_post(**overrides: str) -> dict[str, str]:
    data = {
        "expected_revision": "1",
        "export_limit_mode": "value",
        "export_limit_mw": "100",
        "inverter_capacity_mw": "",
        "storage_present": "no",
        "storage_power_mw": "",
        "storage_energy_mwh": "",
        "storage_coupling": "",
        "storage_charges_from_grid": "",
        "storage_in_licence": "",
        "storage_in_market_unit": "",
        "other_generation_present": "no",
        "other_generation_kind": "",
        "other_generation_power_mw": "",
        "other_generation_in_licence": "",
        "other_generation_in_market_unit": "",
        "arrays-TOTAL_FORMS": "1",
        "arrays-INITIAL_FORMS": "1",
        "arrays-MIN_NUM_FORMS": "1",
        "arrays-MAX_NUM_FORMS": "100",
        "arrays-0-dc_share": "1",
        "arrays-0-placement": "ground",
        "arrays-0-mount": "fixed",
        "arrays-0-tilt": "30",
        "arrays-0-azimuth": "180",
        "arrays-0-axis_azimuth": "",
        "arrays-0-gcr": "",
        "arrays-0-max_angle": "",
        "arrays-0-backtrack": "",
        "arrays-0-other_description": "",
        "arrays-0-bifacial": "",
        "arrays-0-bifaciality": "",
        "arrays-0-gamma_pdc": "-0.0035",
        "arrays-0-thermal_class": "freestanding",
        "stations-TOTAL_FORMS": "0",
        "stations-INITIAL_FORMS": "0",
        "stations-MIN_NUM_FORMS": "0",
        "stations-MAX_NUM_FORMS": "100",
    }
    data.update(overrides)
    return data


def test_layout_page_handles_missing_entry_and_formset_additions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    client, _ = verified_admin()

    missing = client.get(reverse("admin:workspace_plant_layout", args=(system.region.pk, 999)))
    assert missing.status_code == 404

    url = reverse("admin:workspace_plant_layout", args=(system.region.pk, 1))
    added_array = client.post(url, _base_post(form_action="add_array"))
    assert added_array.status_code == 200
    assert b'name="arrays-TOTAL_FORMS" value="2"' in added_array.content

    added_station = client.post(url, _base_post(form_action="add_station"))
    assert added_station.status_code == 200
    assert b'name="stations-TOTAL_FORMS" value="1"' in added_station.content
    assert b'name="stations-0-number" value="1"' in added_station.content

    # GET after saving zero and unknown export limits exercises initial_row_data branches.
    save_capacity(
        Platform(system.admin),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        1,
        DeclareLayout(
            entry=1,
            export_limit_mw=0.0,
            inverter_capacity_mw=None,
            arrays=(
                CapacityArray(
                    dc_share=Decimal("1"),
                    placement="ground",
                    mount=MountKind.FIXED,
                    tilt=30.0,
                    azimuth=180.0,
                ),
            ),
            stations=(),
            storage=StorageSpec(),
            other_generation=OtherGenerationSpec(),
        ),
    )
    zero_page = client.get(url)
    assert zero_page.status_code == 200
    assert zero_page.context["form"]["export_limit_mode"].value() == "zero"

    save_capacity(
        Platform(system.admin),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        2,
        DeclareLayout(
            entry=1,
            export_limit_mw=None,
            inverter_capacity_mw=None,
            arrays=(
                CapacityArray(
                    dc_share=Decimal("1"),
                    placement="ground",
                    mount=MountKind.FIXED,
                    tilt=30.0,
                    azimuth=180.0,
                ),
            ),
            stations=(),
            storage=StorageSpec(),
            other_generation=OtherGenerationSpec(),
        ),
    )
    unknown_page = client.get(url)
    assert unknown_page.status_code == 200
    assert unknown_page.context["form"]["export_limit_mode"].value() == "unknown"


def test_layout_form_rejects_invalid_array_station_and_equipment_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _ = make_plant(monkeypatch)
    client, _ = verified_admin()
    url = reverse("admin:workspace_plant_layout", args=(system.region.pk, 1))

    row_error_cases: list[tuple[dict[str, str], tuple[str, ...]]] = [
        ({"export_limit_mode": "value", "export_limit_mw": ""}, ("export_limit_mw",)),
        ({"storage_present": "no", "storage_power_mw": "10"}, ("storage_power_mw",)),
        ({"storage_present": "no", "storage_energy_mwh": "20"}, ("storage_energy_mwh",)),
        ({"storage_present": "no", "storage_coupling": "ac"}, ("storage_coupling",)),
        (
            {"storage_present": "no", "storage_charges_from_grid": "yes"},
            ("storage_charges_from_grid",),
        ),
        ({"storage_present": "no", "storage_in_licence": "no"}, ("storage_in_licence",)),
        ({"storage_present": "no", "storage_in_market_unit": "yes"}, ("storage_in_market_unit",)),
        (
            {"other_generation_present": "no", "other_generation_kind": "Wind"},
            ("other_generation_kind",),
        ),
        (
            {"other_generation_present": "no", "other_generation_power_mw": "5"},
            ("other_generation_power_mw",),
        ),
        (
            {"other_generation_present": "no", "other_generation_in_licence": "yes"},
            ("other_generation_in_licence",),
        ),
        (
            {"other_generation_present": "no", "other_generation_in_market_unit": "no"},
            ("other_generation_in_market_unit",),
        ),
    ]
    for overrides, expected_fields in row_error_cases:
        response = client.post(url, _base_post(**overrides))
        assert response.status_code == 400, (overrides, response.status_code)
        assert set(response.context["form"].errors.keys()) == set(expected_fields), (
            overrides,
            response.context["form"].errors,
        )

    array_error_cases: list[tuple[dict[str, str], tuple[str, ...]]] = [
        ({"arrays-0-tilt": "95", "arrays-0-azimuth": "360"}, ("tilt", "azimuth")),
        (
            {
                "arrays-0-mount": "other",
                "arrays-0-tilt": "",
                "arrays-0-azimuth": "",
                "arrays-0-other_description": "",
            },
            ("other_description",),
        ),
        ({"arrays-0-bifacial": "no", "arrays-0-bifaciality": "0.7"}, ("bifaciality",)),
    ]
    for overrides, expected_fields in array_error_cases:
        response = client.post(url, _base_post(**overrides))
        assert response.status_code == 400, (overrides, response.status_code)
        assert not response.context["form"].errors, response.context["form"].errors
        assert set(response.context["array_formset"].forms[0].errors.keys()) == set(
            expected_fields
        ), (overrides, response.context["array_formset"].forms[0].errors)

    gap_stations = client.post(
        url,
        _base_post(
            **{
                "stations-TOTAL_FORMS": "1",
                "stations-INITIAL_FORMS": "0",
                "stations-0-number": "2",
                "stations-0-name": "Gap",
                "stations-0-ac_capacity_mw": "",
                "stations-0-inverter_make": "",
            }
        ),
    )
    assert gap_stations.status_code == 400
    assert not gap_stations.context["form"].errors
    assert gap_stations.context["station_formset"].non_form_errors()

    baseline = client.post(url, _base_post())
    assert baseline.status_code == 302, baseline.content


def test_check_rows_rejects_zero_dc_share_array() -> None:
    row = Row(
        1,
        date(2026, 1, 1),
        10.0,
        12.0,
        arrays=(
            CapacityArray(
                dc_share=Decimal("1.000000"),
                placement="ground",
                mount=MountKind.FIXED,
                tilt=30.0,
                azimuth=180.0,
            ),
            CapacityArray(
                dc_share=Decimal("0.000000"),
                placement="ground",
                mount=MountKind.FIXED,
                tilt=20.0,
                azimuth=180.0,
            ),
        ),
    )
    with pytest.raises(DomainError) as refused:
        check_rows((row,), date(2026, 6, 1), date(2026, 1, 1))
    assert refused.value.field == "arrays"


def test_layout_predicates_and_summary_template_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert layout_refusal((), "net_export") == MethodIssueStatus.FACTS_INCOMPLETE
    assert simple_assumed_mounting(()) is None

    bare_system = make_system(approved=True, label="bare")
    bare_plant = Plant.objects.create(region=bare_system.region, name="Bare")
    assert not method_serves_plant(bare_plant)
    assert PlantOutput().get_parameters(bare_plant) is None
    assert bare_plant.pk not in unserved_plant_ids(Plant.objects.filter(pk=bare_plant.pk))
    assert bare_system.region.pk not in unserved_region_ids(Plant.objects.filter(pk=bare_plant.pk))

    system, plant = make_plant(monkeypatch)
    assert plant.pk in unserved_plant_ids(Plant.objects.filter(pk=plant.pk))
    assert system.region.pk in unserved_region_ids(Plant.objects.filter(pk=plant.pk))

    empty_row = Row(1, date(2026, 1, 1), 10.0, 12.0)
    assert layout_summary(empty_row) == "—"

    equipped_row = Row(
        1,
        date(2026, 1, 1),
        10.0,
        12.0,
        arrays=(
            CapacityArray(
                dc_share=Decimal("1"),
                placement="ground",
                mount=MountKind.FIXED,
                tilt=30.0,
                azimuth=180.0,
            ),
        ),
        storage=StorageSpec(present=True),
        other_generation=OtherGenerationSpec(present=True, kind="Wind"),
    )
    summary = layout_summary(equipped_row)
    assert "Fixed" in summary
    assert "Storage" in summary
    assert "Other generation" in summary

    # Confirm capacity row and array records exist before the test finishes.
    assert PlantCapacity.objects.filter(plant=plant).exists()
    assert PlantCapacityRow.objects.filter(capacity__plant=plant).exists()
    assert PlantCapacityArray.objects.filter(row__capacity__plant=plant).exists()

    with pytest.raises(ValueError, match="at least one allowed field name"):
        provenance_check(())

    other_with_desc = Row(
        1,
        date(2026, 1, 1),
        10.0,
        12.0,
        arrays=(
            CapacityArray(
                dc_share=Decimal("1"),
                placement="ground",
                mount=MountKind.OTHER,
                other_description="Fence",
            ),
        ),
    )
    assert layout_summary(other_with_desc) == "Other: Fence"
    other_without_desc = Row(
        1,
        date(2026, 1, 1),
        10.0,
        12.0,
        arrays=(
            CapacityArray(
                dc_share=Decimal("1"),
                placement="ground",
                mount=MountKind.OTHER,
                other_description="",
            ),
        ),
    )
    assert layout_summary(other_without_desc) == "Other"
    multi_array = Row(
        1,
        date(2026, 1, 1),
        10.0,
        12.0,
        arrays=(
            CapacityArray(
                dc_share=Decimal("0.5"),
                placement="roof",
                mount=MountKind.FIXED,
                tilt=20.0,
                azimuth=90.0,
            ),
            CapacityArray(
                dc_share=Decimal("0.5"),
                placement="roof",
                mount=MountKind.FIXED,
                tilt=20.0,
                azimuth=270.0,
            ),
        ),
    )
    assert layout_summary(multi_array) == "2 arrays"

    tracker_array = (assumed_array_for_mounting("tracking"),)
    assert (
        layout_refusal((Row(1, date(2026, 1, 1), 0.0, 12.0, arrays=tracker_array),), "net_export")
        == MethodIssueStatus.UNSUPPORTED_EXPORT_LIMIT
    )
    assert (
        layout_refusal(
            (
                Row(
                    1,
                    date(2026, 1, 1),
                    10.0,
                    12.0,
                    arrays=tracker_array,
                    storage=StorageSpec(present=True),
                ),
            ),
            "net_export",
        )
        == MethodIssueStatus.UNSUPPORTED_SITE_EQUIPMENT
    )


def test_layout_form_and_view_edge_branches_and_provenance_preservation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    client, _ = verified_admin()
    url = reverse("admin:workspace_plant_layout", args=(system.region.pk, 1))

    # Positive export limit GET hits initial_row_data value branch.
    initial_page = client.get(url)
    assert initial_page.status_code == 200
    assert initial_page.context["form"]["export_limit_mode"].value() == "value"

    # Bad TOTAL_FORMS on add_array and save exercises ValueError fallbacks.
    bad_expand = client.post(
        url, _base_post(**{"arrays-TOTAL_FORMS": "bad", "form_action": "add_array"})
    )
    assert bad_expand.status_code == 200
    bad_total = client.post(url, _base_post(**{"arrays-TOTAL_FORMS": "bad"}))
    assert bad_total.status_code == 400

    # Custom single-axis draft is served; storage=yes draft on net_export warns not_forecast_yet.
    non_v2_tracker = client.post(
        url,
        _base_post(
            **{
                "arrays-0-mount": "single_axis",
                "arrays-0-tilt": "",
                "arrays-0-azimuth": "",
                "arrays-0-axis_azimuth": "180",
                "arrays-0-gcr": "0.5",
                "arrays-0-max_angle": "55",
                "arrays-0-backtrack": "yes",
                "storage_present": "",
            }
        ),
    )
    assert non_v2_tracker.status_code == 400
    assert non_v2_tracker.context["not_forecast_yet"] is False

    storage_draft = client.post(
        url,
        _base_post(
            **{
                "storage_present": "yes",
                "storage_power_mw": "0",
            }
        ),
    )
    assert storage_draft.status_code == 400
    assert storage_draft.context["not_forecast_yet"] is True
    assert "storage_power_mw" in storage_draft.context["form"].errors

    # Missing export_limit_mode, non-positive AC, missing mount, invalid single_axis, invalid gamma.
    for overrides in (
        {"export_limit_mode": ""},
        {"inverter_capacity_mw": "0"},
        {"arrays-0-mount": ""},
        {
            "arrays-0-mount": "single_axis",
            "arrays-0-tilt": "",
            "arrays-0-azimuth": "",
            "arrays-0-axis_azimuth": "400",
            "arrays-0-gcr": "0",
            "arrays-0-max_angle": "95",
            "arrays-0-backtrack": "",
        },
        {"arrays-0-gamma_pdc": "0.01"},
        {"arrays-0-DELETE": "on"},
        {"arrays-0-dc_share": "0"},
        {
            "arrays-TOTAL_FORMS": "2",
            "arrays-INITIAL_FORMS": "1",
            "arrays-0-dc_share": "0.4",
            "arrays-1-dc_share": "0.4",
            "arrays-1-placement": "ground",
            "arrays-1-mount": "fixed",
            "arrays-1-tilt": "30",
            "arrays-1-azimuth": "180",
        },
        {"arrays-0-dc_share": "", "arrays-0-array_dc_mw": "0"},
        {"arrays-0-dc_share": "", "arrays-0-array_dc_mw": "50"},
        {"arrays-0-dc_share": "", "arrays-0-array_dc_mw": ""},
        {
            "stations-TOTAL_FORMS": "1",
            "stations-INITIAL_FORMS": "0",
            "stations-0-number": "1",
            "stations-0-name": "Bad",
            "stations-0-ac_capacity_mw": "-5",
            "stations-0-inverter_make": "",
        },
    ):
        resp = client.post(url, _base_post(**overrides))
        assert resp.status_code == 400, (overrides, resp.status_code)

    # More than 100 stations hits BaseStationFormSet max-count validation.
    too_many_stations: dict[str, str] = {
        "stations-TOTAL_FORMS": "101",
        "stations-INITIAL_FORMS": "0",
        "stations-MAX_NUM_FORMS": "200",
    }
    for idx in range(101):
        too_many_stations[f"stations-{idx}-number"] = "1"
        too_many_stations[f"stations-{idx}-name"] = ""
        too_many_stations[f"stations-{idx}-ac_capacity_mw"] = ""
        too_many_stations[f"stations-{idx}-inverter_make"] = ""
    assert client.post(url, _base_post(**too_many_stations)).status_code == 400

    # Save with deleted extra array/station + storage=yes + provenance, then GET & re-POST to keep
    # assumed/derived provenance across row, array and station levels.
    rev = current_capacity(plant.pk).revision
    record_capacity(
        plant,
        (
            Row(
                1,
                capacity_rows(current_capacity(plant.pk))[0].first_day,
                100.0,
                130.0,
                1,
                inverter_capacity_mw=100.0,
                arrays=(
                    CapacityArray(
                        dc_share=Decimal("1"),
                        placement="ground",
                        mount=MountKind.FIXED,
                        tilt=30.0,
                        azimuth=180.0,
                        gamma_pdc=-0.0035,
                        thermal_class="freestanding",
                        provenance={"tilt": "assumed", "dc_share": "derived"},
                    ),
                ),
                stations=(
                    CapacityStation(
                        number=1,
                        name="Inv 1",
                        ac_capacity_mw=100.0,
                        inverter_make="SMA",
                        provenance={"name": "assumed", "ac_capacity_mw": "derived"},
                    ),
                ),
                storage=StorageSpec(present=True, power_mw=5.0),
                other_generation=OtherGenerationSpec(present=False),
                provenance={
                    "dc_capacity_mw": "assumed",
                    "export_limit_mw": "assumed",
                    "inverter_capacity_mw": "derived",
                },
            ),
        ),
        actor=system.admin,
        revision=rev + 1,
        recorded_at=NOW,
        origin=CapacityOrigin.PLATFORM,
    )
    get_saved = client.get(url)
    assert get_saved.status_code == 200
    assert get_saved.context["form"]["storage_present"].value() == "yes"
    assert get_saved.context["form"]["other_generation_present"].value() == "no"

    rev = current_capacity(plant.pk).revision
    resave = client.post(
        url,
        _base_post(
            **{
                "expected_revision": str(rev),
                "inverter_capacity_mw": "100",
                "storage_present": "yes",
                "storage_power_mw": "5",
                "other_generation_present": "no",
                "assumed_fields": "export_limit_mw",
                "derived_fields": "inverter_capacity_mw",
                "arrays-TOTAL_FORMS": "2",
                "arrays-INITIAL_FORMS": "1",
                "arrays-0-assumed_fields": "tilt",
                "arrays-0-derived_fields": "dc_share",
                "arrays-1-dc_share": "0.5",
                "arrays-1-placement": "ground",
                "arrays-1-mount": "fixed",
                "arrays-1-tilt": "20",
                "arrays-1-azimuth": "180",
                "arrays-1-DELETE": "on",
                "stations-TOTAL_FORMS": "2",
                "stations-INITIAL_FORMS": "1",
                "stations-0-number": "1",
                "stations-0-name": "Inv 1",
                "stations-0-ac_capacity_mw": "100",
                "stations-0-inverter_make": "SMA",
                "stations-0-assumed_fields": "name",
                "stations-0-derived_fields": "ac_capacity_mw",
                "stations-1-number": "2",
                "stations-1-name": "Removed",
                "stations-1-ac_capacity_mw": "",
                "stations-1-inverter_make": "",
                "stations-1-DELETE": "on",
            }
        ),
    )
    assert resave.status_code == 302, resave.content
    (preserved,) = capacity_rows(current_capacity(plant.pk))
    assert preserved.provenance == {
        "dc_capacity_mw": "assumed",
        "export_limit_mw": "assumed",
        "inverter_capacity_mw": "derived",
    }
    assert preserved.arrays[0].provenance == {"dc_share": "derived", "tilt": "assumed"}
    assert preserved.stations[0].provenance == {"ac_capacity_mw": "derived", "name": "assumed"}

    # Posting to layout page on a suspended plant hits ValidationError handling.
    system.region.status = RegionStatus.SUSPENDED
    system.region.save(update_fields=("status",))
    blocked = client.post(
        url, _base_post(expected_revision=str(current_capacity(plant.pk).revision))
    )
    assert blocked.status_code == 400
    assert blocked.context["has_errors"] is True


def test_capacity_save_and_check_edge_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    # reconcile_station_ac keeps partial AC and matching AC sum intact.
    partial = (
        CapacityStation(number=1, ac_capacity_mw=50.0),
        CapacityStation(number=2, ac_capacity_mw=None),
    )
    assert reconcile_station_ac(partial, 100.0) == partial
    matching = (
        CapacityStation(number=1, ac_capacity_mw=60.0),
        CapacityStation(number=2, ac_capacity_mw=40.0),
    )
    assert reconcile_station_ac(matching, 100.0) == matching

    fixed_array = (assumed_array_for_mounting("fixed"),)
    with pytest.raises(DomainError) as before_prod:
        check_rows(
            (Row(1, date(2025, 12, 31), 10.0, 12.0, arrays=fixed_array),),
            date(2026, 6, 1),
            date(2026, 1, 1),
        )
    assert before_prod.value.field == "first_day"
    with pytest.raises(DomainError) as bad_export:
        check_rows(
            (Row(1, date(2026, 1, 1), -1.0, 10.0, arrays=fixed_array),),
            date(2026, 6, 1),
            date(2026, 1, 1),
        )
    assert bad_export.value.field == "export_limit_mw"
    with pytest.raises(DomainError) as bad_ac:
        check_rows(
            (Row(1, date(2026, 1, 1), 10.0, 12.0, inverter_capacity_mw=0.0, arrays=fixed_array),),
            date(2026, 6, 1),
            date(2026, 1, 1),
        )
    assert bad_ac.value.field == "inverter_capacity_mw"
    with pytest.raises(DomainError) as bad_declare:
        declare_capacity(
            system.member,
            plant,
            system.region,
            Values(0.0, 12.0),
            date(2026, 1, 1),
            origin=CapacityOrigin.WORKSPACE,
        )
    assert bad_declare.value.field == "export_limit_mw"

    # Workspace admin cannot execute DeclareLayout.
    declare_op = DeclareLayout(
        entry=1,
        export_limit_mw=100.0,
        inverter_capacity_mw=None,
        arrays=fixed_array,
        stations=(),
        storage=StorageSpec(),
        other_generation=OtherGenerationSpec(),
    )
    with pytest.raises(DomainError):
        save_capacity(
            Member(system.member), system.tenant.pk, system.region.pk, plant.pk, 1, declare_op
        )

    # DeclareLayout with unknown entry raises field="entry".
    with pytest.raises(DomainError) as unknown_entry:
        save_capacity(
            Platform(system.admin),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            1,
            DeclareLayout(
                entry=99,
                export_limit_mw=100.0,
                inverter_capacity_mw=None,
                arrays=fixed_array,
                stations=(),
                storage=StorageSpec(),
                other_generation=OtherGenerationSpec(),
            ),
        )
    assert unknown_entry.value.field == "entry"

    # DeclareLayout targeting an entry deleted after the read revision raises CapacityConflictError.
    save_capacity(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        1,
        Add(Row(0, date(2027, 1, 1), 100.0, 140.0)),
    )
    save_capacity(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        2,
        Delete(2),
    )
    with pytest.raises(CapacityConflictError):
        save_capacity(
            Platform(system.admin),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            2,
            DeclareLayout(
                entry=2,
                export_limit_mw=90.0,
                inverter_capacity_mw=None,
                arrays=fixed_array,
                stations=(),
                storage=StorageSpec(),
                other_generation=OtherGenerationSpec(),
            ),
        )

    # Platform admin can correct a pending plant's earliest row without supplying arrays.
    pending_sys = make_system(label="pending-cap")
    pending_plant = submitted_plant(pending_sys)
    (pending_row,) = capacity_rows(current_capacity(pending_plant.pk))
    save_capacity(
        Platform(pending_sys.admin),
        pending_sys.tenant.pk,
        pending_sys.region.pk,
        pending_plant.pk,
        1,
        Correct(Row(pending_row.entry, pending_row.first_day, 3.5, 4.5)),
    )
    (corrected_pending,) = capacity_rows(current_capacity(pending_plant.pk))
    assert (corrected_pending.export_limit_mw, corrected_pending.dc_capacity_mw) == (3.5, 4.5)
    assert corrected_pending.arrays == pending_row.arrays

    # Bare plant without declaration raises CONFIGURATION_UNAVAILABLE.
    bare_sys = make_system(approved=True, label="bare-cap")
    bare_plant = Plant.objects.create(region=bare_sys.region, name="Bare")
    with pytest.raises(DomainError) as no_cfg:
        save_capacity(
            Member(bare_sys.member),
            bare_sys.tenant.pk,
            bare_sys.region.pk,
            bare_plant.pk,
            1,
            Delete(1),
        )
    assert no_cfg.value.code == "configuration_unavailable"

    # Suspended plant refuses revise_plant_declaration.
    params = declared_parameters(plant)
    assert params is not None
    system.region.status = RegionStatus.SUSPENDED
    system.region.save(update_fields=("status",))
    with pytest.raises(DomainError) as blocked_rev:
        revise_plant_declaration(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            params,
            inverter_capacity_mw=120.0,
        )
    assert blocked_rev.value.code == "plant_edit_blocked"


def test_not_forecast_yet_reasons_plausibility_and_method_export_limit_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    served_sys, served_plant = make_plant(monkeypatch, mounting_type="tracking", label="served")
    served_facts = enroll(served_sys, served_plant, monkeypatch, at=NOW)
    MethodIssue.objects.create(
        plant=served_plant,
        configuration=served_plant.current_configuration,
        facts=served_facts,
        capacity=current_capacity(served_plant.pk),
        version="open-blend-v4",
        slot_at=NOW,
        reference_at=NOW,
        target_date=NOW.date(),
        cutoff_at=NOW,
        issued_at=NOW,
        mode="paid",
        origin=MethodIssueOrigin.LIVE,
        status=MethodIssueStatus.ISSUED,
        payloads={},
        steps=[],
        outage_scenarios={},
        inputs={},
    )
    make_plant(monkeypatch, mounting_type="fixed", label="fixed-unserved")
    zero_sys, zero_plant = make_plant(monkeypatch, mounting_type="tracking", label="zero-export")
    equip_sys, equip_plant = make_plant(monkeypatch, mounting_type="tracking", label="with-storage")

    tracker_array = (assumed_array_for_mounting("tracking"),)
    save_capacity(
        Platform(zero_sys.admin),
        zero_sys.tenant.pk,
        zero_sys.region.pk,
        zero_plant.pk,
        1,
        DeclareLayout(
            entry=1,
            export_limit_mw=0.0,
            inverter_capacity_mw=None,
            arrays=tracker_array,
            stations=(),
            storage=StorageSpec(present=False),
            other_generation=OtherGenerationSpec(present=False),
        ),
    )
    save_capacity(
        Platform(equip_sys.admin),
        equip_sys.tenant.pk,
        equip_sys.region.pk,
        equip_plant.pk,
        1,
        DeclareLayout(
            entry=1,
            export_limit_mw=100.0,
            inverter_capacity_mw=None,
            arrays=tracker_array,
            stations=(),
            storage=StorageSpec(present=True, power_mw=5.0),
            other_generation=OtherGenerationSpec(present=False),
        ),
    )

    client, _ = verified_admin()
    listing = client.get("/admin/plants/?issue=plants_not_forecast_yet")
    assert listing.status_code == 200
    body = listing.content.decode()
    assert served_sys.region.name not in body
    assert "Fixed array direction is assumed. Declare the direction the panels face." in body
    assert "From 23 October 2025: Export limit is zero." in body
    assert "Storage is behind the measured meter." in body

    # Plausibility falls back to physical ceiling (DC or min(DC, AC)) when export_limit_mw == 0.
    zero_cfg = zero_plant.current_configuration
    assert zero_cfg is not None
    call = EpiasCall.REALTIME_GENERATION
    refuse_implausible_energy(zero_cfg, ((NOW, Decimal("1300")),), call)
    with pytest.raises(EpiasError):
        refuse_implausible_energy(zero_cfg, ((NOW, Decimal("1301")),), call)

    save_capacity(
        Platform(zero_sys.admin),
        zero_sys.tenant.pk,
        zero_sys.region.pk,
        zero_plant.pk,
        2,
        DeclareLayout(
            entry=1,
            export_limit_mw=0.0,
            inverter_capacity_mw=90.0,
            arrays=tracker_array,
            stations=(),
            storage=StorageSpec(present=False),
            other_generation=OtherGenerationSpec(present=False),
        ),
    )
    refuse_implausible_energy(zero_cfg, ((NOW, Decimal("900")),), call)
    with pytest.raises(EpiasError):
        refuse_implausible_energy(zero_cfg, ((NOW, Decimal("901")),), call)

    # _plant_in_service refuses a capacity row with export_limit_mw <= 0.
    zero_cap = current_capacity(zero_plant.pk)
    zero_facts = enroll(zero_sys, zero_plant, monkeypatch, at=NOW)
    site = WeatherSite(
        plant=PlantFacts(
            site=Site(
                latitude=zero_sys.region.latitude,
                longitude=zero_sys.region.longitude,
                altitude_m=1000,
            ),
            timezone=zero_sys.region.timezone,
            facts_by_date=(),
            layouts_by_date=(),
        ),
        facts=zero_facts,
        capacity=zero_cap,
        slot=NOW,
        mode=Mode.PAID,
        measurement_basis="net_export",
    )
    with pytest.raises(ValueError, match="positive export limit"):
        _plant_in_service(site, ())
