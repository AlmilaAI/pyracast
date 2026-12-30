from datetime import date, timedelta
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.db import IntegrityError, connection, transaction
from django.test import Client
from django.urls import reverse
from psycopg.errors import CheckViolation

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.plants.approval import ReviewDecision, decide_review
from pyracast.plants.capacity import Values, in_force
from pyracast.plants.models import Plant, PlantEvent
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.regions.operations import submit_region
from tests.support.api import verified_admin
from tests.support.domain import NOW, System, make_system, plant_today
from tests.support.support_visits import editing_on, operator_in_visit, support_headers

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])


def _site_payload(
    *,
    name: str = "Solar Park",
    latitude: float = 39.1,
    longitude: float = 32.1,
    licence_kind: str = "licensed",
    seller: str = "self",
    production_start: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    consumer = extra.pop("feeds_consumer_at_connection_point", None)
    payload: dict[str, Any] = {
        "name": name,
        "latitude": latitude,
        "longitude": longitude,
        "mount_card": "ground_fixed",
        "direction": "south",
        "dc_capacity_mw": 12.0,
        "permitted_power_mw": 10.0,
        "production_start": production_start or plant_today().isoformat(),
        "site_equipment": "none",
    }
    if licence_kind == "licensed":
        payload["licence_choice"] = "licensed"
        payload["seller"] = seller
    elif consumer:
        payload["licence_choice"] = "unlicensed_own_site"
        payload["zero_export_device"] = "yes" if seller == "none" else "no"
    else:
        payload["licence_choice"] = "unlicensed_all_grid"
    payload.update(extra)
    return payload


def _client_for(user: User) -> Client:
    client = Client()
    client.force_login(user)
    return client


def _regime_url(tenant_id: int, region_id: int, plant_id: int) -> str:
    return f"/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/regime/"


def _make_undeclared_plant(system: System, name: str = "Undeclared Plant") -> Plant:
    return create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(name=name, production_start=plant_today()),
        Values(10.0, 12.0),
    )


def _create_site(
    client: Client,
    tenant_id: int,
    **overrides: Any,
) -> dict[str, Any]:
    response = client.post(
        f"/api/tenants/{tenant_id}/sites/",
        _site_payload(**overrides),
        content_type="application/json",
    )
    assert response.status_code == 201, response.content
    result: dict[str, Any] = response.json()
    return result


def test_database_refuses_duplicate_regime_first_day() -> None:
    from pyracast.plants.models import (
        LicenceKind,
        PlantRegime,
        PlantRegimeRow,
        RegimeOrigin,
        SellerKind,
    )

    system = make_system()
    plant = _make_undeclared_plant(system)
    regime = PlantRegime.objects.create(
        plant=plant,
        revision=1,
        recorded_at=NOW,
        actor=system.member,
        origin=RegimeOrigin.WORKSPACE,
    )
    day = date(2026, 1, 1)
    PlantRegimeRow.objects.create(
        regime=regime,
        plant=plant,
        entry=1,
        first_day=day,
        licence_kind=LicenceKind.LICENSED,
        seller=SellerKind.SELF,
        field_sources={"licence_kind": "declared", "seller": "declared"},
    )
    with pytest.raises(IntegrityError) as raised, transaction.atomic():
        PlantRegimeRow.objects.create(
            regime=regime,
            plant=plant,
            entry=2,
            first_day=day,
            licence_kind=LicenceKind.LICENSED,
            seller=SellerKind.AGGREGATOR,
            field_sources={"licence_kind": "declared", "seller": "declared"},
        )
    constraint = getattr(getattr(raised.value.__cause__, "diag", None), "constraint_name", None)
    assert constraint == "plantregimerow_day_uniq"


def test_later_regime_row_replaces_earlier_from_its_first_day() -> None:
    from pyracast.plants.regime import plant_regime

    system = make_system()
    client = _client_for(system.member)
    day1 = plant_today() - timedelta(days=30)
    day2 = plant_today() - timedelta(days=5)
    site = _create_site(
        client,
        system.tenant.pk,
        licence_kind="licensed",
        seller="self",
        production_start=day1.isoformat(),
    )
    plant_id = site["plant"]["id"]
    region_id = site["id"]

    added = client.post(
        _regime_url(system.tenant.pk, region_id, plant_id),
        {
            "operation": "add",
            "revision": 1,
            "first_day": day2.isoformat(),
            "licence_kind": "licensed",
            "seller": "aggregator",
        },
        content_type="application/json",
    )
    assert added.status_code == 200, added.content
    plant_obj = Plant.objects.get(pk=plant_id)
    loaded = plant_regime(plant_obj)
    assert loaded is not None
    revision, rows = loaded
    assert revision == 2
    before_row = in_force(rows, day2 - timedelta(days=1))
    after_row = in_force(rows, day2)
    assert before_row is not None
    assert before_row.seller == "self"
    assert after_row is not None
    assert after_row.seller == "aggregator"


def test_a_row_keeps_zero_false_and_unknown_apart_with_their_sources() -> None:
    system = make_system()
    client = _client_for(system.member)
    day = (plant_today() - timedelta(days=30)).isoformat()
    later = (plant_today() - timedelta(days=5)).isoformat()
    site = _create_site(
        client,
        system.tenant.pk,
        name="Factory Roof",
        licence_kind="unlicensed",
        seller="incumbent_supplier",
        feeds_consumer_at_connection_point=True,
        production_start=day,
    )
    url = _regime_url(system.tenant.pk, site["id"], site["plant"]["id"])
    unlicensed = {"licence_kind": "unlicensed", "seller": "incumbent_supplier"}
    for body in (
        {
            **unlicensed,
            "operation": "correct",
            "revision": 1,
            "entry": 1,
            "first_day": day,
            "connection_power_mw": 0.0,
            "scheme": "unlicensed_purchase",
            "purchase_start": "2024-12-01",
        },
        {
            **unlicensed,
            "operation": "add",
            "revision": 2,
            "first_day": later,
            "connection_power_mw": None,
            "feeds_consumer_at_connection_point": False,
        },
    ):
        saved = client.post(url, body, content_type="application/json")
        assert saved.status_code == 200, saved.content

    sites = client.get(f"/api/tenants/{system.tenant.pk}/sites/").json()["results"]
    (listed,) = (item for item in sites if item["id"] == site["id"])
    assert "regime" not in listed["plant"]["parameters"]
    unknown, zero = listed["plant"]["regime"]["rows"]
    assert (zero["connection_power_mw"], zero["feeds_consumer_at_connection_point"]) == (0.0, True)
    assert zero["purchase_start"] == "2024-12-01"
    assert zero["field_sources"] == {
        "connection_power_mw": "declared",
        "feeds_consumer_at_connection_point": "declared",
        "grid_level": "assumed",
        "licence_kind": "declared",
        "purchase_start": "declared",
        "scheme": "declared",
        "seller": "declared",
    }
    assert unknown["connection_power_mw"] is None
    assert unknown["feeds_consumer_at_connection_point"] is False
    assert "connection_power_mw" not in unknown["field_sources"]
    assert unknown["field_sources"]["feeds_consumer_at_connection_point"] == "declared"


def test_unchanged_regime_saves_create_no_revision_or_event() -> None:
    from pyracast.plants.models import PlantRegime

    system = make_system()
    plant = _make_undeclared_plant(system)
    client = _client_for(system.member)
    url = _regime_url(system.tenant.pk, system.region.pk, plant.pk)
    day1 = (plant_today() - timedelta(days=20)).isoformat()
    day2 = (plant_today() - timedelta(days=5)).isoformat()

    # 1. First regime add with revision=None, then repeated with revision=None.
    first_payload = {
        "operation": "add",
        "revision": None,
        "first_day": day1,
        "licence_kind": "unlicensed",
        "seller": "incumbent_supplier",
        "feeds_consumer_at_connection_point": True,
    }
    res1 = client.post(url, first_payload, content_type="application/json")
    assert res1.status_code == 200, res1.content
    assert res1.json()["regime"]["revision"] == 1
    events_after_first = PlantEvent.objects.filter(plant=plant).count()
    regimes_after_first = PlantRegime.objects.filter(plant=plant).count()

    repeat_first = client.post(url, first_payload, content_type="application/json")
    assert repeat_first.status_code == 200, repeat_first.content
    assert repeat_first.json()["regime"]["revision"] == 1
    assert PlantRegime.objects.filter(plant=plant).count() == regimes_after_first
    assert PlantEvent.objects.filter(plant=plant).count() == events_after_first

    # 2. Later dated add, then repeated with pre-add revision AND with current revision.
    second_payload = {
        "operation": "add",
        "revision": 1,
        "first_day": day2,
        "licence_kind": "unlicensed",
        "seller": "none",
    }
    res2 = client.post(url, second_payload, content_type="application/json")
    assert res2.status_code == 200, res2.content
    assert res2.json()["regime"]["revision"] == 2
    events_after_second = PlantEvent.objects.filter(plant=plant).count()

    repeat_pre = client.post(url, second_payload, content_type="application/json")
    assert repeat_pre.status_code == 200, repeat_pre.content
    assert repeat_pre.json()["regime"]["revision"] == 2
    repeat_curr = client.post(
        url, {**second_payload, "revision": 2}, content_type="application/json"
    )
    assert repeat_curr.status_code == 200, repeat_curr.content
    assert repeat_curr.json()["regime"]["revision"] == 2
    assert PlantRegime.objects.filter(plant=plant).count() == 2
    assert PlantEvent.objects.filter(plant=plant).count() == events_after_second

    # 3. Identical correct creates no revision or event.
    entry2 = res2.json()["regime"]["rows"][0]["entry"]
    same_correct = client.post(
        url,
        {
            "operation": "correct",
            "revision": 2,
            "entry": entry2,
            "first_day": day2,
            "licence_kind": "unlicensed",
            "seller": "none",
        },
        content_type="application/json",
    )
    assert same_correct.status_code == 200, same_correct.content
    assert same_correct.json()["regime"]["revision"] == 2
    assert PlantEvent.objects.filter(plant=plant).count() == events_after_second

    # 4. Delete row 2, then repeat identical delete with pre-delete revision.
    delete_payload = {"operation": "delete", "revision": 2, "entry": entry2}
    deleted = client.post(url, delete_payload, content_type="application/json")
    assert deleted.status_code == 200, deleted.content
    assert deleted.json()["regime"]["revision"] == 3
    events_after_delete = PlantEvent.objects.filter(plant=plant).count()
    repeat_delete = client.post(url, delete_payload, content_type="application/json")
    assert repeat_delete.status_code == 200, repeat_delete.content
    assert repeat_delete.json()["regime"]["revision"] == 3
    assert PlantRegime.objects.filter(plant=plant).count() == 3
    assert PlantEvent.objects.filter(plant=plant).count() == events_after_delete

    # 5. Identical console correct_unlicensed_grid_level writes no new revision or event.
    admin_client, _ = verified_admin()
    review_url = reverse("admin:workspace_plant", args=(system.region.pk,))
    first_grid = admin_client.post(
        review_url,
        {
            "action": "correct_unlicensed_grid_level",
            "grid_level-expected_revision": "3",
            "grid_level-entry": "1",
            "grid_level-grid_level": "transmission",
        },
    )
    assert first_grid.status_code == 302
    assert PlantRegime.objects.filter(plant=plant).count() == 4
    events_after_grid = PlantEvent.objects.filter(plant=plant).count()

    repeat_grid = admin_client.post(
        review_url,
        {
            "action": "correct_unlicensed_grid_level",
            "grid_level-expected_revision": "4",
            "grid_level-entry": "1",
            "grid_level-grid_level": "transmission",
        },
    )
    assert repeat_grid.status_code == 302
    assert PlantRegime.objects.filter(plant=plant).count() == 4
    assert PlantEvent.objects.filter(plant=plant).count() == events_after_grid


def test_database_refuses_cross_tenant_links_structural_breaches_and_immutable_updates() -> None:
    from pyracast.plants.models import (
        LicenceKind,
        PlantRegime,
        PlantRegimeEvidence,
        PlantRegimeRow,
        RegimeEvidenceKind,
        RegimeOrigin,
        SchemeKind,
        SellerKind,
    )

    system_a = make_system()
    plant_a = _make_undeclared_plant(system_a, "Plant A")
    tenant_b = Tenant.objects.create(name="Other Workspace")
    user_b = User.objects.create_user(username="other-admin")
    Membership.objects.create(tenant=tenant_b, user=user_b, role=WorkspaceRole.ADMIN)
    region_b = submit_region(
        Member(user_b), tenant_b.pk, name="Region B", latitude=37.0, longitude=31.0
    )
    plant_b = create_plant(
        Member(user_b),
        tenant_b.pk,
        region_b.pk,
        PlantParameters(name="Plant B", production_start=plant_today()),
        Values(5.0, 6.0),
    )

    regime_a = PlantRegime.objects.create(
        plant=plant_a,
        revision=1,
        recorded_at=NOW,
        actor=system_a.member,
        origin=RegimeOrigin.WORKSPACE,
    )

    # Cross-plant composite FK on PlantRegimeRow.
    with pytest.raises(IntegrityError), transaction.atomic():
        PlantRegimeRow.objects.create(
            regime=regime_a,
            plant=plant_b,
            entry=1,
            first_day=date(2026, 1, 1),
            licence_kind=LicenceKind.LICENSED,
            seller=SellerKind.SELF,
            field_sources={"licence_kind": "declared", "seller": "declared"},
        )

    licensed_row = PlantRegimeRow.objects.create(
        regime=regime_a,
        plant=plant_a,
        entry=1,
        first_day=date(2026, 1, 1),
        licence_kind=LicenceKind.LICENSED,
        seller=SellerKind.SELF,
        field_sources={"licence_kind": "declared", "seller": "declared"},
    )
    # Structural CHECK breaches on PlantRegimeRow.
    bad_rows: list[dict[str, Any]] = [
        {"licence_kind": LicenceKind.LICENSED, "seller": SellerKind.INCUMBENT_SUPPLIER},
        {"licence_kind": LicenceKind.LICENSED, "seller": SellerKind.NONE},
        {"licence_kind": LicenceKind.UNLICENSED, "seller": SellerKind.SELF},
        {
            "licence_kind": LicenceKind.UNLICENSED,
            "seller": SellerKind.INCUMBENT_SUPPLIER,
            "scheme": SchemeKind.YEKDEM,
        },
        {
            "licence_kind": LicenceKind.UNLICENSED,
            "seller": SellerKind.INCUMBENT_SUPPLIER,
            "licence_power_mwe": 5.0,
        },
        {
            "licence_kind": LicenceKind.LICENSED,
            "seller": SellerKind.SELF,
            "scheme": SchemeKind.UNLICENSED_PURCHASE,
        },
        {
            "licence_kind": LicenceKind.LICENSED,
            "seller": SellerKind.SELF,
            "purchase_start": date(2025, 1, 1),
        },
        {
            "licence_kind": LicenceKind.LICENSED,
            "seller": SellerKind.SELF,
            "feeds_consumer_at_connection_point": True,
        },
        {
            "licence_kind": LicenceKind.LICENSED,
            "seller": SellerKind.SELF,
            "feeds_consumer_at_connection_point": False,
        },
    ]
    for idx, attrs in enumerate(bad_rows, start=10):
        with pytest.raises(IntegrityError) as raised, transaction.atomic():
            PlantRegimeRow.objects.create(
                regime=regime_a,
                plant=plant_a,
                entry=idx,
                first_day=date(2026, 5, idx),
                field_sources={"licence_kind": "declared", "seller": "declared"},
                **attrs,
            )
        assert isinstance(raised.value.__cause__, CheckViolation)

    evidence = PlantRegimeEvidence.objects.create(
        plant=plant_a,
        kind=RegimeEvidenceKind.EPDK_LICENCE,
        reference="EU-1",
        note="",
        checked_by=system_a.admin,
        checked_at=NOW,
    )

    # Recorded rows and evidence never change.
    for sql, params in (
        ("UPDATE plants_plantregime SET revision = 99 WHERE id = %s", [regime_a.pk]),
        ("UPDATE plants_plantregimerow SET seller = 'other' WHERE id = %s", [licensed_row.pk]),
        (
            "UPDATE plants_plantregimeevidence SET reference = 'Mutated' WHERE id = %s",
            [evidence.pk],
        ),
    ):
        with (
            pytest.raises(IntegrityError) as raised,
            transaction.atomic(),
            connection.cursor() as cursor,
        ):
            cursor.execute(sql, params)
        assert isinstance(raised.value.__cause__, CheckViolation)


def test_structural_seller_and_scheme_choices_refused_with_plain_field_errors() -> None:
    system = make_system()
    client = _client_for(system.member)
    day = (plant_today() - timedelta(days=10)).isoformat()
    site = _create_site(client, system.tenant.pk, licence_kind="licensed", seller="self")
    url = _regime_url(system.tenant.pk, site["id"], site["plant"]["id"])

    # Licensed + incumbent_supplier / none refused with plain error naming the plant's own company.
    for bad_seller in ("incumbent_supplier", "none"):
        res_en = client.post(
            url,
            {
                "operation": "correct",
                "revision": 1,
                "entry": 1,
                "first_day": day,
                "licence_kind": "licensed",
                "seller": bad_seller,
            },
            content_type="application/json",
            headers={"Accept-Language": "en"},
        )
        assert res_en.status_code == 400
        assert (
            res_en.json()["fields"]["seller"]
            == "Choose the plant's own company, an aggregator or other for a licensed plant."
        )
        res_tr = client.post(
            url,
            {
                "operation": "correct",
                "revision": 1,
                "entry": 1,
                "first_day": day,
                "licence_kind": "licensed",
                "seller": bad_seller,
            },
            content_type="application/json",
            headers={"Accept-Language": "tr"},
        )
        assert res_tr.status_code == 400
        assert res_tr.json()["fields"]["seller"] == (
            "Lisansl\u0131 bir santral için Santralin kendi şirketi, "
            "Toplay\u0131c\u0131 veya Diğer seçeneğini seçin."
        )

    # Unlicensed + self refused.
    res_unlic = client.post(
        url,
        {
            "operation": "correct",
            "revision": 1,
            "entry": 1,
            "first_day": day,
            "licence_kind": "unlicensed",
            "seller": "self",
        },
        content_type="application/json",
    )
    assert res_unlic.status_code == 400
    assert "seller" in res_unlic.json()["fields"]

    # Mismatched schemes refused.
    res_scheme_lic = client.post(
        url,
        {
            "operation": "correct",
            "revision": 1,
            "entry": 1,
            "first_day": day,
            "licence_kind": "licensed",
            "seller": "self",
            "scheme": "unlicensed_purchase",
        },
        content_type="application/json",
    )
    assert res_scheme_lic.status_code == 400
    assert "scheme" in res_scheme_lic.json()["fields"]

    res_scheme_unlic = client.post(
        url,
        {
            "operation": "correct",
            "revision": 1,
            "entry": 1,
            "first_day": day,
            "licence_kind": "unlicensed",
            "seller": "incumbent_supplier",
            "scheme": "yekdem",
        },
        content_type="application/json",
    )
    assert res_scheme_unlic.status_code == 400
    assert "scheme" in res_scheme_unlic.json()["fields"]

    # Whether its own site uses the energy first is asked of an unlicensed plant only.
    res_lic_consumer = client.post(
        url,
        {
            "operation": "correct",
            "revision": 1,
            "entry": 1,
            "first_day": day,
            "licence_kind": "licensed",
            "seller": "self",
            "feeds_consumer_at_connection_point": False,
        },
        content_type="application/json",
    )
    assert res_lic_consumer.status_code == 400
    assert "feeds_consumer_at_connection_point" in res_lic_consumer.json()["fields"]


def test_non_blocking_regulatory_warnings_appear_across_every_plant_output() -> None:
    system = make_system()
    client = _client_for(system.member)
    day = plant_today() - timedelta(days=10)

    # 1. aggregator_before_ten_years (unlicensed + aggregator before purchase_start + 10y).
    unlic_site = _create_site(
        client,
        system.tenant.pk,
        name="Unlic Agg",
        latitude=38.4,
        longitude=30.4,
        licence_kind="unlicensed",
        seller="aggregator",
        production_start=day.isoformat(),
    )
    unlic_url = _regime_url(system.tenant.pk, unlic_site["id"], unlic_site["plant"]["id"])
    no_purchase = client.post(
        unlic_url,
        {
            "operation": "correct",
            "revision": 1,
            "entry": 1,
            "first_day": day.isoformat(),
            "licence_kind": "unlicensed",
            "seller": "aggregator",
            "purchase_start": None,
        },
        content_type="application/json",
    )
    assert no_purchase.status_code == 200
    assert no_purchase.json()["regime"]["rows"][0]["warnings"] == []

    within_ten = client.post(
        unlic_url,
        {
            "operation": "correct",
            "revision": no_purchase.json()["regime"]["revision"],
            "entry": 1,
            "first_day": day.isoformat(),
            "licence_kind": "unlicensed",
            "seller": "aggregator",
            "purchase_start": (day - timedelta(days=365 * 5)).isoformat(),
        },
        content_type="application/json",
    )
    assert within_ten.status_code == 200
    assert within_ten.json()["regime"]["rows"][0]["warnings"] == ["aggregator_before_ten_years"]

    after_ten = client.post(
        unlic_url,
        {
            "operation": "correct",
            "revision": within_ten.json()["regime"]["revision"],
            "entry": 1,
            "first_day": day.isoformat(),
            "licence_kind": "unlicensed",
            "seller": "aggregator",
            "purchase_start": (day - timedelta(days=365 * 11)).isoformat(),
        },
        content_type="application/json",
    )
    assert after_ten.status_code == 200
    assert after_ten.json()["regime"]["rows"][0]["warnings"] == []

    # 2. aggregator_over_100_mw across every PlantOutput.
    lic_site = _create_site(
        client,
        system.tenant.pk,
        name="Big Licensed Agg",
        latitude=38.5,
        longitude=30.5,
        licence_kind="licensed",
        seller="aggregator",
        production_start=day.isoformat(),
    )
    lic_url = _regime_url(system.tenant.pk, lic_site["id"], lic_site["plant"]["id"])
    over_100 = client.post(
        lic_url,
        {
            "operation": "correct",
            "revision": 1,
            "entry": 1,
            "first_day": day.isoformat(),
            "licence_kind": "licensed",
            "licence_power_mwe": 120.0,
            "seller": "aggregator",
        },
        content_type="application/json",
    )
    assert over_100.status_code == 200, over_100.content
    expected_warnings = ["aggregator_over_100_mw"]
    assert over_100.json()["regime"]["rows"][0]["warnings"] == expected_warnings

    # GET /sites/, GET /regions/{id}/plants/, PUT /plants/{id}/, POST /capacity/, and 409 current
    # all carry the exact same warnings.
    sites_list = client.get(f"/api/tenants/{system.tenant.pk}/sites/").json()["results"]
    listed_site = next(row for row in sites_list if row["id"] == lic_site["id"])
    assert listed_site["plant"]["regime"]["rows"][0]["warnings"] == expected_warnings

    plants_url = f"/api/tenants/{system.tenant.pk}/regions/{lic_site['id']}/plants/"
    plants_list = client.get(plants_url).json()["results"]
    assert plants_list[0]["regime"]["rows"][0]["warnings"] == expected_warnings

    plant_detail = f"{plants_url}{lic_site['plant']['id']}/"
    put_res = client.put(
        plant_detail,
        {
            "name": "Big Licensed Agg Renamed",
            "production_start": day.isoformat(),
            "expected_revision": 1,
        },
        content_type="application/json",
    )
    assert put_res.status_code == 200, put_res.content
    assert put_res.json()["regime"]["rows"][0]["warnings"] == expected_warnings

    cap_res = client.post(
        f"{plant_detail}capacity/",
        {
            "operation": "correct",
            "revision": 1,
            "entry": 1,
            "first_day": day.isoformat(),
            "dc_capacity_mw": 13.0,
            "export_limit_mw": 10.0,
            "inverter_station_count": None,
        },
        content_type="application/json",
    )
    assert cap_res.status_code == 200, cap_res.content
    assert cap_res.json()["regime"]["rows"][0]["warnings"] == expected_warnings

    conflict_res = client.post(
        lic_url,
        {
            "operation": "correct",
            "revision": 1,
            "entry": 1,
            "first_day": day.isoformat(),
            "licence_kind": "licensed",
            "licence_power_mwe": 50.0,
            "seller": "aggregator",
        },
        content_type="application/json",
    )
    assert conflict_res.status_code == 409
    assert conflict_res.json()["code"] == "regime_entry_changed"
    assert conflict_res.json()["current"]["regime"]["rows"][0]["warnings"] == expected_warnings


def test_unlicensed_grid_level_assumed_refused_and_preserved_across_correct_and_add() -> None:
    system = make_system()
    client = _client_for(system.member)
    day1 = (plant_today() - timedelta(days=30)).isoformat()
    day2 = (plant_today() - timedelta(days=2)).isoformat()
    site = _create_site(
        client,
        system.tenant.pk,
        licence_kind="unlicensed",
        seller="incumbent_supplier",
        production_start=day1,
    )
    row = site["plant"]["regime"]["rows"][0]
    assert row["grid_level"] == "distribution"
    assert row["field_sources"]["grid_level"] == "assumed"

    url = _regime_url(system.tenant.pk, site["id"], site["plant"]["id"])
    refused = client.post(
        url,
        {
            "operation": "correct",
            "revision": 1,
            "entry": 1,
            "first_day": day1,
            "licence_kind": "unlicensed",
            "seller": "incumbent_supplier",
            "grid_level": "transmission",
        },
        content_type="application/json",
    )
    assert refused.status_code == 400
    assert "grid_level" in refused.json()["fields"]

    # Platform admin corrects grid_level to transmission (declared).
    admin_client, _ = verified_admin()
    review_url = reverse("admin:workspace_plant", args=(site["id"],))
    corrected = admin_client.post(
        review_url,
        {
            "action": "correct_unlicensed_grid_level",
            "grid_level-expected_revision": "1",
            "grid_level-entry": "1",
            "grid_level-grid_level": "transmission",
        },
    )
    assert corrected.status_code == 302

    # Workspace correct (own site uses the energy first) preserves transmission (declared).
    after_correct = client.post(
        url,
        {
            "operation": "correct",
            "revision": 2,
            "entry": 1,
            "first_day": day1,
            "licence_kind": "unlicensed",
            "seller": "incumbent_supplier",
            "feeds_consumer_at_connection_point": True,
        },
        content_type="application/json",
    )
    assert after_correct.status_code == 200, after_correct.content
    row_after_correct = after_correct.json()["regime"]["rows"][0]
    assert row_after_correct["grid_level"] == "transmission"
    assert row_after_correct["field_sources"]["grid_level"] == "declared"

    # Workspace add (later dated row) inherits transmission (declared).
    after_add = client.post(
        url,
        {
            "operation": "add",
            "revision": 3,
            "first_day": day2,
            "licence_kind": "unlicensed",
            "seller": "incumbent_supplier",
            "feeds_consumer_at_connection_point": False,
        },
        content_type="application/json",
    )
    assert after_add.status_code == 200, after_add.content
    rows_after_add = after_add.json()["regime"]["rows"]
    assert rows_after_add[0]["grid_level"] == "transmission"
    assert rows_after_add[0]["field_sources"]["grid_level"] == "declared"
    assert rows_after_add[1]["grid_level"] == "transmission"
    assert rows_after_add[1]["field_sources"]["grid_level"] == "declared"


def test_the_regime_route_enforces_isolation_roles_visits_and_suspended_block() -> None:
    system_a = make_system(approved=True)
    client_a = _client_for(system_a.member)
    day = (plant_today() - timedelta(days=5)).isoformat()

    viewer_a = User.objects.create_user(username="viewer-a")
    Membership.objects.create(tenant=system_a.tenant, user=viewer_a, role=WorkspaceRole.VIEWER)
    viewer_client = _client_for(viewer_a)

    tenant_b = Tenant.objects.create(name="Workspace B")
    admin_b = User.objects.create_user(username="admin-b")
    Membership.objects.create(tenant=tenant_b, user=admin_b, role=WorkspaceRole.ADMIN)
    client_b = _client_for(admin_b)

    site_a = _create_site(
        client_a,
        system_a.tenant.pk,
        name="Plant A",
        latitude=38.7,
        longitude=30.7,
        production_start=day,
    )
    site_b = _create_site(
        client_b,
        tenant_b.pk,
        name="Plant B",
        latitude=38.8,
        longitude=30.8,
        production_start=day,
    )
    # Another workspace's plant is refused.
    assert (
        client_a.post(
            _regime_url(tenant_b.pk, site_b["id"], site_b["plant"]["id"]),
            {"operation": "delete", "revision": 1, "entry": 1},
            content_type="application/json",
        ).status_code
        == 403
    )
    correction = {
        "operation": "correct",
        "revision": 1,
        "entry": 1,
        "first_day": day,
        "licence_kind": "licensed",
        "seller": "aggregator",
    }
    url_a = _regime_url(system_a.tenant.pk, site_a["id"], site_a["plant"]["id"])
    viewer_write = viewer_client.post(url_a, correction, content_type="application/json")
    assert viewer_write.status_code == 403
    assert viewer_write.json()["code"] == "workspace_admin_required"

    # Support visit: a write is refused while editing is off and saved while it is on.
    operator_client, visit = operator_in_visit(system_a.tenant)
    headers = support_headers(operator_client, visit)
    read_only = operator_client.post(
        url_a, correction, content_type="application/json", headers=headers
    )
    assert read_only.status_code == 403
    assert read_only.json()["code"] == "support_read_only"
    editing_on(operator_client, visit)
    edited = operator_client.post(
        url_a, correction, content_type="application/json", headers=headers
    )
    assert edited.status_code == 200, edited.content

    # Suspended plant refuses POST .../regime/ with PLANT_EDIT_BLOCKED.
    approved_plant = _make_undeclared_plant(system_a, "Suspended Plant")
    decide_review(
        system_a.admin,
        system_a.region.pk,
        ReviewDecision.SUSPEND,
        reason="Verification suspended",
    )
    suspended_resp = client_a.post(
        _regime_url(system_a.tenant.pk, system_a.region.pk, approved_plant.pk),
        {
            "operation": "add",
            "revision": None,
            "first_day": day,
            "licence_kind": "licensed",
            "seller": "self",
        },
        content_type="application/json",
    )
    assert suspended_resp.status_code == 400
    assert suspended_resp.json()["code"] == "plant_edit_blocked"


def test_an_exact_retry_of_a_console_grid_correction_is_idempotent() -> None:
    from pyracast.plants.models import PlantRegime

    system = make_system()
    admin_client = _client_for(system.member)
    day = (plant_today() - timedelta(days=5)).isoformat()
    plant = _make_undeclared_plant(system, "Grid Retry Plant")
    created_regime = admin_client.post(
        _regime_url(system.tenant.pk, system.region.pk, plant.pk),
        {
            "operation": "add",
            "revision": None,
            "first_day": day,
            "licence_kind": "unlicensed",
            "seller": "incumbent_supplier",
        },
        content_type="application/json",
    )
    assert created_regime.status_code == 200, created_regime.content

    console_client, _ = verified_admin()
    review_url = f"/admin/plants/{system.region.pk}/"
    grid_payload = {
        "action": "correct_unlicensed_grid_level",
        "grid_level-expected_revision": "1",
        "grid_level-entry": "1",
        "grid_level-grid_level": "transmission",
    }
    first_grid = console_client.post(review_url, grid_payload)
    assert first_grid.status_code == 302
    assert PlantRegime.objects.filter(plant=plant).count() == 2
    events_after = PlantEvent.objects.filter(plant=plant).count()

    retry_grid = console_client.post(review_url, grid_payload)
    assert retry_grid.status_code == 302
    assert PlantRegime.objects.filter(plant=plant).count() == 2
    assert PlantEvent.objects.filter(plant=plant).count() == events_after

    # Different grid level with stale revision still conflicts (400).
    wrong_grid = console_client.post(
        review_url,
        {**grid_payload, "grid_level-grid_level": "distribution"},
    )
    assert wrong_grid.status_code == 400

    # Workspace edit after grid correction makes retrying the old revision conflict (400).
    ws_edit = admin_client.post(
        _regime_url(system.tenant.pk, system.region.pk, plant.pk),
        {
            "operation": "correct",
            "revision": 2,
            "entry": 1,
            "first_day": day,
            "licence_kind": "unlicensed",
            "seller": "none",
        },
        content_type="application/json",
    )
    assert ws_edit.status_code == 200, ws_edit.content
    stale_grid = console_client.post(review_url, grid_payload)
    assert stale_grid.status_code == 400


def test_unlicensed_inherited_grid_level_change_conflicts_while_unrelated_edit_passes() -> None:
    system = make_system()
    admin_client = Client()
    admin_client.force_login(system.member)
    console_client, _ = verified_admin()
    today = plant_today()
    jan = (today - timedelta(days=40)).isoformat()
    mar = (today - timedelta(days=10)).isoformat()
    may = (today + timedelta(days=10)).isoformat()

    # 1. Platform admin corrects Jan from assumed distribution to declared transmission (rev 1->2).
    # Workspace add for March submitted at rev 1 must 409 instead of silently storing transmission.
    plant1 = _make_undeclared_plant(system, "Inherited Grid Conflict Plant")
    url1 = _regime_url(system.tenant.pk, system.region.pk, plant1.pk)
    review1 = f"/admin/plants/{system.region.pk}/"
    r1 = admin_client.post(
        url1,
        {
            "operation": "add",
            "revision": None,
            "first_day": jan,
            "licence_kind": "unlicensed",
            "seller": "incumbent_supplier",
        },
        content_type="application/json",
    )
    assert r1.status_code == 200, r1.content
    assert r1.json()["regime"]["revision"] == 1
    assert r1.json()["regime"]["rows"][0]["grid_level"] == "distribution"
    assert r1.json()["regime"]["rows"][0]["field_sources"]["grid_level"] == "assumed"

    grid_change = console_client.post(
        review1,
        {
            "action": "correct_unlicensed_grid_level",
            "grid_level-expected_revision": "1",
            "grid_level-entry": "1",
            "grid_level-grid_level": "transmission",
        },
    )
    assert grid_change.status_code == 302

    march_add = {
        "operation": "add",
        "revision": 1,
        "first_day": mar,
        "licence_kind": "unlicensed",
        "seller": "incumbent_supplier",
        "feeds_consumer_at_connection_point": True,
    }
    stale_add = admin_client.post(url1, march_add, content_type="application/json")
    assert stale_add.status_code == 409, stale_add.content
    assert stale_add.json()["code"] == "regime_entry_changed"
    assert stale_add.json()["current"]["regime"]["revision"] == 2
    assert stale_add.json()["current"]["regime"]["rows"][0]["grid_level"] == "transmission"

    # Re-submitting with refreshed rev 2 stores transmission/declared honestly.
    confirmed_add = admin_client.post(
        url1, {**march_add, "revision": 2}, content_type="application/json"
    )
    assert confirmed_add.status_code == 200, confirmed_add.content
    mar_row = next(row for row in confirmed_add.json()["regime"]["rows"] if row["first_day"] == mar)
    assert mar_row["grid_level"] == "transmission"
    assert mar_row["field_sources"]["grid_level"] == "declared"

    # 2. Same level (distribution) but provenance changed (assumed -> declared) must also 409.
    site2 = _create_site(
        admin_client,
        system.tenant.pk,
        name="Provenance Conflict Plant",
        latitude=38.7,
        longitude=30.7,
        dc_capacity_mw=2.0,
        permitted_power_mw=1.5,
        production_start=jan,
        licence_kind="unlicensed",
        seller="incumbent_supplier",
    )
    r2_id = site2["id"]
    p2_id = site2["plant"]["id"]
    url2 = _regime_url(system.tenant.pk, r2_id, p2_id)
    confirm_dist = console_client.post(
        f"/admin/plants/{r2_id}/",
        {
            "action": "correct_unlicensed_grid_level",
            "grid_level-expected_revision": "1",
            "grid_level-entry": "1",
            "grid_level-grid_level": "distribution",
        },
    )
    assert confirm_dist.status_code == 302
    stale_prov = admin_client.post(url2, march_add, content_type="application/json")
    assert stale_prov.status_code == 409, stale_prov.content
    assert stale_prov.json()["code"] == "regime_entry_changed"

    # 3. Unrelated edit on a later row (leaving in_force and inherited grid level for March
    # unchanged) still passes.
    site3 = _create_site(
        admin_client,
        system.tenant.pk,
        name="Unrelated Edit Plant",
        latitude=38.6,
        longitude=30.6,
        dc_capacity_mw=2.0,
        permitted_power_mw=1.5,
        production_start=jan,
        licence_kind="unlicensed",
        seller="incumbent_supplier",
    )
    r3_id = site3["id"]
    p3_id = site3["plant"]["id"]
    url3 = _regime_url(system.tenant.pk, r3_id, p3_id)
    licensed_may = admin_client.post(
        url3,
        {
            "operation": "add",
            "revision": 1,
            "first_day": may,
            "licence_kind": "licensed",
            "seller": "self",
        },
        content_type="application/json",
    )
    assert licensed_may.status_code == 200, licensed_may.content
    allowed_add = admin_client.post(url3, march_add, content_type="application/json")
    assert allowed_add.status_code == 200, allowed_add.content
    assert allowed_add.json()["regime"]["revision"] == 3

    # 4. Correct switching a licensed row to unlicensed also conflicts when inherited level changed.
    may_entry = next(
        row["entry"] for row in allowed_add.json()["regime"]["rows"] if row["first_day"] == may
    )
    mar_entry = next(
        row["entry"] for row in allowed_add.json()["regime"]["rows"] if row["first_day"] == mar
    )
    grid_mar = console_client.post(
        f"/admin/plants/{r3_id}/",
        {
            "action": "correct_unlicensed_grid_level",
            "grid_level-expected_revision": "3",
            "grid_level-entry": str(mar_entry),
            "grid_level-grid_level": "transmission",
        },
    )
    assert grid_mar.status_code == 302
    stale_switch = admin_client.post(
        url3,
        {
            "operation": "correct",
            "revision": 3,
            "entry": may_entry,
            "first_day": may,
            "licence_kind": "unlicensed",
            "seller": "none",
        },
        content_type="application/json",
    )
    assert stale_switch.status_code == 409, stale_switch.content
    assert stale_switch.json()["code"] == "regime_entry_changed"


def test_slim_regime_correction_and_add_preserve_omitted_fields() -> None:
    system = make_system()
    client = _client_for(system.member)
    today = plant_today()
    day1 = (today - timedelta(days=30)).isoformat()
    day1_fixed = (today - timedelta(days=29)).isoformat()
    day2 = (today - timedelta(days=10)).isoformat()
    site = _create_site(
        client,
        system.tenant.pk,
        name="Slim Licensed Preserve",
        latitude=38.8,
        longitude=30.8,
        licence_kind="licensed",
        seller="aggregator",
        production_start=day1,
    )
    url = _regime_url(system.tenant.pk, site["id"], site["plant"]["id"])

    populated = client.post(
        url,
        {
            "operation": "correct",
            "revision": 1,
            "entry": 1,
            "first_day": day1,
            "licence_kind": "licensed",
            "licence_power_mwe": 120.0,
            "connection_power_mw": 110.0,
            "seller": "aggregator",
            "scheme": "yekdem",
            "scheme_ends_on": "2034-12-31",
            "grid_level": "transmission",
        },
        content_type="application/json",
    )
    assert populated.status_code == 200, populated.content
    rev2_row = populated.json()["regime"]["rows"][0]
    assert rev2_row["warnings"] == ["aggregator_over_100_mw"]

    # Unchanged slim save keeps every omitted field byte for byte and adds no revision.
    unchanged = client.post(
        url,
        {
            "operation": "correct",
            "revision": 2,
            "entry": 1,
            "first_day": day1,
            "licence_kind": "licensed",
            "seller": "aggregator",
            "grid_level": "transmission",
        },
        content_type="application/json",
    )
    assert unchanged.status_code == 200, unchanged.content
    assert unchanged.json()["regime"]["revision"] == 2
    assert unchanged.json()["regime"]["rows"][0] == rev2_row

    # Single-field slim correction preserves every omitted field and warnings.
    slim_correct_payload = {
        "operation": "correct",
        "revision": 2,
        "entry": 1,
        "first_day": day1_fixed,
        "licence_kind": "licensed",
        "seller": "aggregator",
        "grid_level": "transmission",
    }
    corrected = client.post(url, slim_correct_payload, content_type="application/json")
    assert corrected.status_code == 200, corrected.content
    assert corrected.json()["regime"]["revision"] == 3
    rev3_row = corrected.json()["regime"]["rows"][0]
    assert rev3_row == {**rev2_row, "first_day": day1_fixed}

    # Exact retry after an uncertain save is idempotent at the old revision.
    retried = client.post(url, slim_correct_payload, content_type="application/json")
    assert retried.status_code == 200, retried.content
    assert retried.json()["regime"]["revision"] == 3
    assert retried.json()["regime"]["rows"][0] == rev3_row

    # A new dated slim add inherits omitted fields from the row in force on its first day.
    slim_add_payload = {
        "operation": "add",
        "revision": 3,
        "first_day": day2,
        "licence_kind": "licensed",
        "seller": "aggregator",
        "grid_level": "distribution",
    }
    added = client.post(url, slim_add_payload, content_type="application/json")
    assert added.status_code == 200, added.content
    assert added.json()["regime"]["revision"] == 4
    added_row = added.json()["regime"]["rows"][0]
    assert added_row["first_day"] == day2
    assert added_row["grid_level"] == "distribution"
    for field in (
        "licence_power_mwe",
        "connection_power_mw",
        "scheme",
        "scheme_ends_on",
        "warnings",
    ):
        assert added_row[field] == rev3_row[field], field

    # Exact retry of the slim add is idempotent.
    retried_add = client.post(url, slim_add_payload, content_type="application/json")
    assert retried_add.status_code == 200, retried_add.content
    assert retried_add.json()["regime"]["revision"] == 4

    # An explicit null clears its field while the omitted ones stay.
    cleared = client.post(
        url,
        {
            "operation": "correct",
            "revision": 4,
            "entry": added_row["entry"],
            "first_day": day2,
            "licence_kind": "licensed",
            "scheme_ends_on": None,
            "seller": "aggregator",
            "grid_level": "distribution",
        },
        content_type="application/json",
    )
    assert cleared.status_code == 200, cleared.content
    rev5_row = cleared.json()["regime"]["rows"][0]
    assert rev5_row["scheme_ends_on"] is None
    assert rev5_row["scheme"] == "yekdem"

    # A stale slim correction after a hidden field changed on the server conflicts (409).
    stale_after_hidden = client.post(
        url,
        {
            "operation": "correct",
            "revision": 4,
            "entry": added_row["entry"],
            "first_day": (today - timedelta(days=9)).isoformat(),
            "licence_kind": "licensed",
            "seller": "aggregator",
            "grid_level": "distribution",
        },
        content_type="application/json",
    )
    assert stale_after_hidden.status_code == 409, stale_after_hidden.content

    dated_again = client.post(
        url,
        {
            "operation": "correct",
            "revision": 5,
            "entry": added_row["entry"],
            "first_day": day2,
            "licence_kind": "licensed",
            "scheme_ends_on": "2034-12-31",
            "seller": "aggregator",
            "grid_level": "distribution",
        },
        content_type="application/json",
    )
    assert dated_again.status_code == 200, dated_again.content

    # Changing only the seller keeps powers, scheme and its end date.
    self_seller = client.post(
        url,
        {
            "operation": "correct",
            "revision": 6,
            "entry": added_row["entry"],
            "first_day": day2,
            "licence_kind": "licensed",
            "seller": "self",
            "grid_level": "distribution",
        },
        content_type="application/json",
    )
    assert self_seller.status_code == 200, self_seller.content
    rev7_row = self_seller.json()["regime"]["rows"][0]
    assert rev7_row["seller"] == "self"
    assert rev7_row["licence_power_mwe"] == 120.0
    assert rev7_row["connection_power_mw"] == 110.0
    assert rev7_row["scheme"] == "yekdem"
    assert rev7_row["scheme_ends_on"] == "2034-12-31"
    assert rev7_row["grid_level"] == "distribution"

    # Changing licence_kind to unlicensed clears licensed powers & incompatible scheme,
    # while keeping connection_power_mw.
    switched = client.post(
        url,
        {
            "operation": "correct",
            "revision": 7,
            "entry": added_row["entry"],
            "first_day": day2,
            "licence_kind": "unlicensed",
            "seller": "incumbent_supplier",
        },
        content_type="application/json",
    )
    assert switched.status_code == 200, switched.content
    rev8_row = switched.json()["regime"]["rows"][0]
    for cleared_field in (
        "licence_power_mwe",
        "scheme",
        "scheme_ends_on",
    ):
        assert rev8_row[cleared_field] is None, cleared_field
    assert rev8_row["connection_power_mw"] == 110.0
    assert rev8_row["grid_level"] == "distribution"
    assert rev8_row["field_sources"]["grid_level"] == "assumed"


@pytest.mark.parametrize("operation", ["add", "correct"])
def test_a_new_scheme_does_not_take_over_the_end_of_the_one_before(operation: str) -> None:
    from pyracast.plants.regime import paid_market_price, plant_regime

    system = make_system()
    client = _client_for(system.member)
    today = plant_today()
    day1 = (today - timedelta(days=30)).isoformat()
    ended = (today - timedelta(days=11)).isoformat()
    day2 = (today - timedelta(days=10)).isoformat()
    site = _create_site(
        client,
        system.tenant.pk,
        licence_kind="licensed",
        seller="self",
        production_start=day1,
        scheme="other",
        scheme_ends_on=ended,
    )
    url = _regime_url(system.tenant.pk, site["id"], site["plant"]["id"])
    payload = {
        "operation": operation,
        "revision": 1,
        "licence_kind": "licensed",
        "seller": "self",
        "scheme": "yeka",
        **({"first_day": day2} if operation == "add" else {"first_day": day1, "entry": 1}),
    }

    changed = client.post(url, payload, content_type="application/json")
    assert changed.status_code == 200, changed.content
    current = changed.json()["regime"]["rows"][0]
    assert (current["scheme"], current["scheme_ends_on"]) == ("yeka", None)
    assert "scheme_ends_on" not in current["field_sources"]
    recorded = plant_regime(Plant.objects.get(pk=site["plant"]["id"]))
    assert recorded is not None
    assert paid_market_price(recorded[1], today) is False

    retried = client.post(url, payload, content_type="application/json")
    assert retried.status_code == 200, retried.content
    assert retried.json()["regime"] == changed.json()["regime"]


def test_slim_unlicensed_regime_keeps_omitted_fields_and_clears_on_kind_change() -> None:
    system = make_system()
    client = _client_for(system.member)
    today = plant_today()
    day1 = (today - timedelta(days=30)).isoformat()
    day1_fixed = (today - timedelta(days=28)).isoformat()
    day2 = (today - timedelta(days=10)).isoformat()
    plant = _make_undeclared_plant(system, "Slim Unlicensed First")
    url = _regime_url(system.tenant.pk, system.region.pk, plant.pk)

    # First record with no earlier row keeps defaults.
    first = client.post(
        url,
        {
            "operation": "add",
            "revision": None,
            "first_day": day1,
            "licence_kind": "unlicensed",
            "seller": "incumbent_supplier",
            "feeds_consumer_at_connection_point": True,
        },
        content_type="application/json",
    )
    assert first.status_code == 200, first.content
    first_row = first.json()["regime"]["rows"][0]
    assert first_row["connection_power_mw"] is None
    assert first_row["grid_level"] == "distribution"
    assert first_row["field_sources"]["grid_level"] == "assumed"

    populated = client.post(
        url,
        {
            "operation": "correct",
            "revision": 1,
            "entry": 1,
            "first_day": day1,
            "licence_kind": "unlicensed",
            "connection_power_mw": 5.5,
            "seller": "incumbent_supplier",
            "scheme": "unlicensed_purchase",
            "purchase_start": "2024-12-01",
            "feeds_consumer_at_connection_point": True,
        },
        content_type="application/json",
    )
    assert populated.status_code == 200, populated.content
    rev2_row = populated.json()["regime"]["rows"][0]

    # Single-field slim correction keeps all unlicensed fields.
    corrected = client.post(
        url,
        {
            "operation": "correct",
            "revision": 2,
            "entry": 1,
            "first_day": day1_fixed,
            "licence_kind": "unlicensed",
            "seller": "incumbent_supplier",
            "feeds_consumer_at_connection_point": True,
        },
        content_type="application/json",
    )
    assert corrected.status_code == 200, corrected.content
    rev3_row = corrected.json()["regime"]["rows"][0]
    assert rev3_row == {**rev2_row, "first_day": day1_fixed}

    # New dated slim add inherits the unlicensed fields.
    added = client.post(
        url,
        {
            "operation": "add",
            "revision": 3,
            "first_day": day2,
            "licence_kind": "unlicensed",
            "seller": "other",
            "seller_other": "Industrial buyer",
            "feeds_consumer_at_connection_point": True,
        },
        content_type="application/json",
    )
    assert added.status_code == 200, added.content
    rev4_row = added.json()["regime"]["rows"][0]
    assert rev4_row["purchase_start"] == "2024-12-01"
    assert rev4_row["scheme"] == "unlicensed_purchase"

    # Another answer about its own consumer keeps the other unlicensed fields.
    no_consumer = client.post(
        url,
        {
            "operation": "correct",
            "revision": 4,
            "entry": rev4_row["entry"],
            "first_day": day2,
            "licence_kind": "unlicensed",
            "seller": "other",
            "seller_other": "Industrial buyer",
            "feeds_consumer_at_connection_point": False,
        },
        content_type="application/json",
    )
    assert no_consumer.status_code == 200, no_consumer.content
    rev5_row = no_consumer.json()["regime"]["rows"][0]
    assert rev5_row["feeds_consumer_at_connection_point"] is False
    assert rev5_row["purchase_start"] == "2024-12-01"

    # Switching from unlicensed to licensed clears unlicensed fields and does not promote
    # assumed unlicensed grid_level.
    to_licensed = client.post(
        url,
        {
            "operation": "correct",
            "revision": 5,
            "entry": rev4_row["entry"],
            "first_day": day2,
            "licence_kind": "licensed",
            "seller": "self",
        },
        content_type="application/json",
    )
    assert to_licensed.status_code == 200, to_licensed.content
    rev6_row = to_licensed.json()["regime"]["rows"][0]
    for cleared_field in (
        "purchase_start",
        "scheme",
        "feeds_consumer_at_connection_point",
        "seller_other",
        "grid_level",
    ):
        assert rev6_row[cleared_field] is None, cleared_field
    assert rev6_row["connection_power_mw"] == 5.5


def test_stale_regime_add_conflicts_when_in_force_row_changed_while_retries_stay_idempotent() -> (
    None
):
    system = make_system()
    client = _client_for(system.member)
    today = plant_today()
    day1 = (today - timedelta(days=30)).isoformat()
    day2 = (today - timedelta(days=15)).isoformat()
    day3 = (today - timedelta(days=5)).isoformat()
    site = _create_site(
        client,
        system.tenant.pk,
        name="Stale Add Conflict Plant",
        latitude=38.9,
        longitude=30.9,
        licence_kind="licensed",
        seller="aggregator",
        production_start=day1,
    )
    url = _regime_url(system.tenant.pk, site["id"], site["plant"]["id"])

    populated = client.post(
        url,
        {
            "operation": "correct",
            "revision": 1,
            "entry": 1,
            "first_day": day1,
            "licence_kind": "licensed",
            "seller": "aggregator",
            "scheme": "yekdem",
            "grid_level": "transmission",
        },
        content_type="application/json",
    )
    assert populated.status_code == 200, populated.content
    assert populated.json()["regime"]["revision"] == 2

    # Another edit updates a hidden field on the day1 row in force for day3 (rev 2 -> 3).
    updated = client.post(
        url,
        {
            "operation": "correct",
            "revision": 2,
            "entry": 1,
            "first_day": day1,
            "licence_kind": "licensed",
            "licence_power_mwe": 60.0,
            "seller": "aggregator",
            "grid_level": "transmission",
        },
        content_type="application/json",
    )
    assert updated.status_code == 200, updated.content
    assert updated.json()["regime"]["revision"] == 3

    # A stale slim add at revision 2 must 409 rather than merging old hidden fields from rev 2.
    stale_add = client.post(
        url,
        {
            "operation": "add",
            "revision": 2,
            "first_day": day3,
            "licence_kind": "licensed",
            "seller": "aggregator",
            "grid_level": "distribution",
        },
        content_type="application/json",
    )
    assert stale_add.status_code == 409, stale_add.content
    assert stale_add.json()["code"] == "regime_entry_changed"
    assert stale_add.json()["current"]["regime"]["revision"] == 3

    # Adding an intervening row at day2 (rev 3 -> 4) also makes a rev-3 add at day3 conflict.
    intervening = client.post(
        url,
        {
            "operation": "add",
            "revision": 3,
            "first_day": day2,
            "licence_kind": "licensed",
            "seller": "self",
            "grid_level": "transmission",
        },
        content_type="application/json",
    )
    assert intervening.status_code == 200, intervening.content
    assert intervening.json()["regime"]["revision"] == 4

    stale_after_insert = client.post(
        url,
        {
            "operation": "add",
            "revision": 3,
            "first_day": day3,
            "licence_kind": "licensed",
            "seller": "aggregator",
            "grid_level": "distribution",
        },
        content_type="application/json",
    )
    assert stale_after_insert.status_code == 409, stale_after_insert.content
    assert stale_after_insert.json()["code"] == "regime_entry_changed"

    # A fresh add at rev 4 succeeds (rev 4 -> 5), and repeating the exact request is idempotent.
    fresh_payload = {
        "operation": "add",
        "revision": 4,
        "first_day": day3,
        "licence_kind": "licensed",
        "seller": "aggregator",
        "grid_level": "distribution",
    }
    added = client.post(url, fresh_payload, content_type="application/json")
    assert added.status_code == 200, added.content
    assert added.json()["regime"]["revision"] == 5

    retried = client.post(url, fresh_payload, content_type="application/json")
    assert retried.status_code == 200, retried.content
    assert retried.json()["regime"]["revision"] == 5
    assert retried.json()["regime"]["rows"] == added.json()["regime"]["rows"]


def test_declared_unlicensed_grid_level_survives_switch_to_licensed_when_omitted() -> None:
    system = make_system()
    admin_client = _client_for(system.member)
    console_client, _ = verified_admin()
    today = plant_today()
    day1 = (today - timedelta(days=30)).isoformat()
    day2 = (today - timedelta(days=10)).isoformat()
    site = _create_site(
        admin_client,
        system.tenant.pk,
        name="Declared Grid Transition Plant",
        latitude=38.4,
        longitude=30.4,
        licence_kind="unlicensed",
        seller="incumbent_supplier",
        production_start=day1,
    )
    region_id = site["id"]
    plant_id = site["plant"]["id"]
    url = _regime_url(system.tenant.pk, region_id, plant_id)

    # Platform admin declares transmission on the unlicensed row (rev 1 -> 2).
    declared = console_client.post(
        f"/admin/plants/{region_id}/",
        {
            "action": "correct_unlicensed_grid_level",
            "grid_level-expected_revision": "1",
            "grid_level-entry": "1",
            "grid_level-grid_level": "transmission",
        },
    )
    assert declared.status_code == 302

    # Dated add turning licensed without sending grid_level keeps the declared grid level.
    added_licensed = admin_client.post(
        url,
        {
            "operation": "add",
            "revision": 2,
            "first_day": day2,
            "licence_kind": "licensed",
            "seller": "self",
        },
        content_type="application/json",
    )
    assert added_licensed.status_code == 200, added_licensed.content
    day2_row = next(
        row for row in added_licensed.json()["regime"]["rows"] if row["first_day"] == day2
    )
    assert day2_row["grid_level"] == "transmission"
    assert day2_row["field_sources"]["grid_level"] == "declared"

    # Correcting the unlicensed row itself to licensed without sending grid_level also keeps it.
    corrected_licensed = admin_client.post(
        url,
        {
            "operation": "correct",
            "revision": 3,
            "entry": 1,
            "first_day": day1,
            "licence_kind": "licensed",
            "seller": "aggregator",
        },
        content_type="application/json",
    )
    assert corrected_licensed.status_code == 200, corrected_licensed.content
    day1_row = next(
        row for row in corrected_licensed.json()["regime"]["rows"] if row["first_day"] == day1
    )
    assert day1_row["grid_level"] == "transmission"
    assert day1_row["field_sources"]["grid_level"] == "declared"

    # Explicit null still clears grid_level.
    cleared = admin_client.post(
        url,
        {
            "operation": "correct",
            "revision": 4,
            "entry": day2_row["entry"],
            "first_day": day2,
            "licence_kind": "licensed",
            "seller": "self",
            "grid_level": None,
        },
        content_type="application/json",
    )
    assert cleared.status_code == 200, cleared.content
    cleared_row = next(row for row in cleared.json()["regime"]["rows"] if row["first_day"] == day2)
    assert cleared_row["grid_level"] is None
    assert "grid_level" not in cleared_row["field_sources"]


def test_single_shown_field_change_preserves_rest_of_row_whole() -> None:
    system = make_system()
    client = _client_for(system.member)
    today = plant_today()
    day1 = (today - timedelta(days=30)).isoformat()
    site = _create_site(
        client,
        system.tenant.pk,
        name="Single Field Whole Row Plant",
        latitude=38.3,
        longitude=30.3,
        licence_kind="licensed",
        seller="other",
        seller_other="Bilateral Buyer A",
        production_start=day1,
    )
    url = _regime_url(system.tenant.pk, site["id"], site["plant"]["id"])

    populated = client.post(
        url,
        {
            "operation": "correct",
            "revision": 1,
            "entry": 1,
            "first_day": day1,
            "licence_kind": "licensed",
            "licence_power_mwe": 80.0,
            "connection_power_mw": 75.0,
            "seller": "other",
            "seller_other": "Bilateral Buyer A",
            "scheme": "other",
            "scheme_ends_on": "2035-12-31",
            "grid_level": "transmission",
        },
        content_type="application/json",
    )
    assert populated.status_code == 200, populated.content
    rev2_row = populated.json()["regime"]["rows"][0]

    # Change only grid_level; every other field on the row stays identical.
    grid_changed = client.post(
        url,
        {
            "operation": "correct",
            "revision": 2,
            "entry": 1,
            "first_day": day1,
            "licence_kind": "licensed",
            "seller": "other",
            "seller_other": "Bilateral Buyer A",
            "grid_level": "distribution",
        },
        content_type="application/json",
    )
    assert grid_changed.status_code == 200, grid_changed.content
    rev3_row = grid_changed.json()["regime"]["rows"][0]
    assert rev3_row == {**rev2_row, "grid_level": "distribution"}

    # Change only seller_other; every other field on the row stays identical.
    seller_changed = client.post(
        url,
        {
            "operation": "correct",
            "revision": 3,
            "entry": 1,
            "first_day": day1,
            "licence_kind": "licensed",
            "seller": "other",
            "seller_other": "Bilateral Buyer B",
            "grid_level": "distribution",
        },
        content_type="application/json",
    )
    assert seller_changed.status_code == 200, seller_changed.content
    rev4_row = seller_changed.json()["regime"]["rows"][0]
    assert rev4_row == {**rev3_row, "seller_other": "Bilateral Buyer B"}


def test_another_scheme_and_its_end_survive_licence_kind_changes() -> None:
    system = make_system()
    client = _client_for(system.member)
    today = plant_today()
    day1 = (today - timedelta(days=30)).isoformat()
    site = _create_site(
        client,
        system.tenant.pk,
        name="Scheme Other Survival Plant",
        latitude=38.2,
        longitude=30.2,
        licence_kind="licensed",
        seller="self",
        production_start=day1,
    )
    url = _regime_url(system.tenant.pk, site["id"], site["plant"]["id"])

    populated = client.post(
        url,
        {
            "operation": "correct",
            "revision": 1,
            "entry": 1,
            "first_day": day1,
            "licence_kind": "licensed",
            "licence_power_mwe": 50.0,
            "connection_power_mw": 45.0,
            "seller": "self",
            "scheme": "other",
            "scheme_ends_on": "2035-06-30",
            "grid_level": "transmission",
        },
        content_type="application/json",
    )
    assert populated.status_code == 200, populated.content

    # Licensed -> unlicensed keeps scheme="other" and all details while clearing licensed powers.
    to_unlicensed = client.post(
        url,
        {
            "operation": "correct",
            "revision": 2,
            "entry": 1,
            "first_day": day1,
            "licence_kind": "unlicensed",
            "seller": "incumbent_supplier",
            "feeds_consumer_at_connection_point": True,
        },
        content_type="application/json",
    )
    assert to_unlicensed.status_code == 200, to_unlicensed.content
    unlicensed_row = to_unlicensed.json()["regime"]["rows"][0]
    assert unlicensed_row["licence_power_mwe"] is None
    assert unlicensed_row["connection_power_mw"] == 45.0
    assert unlicensed_row["scheme"] == "other"
    assert unlicensed_row["scheme_ends_on"] == "2035-06-30"

    # Add unlicensed paperwork & site, then switch back to licensed: scheme="other" still survives.
    with_unlicensed_details = client.post(
        url,
        {
            "operation": "correct",
            "revision": 3,
            "entry": 1,
            "first_day": day1,
            "licence_kind": "unlicensed",
            "seller": "incumbent_supplier",
            "purchase_start": "2024-06-01",
            "feeds_consumer_at_connection_point": True,
        },
        content_type="application/json",
    )
    assert with_unlicensed_details.status_code == 200, with_unlicensed_details.content

    back_to_licensed = client.post(
        url,
        {
            "operation": "correct",
            "revision": 4,
            "entry": 1,
            "first_day": day1,
            "licence_kind": "licensed",
            "seller": "self",
        },
        content_type="application/json",
    )
    assert back_to_licensed.status_code == 200, back_to_licensed.content
    licensed_row = back_to_licensed.json()["regime"]["rows"][0]
    assert licensed_row["purchase_start"] is None
    assert licensed_row["feeds_consumer_at_connection_point"] is None
    assert licensed_row["scheme"] == "other"
    assert licensed_row["scheme_ends_on"] == "2035-06-30"

    # A scheme without an end drops the omitted end of the one before.
    market = client.post(
        url,
        {
            "operation": "correct",
            "revision": 5,
            "entry": 1,
            "first_day": day1,
            "licence_kind": "licensed",
            "seller": "self",
            "scheme": "market",
        },
        content_type="application/json",
    )
    assert market.status_code == 200, market.content
    assert market.json()["regime"]["rows"][0]["scheme_ends_on"] is None


def test_saving_without_touching_assumed_seller_keeps_it_assumed() -> None:
    system = make_system()
    client = _client_for(system.member)
    day1 = (plant_today() - timedelta(days=30)).isoformat()
    day2 = (plant_today() - timedelta(days=2)).isoformat()

    licensed = _create_site(
        client,
        system.tenant.pk,
        name="Licensed Assumed Seller",
        latitude=39.2,
        longitude=32.2,
        licence_kind="licensed",
        seller=None,
        production_start=day1,
    )
    assert licensed["plant"]["regime"]["rows"][0]["seller"] == "self"
    assert licensed["plant"]["regime"]["rows"][0]["field_sources"]["seller"] == "assumed"
    lic_url = _regime_url(system.tenant.pk, licensed["id"], licensed["plant"]["id"])

    # Saving without touching seller (no-op and editing another field) keeps seller assumed.
    noop = client.post(
        lic_url,
        {
            "operation": "correct",
            "revision": 1,
            "entry": 1,
            "first_day": day1,
            "licence_kind": "licensed",
            "grid_level": None,
        },
        content_type="application/json",
    )
    assert noop.status_code == 200, noop.content
    assert noop.json()["regime"]["revision"] == 1
    assert noop.json()["regime"]["rows"][0]["field_sources"]["seller"] == "assumed"

    edited = client.post(
        lic_url,
        {
            "operation": "correct",
            "revision": 1,
            "entry": 1,
            "first_day": day1,
            "licence_kind": "licensed",
            "grid_level": "transmission",
        },
        content_type="application/json",
    )
    assert edited.status_code == 200, edited.content
    edited_row = edited.json()["regime"]["rows"][0]
    assert edited_row["seller"] == "self"
    assert edited_row["field_sources"]["seller"] == "assumed"
    assert edited_row["grid_level"] == "transmission"

    # Switching licence kind without choosing a seller is refused.
    switched = client.post(
        lic_url,
        {
            "operation": "correct",
            "revision": 2,
            "entry": 1,
            "first_day": day1,
            "licence_kind": "unlicensed",
        },
        content_type="application/json",
    )
    assert switched.status_code == 400
    assert "seller" in switched.json()["fields"]

    # Explicitly choosing the seller flips assumed -> declared, and then omitting seller fails.
    confirmed = client.post(
        lic_url,
        {
            "operation": "correct",
            "revision": 2,
            "entry": 1,
            "first_day": day1,
            "licence_kind": "licensed",
            "seller": "self",
            "grid_level": "transmission",
        },
        content_type="application/json",
    )
    assert confirmed.status_code == 200, confirmed.content
    assert confirmed.json()["regime"]["rows"][0]["field_sources"]["seller"] == "declared"
    missing_after_declared = client.post(
        lic_url,
        {
            "operation": "correct",
            "revision": 3,
            "entry": 1,
            "first_day": day1,
            "licence_kind": "licensed",
            "grid_level": "distribution",
        },
        content_type="application/json",
    )
    assert missing_after_declared.status_code == 400
    assert "seller" in missing_after_declared.json()["fields"]

    # Unlicensed plant with assumed seller also keeps seller assumed on correct and add.
    unlicensed = _create_site(
        client,
        system.tenant.pk,
        name="Unlicensed Assumed Seller",
        latitude=39.3,
        longitude=32.3,
        licence_kind="unlicensed",
        seller="incumbent_supplier",
        production_start=day1,
    )
    assert unlicensed["plant"]["regime"]["rows"][0]["field_sources"]["seller"] == "assumed"
    unlic_url = _regime_url(system.tenant.pk, unlicensed["id"], unlicensed["plant"]["id"])
    unlic_correct = client.post(
        unlic_url,
        {
            "operation": "correct",
            "revision": 1,
            "entry": 1,
            "first_day": day1,
            "licence_kind": "unlicensed",
            "feeds_consumer_at_connection_point": True,
        },
        content_type="application/json",
    )
    assert unlic_correct.status_code == 200, unlic_correct.content
    assert unlic_correct.json()["regime"]["rows"][0]["seller"] == "incumbent_supplier"
    assert unlic_correct.json()["regime"]["rows"][0]["field_sources"]["seller"] == "assumed"

    unlic_add = client.post(
        unlic_url,
        {
            "operation": "add",
            "revision": 2,
            "first_day": day2,
            "licence_kind": "unlicensed",
            "feeds_consumer_at_connection_point": False,
        },
        content_type="application/json",
    )
    assert unlic_add.status_code == 200, unlic_add.content
    assert unlic_add.json()["regime"]["rows"][1]["seller"] == "incumbent_supplier"
    assert unlic_add.json()["regime"]["rows"][1]["field_sources"]["seller"] == "assumed"
