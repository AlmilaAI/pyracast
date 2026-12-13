from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.apps import apps
from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.test import Client
from django.urls import reverse
from django.utils import timezone, translation

from pyracast.forecasts.management.commands import fixture_demo
from pyracast.plants.models import CapacityOrigin, Plant, PlantCapacity, PlantCapacityRow
from pyracast.regions.templatetags.capacity_format import capacity_number
from tests.support.api import verified_admin
from tests.support.domain import NOW, make_system
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)


def _model(name: str) -> Any:
    return apps.get_model("plants", name)


def _row_with_default_array(plant: Plant, *, actor: User, revision: int, **row_kwargs: Any) -> Any:
    capacity = PlantCapacity.objects.create(
        plant=plant,
        revision=revision,
        recorded_at=NOW,
        actor=actor,
        origin=CapacityOrigin.SYSTEM,
    )
    row = PlantCapacityRow.objects.create(
        capacity=capacity,
        entry=1,
        first_day=date(2025, 11, 1),
        export_limit_mw=row_kwargs.pop("export_limit_mw", 10.0),
        dc_capacity_mw=row_kwargs.pop("dc_capacity_mw", 12.0),
        **row_kwargs,
    )
    return row


def _insert_valid_array(row: Any, **overrides: Any) -> Any:
    array_model = _model("PlantCapacityArray")
    values: dict[str, Any] = {
        "row": row,
        "position": 1,
        "dc_share": Decimal("1.000000"),
        "placement": "ground",
        "mount": "fixed",
        "tilt": 30.0,
        "azimuth": 180.0,
        "axis_azimuth": None,
        "gcr": None,
        "max_angle": None,
        "backtrack": None,
        "other_description": "",
        "bifacial": None,
        "bifaciality": None,
        "gamma_pdc": -0.0035,
        "thermal_class": "freestanding",
        "provenance": {},
    }
    values.update(overrides)
    return array_model._default_manager.create(**values)


def test_array_mount_bounds_and_child_immutability(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    array_model = _model("PlantCapacityArray")
    station_model = _model("PlantCapacityStation")
    row = PlantCapacityRow.objects.filter(capacity__plant=plant).first()
    assert row is not None

    invalid_arrays: list[dict[str, Any]] = [
        # Fixed array with tracker field.
        {"mount": "fixed", "tilt": 30.0, "azimuth": 180.0, "gcr": 0.45},
        # Fixed array missing tilt.
        {"mount": "fixed", "tilt": None, "azimuth": 180.0},
        # Single-axis array with fixed field.
        {
            "mount": "single_axis",
            "tilt": 30.0,
            "azimuth": None,
            "axis_azimuth": 180.0,
            "gcr": 0.45,
            "max_angle": 55.0,
            "backtrack": True,
        },
        # Single-axis array missing backtrack.
        {
            "mount": "single_axis",
            "tilt": None,
            "azimuth": None,
            "axis_azimuth": 180.0,
            "gcr": 0.45,
            "max_angle": 55.0,
            "backtrack": None,
        },
        # Dual-axis array with tilt.
        {"mount": "dual_axis", "tilt": 30.0, "azimuth": None},
        # Other mount with empty or whitespace-only description.
        {"mount": "other", "tilt": None, "azimuth": None, "other_description": ""},
        {"mount": "other", "tilt": None, "azimuth": None, "other_description": "   "},
        # gamma_pdc out of physical bounds [-0.01, 0).
        {"gamma_pdc": 0.0},
        {"gamma_pdc": -0.02},
        # bifaciality without bifacial=True.
        {"bifacial": False, "bifaciality": 0.8},
        {"bifacial": None, "bifaciality": 0.8},
    ]
    for index, bad in enumerate(invalid_arrays, start=10):
        with pytest.raises(IntegrityError), transaction.atomic():
            _insert_valid_array(row, position=index, dc_share=Decimal("0.100000"), **bad)

    with transaction.atomic():
        extra_row = _row_with_default_array(
            plant, actor=system.admin, revision=2, inverter_station_count=1
        )
        created_array = _insert_valid_array(extra_row)
        created_station = station_model._default_manager.create(
            row=extra_row,
            number=1,
            name="Inv-1",
            ac_capacity_mw=5.0,
            inverter_make="SMA",
            provenance={},
        )
    with pytest.raises(IntegrityError), transaction.atomic():
        array_model._default_manager.filter(pk=created_array.pk).update(tilt=25.0)
    with pytest.raises(IntegrityError), transaction.atomic():
        station_model._default_manager.filter(pk=created_station.pk).update(name="Changed")


def test_storage_other_generation_and_provenance_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    array_model = _model("PlantCapacityArray")
    station_model = _model("PlantCapacityStation")
    revision = 10

    bad_rows: tuple[dict[str, Any], ...] = (
        {"storage_present": False, "storage_power_mw": 2.0},
        {"storage_present": None, "storage_power_mw": 2.0},
        {"other_generation_present": False, "other_generation_kind": "Diesel"},
        {"other_generation_present": None, "other_generation_power_mw": 1.0},
        {"provenance": {"unknown_key": "assumed"}},
        {"provenance": {"export_limit_mw": "declared"}},
        {"provenance": []},
        {"provenance": {"export_limit_mw": 1}},
        {"provenance": {"export_limit_mw": True}},
        {"provenance": {"export_limit_mw": None}},
        {"provenance": {"export_limit_mw": []}},
        {"provenance": {"export_limit_mw": {}}},
    )
    for bad_row in bad_rows:
        revision += 1

        def _insert_bad(bad: dict[str, Any] = bad_row, rev: int = revision) -> None:
            with transaction.atomic():
                row = _row_with_default_array(plant, actor=system.admin, revision=rev, **bad)
                _insert_valid_array(row)

        with pytest.raises(IntegrityError):
            _insert_bad()

    with transaction.atomic():
        revision += 1
        valid_row = _row_with_default_array(
            plant, actor=system.admin, revision=revision, inverter_station_count=1
        )
        _insert_valid_array(valid_row, provenance={"tilt": "assumed", "dc_share": "derived"})
        station_model._default_manager.create(
            row=valid_row, number=1, name="S1", provenance={"name": "assumed"}
        )

    bad_provenance_values: list[Any] = [
        {"unknown_key": "assumed"},
        {"tilt": "declared"},
        [],
        {"tilt": 1},
        {"tilt": True},
        {"tilt": None},
        {"tilt": []},
        {"tilt": {}},
    ]
    for index, bad_prov in enumerate(bad_provenance_values, start=20):
        with pytest.raises(IntegrityError), transaction.atomic():
            _insert_valid_array(
                valid_row, position=index, dc_share=Decimal("0.100000"), provenance=bad_prov
            )

    bad_station_prov: list[Any] = [
        {"unknown_key": "assumed"},
        {"name": "declared"},
        [],
        {"name": 1},
        {"name": True},
        {"name": None},
    ]
    for index, bad_prov in enumerate(bad_station_prov, start=20):
        with pytest.raises(IntegrityError), transaction.atomic():
            station_model._default_manager.create(
                row=valid_row, number=index, name="Bad", provenance=bad_prov
            )
    assert array_model._default_manager.filter(row=valid_row).count() == 1


def test_deferred_triggers_enforce_shares_and_stations_on_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    station_model = _model("PlantCapacityStation")

    def _commit_layout(
        revision: int,
        *,
        shares: tuple[Decimal, ...] = (Decimal("1.000000"),),
        station_count: int | None = None,
        station_numbers: tuple[int, ...] = (),
    ) -> None:
        with transaction.atomic():
            row = _row_with_default_array(
                plant,
                actor=system.admin,
                revision=revision,
                inverter_station_count=station_count,
            )
            for position, share in enumerate(shares, start=1):
                _insert_valid_array(row, position=position, dc_share=share)
            for number in station_numbers:
                station_model._default_manager.create(row=row, number=number)

    # 0 arrays on a committed row raises IntegrityError.
    with pytest.raises(IntegrityError):
        _commit_layout(20, shares=())

    # Array shares summing to 0.900000 raises IntegrityError at commit.
    with pytest.raises(IntegrityError):
        _commit_layout(21, shares=(Decimal("0.400000"), Decimal("0.500000")))

    # inverter_station_count=2 with only 1 station raises IntegrityError at commit.
    with pytest.raises(IntegrityError):
        _commit_layout(22, station_count=2, station_numbers=(1,))

    # inverter_station_count=2 with non-contiguous numbers (1, 3) raises IntegrityError at commit.
    with pytest.raises(IntegrityError):
        _commit_layout(23, station_count=2, station_numbers=(1, 3))

    # inverter_station_count=None with a station row raises IntegrityError at commit.
    with pytest.raises(IntegrityError):
        _commit_layout(24, station_count=None, station_numbers=(1,))

    # 3 arrays summing exactly 1.000000 and stations 1..2 commit cleanly.
    with transaction.atomic():
        good = _row_with_default_array(
            plant, actor=system.admin, revision=25, inverter_station_count=2
        )
        _insert_valid_array(good, position=1, dc_share=Decimal("0.333334"))
        _insert_valid_array(good, position=2, dc_share=Decimal("0.333333"))
        _insert_valid_array(good, position=3, dc_share=Decimal("0.333333"))
        station_model._default_manager.create(row=good, number=1, name="S1")
        station_model._default_manager.create(row=good, number=2, name="S2")
    assert _model("PlantCapacityArray")._default_manager.filter(row=good).count() == 3
    assert station_model._default_manager.filter(row=good).count() == 2


def test_every_production_capacity_writer_commits_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system = make_system(approved=True)
    member_client = Client()
    member_client.force_login(system.member)
    admin_client, operator = verified_admin()

    # 1. POST /sites/
    created_site = member_client.post(
        f"/api/tenants/{system.tenant.pk}/sites/",
        {
            "name": "API site",
            "latitude": 40.5,
            "longitude": 29.5,
            "mount_card": "tracker",
            "production_start": "2026-06-01",
            "dc_capacity_mw": 12.0,
            "permitted_power_mw": 10.0,
            "licence_choice": "licensed",
            "seller": "self",
            "site_equipment": "none",
        },
        content_type="application/json",
    )
    assert created_site.status_code == 201, created_site.content
    api_region_id = created_site.json()["id"]
    api_plant = Plant.objects.get(region_id=api_region_id)

    # 2. Console Add plant
    added = admin_client.post(
        f"/admin/workspaces/{system.tenant.pk}/plants/new/",
        {
            "name": "Console plant",
            "latitude": "40.6",
            "longitude": "29.6",
            "mount_card": "ground_fixed",
            "direction": "south",
            "production_start": "2026-06-01",
            "dc_capacity_mw": "10",
            "permitted_power_mw": "8",
            "licence_choice": "licensed",
            "seller": "self",
            "site_equipment": "none",
        },
    )
    assert added.status_code == 302, added.content
    console_plant = Plant.objects.get(name="Console plant")

    # 3. configure_plant command
    call_command(
        "configure_plant",
        username=system.member.username,
        region_id=system.region.pk,
        name="CLI plant",
        mounting_type="tracking",
        production_start=date(2026, 6, 1),
        dc_capacity_mw=15.0,
        export_limit_mw=12.0,
    )
    cli_plant = Plant.objects.get(region=system.region)

    # 4. fixture_demo.run_demo
    fixture_demo.run_demo(operator)

    # 5. PUT /plants/{id}/ (mount + AC change)
    put_resp = member_client.put(
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{cli_plant.pk}/",
        {
            "name": "CLI plant",
            "mounting_type": "fixed",
            "production_start": "2026-06-01",
            "measurement_basis": "net_export",
            "inverter_capacity_mw": 13.0,
            "expected_revision": cli_plant.parameters_revision,
        },
        content_type="application/json",
    )
    assert put_resp.status_code == 200, put_resp.content

    # 6. POST /plants/{id}/capacity/ Add, Correct, Delete
    cap_url = (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}"
        f"/plants/{cli_plant.pk}/capacity/"
    )
    rev = put_resp.json()["capacity"]["revision"]
    add_resp = member_client.post(
        cap_url,
        {
            "operation": "add",
            "revision": rev,
            "first_day": (NOW.date() - timedelta(days=2)).isoformat(),
            "dc_capacity_mw": 16.0,
            "export_limit_mw": 12.0,
            "inverter_station_count": 2,
        },
        content_type="application/json",
    )
    assert add_resp.status_code == 200, add_resp.content
    rev = add_resp.json()["capacity"]["revision"]
    new_entry = add_resp.json()["capacity"]["rows"][0]["entry"]
    corr_resp = member_client.post(
        cap_url,
        {
            "operation": "correct",
            "revision": rev,
            "entry": new_entry,
            "first_day": (NOW.date() - timedelta(days=2)).isoformat(),
            "dc_capacity_mw": 17.0,
            "export_limit_mw": 12.0,
            "inverter_station_count": 3,
        },
        content_type="application/json",
    )
    assert corr_resp.status_code == 200, corr_resp.content
    rev = corr_resp.json()["capacity"]["revision"]
    del_resp = member_client.post(
        cap_url,
        {"operation": "delete", "revision": rev, "entry": new_entry},
        content_type="application/json",
    )
    assert del_resp.status_code == 200, del_resp.content

    # 7. Console pending PlantDetailsForm
    details_url = f"/admin/plants/{console_plant.region_id}/details/"
    details_get = admin_client.get(details_url)
    assert details_get.status_code == 200
    expected_version = details_get.context["form"]["expected_version"].value()
    details_post = admin_client.post(
        details_url,
        {
            "name": "Console plant",
            "latitude": "40.6",
            "longitude": "29.6",
            "mounting_type": "tracking",
            "production_start": "2026-06-01",
            "capacities_from": "2026-06-01",
            "dc_capacity_mw": "10.5",
            "export_limit_mw": "8",
            "measurement_basis": "net_export",
            "expected_version": expected_version,
        },
    )
    assert details_post.status_code == 302, details_post.content

    # 8. Console DeclareLayout
    layout_url = reverse("admin:workspace_plant_layout", args=(api_region_id, 1))
    layout_get = admin_client.get(layout_url)
    assert layout_get.status_code == 200
    layout_post = admin_client.post(
        layout_url,
        {
            "expected_revision": "1",
            "export_limit_mode": "value",
            "export_limit_mw": "10",
            "inverter_capacity_mw": "11",
            "storage_present": "no",
            "other_generation_present": "no",
            "arrays-TOTAL_FORMS": "1",
            "arrays-INITIAL_FORMS": "1",
            "arrays-MIN_NUM_FORMS": "1",
            "arrays-MAX_NUM_FORMS": "100",
            "arrays-0-dc_share": "1.000000",
            "arrays-0-placement": "ground",
            "arrays-0-mount": "fixed",
            "arrays-0-tilt": "25",
            "arrays-0-azimuth": "180",
            "stations-TOTAL_FORMS": "1",
            "stations-INITIAL_FORMS": "0",
            "stations-MIN_NUM_FORMS": "0",
            "stations-MAX_NUM_FORMS": "100",
            "stations-0-number": "1",
            "stations-0-name": "Station A",
            "stations-0-ac_capacity_mw": "11",
            "stations-0-inverter_make": "Sungrow",
            "form_action": "save",
        },
    )
    assert layout_post.status_code == 302, layout_post.content

    array_model = _model("PlantCapacityArray")
    station_model = _model("PlantCapacityStation")
    for row in PlantCapacityRow.objects.all():
        arrays = list(array_model._default_manager.filter(row=row))
        assert len(arrays) >= 1
        assert sum((a.dc_share for a in arrays), Decimal(0)) == Decimal("1.000000")
        stations = list(station_model._default_manager.filter(row=row).order_by("number"))
        if row.inverter_station_count is None:
            assert stations == []
        else:
            assert [s.number for s in stations] == list(range(1, row.inverter_station_count + 1))
    assert api_plant.capacity_revisions.count() == 2


def test_export_limit_three_states_in_database(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    saved: list[float | None] = []
    for revision, value in ((30, 0.0), (31, None), (32, 12.5)):
        with transaction.atomic():
            row = _row_with_default_array(
                plant, actor=system.admin, revision=revision, export_limit_mw=value
            )
            _insert_valid_array(row)
        saved.append(PlantCapacityRow.objects.get(pk=row.pk).export_limit_mw)
    assert saved == [0.0, None, 12.5]

    def _insert_bad_limit(revision: int, bad: float) -> None:
        with transaction.atomic(), connection.cursor() as cursor:
            cap = PlantCapacity.objects.create(
                plant=plant,
                revision=revision,
                recorded_at=NOW,
                actor=system.admin,
                origin=CapacityOrigin.SYSTEM,
            )
            cursor.execute(
                """
                INSERT INTO plants_plantcapacityrow
                    (capacity_id, entry, first_day, export_limit_mw, dc_capacity_mw)
                VALUES (%s, 1, %s, %s, 10.0)
                """,
                [cap.pk, date(2025, 11, 1), bad],
            )

    for revision, bad in ((33, -1.0), (34, float("nan")), (35, float("inf"))):
        with pytest.raises(IntegrityError):
            _insert_bad_limit(revision, bad)


def test_capacity_number_distinguishes_zero_and_not_known() -> None:
    formatter: Any = capacity_number
    with translation.override("en"):
        assert formatter(None) == "Not known"
        assert formatter(0.0) == "0"
    with translation.override("tr"):
        assert formatter(None) == "Bilinmiyor"
        assert formatter(0.0) == "0"
