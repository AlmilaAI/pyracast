from __future__ import annotations

import json
from datetime import timedelta

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from pyracast.accounts.models import ErrorCostBearer, SupportVisit, Tenant
from pyracast.outreach.models import LastMailDay
from pyracast.plants.models import MeasurementBasis
from tests.support.api import expired_admin, verified_admin
from tests.support.domain import NOW, make_system
from tests.support.meter_periods import meter_source
from tests.support.series_reads import SeriesReads, local_day, official_day, official_mapping
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)


def test_console_trial_routes_require_verified_platform_admin_and_console_proof() -> None:
    system = make_system()
    no_proof, _operator = expired_admin()
    roles_url = reverse("admin:workspace_tenant_trial_roles", args=(system.tenant.pk,))
    crm_url = reverse("admin:workspace_tenant_call_record", args=(system.tenant.pk,))
    adoption_url = reverse(
        "admin:workspace_plant_trial_adoption", args=(system.tenant.pk, system.region.pk)
    )

    # Anonymous user redirected to sign-in.
    anon = Client()
    for url in (roles_url, crm_url, adoption_url):
        assert anon.get(url).status_code == 302

    # Ordinary workspace admin cannot reach console endpoints.
    member_client = Client()
    member_client.force_login(system.member)
    for url in (roles_url, crm_url, adoption_url):
        resp = member_client.get(url)
        assert resp.status_code == 302

    # Platform admin without fresh console proof receives 403 confirmation prompt.
    for url in (roles_url, crm_url, adoption_url):
        assert no_proof.get(url).status_code == 403


def test_console_trial_roles_endpoint_full_contract() -> None:
    system = make_system()
    client, _operator = verified_admin()
    url = reverse("admin:workspace_tenant_trial_roles", args=(system.tenant.pk,))

    initial = client.get(url)
    assert initial.status_code == 200
    assert "private" in initial["Cache-Control"]
    assert "no-store" in initial["Cache-Control"]
    assert initial.json() == {
        "revision": 0,
        "error_cost_bearer": "",
        "kgup_filer_label": "",
        "outage_reporter_label": "",
    }

    # Wrong method -> 405; non-JSON -> 415.
    assert client.delete(url).status_code == 405
    assert client.post(url, data={"expected_revision": 0}).status_code == 415

    # Invalid JSON bodies -> 400.
    assert client.post(url, data="{bad", content_type="application/json").status_code == 400
    assert client.post(url, data="[]", content_type="application/json").status_code == 400
    assert (
        client.post(
            url,
            data='{"expected_revision": 0, "expected_revision": 0}',
            content_type="application/json",
        ).status_code
        == 400
    )
    assert (
        client.post(
            url,
            data=json.dumps({"expected_revision": 0, "extra": 1}),
            content_type="application/json",
        ).status_code
        == 400
    )
    assert (
        client.post(
            url,
            data=json.dumps({"error_cost_bearer": "plant"}),
            content_type="application/json",
        ).status_code
        == 400
    )
    assert (
        client.post(
            url,
            data=" " * 20_000,
            content_type="application/json",
        ).status_code
        == 400
    )
    # Deeply nested JSON (RecursionError) maps cleanly to 400.
    assert (
        client.post(
            url,
            data="[" * 2000 + "]" * 2000,
            content_type="application/json",
        ).status_code
        == 400
    )

    # CSRF protection enforced on console POST endpoints.
    csrf_client, _csrf_op = verified_admin(enforce_csrf_checks=True)
    assert (
        csrf_client.post(
            url,
            data=json.dumps({"expected_revision": 0, "error_cost_bearer": "plant"}),
            content_type="application/json",
        ).status_code
        == 403
    )

    # Valid save & partial update.
    saved = client.post(
        url,
        data=json.dumps(
            {
                "expected_revision": 0,
                "error_cost_bearer": ErrorCostBearer.PLANT,
                "kgup_filer_label": "Trading desk",
                "outage_reporter_label": "Site engineer",
            }
        ),
        content_type="application/json",
    )
    assert saved.status_code == 200
    assert saved.json() == {
        "revision": 1,
        "error_cost_bearer": "plant",
        "kgup_filer_label": "Trading desk",
        "outage_reporter_label": "Site engineer",
    }

    # Stale revision -> 409.
    conflict = client.post(
        url,
        data=json.dumps({"expected_revision": 0, "error_cost_bearer": "aggregator"}),
        content_type="application/json",
    )
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "conflict"

    # Internal ST1 workspace -> 404.
    Tenant.objects.filter(pk=system.tenant.pk).update(is_internal=True)
    assert client.get(url).status_code == 404


def test_console_call_record_endpoint_and_workspace_api_isolation() -> None:
    system = make_system()
    client, operator = verified_admin()
    url = reverse("admin:workspace_tenant_call_record", args=(system.tenant.pk,))

    assert client.get(url).json() == {
        "revision": 0,
        "call_note": "",
        "do_not_call": False,
    }

    internal_note = "Super-admin internal call note 9912"
    saved = client.post(
        url,
        data=json.dumps(
            {
                "expected_revision": 0,
                "call_note": internal_note,
                "do_not_call": True,
            }
        ),
        content_type="application/json",
    )
    assert saved.status_code == 200
    assert saved.json() == {
        "revision": 1,
        "call_note": internal_note,
        "do_not_call": True,
    }

    # Partial update preserves do_not_call=True.
    updated = client.post(
        url,
        data=json.dumps({"expected_revision": 1, "call_note": "Güncel iç not"}),
        content_type="application/json",
    )
    assert updated.status_code == 200
    assert updated.json()["do_not_call"] is True

    # PII rejection returns 400 with field name and never echoes input.
    bad_pii = client.post(
        url,
        data=json.dumps({"expected_revision": 2, "call_note": "owner@private-solar.tr"}),
        content_type="application/json",
    )
    assert bad_pii.status_code == 400
    assert bad_pii.json()["field"] == "call_note"
    assert "private-solar.tr" not in bad_pii.content.decode()

    # Customer workspace API NEVER exposes CRM fields or call_note.
    member_client = Client()
    member_client.force_login(system.member)
    tenants_resp = member_client.get("/api/tenants/")
    assert tenants_resp.status_code == 200
    body_text = tenants_resp.content.decode()
    assert "do_not_call" not in body_text
    assert "call_note" not in body_text
    assert "Güncel iç not" not in body_text

    # Active support visit blocks console CRM access with 403.
    now = timezone.now()
    SupportVisit.objects.create(
        user=operator,
        tenant_id=system.tenant.pk,
        workspace=system.tenant.name,
        reason="Checking",
        session_digest="d" * 64,
        started_at=now,
        ends_at=now + timedelta(minutes=20),
    )
    blocked = client.get(url)
    assert blocked.status_code == 403
    assert blocked.json()["code"] == "support_read_only"


def test_console_trial_adoption_endpoint_and_zero_leak_guarantees(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    client, operator = verified_admin()
    url = reverse(
        "admin:workspace_plant_trial_adoption",
        args=(read.system.tenant.pk, read.plant.pk),
    )

    # Not in trial yet -> 404; POST -> 405.
    assert client.get(url).status_code == 404
    assert client.post(url, data="{}", content_type="application/json").status_code == 405

    read.system.member.email = "owner@tenant-a.test"
    read.system.member.save(update_fields=("email",))
    LastMailDay.objects.create(
        plant=read.plant,
        day=local_day(0) + timedelta(days=20),
        trial=True,
        set_by=operator,
        set_at=NOW - timedelta(days=10),
    )
    meter_source(read.plant, read.system.member)
    config = read.plant.current_configuration
    assert config is not None
    mapping = official_mapping(read, MeasurementBasis(config.measurement_basis))
    official_day(read, mapping, -1, energy=dict.fromkeys(range(24), 10))

    resp = client.get(url)
    assert resp.status_code == 200
    assert "private" in resp["Cache-Control"]
    assert "no-store" in resp["Cache-Control"]
    data = resp.json()
    assert data["plant_id"] == read.plant.pk
    assert set(data["windows"]) == {"7", "14", "30"}
    assert data["engagement"]["tracking"] == "not_recorded"
    raw = resp.content.decode()
    assert "call_note" not in raw
    assert "do_not_call" not in raw
    assert "40W0123456789ABC" not in raw
    assert read.system.member.email not in raw

    # Internal ST1 workspace -> 404.
    Tenant.objects.filter(pk=read.system.tenant.pk).update(is_internal=True)
    assert client.get(url).status_code == 404
