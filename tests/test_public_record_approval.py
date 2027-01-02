import json
import re
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from html import unescape
from types import MappingProxyType
from typing import Any

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import OutboundMail
from pyracast.metering.code_state import workspace_code_state
from pyracast.metering.directory_models import DirectoryScope
from pyracast.metering.directory_reconcile import reconcile_pending_proposals
from pyracast.metering.models import EpiasConnection, LookupOutcome, PlantCodeProposal
from pyracast.metering.plant_codes import propose_code
from pyracast.notifications.models import ReminderSchedule
from pyracast.plants.approval import (
    PUBLIC_RECORD_CHANGED,
    CheckedDocument,
    decide_review,
    resubmit_region,
)
from pyracast.plants.capacity import CapacityArray, plant_capacity
from pyracast.plants.known_plants import KnownPlantCatalog, load_known_plants
from pyracast.plants.known_plants.review import (
    MIN_SITE_RADIUS_KM,
    _entry_mounting,
    compare_public_record,
    site_radius_km,
)
from pyracast.plants.models import (
    ArrayPlacement,
    MountKind,
    Plant,
    PlantConfiguration,
    RegimeEvidenceKind,
)
from pyracast.plants.regime import CorrectRegime, plant_regime, save_regime
from pyracast.platform_admin.plant_review import _fmt_fact_value, _fmt_licence, _fmt_mount
from pyracast.regions.audit import _public_record_audit
from pyracast.regions.models import AuditAction, AuditEvent, Region, RegionStatus
from tests.support.admin_setup import form_fields
from tests.support.api import expired_admin, verified_admin
from tests.support.approvals import approve_region
from tests.support.domain import System, make_system
from tests.support.market_directory import hold_directory

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])

HAMAL_EIC = "40W0000000123055"
VIRANSEHIR_EIC = "40W0000050050039"
RENOE_EIC = "40W000000011623X"
UNLISTED_EIC = "40W0000000000014"


def _workspace_client(user: User) -> Client:
    client = Client()
    client.force_login(user)
    return client


def _hamal_payload(**overrides: Any) -> dict[str, Any]:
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


def _register_short_way(
    system: System,
    payload: dict[str, Any],
    *,
    reconcile: bool = True,
    seed_directory: bool = True,
    directory_rows: list[tuple[str, str, str]] | None = None,
) -> tuple[Region, Plant]:
    if not system.member.email:
        system.member.email = f"{system.member.username}@example.com"
        system.member.save(update_fields=["email"])
    EmailAddress.objects.get_or_create(
        user=system.member,
        email=system.member.email,
        defaults={"primary": True, "verified": True},
    )
    eic = str(payload.get("eic") or "")
    rows = directory_rows or (
        [(str(payload.get("eic_registered_name") or payload["name"]).upper(), "PLANT", eic)]
        if eic
        else []
    )
    if seed_directory and rows:
        hold_directory(rows, DirectoryScope.REALTIME)
        hold_directory(rows, DirectoryScope.SETTLEMENT)
    resp = _workspace_client(system.member).post(
        f"/api/tenants/{system.tenant.pk}/sites/",
        data=json.dumps(payload),
        content_type="application/json",
    )
    assert resp.status_code == 201, resp.content
    region = Region.objects.get(pk=resp.json()["id"])
    plant = Plant.objects.get(region=region)
    if reconcile and rows:
        reconcile_pending_proposals(timezone.now())
    return region, plant


def _approval_summary_text(html: str) -> str | None:
    match = re.search(
        r'<p class="production-state production-state--approval">\s*'
        r'<a href="#production-data-title">(.*?)</a>',
        html,
        re.S,
    )
    return " ".join(match.group(1).split()) if match else None


def _diff_labels(html: str) -> list[str]:
    return [
        re.sub(r"<[^>]+>", "", match).strip()
        for match in re.findall(r'<p class="record-diff-label">(.*?)</p>', html, re.S)
    ]


def test_agrees_with_public_record_approves_in_one_press_and_audits_comparison() -> None:
    system = make_system(label="agrees")
    # Offset by ~220m (< 495m plant size radius for 10.9 MWp Hamal GES): still agrees.
    region, plant = _register_short_way(system, _hamal_payload(latitude=39.0958, longitude=37.3327))
    assert site_radius_km(10.9, 9.0) > 0.45

    client, _ = verified_admin()
    # Waiting list and overview show the verdict badge in both languages.
    list_en = unescape(
        client.get(
            reverse("admin:workspace_plants") + "?status=pending",
            headers={"Accept-Language": "en"},
        ).content.decode()
    )
    assert "Agrees with record" in list_en
    list_tr = unescape(
        client.get(
            reverse("admin:workspace_plants") + "?status=pending",
            headers={"Accept-Language": "tr"},
        ).content.decode()
    )
    assert "Kay\u0131tla uyumlu" in list_tr
    overview_en = unescape(
        client.get(reverse("admin:index"), headers={"Accept-Language": "en"}).content.decode()
    )
    assert "Agrees with record" in overview_en

    # Detail page opens with one-line verdict, compact figures, single main Approve/Onayla button.
    url = reverse("admin:workspace_plant", args=(region.pk,))
    page_tr = unescape(client.get(url, headers={"Accept-Language": "tr"}).content.decode())
    assert "Kamusal kay\u0131tla uyumlu" in page_tr
    assert page_tr.count('value="approve"') == 1
    assert ">Onayla</button>" in page_tr
    assert 'id="weather-approval-estimate"' not in page_tr
    assert "Üretim verisi EPİAŞ'tan kendiliğinden gelir." in page_tr
    assert _approval_summary_text(page_tr) == (
        f"Üretim verisi: EPİAŞ eşleşmesi kabul edildi · EIC {HAMAL_EIC}"
    )
    assert "Sahadaki ekipman" not in page_tr
    assert "Tüm santral bilgileri ve işlemler" in page_tr

    page_en_resp = client.get(url, headers={"Accept-Language": "en"})
    page_en = unescape(page_en_resp.content.decode())
    assert "Agrees with the public record" in page_en
    assert page_en.count('value="approve"') == 1
    assert ">Approve</button>" in page_en
    assert 'id="weather-approval-estimate"' not in page_en
    assert "Production data comes automatically from EPİAŞ." in page_en
    assert _approval_summary_text(page_en) == (
        f"Production data: EPİAŞ match accepted · EIC {HAMAL_EIC}"
    )
    assert 'class="record-diff-list"' not in page_en

    # One press does everything approval needs today.
    fields = form_fields(page_en_resp.content, "approve")
    assert fields["public_record"]
    approved = client.post(url, {**fields, "action": "approve"})
    assert approved.status_code == 302
    assert approved["Location"].endswith(f"/admin/plants/{region.pk}/#weather-history")

    region.refresh_from_db()
    plant.refresh_from_db()
    assert region.status == RegionStatus.APPROVED
    assert plant.current_configuration_id is not None
    assert ReminderSchedule.objects.filter(region=region, enabled=True).exists()
    # Firm's own coordinates (39.0958) were never silently replaced by the catalog's (39.0938).
    assert region.latitude == pytest.approx(39.0958)

    events = list(AuditEvent.objects.filter(region=region, action=AuditAction.REGION_APPROVED))
    assert len(events) == 1
    audit = events[0].details
    assert audit["market_code"]["code"] == HAMAL_EIC
    pr = audit["public_record"]
    assert pr["eic"] == HAMAL_EIC
    assert pr["as_of"] == load_known_plants().as_of.isoformat()
    assert pr["verdict"] == "agrees"
    assert pr["other_workspaces"] == 0
    assert all(entry["status"] == "agrees" for entry in pr["compared"].values())


@pytest.mark.parametrize("card", ["dual_axis", "tracker"])
def test_public_dual_axis_record_compares_kind_without_direction(
    monkeypatch: pytest.MonkeyPatch, card: str
) -> None:
    catalog = load_known_plants()
    record = replace(catalog.by_eic[HAMAL_EIC], mount_card="dual_axis", direction=None)
    adjusted = replace(catalog, by_eic=MappingProxyType({**catalog.by_eic, HAMAL_EIC: record}))
    monkeypatch.setattr("pyracast.plants.known_plants.review.load_known_plants", lambda: adjusted)
    system = make_system(label="dual")
    region, _ = _register_short_way(system, _hamal_payload(mount_card=card, direction=None))
    client, _ = verified_admin()
    url = reverse("admin:workspace_plant", args=(region.pk,))
    page = client.get(url, headers={"Accept-Language": "en"})
    assert ("Agrees with the public record" in page.content.decode()) == (card == "dual_axis")
    assert "Dual-axis tracker" in page.content.decode()
    if card == "dual_axis":
        fields = form_fields(page.content, "approve")
        response = client.post(url, {**fields, "action": "approve"})
        assert response.status_code == 302
        region.refresh_from_db()
        assert region.status == RegionStatus.APPROVED


def test_tracker_plant_agrees_with_public_record() -> None:
    system = make_system(label="tracker")
    region, _ = _register_short_way(
        system,
        {
            "name": "G4-Viranşehir-8 GES",
            "latitude": 37.3968,
            "longitude": 39.9351,
            "mount_card": "tracker",
            "licence_choice": "licensed",
            "seller": "self",
            "eic": VIRANSEHIR_EIC,
            "eic_registered_name": "G4-VİRANŞEHİR-8 GES",
            "scheme": "yeka",
            "dc_capacity_mw": 65.0,
            "permitted_power_mw": 50.0,
            "production_start": "2025-02-17",
            "site_equipment": "none",
        },
    )
    client, _ = verified_admin()
    page = unescape(
        client.get(
            reverse("admin:workspace_plant", args=(region.pk,)),
            headers={"Accept-Language": "en"},
        ).content.decode()
    )
    assert "Agrees with the public record" in page


@pytest.mark.parametrize(
    ("fact_key", "expected_label", "overrides", "reconcile"),
    [
        ("code", "EIC code", {}, False),
        ("name", "Plant name", {"name": "Other Solar Park"}, True),
        ("dc_capacity_mw", "Panel capacity (MWp)", {"dc_capacity_mw": 14.5}, True),
        ("permitted_power_mw", "Licence power", {"permitted_power_mw": 7.5}, True),
        ("place", "Location", {"latitude": 39.12, "longitude": 37.3327}, True),
        ("licence", "Licence and sales", {"seller": "self"}, True),
        ("licence", "Licence and sales", {"scheme": "market", "scheme_ends_on": None}, True),
        (
            "licence",
            "Licence and sales",
            {"scheme": "yekdem", "scheme_ends_on": "2029-12-31"},
            True,
        ),
        ("mounting", "Mounting", {"mount_card": "tracker", "direction": None}, True),
        ("mounting", "Mounting", {"direction": "east"}, True),
        ("production_start", "Production start date", {"production_start": "2019-08-01"}, True),
        ("site_equipment", "On-site equipment", {"site_equipment": "storage"}, True),
    ],
    ids=[
        "code_unverified",
        "name",
        "dc_power",
        "permitted_power",
        "place_outside_radius",
        "licence_seller",
        "licence_scheme",
        "licence_scheme_end",
        "mounting_kind",
        "mounting_direction",
        "production_start",
        "site_equipment",
    ],
)
def test_differs_in_each_fact_shows_only_the_diff_and_preserves_firms_figures(
    fact_key: str,
    expected_label: str,
    overrides: dict[str, Any],
    reconcile: bool,
) -> None:
    system = make_system(label=f"diff-{fact_key}")
    payload = _hamal_payload(**overrides)
    if payload.get("direction") is None:
        payload.pop("direction", None)
    if payload.get("scheme_ends_on") is None:
        payload.pop("scheme_ends_on", None)
    region, plant = _register_short_way(system, payload, reconcile=reconcile)

    client, _ = verified_admin()
    # Waiting list shows Differs (1)
    listing = unescape(
        client.get(
            reverse("admin:workspace_plants") + "?status=pending",
            headers={"Accept-Language": "en"},
        ).content.decode()
    )
    assert "Differs (1)" in listing

    url = reverse("admin:workspace_plant", args=(region.pk,))
    resp = client.get(url, headers={"Accept-Language": "en"})
    html = unescape(resp.content.decode())
    assert "Differs from the public record (1)" in html
    labels = _diff_labels(html)
    assert len(labels) == 1
    assert labels[0].startswith(expected_label)
    assert "Public record" in html
    assert "Firm's entry" in html

    if not reconcile:
        # Unverified code still requires documentary evidence before approval.
        assert 'name="checked_document-reference"' in html
        fields = form_fields(resp.content, "approve") | {
            "action": "approve",
            "checked_document-kind": "epdk_licence",
            "checked_document-reference": "EÜ/1-1/1",
        }
        assert client.post(url, fields).status_code == 302
        region.refresh_from_db()
        assert region.status == RegionStatus.APPROVED
        assert plant.regime_evidence.get().reference == "EÜ/1-1/1"
        return

    # Approving preserves the firm's own submitted values and audits the diff.
    fields = form_fields(resp.content, "approve")
    approved = client.post(url, {**fields, "action": "approve"})
    assert approved.status_code == 302

    region.refresh_from_db()
    plant.refresh_from_db()
    assert region.status == RegionStatus.APPROVED
    cap = plant_capacity(plant)
    reg = plant_regime(plant)
    assert cap is not None
    assert reg is not None
    if "name" in overrides:
        assert plant.name == overrides["name"]
    if "dc_capacity_mw" in overrides:
        assert cap[1][0].dc_capacity_mw == pytest.approx(overrides["dc_capacity_mw"])
    if "permitted_power_mw" in overrides:
        assert cap[1][0].export_limit_mw == pytest.approx(overrides["permitted_power_mw"])
    if "latitude" in overrides:
        assert region.latitude == pytest.approx(overrides["latitude"])
    if "seller" in overrides:
        assert reg[1][0].seller == overrides["seller"]
    if "scheme" in overrides:
        assert reg[1][0].scheme == overrides["scheme"]

    event = AuditEvent.objects.get(region=region, action=AuditAction.REGION_APPROVED)
    pr = event.details["public_record"]
    assert pr["verdict"] == "differs"
    assert pr["compared"][fact_key]["status"] == "differs"
    for other_key, entry in pr["compared"].items():
        if other_key != fact_key:
            assert entry["status"] == "agrees", (other_key, entry)


def test_partial_public_record_agrees_and_lists_unrecorded_facts() -> None:
    # Renoe GES has no dc_capacity_mw in known_plants.json.
    system = make_system(label="partial")
    region, _ = _register_short_way(
        system,
        {
            "name": "Renoe GES",
            "latitude": 37.4401,
            "longitude": 29.439,
            "mount_card": "tracker",
            "licence_choice": "licensed",
            "seller": "aggregator",
            "eic": RENOE_EIC,
            "eic_registered_name": "RENOE GES",
            "scheme": "yekdem",
            "scheme_ends_on": "2027-12-31",
            "dc_capacity_mw": 12.0,
            "permitted_power_mw": 10.0,
            "production_start": "2017-10-13",
            "site_equipment": "none",
        },
    )
    client, _ = verified_admin()
    listing = unescape(
        client.get(
            reverse("admin:workspace_plants") + "?status=pending",
            headers={"Accept-Language": "en"},
        ).content.decode()
    )
    assert "Agrees with record" in listing

    url = reverse("admin:workspace_plant", args=(region.pk,))
    html_en = unescape(client.get(url, headers={"Accept-Language": "en"}).content.decode())
    assert "Agrees with the public record" in html_en
    assert "Not on record: Panel capacity (MWp)." in html_en
    assert _diff_labels(html_en) == []

    html_tr = unescape(client.get(url, headers={"Accept-Language": "tr"}).content.decode())
    assert "Kamusal kay\u0131tla uyumlu" in html_tr
    assert "Kay\u0131tta olmayan: Panel kurulu gücü (MWp)." in html_tr


def test_no_public_record_keeps_todays_full_page_and_no_record_badge() -> None:
    system = make_system(label="norecord")
    region, _ = _register_short_way(
        system,
        _hamal_payload(
            name="Unlisted GES",
            eic=UNLISTED_EIC,
            eic_registered_name="UNLISTED GES",
        ),
    )
    client, _ = verified_admin()
    listing = unescape(
        client.get(
            reverse("admin:workspace_plants") + "?status=pending",
            headers={"Accept-Language": "en"},
        ).content.decode()
    )
    assert "No record" in listing

    url = reverse("admin:workspace_plant", args=(region.pk,))
    resp = client.get(url, headers={"Accept-Language": "en"})
    html = unescape(resp.content.decode())
    assert "record-verdict-panel" not in html
    assert ">Approve plant</button>" in html

    fields = form_fields(resp.content, "approve")
    assert fields["public_record"] == ""
    assert client.post(url, {**fields, "action": "approve"}).status_code == 302
    event = AuditEvent.objects.get(region=region, action=AuditAction.REGION_APPROVED)
    assert "public_record" not in event.details


def test_second_workspace_with_same_code_warns_operator_keeps_both_and_hides_firm_name() -> None:
    first = make_system(label="firm-a")
    first.tenant.name = "Alpha Enerji A.Ş."
    first.tenant.save(update_fields=["name"])
    # Make Alpha a real customer workspace (has active member/mail, not silent).
    first_region, first_plant = _register_short_way(first, _hamal_payload())
    client, operator = verified_admin()
    first_url = reverse("admin:workspace_plant", args=(first_region.pk,))
    first_fields = form_fields(client.get(first_url).content, "approve")
    assert client.post(first_url, {**first_fields, "action": "approve"}).status_code == 302
    EpiasConnection.objects.create(
        plant=first_plant,
        provider_plant_id=9001,
        eic=HAMAL_EIC,
        name="HAMAL GES",
        connected_by=operator,
    )

    second = make_system(label="firm-b")
    second.tenant.name = "Beta Güneş A.Ş."
    second.tenant.save(update_fields=["name"])
    second_region, second_plant = _register_short_way(
        second, _hamal_payload(), seed_directory=False
    )

    # Waiting list flags other workspace.
    list_html = unescape(
        client.get(
            reverse("admin:workspace_plants") + "?status=pending",
            headers={"Accept-Language": "en"},
        ).content.decode()
    )
    assert "Also in another workspace" in list_html

    # Operator review page plainly states another workspace has this code and both stay separate.
    second_url = reverse("admin:workspace_plant", args=(second_region.pk,))
    page_en_resp = client.get(second_url, headers={"Accept-Language": "en"})
    page_en = unescape(page_en_resp.content.decode())
    assert "Another workspace already has this code:" in page_en
    assert "Alpha Enerji A.Ş." in page_en
    assert "Both workspaces keep a plant of their own and neither sees the other's." in page_en
    assert "Never name that firm to the asking firm." in page_en

    page_tr = unescape(client.get(second_url, headers={"Accept-Language": "tr"}).content.decode())
    assert "Başka bir çal\u0131şma alan\u0131nda bu kod zaten var:" in page_tr
    assert (
        "Her iki çal\u0131şma alan\u0131n\u0131n kendi santrali olur ve birbirini görmez."
        in page_tr
    )

    # Approving succeeds; both keep their own plant; neither sees the other's.
    fields = form_fields(page_en_resp.content, "approve")
    assert client.post(second_url, {**fields, "action": "approve"}).status_code == 302
    first_region.refresh_from_db()
    second_region.refresh_from_db()
    assert first_region.status == RegionStatus.APPROVED
    assert second_region.status == RegionStatus.APPROVED
    assert first_plant.pk != second_plant.pk

    # Audit records count only, never the other firm's name.
    event = AuditEvent.objects.get(region=second_region, action=AuditAction.REGION_APPROVED)
    assert event.details["public_record"]["other_workspaces"] == 1
    assert "Alpha Enerji" not in json.dumps(event.details)

    # Asking firm's API and approval mail NEVER see Alpha Enerji's name or plant.
    beta_client = _workspace_client(second.member)
    beta_sites = beta_client.get(f"/api/tenants/{second.tenant.pk}/sites/")
    assert beta_sites.status_code == 200
    beta_ids = {row["id"] for row in beta_sites.json()["results"]}
    assert second_region.pk in beta_ids
    assert first_region.pk not in beta_ids
    assert "Alpha Enerji" not in beta_sites.content.decode()

    beta_code = beta_client.get(
        f"/api/tenants/{second.tenant.pk}/regions/{second_region.pk}/plants/{second_plant.pk}/code/"
    )
    assert beta_code.status_code == 200
    assert "Alpha Enerji" not in beta_code.content.decode()

    alpha_sites = _workspace_client(first.member).get(f"/api/tenants/{first.tenant.pk}/sites/")
    assert alpha_sites.status_code == 200
    alpha_ids = {row["id"] for row in alpha_sites.json()["results"]}
    assert first_region.pk in alpha_ids
    assert second_region.pk not in alpha_ids
    assert "Beta Güneş" not in alpha_sites.content.decode()

    mails = OutboundMail.objects.filter(tenant_id=second.tenant.pk)
    assert mails.exists()
    for mail in mails:
        assert "Alpha Enerji" not in json.dumps(mail.context)


@pytest.mark.parametrize("document", [{}, {"checked_document-reference": " "}])
def test_record_renewed_between_page_and_press_refuses_and_re_renders_updated_record(
    monkeypatch: pytest.MonkeyPatch, document: dict[str, str]
) -> None:
    system = make_system(label="renewed")
    region, plant = _register_short_way(system, _hamal_payload())
    client, _ = verified_admin()
    url = reverse("admin:workspace_plant", args=(region.pk,))

    first_resp = client.get(url, headers={"Accept-Language": "en"})
    assert "Agrees with the public record" in unescape(first_resp.content.decode())
    stale_fields = form_fields(first_resp.content, "approve")

    # Public record catalog is renewed with a newer date and updated DC capacity.
    base_catalog = load_known_plants()
    updated_hamal = replace(base_catalog.by_eic[HAMAL_EIC], dc_capacity_mw=12.5)
    renewed_catalog = KnownPlantCatalog(
        as_of=base_catalog.as_of + timedelta(days=1),
        by_eic=MappingProxyType({**base_catalog.by_eic, HAMAL_EIC: updated_hamal}),
    )
    monkeypatch.setattr(
        "pyracast.plants.known_plants.review.load_known_plants", lambda: renewed_catalog
    )

    refused = client.post(
        url, {**stale_fields, **document, "action": "approve"}, headers={"Accept-Language": "en"}
    )
    assert refused.status_code == 400
    refused_html = unescape(refused.content.decode())
    assert str(PUBLIC_RECORD_CHANGED) in refused_html
    assert "Differs from the public record (1)" in refused_html
    assert "12.5 MWp" in refused_html

    region.refresh_from_db()
    assert region.status == RegionStatus.PENDING
    assert not PlantConfiguration.objects.filter(plant=plant).exists()
    assert not AuditEvent.objects.filter(region=region, action=AuditAction.REGION_APPROVED).exists()

    # Approving from the refreshed page succeeds and audits the renewed comparison.
    fresh_fields = form_fields(refused.content, "approve")
    assert fresh_fields["public_record"] != stale_fields["public_record"]
    approved = client.post(url, {**fresh_fields, "action": "approve"})
    assert approved.status_code == 302
    event = AuditEvent.objects.get(region=region, action=AuditAction.REGION_APPROVED)
    assert event.details["public_record"]["as_of"] == renewed_catalog.as_of.isoformat()
    assert event.details["public_record"]["verdict"] == "differs"
    assert event.details["public_record"]["compared"]["dc_capacity_mw"]["record"] == 12.5


def test_double_press_approves_once_with_single_audit_and_single_email() -> None:
    system = make_system(label="double")
    region, _ = _register_short_way(system, _hamal_payload())
    client, _ = verified_admin()
    url = reverse("admin:workspace_plant", args=(region.pk,))
    fields = form_fields(client.get(url).content, "approve")

    first = client.post(url, {**fields, "action": "approve"}, follow=True)
    assert first.redirect_chain[0][1] == 302
    assert [str(m) for m in first.context["messages"]] == ["Plant approved."]

    second = client.post(url, {**fields, "action": "approve"}, follow=True)
    assert second.redirect_chain[0][1] == 302
    assert [str(m) for m in second.context["messages"]] == ["This plant is already approved."]

    assert AuditEvent.objects.filter(region=region, action=AuditAction.REGION_APPROVED).count() == 1
    assert OutboundMail.objects.filter(tenant_id=system.tenant.pk).count() == 1


def test_missing_right_and_expired_passkey_proof_are_refused() -> None:
    system = make_system(label="rights")
    region, _ = _register_short_way(system, _hamal_payload())
    url = reverse("admin:workspace_plant", args=(region.pk,))

    admin_client, _ = verified_admin()
    fields = form_fields(admin_client.get(url).content, "approve")

    # 1. Anonymous user cannot view or approve.
    anon = Client()
    assert anon.post(url, {**fields, "action": "approve"}).status_code == 302
    assert Region.objects.get(pk=region.pk).status == RegionStatus.PENDING

    # 2. Workspace member (not platform admin) cannot view or approve.
    member_client = _workspace_client(system.member)
    member_resp = member_client.post(url, {**fields, "action": "approve"})
    assert member_resp.status_code == 302
    assert member_resp["Location"].startswith("/admin/login/")
    assert member_client.get(member_resp["Location"])["Location"] == "/app/"
    assert Region.objects.get(pk=region.pk).status == RegionStatus.PENDING

    # 3. Platform admin with expired console proof is refused with 403 and confirmation demand.
    expired_client, _ = expired_admin()
    expired_resp = expired_client.post(url, {**fields, "action": "approve"})
    assert expired_resp.status_code == 403
    assert "X-Console-Confirmation" in expired_resp.headers
    assert Region.objects.get(pk=region.pk).status == RegionStatus.PENDING
    assert not AuditEvent.objects.filter(region=region, action=AuditAction.REGION_APPROVED).exists()


def test_reject_records_single_audit_entry_with_what_was_compared() -> None:
    system = make_system(label="reject-pr")
    region, _ = _register_short_way(system, _hamal_payload(dc_capacity_mw=25.0))
    client, _ = verified_admin()
    plant_url = reverse("admin:workspace_plant", args=(region.pk,))
    reject_fields = form_fields(client.get(plant_url).content, "reject")
    decision_url = reverse("admin:workspace_decision", args=(region.pk,))
    resp = client.post(
        decision_url,
        {
            **reject_fields,
            "decision_reason": "DC power does not match the licence.",
        },
    )
    assert resp.status_code == 302
    region.refresh_from_db()
    assert region.status == RegionStatus.REJECTED
    events = list(AuditEvent.objects.filter(region=region, action=AuditAction.REGION_REJECTED))
    assert len(events) == 1
    assert events[0].details["reason"] == "DC power does not match the licence."
    assert events[0].details["public_record"]["verdict"] == "differs"
    assert events[0].details["public_record"]["compared"]["dc_capacity_mw"]["status"] == "differs"


def test_next_waiting_plant_link_appears_after_approval_when_another_plant_waits() -> None:
    first = make_system(label="queue-1")
    first_region, _ = _register_short_way(first, _hamal_payload())
    second = make_system(label="queue-2")
    second_region, _ = _register_short_way(
        second,
        {
            "name": "G4-Viranşehir-8 GES",
            "latitude": 37.3968,
            "longitude": 39.9351,
            "mount_card": "tracker",
            "licence_choice": "licensed",
            "seller": "self",
            "eic": VIRANSEHIR_EIC,
            "eic_registered_name": "G4-VİRANŞEHİR-8 GES",
            "scheme": "yeka",
            "dc_capacity_mw": 65.0,
            "permitted_power_mw": 50.0,
            "production_start": "2025-02-17",
            "site_equipment": "none",
        },
    )

    client, _ = verified_admin()
    url = reverse("admin:workspace_plant", args=(first_region.pk,))
    fields = form_fields(client.get(url).content, "approve")
    after = client.post(url, {**fields, "action": "approve"}, follow=True)
    html = unescape(after.content.decode())
    assert "Next waiting plant" in html
    assert reverse("admin:workspace_plant", args=(second_region.pk,)) in html


def test_sparse_public_record_is_incomplete_names_missing_first_and_shows_inverter() -> None:
    system = make_system(label="sparse-pr")
    region, _ = _register_short_way(
        system,
        {
            "name": "\u00c7ayp\u0131nar RES",
            "latitude": 39.65,
            "longitude": 27.89,
            "mount_card": "ground_fixed",
            "direction": "east_west",
            "licence_choice": "licensed",
            "seller": "self",
            "eic": "40W0000000156259",
            "eic_registered_name": "\u00c7AYPINAR RES",
            "scheme": "yekdem",
            "scheme_ends_on": "2030-12-31",
            "dc_capacity_mw": 5.5,
            "inverter_capacity_mw": 5.0,
            "permitted_power_mw": 5.0,
            "production_start": "2022-09-22",
            "site_equipment": "other_generation",
        },
    )
    client, _ = verified_admin()
    queue_html = unescape(client.get(reverse("admin:workspace_plants")).content.decode())
    assert "badge--record-incomplete" in queue_html
    assert "Record incomplete" in queue_html
    html = unescape(
        client.get(reverse("admin:workspace_plant", args=(region.pk,))).content.decode()
    )
    assert "badge--record-incomplete" in html
    assert "Record incomplete" in html
    assert "Agrees with the public record" not in html
    assert "Not on record, check yourself: Location, Licence power." in html
    assert html.index("Not on record, check yourself:") < html.index("Inverter capacity (MW AC)")
    assert "5 MW AC" in html


def test_storage_in_record_name_marks_record_incomplete_and_names_storage() -> None:
    system = make_system(label="dges-pr")
    region, _ = _register_short_way(
        system,
        {
            "name": "Ho\u015fhaber DGES",
            "latitude": 39.8908,
            "longitude": 43.9573,
            "mount_card": "ground_fixed",
            "direction": "south",
            "licence_choice": "licensed",
            "seller": "aggregator",
            "eic": "40W0000050140240",
            "eic_registered_name": "HO\u015eHABER DGES",
            "scheme": "yekdem",
            "scheme_ends_on": "2036-12-31",
            "dc_capacity_mw": 132.01,
            "permitted_power_mw": 95.0,
            "production_start": "2026-02-07",
            "site_equipment": "none",
        },
    )
    client, _ = verified_admin()
    html = unescape(
        client.get(reverse("admin:workspace_plant", args=(region.pk,))).content.decode()
    )
    assert "badge--record-incomplete" in html
    assert "Record incomplete" in html
    assert "Agrees with the public record" not in html
    assert "Not on record, check yourself: On-site equipment (storage)." in html
    assert "Not on record: Mounting." in html


def test_site_radius_ignores_firm_typed_power_when_record_has_no_power(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = make_system(label="radius-pr")
    region, plant = _register_short_way(
        system, _hamal_payload(dc_capacity_mw=10_000.0, latitude=39.1388)
    )
    catalog = load_known_plants()
    hamal = replace(catalog.by_eic[HAMAL_EIC], dc_capacity_mw=None, permitted_power_mw=None)
    patched = KnownPlantCatalog(
        as_of=catalog.as_of,
        by_eic=MappingProxyType({**catalog.by_eic, HAMAL_EIC: hamal}),
    )
    monkeypatch.setattr("pyracast.plants.known_plants.review.load_known_plants", lambda: patched)
    assert site_radius_km(None, None) == MIN_SITE_RADIUS_KM
    cap = plant_capacity(plant)
    reg = plant_regime(plant)
    assert cap is not None
    assert reg is not None
    comp = compare_public_record(
        region, plant, plant.submission, cap[1], reg[1], eic=HAMAL_EIC, verified_eic=True
    )
    assert comp is not None
    place = next(f for f in comp.facts if f.key == "place")
    assert place.status == "differs"
    assert place.extra is not None
    assert place.extra["radius_km"] == MIN_SITE_RADIUS_KM
    assert comp.verdict == "differs"


def test_licence_power_mwe_is_compared_against_record_not_only_export_limit() -> None:
    system = make_system(label="lic-power-pr")
    region, plant = _register_short_way(system, _hamal_payload(permitted_power_mw=9.0))
    loaded_reg = plant_regime(plant)
    assert loaded_reg is not None
    rev, rows = loaded_reg
    row = rows[0]
    save_regime(
        Member(system.member),
        system.tenant.pk,
        region.pk,
        plant.pk,
        rev,
        CorrectRegime(replace(row, licence_power_mwe=6.0)),
    )
    cap = plant_capacity(plant)
    reg = plant_regime(plant)
    assert cap is not None
    assert reg is not None
    comp = compare_public_record(
        region, plant, plant.submission, cap[1], reg[1], eic=HAMAL_EIC, verified_eic=True
    )
    assert comp is not None
    perm = next(f for f in comp.facts if f.key == "permitted_power_mw")
    assert perm.status == "differs"
    assert comp.verdict == "differs"
    client, _ = verified_admin()
    html = unescape(
        client.get(reverse("admin:workspace_plant", args=(region.pk,))).content.decode()
    )
    assert "6 MWe (Export limit: 9 MW)" in html


@pytest.mark.parametrize(
    ("later", "differs", "steps"),
    [
        ({}, set(), None),
        ({"licence_power_mwe": 6.0}, {"permitted_power_mw"}, None),
        ({"seller": "self"}, {"licence"}, 2),
    ],
    ids=["price alone", "licence power", "seller"],
)
def test_a_new_support_price_is_no_difference_from_the_public_record(
    later: dict[str, Any], differs: set[str], steps: int | None
) -> None:
    region, plant = _register_short_way(make_system(), _hamal_payload())
    regime = plant_regime(plant)
    capacity = plant_capacity(plant)
    assert regime is not None
    assert capacity is not None
    cents: dict[str, Any] = {"licence_power_mwe": 9.0, "support_price_unit": "us_cent_kwh"}
    first = replace(regime[1][0], support_price=Decimal("13.3"), **cents)
    second = replace(
        first, entry=2, first_day=date(2026, 1, 1), support_price=Decimal("12.9"), **later
    )
    third = replace(second, entry=3, first_day=date(2026, 7, 1), support_price=Decimal("12.5"))
    compared = compare_public_record(
        region,
        plant,
        plant.submission,
        capacity[1],
        (first, second, third),
        eic=HAMAL_EIC,
        verified_eic=True,
    )
    assert compared is not None
    facts = {fact.key: fact for fact in compared.facts}
    assert {key for key, fact in facts.items() if fact.status == "differs"} == differs
    assert isinstance(facts["licence"].entry, dict)
    assert facts["licence"].entry.get("steps") == steps


def test_unaccepted_epias_proposal_and_pending_switch_in_card() -> None:
    system = make_system(label="unaccepted-epias")
    payload = _hamal_payload()
    payload.pop("eic_registered_name")
    region, plant = _register_short_way(system, payload)
    client, operator = verified_admin()
    url = reverse("admin:workspace_plant", args=(region.pk,))
    html = unescape(client.get(url).content.decode())
    assert "Production data comes automatically from EP\u0130A\u015e." not in html
    assert "customer still needs to confirm" in html

    # Live connection + waiting replacement proposal for another code must show on the card.
    EpiasConnection.objects.create(
        plant=plant,
        eic=HAMAL_EIC,
        provider_plant_id=90000,
        settlement_plant_id=90000,
        name="HAMAL GES",
        connected_by=operator,
    )
    PlantCodeProposal.objects.filter(plant=plant).delete()
    propose_code(
        Member(system.member),
        system.tenant.pk,
        region.pk,
        plant.pk,
        VIRANSEHIR_EIC,
        expected_version=workspace_code_state(plant).version,
    )
    html2 = unescape(client.get(url).content.decode())
    assert "Production data comes automatically from EP\u0130A\u015e." in html2
    assert "Pending replacement (not part of this approval)" in html2
    assert VIRANSEHIR_EIC in html2

    # Waiting list reads EIC from a live connection on a pending plant too.
    queue_html = unescape(
        client.get(reverse("admin:workspace_plants") + "?status=pending").content.decode()
    )
    assert "Hamal GES" in queue_html
    assert "Agrees with record" in queue_html

    # Held/disconnected connection with no proposal -> not_connected card line.
    PlantCodeProposal.objects.filter(plant=plant).delete()
    EpiasConnection.objects.filter(plant=plant).update(enabled=False, reconnect_required=True)
    html3 = unescape(client.get(url).content.decode())
    assert "No EP\u0130A\u015e connection yet" in html3


def test_not_found_epias_proposal_shows_operator_check_line_in_card() -> None:
    s_nf = make_system(label="notfound-epias")
    r_nf, p_nf = _register_short_way(
        s_nf,
        _hamal_payload(),
        reconcile=False,
        seed_directory=False,
    )
    PlantCodeProposal.objects.filter(plant=p_nf).update(outcome=LookupOutcome.NOT_FOUND)
    client, _ = verified_admin()
    html = unescape(client.get(reverse("admin:workspace_plant", args=(r_nf.pk,))).content.decode())
    assert "check the EP\u0130A\u015e code in the details below" in html


def test_differs_approve_button_warns_despite_differences_in_en_and_tr() -> None:
    system = make_system(label="diff-btn")
    region, _ = _register_short_way(system, _hamal_payload(dc_capacity_mw=25.0))
    client, _ = verified_admin()
    url = reverse("admin:workspace_plant", args=(region.pk,))
    en_html = unescape(client.get(url, headers={"Accept-Language": "en"}).content.decode())
    assert "Approve despite the differences" in en_html
    tr_html = unescape(client.get(url, headers={"Accept-Language": "tr"}).content.decode())
    assert "Farklara ra\u011fmen onayla" in tr_html


def test_digest_blocks_stale_approval_on_other_workspace_or_new_round_and_blocks_stale_reject() -> (
    None
):
    # 1. Another workspace takes the same EIC after tab opened -> approval refused.
    s1 = make_system(label="stale-ws-1")
    r1, _ = _register_short_way(s1, _hamal_payload())
    client, admin = verified_admin()
    url1 = reverse("admin:workspace_plant", args=(r1.pk,))
    fields1 = form_fields(client.get(url1).content, "approve")
    s2 = make_system(label="stale-ws-2")
    _register_short_way(s2, _hamal_payload(), seed_directory=False)
    resp1 = client.post(url1, {**fields1, "action": "approve"})
    assert resp1.status_code == 400
    assert Region.objects.get(pk=r1.pk).status == RegionStatus.PENDING

    # 2. Rejected by B and resubmitted unchanged by firm -> A's old tab approval refused.
    s3 = make_system(label="stale-round")
    r3, _ = _register_short_way(s3, _hamal_payload(), seed_directory=False)
    url3 = reverse("admin:workspace_plant", args=(r3.pk,))
    fields3 = form_fields(client.get(url3).content, "approve")
    decide_review(admin, r3.pk, "reject", reason="Need recheck.")
    resubmit_region(Member(s3.member), s3.tenant.pk, r3.pk, expected_revision=r3.revision)
    resp3 = client.post(url3, {**fields3, "action": "approve"})
    assert resp3.status_code == 400
    assert Region.objects.get(pk=r3.pk).status == RegionStatus.PENDING

    # 3. Firm changes licence power after tab opened -> A's old tab rejection refused.
    s4 = make_system(label="stale-reject")
    r4, p4 = _register_short_way(s4, _hamal_payload(dc_capacity_mw=10.9), seed_directory=False)
    url4 = reverse("admin:workspace_plant", args=(r4.pk,))
    reject_fields = form_fields(client.get(url4).content, "reject")
    loaded_reg = plant_regime(p4)
    assert loaded_reg is not None
    rev, rows = loaded_reg
    save_regime(
        Member(s4.member),
        s4.tenant.pk,
        r4.pk,
        p4.pk,
        rev,
        CorrectRegime(replace(rows[0], licence_power_mwe=6.0)),
    )
    decision_url = reverse("admin:workspace_decision", args=(r4.pk,))
    rej_resp = client.post(
        decision_url,
        {**reject_fields, "decision_reason": "Wrong capacity."},
    )
    assert rej_resp.status_code == 302
    assert Region.objects.get(pk=r4.pk).status == RegionStatus.PENDING
    assert not AuditEvent.objects.filter(region=r4, action=AuditAction.REGION_REJECTED).exists()

    # 4. Another workspace takes the same EIC (declaration unchanged, public_record changed)
    # -> A's old tab rejection is refused with PUBLIC_RECORD_CHANGED.
    s5 = make_system(label="stale-reject-pr")
    r5, _ = _register_short_way(s5, _hamal_payload(), seed_directory=False)
    url5 = reverse("admin:workspace_plant", args=(r5.pk,))
    reject_fields5 = form_fields(client.get(url5).content, "reject")
    s6 = make_system(label="stale-reject-other")
    _register_short_way(s6, _hamal_payload(), seed_directory=False)
    rej5 = client.post(
        reverse("admin:workspace_decision", args=(r5.pk,)),
        {**reject_fields5, "decision_reason": "Check duplicate code."},
    )
    assert rej5.status_code == 302
    assert Region.objects.get(pk=r5.pk).status == RegionStatus.PENDING
    assert not AuditEvent.objects.filter(region=r5, action=AuditAction.REGION_REJECTED).exists()


def test_approval_event_records_inverter_capacity_and_card_facts() -> None:
    system = make_system(label="audit-inv")
    region, _ = _register_short_way(system, _hamal_payload(inverter_capacity_mw=10.0))
    client, _ = verified_admin()
    url = reverse("admin:workspace_plant", args=(region.pk,))
    fields = form_fields(client.get(url).content, "approve")
    resp = client.post(url, {**fields, "action": "approve"})
    assert resp.status_code == 302
    event = AuditEvent.objects.get(region=region, action=AuditAction.REGION_APPROVED)
    pr = event.details["public_record"]
    assert pr["inverter_capacity_mw"] == 10.0
    assert pr["province"] == "Sivas"
    assert pr["check_yourself"] == []
    assert pr["epias_card_state"] == "automatic"
    assert pr["pending_replacement"] is None


def test_mounting_and_formatting_edge_cases_and_audit_validator() -> None:
    def _arr(
        mount: str,
        placement: str = ArrayPlacement.GROUND,
        azimuth: float | None = 180.0,
        share: str = "1.000000",
        other: str = "",
        provenance: dict[str, str] | None = None,
    ) -> CapacityArray:
        return CapacityArray(
            dc_share=Decimal(share),
            placement=placement,
            mount=mount,
            tilt=30.0,
            azimuth=azimuth,
            gamma_pdc=-0.004,
            thermal_class="open_rack",
            provenance=provenance or {},
            other_description=other,
        )

    assert _entry_mounting((_arr(MountKind.FIXED, provenance={"azimuth": "assumed"}),)) == (
        "ground_fixed",
        "not_sure",
    )
    assert _entry_mounting((_arr(MountKind.FIXED, azimuth=123.0),)) == ("ground_fixed", "123°")
    assert _entry_mounting((_arr(MountKind.DUAL_AXIS),)) == ("dual_axis", None)
    assert _entry_mounting((_arr(MountKind.OTHER, other="Bifacial canopy"),)) == (
        "other",
        "Bifacial canopy",
    )
    assert _entry_mounting((_arr(MountKind.SINGLE_AXIS, placement=ArrayPlacement.ROOF),)) == (
        "custom",
        None,
    )
    assert _entry_mounting(
        (
            _arr(MountKind.FIXED, azimuth=90.0, share="0.500000"),
            _arr(MountKind.FIXED, azimuth=270.0, share="0.500000"),
        )
    ) == ("ground_fixed", "east_west")
    assert _entry_mounting(
        (
            _arr(MountKind.FIXED, azimuth=180.0, share="0.500000"),
            _arr(MountKind.FIXED, azimuth=180.0, share="0.500000"),
        )
    ) == ("custom", None)
    assert _entry_mounting((_arr(MountKind.SINGLE_AXIS), _arr(MountKind.SINGLE_AXIS))) == (
        "custom",
        None,
    )

    assert _fmt_mount({"mount_card": None, "direction": None}) == "Not on record"
    assert _fmt_mount({"mount_card": "dual_axis", "direction": None}) == "Dual-axis tracker"
    assert _fmt_mount({"mount_card": "none", "direction": None}) == "Not set"
    assert _fmt_mount({"mount_card": "custom", "direction": None}) == "Custom layout"
    assert _fmt_licence(None) == "Not declared"
    assert _fmt_licence({"licence_kind": "licensed", "seller": None, "scheme": None}) == "Licensed"
    assert _fmt_licence({"licence_kind": "licensed", "seller": "other", "seller_other": "X"}) == (
        "Licensed · Other (X)"
    )
    assert _fmt_fact_value("dc_capacity_mw", [10.0, 20.0]) == "10 MWp (2)"
    assert _fmt_fact_value("place", None, province="Sivas") == "Sivas"

    system = make_system(label="no-regime-pr")
    region, plant = _register_short_way(system, _hamal_payload())
    loaded = plant_capacity(plant)
    assert loaded is not None
    comp = compare_public_record(
        region,
        plant,
        plant.submission,
        loaded[1],
        (),
        eic=HAMAL_EIC,
        verified_eic=True,
    )
    assert comp is not None
    assert comp.verdict == "differs"
    assert any(f.key == "licence" and f.status == "differs" for f in comp.facts)

    valid = comp.audit_details()
    compared = valid["compared"]
    assert isinstance(compared, dict)
    assert _public_record_audit(valid)
    assert not _public_record_audit("not-a-dict")
    assert not _public_record_audit({**valid, "as_of": 123})
    assert not _public_record_audit({**valid, "as_of": "not-a-date"})
    assert not _public_record_audit({**valid, "verdict": "maybe"})
    assert not _public_record_audit({**valid, "compared": {**compared, "extra": {}}})
    assert date.fromisoformat(str(valid["as_of"])) > date(2020, 1, 1)


def test_reapproval_with_matched_or_accepted_proposal_avoids_not_connected_summary() -> None:
    client, admin = verified_admin()

    # Case 1: previously approved plant with open FoundProposal, then suspended for re-approval.
    s_found = make_system(label="reapprove-found")
    r_found, p_found = _register_short_way(
        s_found,
        _hamal_payload(eic="", eic_registered_name=""),
        reconcile=False,
        seed_directory=False,
    )
    assert approve_region(
        admin,
        r_found.pk,
        timezone.now(),
        verified_market_code=False,
        checked_document=CheckedDocument(RegimeEvidenceKind.EPDK_LICENCE, "EÜ/2018-01"),
    )
    hold_directory([("HAMAL GES", "PLANT", HAMAL_EIC)], DirectoryScope.REALTIME)
    hold_directory([("HAMAL GES", "PLANT", HAMAL_EIC)], DirectoryScope.SETTLEMENT)
    propose_code(
        Member(s_found.member),
        s_found.tenant.pk,
        r_found.pk,
        p_found.pk,
        HAMAL_EIC,
        expected_version=workspace_code_state(p_found).version,
    )
    reconcile_pending_proposals(timezone.now())
    assert decide_review(admin, r_found.pk, "suspend", reason="Recheck coordinates")
    p_found.refresh_from_db()
    assert p_found.current_configuration_id is not None

    url_found = reverse("admin:workspace_plant", args=(r_found.pk,))
    en_matched = unescape(client.get(url_found, headers={"Accept-Language": "en"}).content.decode())
    tr_matched = unescape(client.get(url_found, headers={"Accept-Language": "tr"}).content.decode())
    assert _approval_summary_text(en_matched) == (
        f"Production data: Matched in EPİAŞ (awaiting customer) · EIC {HAMAL_EIC}"
    )
    assert _approval_summary_text(tr_matched) == (
        f"Üretim verisi: EPİAŞ'ta eşleşti (müşteri onay\u0131 bekleniyor) · EIC {HAMAL_EIC}"
    )

    # Case 2: previously approved plant with open AcceptedProposal before connection, suspended.
    s_acc = make_system(label="reapprove-accepted")
    r_acc, p_acc = _register_short_way(s_acc, _hamal_payload(), seed_directory=False)
    url_acc = reverse("admin:workspace_plant", args=(r_acc.pk,))
    fields_acc = form_fields(client.get(url_acc).content, "approve")
    assert client.post(url_acc, {**fields_acc, "action": "approve"}).status_code == 302
    assert decide_review(admin, r_acc.pk, "suspend", reason="Recheck coordinates")
    p_acc.refresh_from_db()
    assert p_acc.current_configuration_id is not None

    en_accepted = unescape(client.get(url_acc, headers={"Accept-Language": "en"}).content.decode())
    tr_accepted = unescape(client.get(url_acc, headers={"Accept-Language": "tr"}).content.decode())
    assert _approval_summary_text(en_accepted) == (
        f"Production data: EPİAŞ match accepted · EIC {HAMAL_EIC}"
    )
    assert _approval_summary_text(tr_accepted) == (
        f"Üretim verisi: EPİAŞ eşleşmesi kabul edildi · EIC {HAMAL_EIC}"
    )
