from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.apps import apps
from django.test import Client
from django.urls import reverse
from django.utils import translation

from pyracast.accounts.authorization import Platform
from pyracast.errors import DomainError
from pyracast.incidents.detection_state import OutageDetectionScan
from pyracast.method_forecasts.capacity_save import save_capacity
from pyracast.method_forecasts.runtime import refusal
from pyracast.orchestration.delivery_health import check as health_check
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.plants.capacity import (
    Add,
    Correct,
    Delete,
    Row,
    capacity_rows,
    current_capacity,
    first_difference,
    plant_capacity,
    with_latest_capacity,
)
from pyracast.plants.layout import method_serves_plant
from pyracast.plants.models import MethodIssueStatus, Plant, PlantCapacity
from pyracast.platform_admin.layout_forms import ArrayPowerField
from tests.support.admin_setup import admin_system, submitted_plant
from tests.support.api import verified_admin
from tests.support.delivery_health import dispatched, recent_forecast
from tests.support.domain import NOW
from tests.support.method_issues import enroll, neutral_plant
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)


def _layout_payload(
    *,
    expected_revision: int,
    export_limit_mode: str = "value",
    export_limit_mw: str = "100",
    inverter_capacity_mw: str = "",
    storage_present: str = "no",
    other_generation_present: str = "no",
    arrays: list[dict[str, str]],
    stations: list[dict[str, str]] | None = None,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    stations = stations or []
    data: dict[str, str] = {
        "expected_revision": str(expected_revision),
        "export_limit_mode": export_limit_mode,
        "export_limit_mw": export_limit_mw,
        "inverter_capacity_mw": inverter_capacity_mw,
        "storage_present": storage_present,
        "other_generation_present": other_generation_present,
        "arrays-TOTAL_FORMS": str(len(arrays)),
        "arrays-INITIAL_FORMS": str(len(arrays)),
        "arrays-MIN_NUM_FORMS": "1",
        "arrays-MAX_NUM_FORMS": "100",
        "stations-TOTAL_FORMS": str(len(stations)),
        "stations-INITIAL_FORMS": str(len(stations)),
        "stations-MIN_NUM_FORMS": "0",
        "stations-MAX_NUM_FORMS": "100",
        "form_action": "save",
    }
    for index, array in enumerate(arrays):
        for key, value in array.items():
            data[f"arrays-{index}-{key}"] = value
    for index, station in enumerate(stations):
        for key, value in station.items():
            data[f"stations-{index}-{key}"] = value
    if extra:
        data.update(extra)
    return data


def test_console_declares_six_face_roof_with_hamilton_shares_and_zero_export(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    workspace_client = Client()
    workspace_client.force_login(system.member)
    corr = workspace_client.post(
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/capacity/",
        {
            "operation": "correct",
            "revision": 1,
            "entry": 1,
            "first_day": "2025-10-23",
            "dc_capacity_mw": 6.0,
            "export_limit_mw": 5.0,
            "inverter_station_count": None,
        },
        content_type="application/json",
    )
    assert corr.status_code == 200, corr.content

    admin_client, _ = verified_admin()
    url = reverse("admin:workspace_plant_layout", args=(system.region.pk, 1))
    arrays = [
        {
            "array_dc_mw": "1.0",
            "placement": "roof",
            "mount": "fixed",
            "tilt": str(10 + idx * 5),
            "azimuth": str(90 + idx * 30),
        }
        for idx in range(6)
    ]
    response = admin_client.post(
        url,
        _layout_payload(
            expected_revision=2,
            export_limit_mode="zero",
            export_limit_mw="",
            storage_present="no",
            other_generation_present="no",
            arrays=arrays,
        ),
    )
    assert response.status_code == 302, response.content

    latest = current_capacity(plant.pk)
    assert latest.revision == 3
    (row,) = latest.rows.all()
    row_obj: Any = row
    assert row_obj.export_limit_mw == 0.0
    assert row_obj.storage_present is False
    assert row_obj.other_generation_present is False
    array_name = "PlantCapacityArray"
    array_model: Any = apps.get_model("plants", array_name)
    stored_arrays = list(array_model._default_manager.filter(row=row).order_by("position"))
    assert len(stored_arrays) == 6
    shares = [a.dc_share for a in stored_arrays]
    assert shares == [
        Decimal("0.166667"),
        Decimal("0.166667"),
        Decimal("0.166667"),
        Decimal("0.166667"),
        Decimal("0.166666"),
        Decimal("0.166666"),
    ]
    assert sum(shares, Decimal(0)) == Decimal("1.000000")
    assert all(a.provenance["dc_share"] == "derived" for a in stored_arrays)
    assert all(a.thermal_class == "semi_integrated" for a in stored_arrays)
    assert all(a.provenance["thermal_class"] == "assumed" for a in stored_arrays)


def test_console_declares_dual_axis_storage_other_gen_and_stations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    admin_client, _ = verified_admin()
    url = reverse("admin:workspace_plant_layout", args=(system.region.pk, 1))

    missing_presence = admin_client.post(
        url,
        _layout_payload(
            expected_revision=1,
            export_limit_mode="unknown",
            export_limit_mw="",
            storage_present="",
            other_generation_present="",
            arrays=[{"dc_share": "1", "placement": "ground", "mount": "dual_axis"}],
        ),
    )
    assert missing_presence.status_code == 400
    assert b"Choose yes or no." in missing_presence.content

    mismatch = admin_client.post(
        url,
        _layout_payload(
            expected_revision=1,
            export_limit_mode="value",
            export_limit_mw="100",
            inverter_capacity_mw="100",
            storage_present="no",
            other_generation_present="no",
            arrays=[{"dc_share": "1", "placement": "ground", "mount": "dual_axis"}],
            stations=[
                {"number": "1", "name": "S1", "ac_capacity_mw": "40", "inverter_make": "SMA"},
                {"number": "2", "name": "S2", "ac_capacity_mw": "40", "inverter_make": "SMA"},
            ],
        ),
    )
    assert mismatch.status_code == 400
    assert b"must match declared inverter capacity" in mismatch.content

    saved = admin_client.post(
        url,
        _layout_payload(
            expected_revision=1,
            export_limit_mode="unknown",
            export_limit_mw="",
            inverter_capacity_mw="90",
            storage_present="yes",
            other_generation_present="yes",
            arrays=[{"dc_share": "1", "placement": "ground", "mount": "dual_axis"}],
            stations=[
                {"number": "1", "name": "North", "ac_capacity_mw": "30", "inverter_make": "SMA"},
                {"number": "2", "name": "Center", "ac_capacity_mw": "30", "inverter_make": "SMA"},
                {"number": "3", "name": "South", "ac_capacity_mw": "30", "inverter_make": "Huawei"},
            ],
            extra={
                "storage_power_mw": "10",
                "storage_energy_mwh": "20",
                "storage_coupling": "ac",
                "storage_charges_from_grid": "",
                "storage_in_licence": "yes",
                "storage_in_market_unit": "no",
                "other_generation_kind": "Gas engine",
                "other_generation_power_mw": "5",
                "other_generation_in_licence": "no",
                "other_generation_in_market_unit": "",
            },
        ),
    )
    assert saved.status_code == 302, saved.content

    latest = current_capacity(plant.pk)
    assert latest.revision == 2
    (row,) = latest.rows.all()
    row_obj: Any = row
    assert row_obj.export_limit_mw is None
    assert row_obj.inverter_capacity_mw == 90.0
    assert row_obj.inverter_station_count == 3
    assert row_obj.storage_present is True
    assert row_obj.storage_power_mw == 10.0
    assert row_obj.storage_energy_mwh == 20.0
    assert row_obj.storage_coupling == "ac"
    assert row_obj.storage_charges_from_grid is None
    assert row_obj.other_generation_present is True
    assert row_obj.other_generation_kind == "Gas engine"
    assert row_obj.other_generation_power_mw == 5.0

    stale = admin_client.post(
        url,
        _layout_payload(
            expected_revision=1,
            export_limit_mode="zero",
            export_limit_mw="",
            storage_present="no",
            other_generation_present="no",
            arrays=[{"dc_share": "1", "placement": "ground", "mount": "dual_axis"}],
        ),
    )
    assert stale.status_code in (400, 409)
    assert PlantCapacity.objects.filter(plant=plant).count() == 2


def test_console_refuses_dc_and_first_day_changes_on_approved_plant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    admin_client, operator = verified_admin()
    url = reverse("admin:workspace_plant_layout", args=(system.region.pk, 1))

    for forbidden in ({"dc_capacity_mw": "150"}, {"first_day": "2026-01-01"}):
        response = admin_client.post(
            url,
            _layout_payload(
                expected_revision=1,
                storage_present="no",
                other_generation_present="no",
                arrays=[{"dc_share": "1", "placement": "ground", "mount": "dual_axis"}],
                extra=forbidden,
            ),
        )
        assert response.status_code == 400
    assert PlantCapacity.objects.filter(plant=plant).count() == 1

    for op in (
        Add(Row(0, date(2026, 6, 1), 100.0, 140.0)),
        Correct(Row(1, date(2025, 10, 23), 100.0, 140.0)),
        Delete(1),
    ):
        with pytest.raises(DomainError) as refused:
            save_capacity(
                Platform(operator),
                system.tenant.pk,
                system.region.pk,
                plant.pk,
                1,
                op,
            )
        assert refused.value.code == "invalid_request"
    assert PlantCapacity.objects.filter(plant=plant).count() == 1


def test_unchanged_layout_save_makes_no_revision_across_both_read_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    admin_client, _ = verified_admin()
    url = reverse("admin:workspace_plant_layout", args=(system.region.pk, 1))
    three_arrays = [
        {
            "dc_share": "0.333334",
            "placement": "roof",
            "mount": "fixed",
            "tilt": "20",
            "azimuth": "90",
            "gamma_pdc": "-0.0035",
            "thermal_class": "semi_integrated",
        },
        {
            "dc_share": "0.333333",
            "placement": "roof",
            "mount": "fixed",
            "tilt": "25",
            "azimuth": "180",
            "gamma_pdc": "-0.0035",
            "thermal_class": "semi_integrated",
        },
        {
            "dc_share": "0.333333",
            "placement": "roof",
            "mount": "fixed",
            "tilt": "20",
            "azimuth": "270",
            "gamma_pdc": "-0.0035",
            "thermal_class": "semi_integrated",
        },
    ]
    payload = _layout_payload(
        expected_revision=1,
        export_limit_mode="value",
        export_limit_mw="100",
        inverter_capacity_mw="110",
        storage_present="no",
        other_generation_present="no",
        arrays=three_arrays,
        stations=[
            {"number": "1", "name": "Inv A", "ac_capacity_mw": "110", "inverter_make": "SMA"}
        ],
    )
    assert admin_client.post(url, payload).status_code == 302
    assert PlantCapacity.objects.filter(plant=plant).count() == 2

    annotated = with_latest_capacity(Plant.objects.filter(pk=plant.pk)).get()
    rev_subquery, rows_subquery = plant_capacity(annotated)
    orm_cap = current_capacity(plant.pk)
    rows_orm = capacity_rows(orm_cap)
    assert rev_subquery == orm_cap.revision == 2
    assert rows_subquery == rows_orm

    repeat = admin_client.post(url, {**payload, "expected_revision": "2"})
    assert repeat.status_code == 302
    assert PlantCapacity.objects.filter(plant=plant).count() == 2

    cfg = plant.current_configuration
    assert cfg is not None
    scan = OutageDetectionScan.objects.create(
        plant=plant,
        configuration=cfg,
        next_scan_at=NOW,
        processed_through=NOW.date() - timedelta(days=2),
        checkpoint={"detector": {"healthy_through": "2026-11-06"}},
    )
    edited_arrays = [dict(a) for a in three_arrays]
    edited_arrays[0]["tilt"] = "22"
    edited = admin_client.post(
        url,
        _layout_payload(
            expected_revision=2,
            export_limit_mode="value",
            export_limit_mw="100",
            inverter_capacity_mw="110",
            storage_present="no",
            other_generation_present="no",
            arrays=edited_arrays,
            stations=[
                {
                    "number": "1",
                    "name": "Inv A renamed",
                    "ac_capacity_mw": "110",
                    "inverter_make": "SMA",
                }
            ],
        ),
    )
    assert edited.status_code == 302
    assert PlantCapacity.objects.filter(plant=plant).count() == 3
    rows_after = capacity_rows(current_capacity(plant.pk))
    assert first_difference(rows_orm, rows_after) is None
    scan.refresh_from_db()
    assert scan.processed_through == NOW.date() - timedelta(days=2)


def test_other_mount_saves_warns_before_save_refuses_forecast_and_lists_in_delivery_health(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch, at=NOW - timedelta(days=1))
    dispatched(NOW)
    recent_forecast(system, NOW)
    admin_client, _ = verified_admin()
    latest = current_capacity(plant.pk)
    entry = latest.rows.order_by("first_day").first()
    assert entry is not None
    url = reverse("admin:workspace_plant_layout", args=(system.region.pk, entry.entry))

    bad = admin_client.post(
        url,
        _layout_payload(
            expected_revision=latest.revision,
            storage_present="no",
            other_generation_present="no",
            arrays=[
                {
                    "dc_share": "1",
                    "placement": "ground",
                    "mount": "other",
                    "other_description": "   ",
                }
            ],
        ),
    )
    assert bad.status_code == 400
    assert b"Enter a short description of the mount." in bad.content
    assert b"not forecast yet" in bad.content.lower()

    sentence = "East-west vertical bifacial fence panels."
    saved = admin_client.post(
        url,
        _layout_payload(
            expected_revision=latest.revision,
            storage_present="no",
            other_generation_present="no",
            arrays=[
                {
                    "dc_share": "1",
                    "placement": "ground",
                    "mount": "other",
                    "other_description": sentence,
                }
            ],
        ),
    )
    assert saved.status_code == 302, saved.content
    updated_cap = current_capacity(plant.pk)
    assert (
        refusal(plant.current_configuration, updated_cap, facts, system.region, NOW.date())
        == MethodIssueStatus.UNSUPPORTED_MOUNTING
    )

    item = health_check("plants_not_forecast_yet")
    assert item.alarm is False
    report = delivery_health(NOW)
    assert report.counts["plants_not_forecast_yet"] == 1
    assert report.healthy is True

    listing = admin_client.get("/admin/plants/?issue=plants_not_forecast_yet")
    assert listing.status_code == 200
    body = listing.content.decode()
    assert sentence in body
    assert plant.name in body


def test_console_defaults_blank_gamma_pdc_on_tracker_and_keeps_dual_axis_and_other_blank(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    admin_client, _ = verified_admin()
    url = reverse("admin:workspace_plant_layout", args=(system.region.pk, 1))
    tracker_array = {
        "dc_share": "1",
        "placement": "ground",
        "mount": "single_axis",
        "axis_azimuth": "180",
        "gcr": "0.45",
        "max_angle": "55",
        "backtrack": "yes",
        "gamma_pdc": "",
        "thermal_class": "",
    }

    draft_check = admin_client.post(
        url,
        _layout_payload(
            expected_revision=1,
            storage_present="",
            other_generation_present="no",
            arrays=[tracker_array],
        ),
    )
    assert draft_check.status_code == 400
    assert draft_check.context["not_forecast_yet"] is False

    saved = admin_client.post(
        url,
        _layout_payload(
            expected_revision=1,
            storage_present="no",
            other_generation_present="no",
            arrays=[tracker_array],
        ),
    )
    assert saved.status_code == 302, saved.content
    (row,) = capacity_rows(current_capacity(plant.pk))
    assert row.arrays[0].gamma_pdc == -0.0035
    assert row.arrays[0].provenance["gamma_pdc"] == "assumed"
    assert row.arrays[0].thermal_class == "freestanding"
    assert row.arrays[0].provenance["thermal_class"] == "assumed"
    assert method_serves_plant(with_latest_capacity(Plant.objects.filter(pk=plant.pk)).get())

    for mount, extra_fields in (
        ("dual_axis", {}),
        ("other", {"other_description": "Vertical bifacial fence."}),
    ):
        rev = current_capacity(plant.pk).revision
        resp = admin_client.post(
            url,
            _layout_payload(
                expected_revision=rev,
                storage_present="no",
                other_generation_present="no",
                arrays=[
                    {
                        "dc_share": "1",
                        "placement": "ground",
                        "mount": mount,
                        "gamma_pdc": "",
                        "thermal_class": "",
                        **extra_fields,
                    }
                ],
            ),
        )
        assert resp.status_code == 302, resp.content
        (updated_row,) = capacity_rows(current_capacity(plant.pk))
        assert updated_row.arrays[0].gamma_pdc is None
        assert updated_row.arrays[0].thermal_class is None
        assert "gamma_pdc" not in updated_row.arrays[0].provenance
        assert "thermal_class" not in updated_row.arrays[0].provenance


@pytest.mark.parametrize(
    ("export_limit_mode", "expected_export_limit"),
    [("zero", 0.0), ("unknown", None)],
)
def test_pending_plant_details_preserves_custom_layout_and_zero_or_unknown_export_limit(
    export_limit_mode: str,
    expected_export_limit: float | None,
) -> None:
    system = admin_system()
    plant = submitted_plant(system)
    admin_client, _ = verified_admin()
    layout_url = reverse("admin:workspace_plant_layout", args=(system.region.pk, 1))
    saved_layout = admin_client.post(
        layout_url,
        _layout_payload(
            expected_revision=1,
            export_limit_mode=export_limit_mode,
            export_limit_mw="",
            storage_present="no",
            other_generation_present="no",
            arrays=[
                {
                    "dc_share": "0.600000",
                    "placement": "roof",
                    "mount": "fixed",
                    "tilt": "20",
                    "azimuth": "90",
                },
                {
                    "dc_share": "0.400000",
                    "placement": "roof",
                    "mount": "fixed",
                    "tilt": "20",
                    "azimuth": "270",
                },
            ],
        ),
    )
    assert saved_layout.status_code == 302, saved_layout.content

    details_url = reverse("admin:workspace_plant_details", args=(system.region.pk,))
    page = admin_client.get(details_url)
    assert page.status_code == 200
    form = page.context["form"]
    assert "export_limit_mw" not in form.fields
    assert "mounting_type" not in form.fields

    post_data = {
        name: "" if form[name].value() is None else form[name].value() for name in form.fields
    }
    post_data["name"] = f"Renamed {export_limit_mode}"
    post_data["dc_capacity_mw"] = "140"
    post_data["reason"] = ""
    response = admin_client.post(details_url, post_data)
    assert response.status_code == 302, response.content

    plant.refresh_from_db()
    assert plant.name == f"Renamed {export_limit_mode}"
    (row,) = capacity_rows(current_capacity(plant.pk))
    assert row.export_limit_mw == expected_export_limit
    assert row.dc_capacity_mw == 140.0
    assert len(row.arrays) == 2
    assert [a.azimuth for a in row.arrays] == [90.0, 270.0]


@pytest.mark.parametrize("language", ["en", "tr"])
def test_layout_powers_that_can_mean_two_numbers_are_refused_once_in_both_languages(
    monkeypatch: pytest.MonkeyPatch, language: str
) -> None:
    system, plant = make_plant(monkeypatch)
    admin_client, _ = verified_admin()
    response = admin_client.post(
        reverse("admin:workspace_plant_layout", args=(system.region.pk, 1)),
        _layout_payload(
            expected_revision=1,
            export_limit_mw="1.200",
            inverter_capacity_mw="1,200",
            arrays=[
                {
                    "array_dc_mw": "130.000",
                    "placement": "ground",
                    "mount": "fixed",
                    "tilt": "30",
                    "azimuth": "180",
                }
            ],
            stations=[{"number": "1", "ac_capacity_mw": "1.250"}],
        ),
    )
    assert response.status_code == 400
    context = response.context
    errors = [
        context["form"].errors["export_limit_mw"],
        context["form"].errors["inverter_capacity_mw"],
        context["array_formset"].forms[0].errors["array_dc_mw"],
        context["station_formset"].forms[0].errors["ac_capacity_mw"],
    ]
    values = (
        ("1.200", "1200", "1.2"),
        ("1,200", "1200", "1,2"),
        ("130.000", "130000", "130"),
        (
            "1.250",
            "1250",
            "1.25",
        ),
    )
    sentence = {
        "en": "{} can mean two numbers. Write {} or {}.",
        "tr": "{} iki farkl\u0131 say\u0131 olarak okunabilir. {} veya {} yaz\u0131n.",
    }[language]
    with translation.override(language):
        assert errors == [[sentence.format(*value)] for value in values]
    assert PlantCapacity.objects.filter(plant=plant).count() == 1


@pytest.mark.parametrize("language", ["en", "tr"])
@pytest.mark.parametrize("typed", ["1.2", "1,2"])
def test_an_array_power_is_read_with_either_decimal_separator(language: str, typed: str) -> None:
    with translation.override(language):
        assert ArrayPowerField().clean(typed) == Decimal("1.2")


def test_console_rejects_sub_ppm_array_power_that_rounds_to_zero_share(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    admin_client, _ = verified_admin()
    url = reverse("admin:workspace_plant_layout", args=(system.region.pk, 1))
    # Default row DC is 130.0 MWp: 129.99996 + 0.00004 == 130.00000, ratio of 2nd < 0.5e-6.
    response = admin_client.post(
        url,
        _layout_payload(
            expected_revision=1,
            storage_present="no",
            other_generation_present="no",
            arrays=[
                {
                    "array_dc_mw": "129.99996",
                    "placement": "ground",
                    "mount": "fixed",
                    "tilt": "30",
                    "azimuth": "180",
                },
                {
                    "array_dc_mw": "0.00004",
                    "placement": "ground",
                    "mount": "fixed",
                    "tilt": "25",
                    "azimuth": "180",
                },
            ],
        ),
    )
    assert response.status_code == 400
    assert response.context["array_formset"].non_form_errors()
    assert PlantCapacity.objects.filter(plant=plant).count() == 1


def test_draft_not_forecast_yet_covers_ac_generation_and_fixed_assumed_azimuth() -> None:
    from django.http import QueryDict

    from pyracast.plants.capacity import CapacityArray, Row
    from pyracast.plants.models import (
        ArrayPlacement,
        MeasurementBasis,
        MountKind,
        StorageCoupling,
        ThermalClass,
    )
    from pyracast.platform_admin.layout_views import _draft_not_forecast_yet

    assumed_fixed = CapacityArray(
        dc_share=Decimal("1.000000"),
        placement=ArrayPlacement.ROOF,
        mount=MountKind.FIXED,
        tilt=15.0,
        azimuth=180.0,
        gamma_pdc=-0.0035,
        thermal_class=ThermalClass.SEMI_INTEGRATED,
        provenance={"azimuth": "assumed"},
    )
    target = Row(
        1, date(2025, 1, 1), 50.0, 60.0, inverter_capacity_mw=50.0, arrays=(assumed_fixed,)
    )

    def draft(**overrides: str) -> QueryDict:
        qd = QueryDict("", mutable=True)
        base = {
            "export_limit_mode": "unknown",
            "export_limit_mw": "",
            "inverter_capacity_mw": "50",
            "storage_present": "no",
            "storage_coupling": "",
            "other_generation_present": "no",
            "arrays-TOTAL_FORMS": "1",
            "arrays-0-mount": MountKind.FIXED,
            "arrays-0-tilt": "15",
            "arrays-0-azimuth": "180",
            "arrays-0-assumed_fields": "",
        }
        base.update(overrides)
        for key, value in base.items():
            qd[key] = value
        return qd

    # ac_generation: missing or non-numeric inverter -> not forecast yet
    assert (
        _draft_not_forecast_yet(
            draft(inverter_capacity_mw="abc"), (target,), target, MeasurementBasis.AC_GENERATION
        )
        is True
    )
    # ac_generation: export limit below inverter capacity -> not forecast yet
    assert (
        _draft_not_forecast_yet(
            draft(export_limit_mode="value", export_limit_mw="40", inverter_capacity_mw="50"),
            (target,),
            target,
            MeasurementBasis.AC_GENERATION,
        )
        is True
    )
    # ac_generation: DC-coupled storage -> not forecast yet; AC-coupled storage -> computable
    assert (
        _draft_not_forecast_yet(
            draft(storage_present="yes", storage_coupling=StorageCoupling.DC),
            (target,),
            target,
            MeasurementBasis.AC_GENERATION,
        )
        is True
    )
    assert (
        _draft_not_forecast_yet(
            draft(storage_present="yes", storage_coupling=StorageCoupling.AC),
            (target,),
            target,
            MeasurementBasis.AC_GENERATION,
        )
        is False
    )
    # fixed array missing tilt or keeping assumed azimuth -> not forecast yet
    assert (
        _draft_not_forecast_yet(
            draft(**{"arrays-0-tilt": ""}), (target,), target, MeasurementBasis.AC_GENERATION
        )
        is True
    )
    assert (
        _draft_not_forecast_yet(
            draft(**{"arrays-0-assumed_fields": "azimuth"}),
            (target,),
            target,
            MeasurementBasis.AC_GENERATION,
        )
        is True
    )
