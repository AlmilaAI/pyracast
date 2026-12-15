import inspect
from collections.abc import Callable
from datetime import timedelta
from html import unescape

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse

from pyracast.errors import ConflictError
from pyracast.forecasts.validation import validate_binding
from pyracast.metering.models import EpiasConnection
from pyracast.metering.plant_code_models import LookupOutcome, PlantCodeProposal
from pyracast.plants.approval import approve_region
from pyracast.plants.models import Plant
from pyracast.regions.models import Region, RegionStatus
from tests.support.admin_setup import admin_system, form_fields, review_snapshot, submitted_plant
from tests.support.api import verified_admin
from tests.support.domain import NOW, FakeAdapter, plant_today

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])

EVIDENCE_BLOCKER_EN = (
    "Record the licence or connection evidence you checked, "
    "or verify the plant's market code before approval."
)
EVIDENCE_BLOCKER_TR = (
    "Onaylamadan önce incelediğiniz lisans veya bağlant\u0131 belgesini kaydedin "
    "ya da santralin piyasa kodunu doğrulay\u0131n."
)


def _declare_regime_via_api(
    member_user: User, tenant_id: int, region_id: int, plant_id: int
) -> None:
    client = Client()
    client.force_login(member_user)
    day = (plant_today() - timedelta(days=5)).isoformat()
    response = client.post(
        f"/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/regime/",
        {
            "operation": "add",
            "revision": None,
            "first_day": day,
            "licence_kind": "licensed",
            "seller": "self",
        },
        content_type="application/json",
    )
    assert response.status_code == 200, response.content


def test_approve_region_requires_verified_market_code_keyword_argument() -> None:
    system = admin_system()
    submitted_plant(system)
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), NOW)
    param = inspect.signature(approve_region).parameters.get("verified_market_code")
    assert param is not None
    assert param.kind is inspect.Parameter.KEYWORD_ONLY
    assert param.default is inspect.Parameter.empty
    call: Callable[..., object] = approve_region
    with pytest.raises(TypeError):
        call(system.admin, system.region.pk, system.binding.pk, NOW)
    with pytest.raises(TypeError):
        call(system.admin, system.region.pk, system.binding.pk, NOW, True)


def test_declared_plant_without_verified_code_needs_evidence_then_approves_with_same_hash() -> None:
    system = admin_system()
    plant = submitted_plant(system)
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), NOW)
    _declare_regime_via_api(system.member, system.tenant.pk, system.region.pk, plant.pk)

    seen = review_snapshot(system.region.pk)
    with pytest.raises(ConflictError) as raised:
        approve_region(
            system.admin,
            system.region.pk,
            system.binding.pk,
            NOW,
            seen=seen,
            verified_market_code=False,
        )
    assert str(raised.value.message) == EVIDENCE_BLOCKER_EN

    client, _ = verified_admin()
    url = reverse("admin:workspace_plant", args=(system.region.pk,))
    html_en = client.get(url, headers={"Accept-Language": "en"}).content.decode()
    assert 'id="approve-hint"' in html_en
    assert EVIDENCE_BLOCKER_EN in unescape(html_en)
    assert 'value="approve" class="btn btn--primary" disabled' in html_en

    html_tr = client.get(url, headers={"Accept-Language": "tr"}).content.decode()
    assert EVIDENCE_BLOCKER_TR in unescape(html_tr)

    # Capture the approve form hidden fields BEFORE recording evidence.
    approve_fields = form_fields(html_en.encode(), "approve")
    recorded = client.post(
        url,
        {
            "action": "record_regime_evidence",
            "regime_evidence-kind": "epdk_licence",
            "regime_evidence-reference": "EÜ/12345-1/09876",
            "regime_evidence-note": "Checked EPDK public registry",
        },
    )
    assert recorded.status_code == 302

    # Page now enables approve and shows recorded evidence.
    after_html = client.get(url, headers={"Accept-Language": "en"}).content.decode()
    assert 'id="approve-hint"' not in after_html
    assert "EÜ/12345-1/09876" in after_html

    # Submitting the PRE-EVIDENCE approve snapshot succeeds (evidence is outside fingerprint_of).
    approved = client.post(url, {**approve_fields, "action": "approve"})
    assert approved.status_code == 302
    region = Region.objects.get(pk=system.region.pk)
    assert region.status == RegionStatus.APPROVED


def test_verified_market_code_approves_without_evidence_while_held_refuses() -> None:
    # First-approval proposed + matched (no conflict) approves without evidence.
    system_proposed = admin_system()
    plant_proposed = submitted_plant(system_proposed)
    validate_binding(system_proposed.admin, system_proposed.binding.pk, FakeAdapter(), NOW)
    _declare_regime_via_api(
        system_proposed.member,
        system_proposed.tenant.pk,
        system_proposed.region.pk,
        plant_proposed.pk,
    )
    PlantCodeProposal.objects.create(
        plant=plant_proposed,
        eic="40W0000000000014",
        proposed_by=system_proposed.member,
        proposed_at=NOW,
        origin="workspace",
        outcome=LookupOutcome.MATCHED,
        provider_plant_id=10001,
        epias_name="Verified Solar Plant",
        offer_realtime_id=10001,
        offer_registered_name="Verified Solar Plant",
        available_at=NOW,
    )
    client, _ = verified_admin()
    url_proposed = reverse("admin:workspace_plant", args=(system_proposed.region.pk,))
    html_proposed = client.get(url_proposed).content.decode()
    assert 'id="approve-hint"' not in html_proposed
    fields_proposed = form_fields(html_proposed.encode(), "approve")
    res_proposed = client.post(url_proposed, {**fields_proposed, "action": "approve"})
    assert res_proposed.status_code == 302
    assert Region.objects.get(pk=system_proposed.region.pk).status == RegionStatus.APPROVED

    # 2. Connected code -> console approves without evidence.
    system_connected = admin_system("connected")
    plant_connected = submitted_plant(system_connected)
    validate_binding(system_connected.admin, system_connected.binding.pk, FakeAdapter(), NOW)
    _declare_regime_via_api(
        system_connected.member,
        system_connected.tenant.pk,
        system_connected.region.pk,
        plant_connected.pk,
    )
    EpiasConnection.objects.create(
        plant=plant_connected,
        eic="40W0000000000022",
        provider_plant_id=10002,
        name="Connected Solar",
        enabled=True,
        reconnect_required=False,
        connected_by=system_connected.admin,
    )
    url_connected = reverse("admin:workspace_plant", args=(system_connected.region.pk,))
    html_connected = client.get(url_connected).content.decode()
    assert 'id="approve-hint"' not in html_connected
    fields_connected = form_fields(html_connected.encode(), "approve")
    res_connected = client.post(url_connected, {**fields_connected, "action": "approve"})
    assert res_connected.status_code == 302
    assert Region.objects.get(pk=system_connected.region.pk).status == RegionStatus.APPROVED

    # 3. Held (disconnected) code does NOT count as verified -> blocked without evidence.
    system_held = admin_system("held")
    plant_held = submitted_plant(system_held)
    validate_binding(system_held.admin, system_held.binding.pk, FakeAdapter(), NOW)
    _declare_regime_via_api(
        system_held.member, system_held.tenant.pk, system_held.region.pk, plant_held.pk
    )
    EpiasConnection.objects.create(
        plant=plant_held,
        eic="40W0000000000030",
        provider_plant_id=10003,
        name="Held Solar",
        enabled=False,
        reconnect_required=True,
        connected_by=system_held.admin,
    )
    url_held = reverse("admin:workspace_plant", args=(system_held.region.pk,))
    html_held = client.get(url_held).content.decode()
    assert 'id="approve-hint"' in html_held
    assert EVIDENCE_BLOCKER_EN in unescape(html_held)
    fields_held = form_fields(html_held.encode(), "approve")
    res_held = client.post(url_held, {**fields_held, "action": "approve"})
    assert res_held.status_code == 400
    assert Region.objects.get(pk=system_held.region.pk).status == RegionStatus.PENDING


def test_undeclared_and_already_approved_plants_approve_without_evidence() -> None:
    system = admin_system()
    plant = submitted_plant(system)
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), NOW)

    first = approve_region(
        system.admin,
        system.region.pk,
        system.binding.pk,
        NOW,
        verified_market_code=False,
    )
    assert first.changed is True

    # Idempotent re-approval returns early before the evidence blocker even after a later regime.
    _declare_regime_via_api(system.member, system.tenant.pk, system.region.pk, plant.pk)
    second = approve_region(
        system.admin,
        system.region.pk,
        system.binding.pk,
        NOW,
        verified_market_code=False,
    )
    assert second.changed is False
    assert Plant.objects.get(pk=plant.pk).current_configuration_id is not None


def test_approve_region_rejects_bare_true_and_validates_market_code_audit() -> None:
    from pyracast.regions.models import AuditAction, AuditEvent

    system = admin_system()
    submitted_plant(system)
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), NOW)
    call: Callable[..., object] = approve_region
    with pytest.raises(TypeError):
        call(system.admin, system.region.pk, system.binding.pk, NOW, verified_market_code=True)
    approve_region(
        system.admin, system.region.pk, system.binding.pk, NOW, verified_market_code=None
    )
    assert AuditEvent.objects.get(
        region=system.region, action=AuditAction.REGION_APPROVED
    ).details == {
        "binding_id": system.binding.pk,
        "market_code": None,
    }


def test_documentary_approval_without_a_code_records_no_market_exemption() -> None:
    from pyracast.regions.models import AuditAction, AuditEvent

    system = admin_system()
    plant = submitted_plant(system)
    system.binding.delete()
    _declare_regime_via_api(system.member, system.tenant.pk, system.region.pk, plant.pk)
    client, _ = verified_admin()
    url = reverse("admin:workspace_plant", args=(plant.region_id,))
    page = client.get(url)
    seen = form_fields(page.content, "approve")
    assert (
        client.post(
            url,
            {
                "action": "record_regime_evidence",
                "regime_evidence-kind": "epdk_licence",
                "regime_evidence-reference": "North document",
                "regime_evidence-note": "Checked",
            },
        ).status_code
        == 302
    )
    assert client.post(url, {**seen, "action": "approve"}).status_code == 302
    assert AuditEvent.objects.get(
        region=system.region, action=AuditAction.REGION_APPROVED
    ).details == {
        "binding_id": None,
        "market_code": None,
    }
