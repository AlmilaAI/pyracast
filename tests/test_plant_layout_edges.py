from datetime import date
from decimal import Decimal

import pytest
from django.urls import reverse

from pyracast.accounts.authorization import Platform
from pyracast.method_forecasts.capacity_save import save_capacity
from pyracast.plants.capacity import (
    CapacityArray,
    DeclareLayout,
    OtherGenerationSpec,
    Row,
    StorageSpec,
)
from pyracast.plants.layout import (
    layout_refusal,
    method_serves_plant,
    simple_assumed_mounting,
    unserved_plant_ids,
    unserved_region_ids,
)
from pyracast.plants.models import (
    MethodIssueStatus,
    MountKind,
    Plant,
    PlantCapacity,
    PlantCapacityArray,
    PlantCapacityRow,
)
from pyracast.regions.templatetags.capacity_format import layout_summary
from tests.support.api import verified_admin
from tests.support.domain import make_system
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)


def _base_post(**overrides: str) -> dict[str, str]:
    data = {
        "expected_revision": "1",
        "export_limit_mode": "value",
        "export_limit_mw": "100",
        "inverter_capacity_mw": "",
        "storage_present": "unknown",
        "storage_power_mw": "",
        "storage_energy_mwh": "",
        "storage_coupling": "",
        "storage_charges_from_grid": "unknown",
        "storage_in_licence": "unknown",
        "storage_in_market_unit": "unknown",
        "other_generation_present": "unknown",
        "other_generation_kind": "",
        "other_generation_power_mw": "",
        "other_generation_in_licence": "unknown",
        "other_generation_in_market_unit": "unknown",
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
        "arrays-0-backtrack": "unknown",
        "arrays-0-other_description": "",
        "arrays-0-bifacial": "unknown",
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
    system, _plant = make_plant(monkeypatch)
    client, _ = verified_admin()
    url = reverse("admin:workspace_plant_layout", args=(system.region.pk, 1))

    cases = [
        # Missing positive export limit when mode is value
        {"export_limit_mode": "value", "export_limit_mw": ""},
        # Non-contiguous station numbers (2 without 1)
        {
            "stations-TOTAL_FORMS": "1",
            "stations-INITIAL_FORMS": "0",
            "stations-0-number": "2",
            "stations-0-name": "Gap",
            "stations-0-ac_capacity_mw": "",
            "stations-0-inverter_make": "",
        },
        # Fixed array with out-of-range tilt and azimuth
        {"arrays-0-tilt": "95", "arrays-0-azimuth": "360"},
        # Other mount without description
        {
            "arrays-0-mount": "other",
            "arrays-0-tilt": "",
            "arrays-0-azimuth": "",
            "arrays-0-other_description": "",
        },
        # Bifaciality without bifacial=yes
        {"arrays-0-bifacial": "no", "arrays-0-bifaciality": "0.7"},
        # Storage detail filled while storage_present=no
        {"storage_present": "no", "storage_power_mw": "10"},
        # Other generation detail filled while other_generation_present=no
        {"other_generation_present": "no", "other_generation_kind": "Wind"},
    ]
    for overrides in cases:
        response = client.post(url, _base_post(**overrides))
        assert response.status_code == 400, (overrides, response.status_code)


def test_layout_predicates_and_summary_template_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert layout_refusal(()) == MethodIssueStatus.FACTS_INCOMPLETE
    assert simple_assumed_mounting(()) is None

    bare_system = make_system(approved=True, label="bare")
    bare_plant = Plant.objects.create(region=bare_system.region, name="Bare")
    assert not method_serves_plant(bare_plant)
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
