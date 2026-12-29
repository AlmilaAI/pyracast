from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import pytest
from django.db import OperationalError
from django.test import Client
from django.urls import reverse
from django.utils import timezone, translation

from pyracast.accounts.models import ErrorCostBearer, SupportVisit, Tenant
from pyracast.errors import MESSAGES, DomainError, ErrorCode, ForbiddenError
from pyracast.outreach.models import LastMailDay
from pyracast.plants.models import MeasurementBasis
from pyracast.platform_admin import trial_setup_views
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


def _assert_no_store(response: Any) -> None:
    cache_control = response["Cache-Control"]
    assert "private" in cache_control
    assert "no-store" in cache_control


def test_console_trial_setup_error_contracts_statuses_and_translations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = make_system()
    client, operator = verified_admin()
    roles_url = reverse("admin:workspace_tenant_trial_roles", args=(system.tenant.pk,))
    crm_url = reverse("admin:workspace_tenant_call_record", args=(system.tenant.pk,))
    adoption_url = reverse(
        "admin:workspace_plant_trial_adoption", args=(system.tenant.pk, system.region.pk)
    )

    with translation.override("en"):
        # 415 unsupported media type.
        r415 = client.post(roles_url, data={"expected_revision": 0})
        assert r415.status_code == 415
        _assert_no_store(r415)
        assert r415.json() == {
            "code": "unsupported_media_type",
            "message": str(MESSAGES[ErrorCode.UNSUPPORTED_MEDIA_TYPE]),
        }

        # 400 body parser contracts on both POST endpoints.
        body_cases = [
            (" " * 20_000, "request_too_large", str(MESSAGES[ErrorCode.REQUEST_TOO_LARGE]), None),
            (
                '{"expected_revision": 0, "expected_revision": 0}',
                "invalid_request",
                "Duplicate keys are not allowed.",
                None,
            ),
            (b"\xff\xfe", "invalid_request", "Enter valid JSON.", None),
            ("[]", "invalid_request", "Enter a JSON object.", None),
            (
                json.dumps({"expected_revision": 0, "unknown": 1}),
                "invalid_request",
                "Unexpected fields in request.",
                None,
            ),
            (
                json.dumps({}),
                "invalid_request",
                "Enter a valid revision.",
                "expected_revision",
            ),
        ]
        for url in (roles_url, crm_url):
            for payload, code, message, field in body_cases:
                resp = client.post(url, data=payload, content_type="application/json")
                assert resp.status_code == 400
                _assert_no_store(resp)
                expected: dict[str, Any] = {"code": code, "message": message}
                if field is not None:
                    expected["field"] = field
                assert resp.json() == expected

        # 400 domain field validation on trial roles and call record.
        role_bad: list[tuple[dict[str, Any], str, str]] = [
            (
                {"expected_revision": 0, "error_cost_bearer": "invalid"},
                "error_cost_bearer",
                "Choose who bears error cost.",
            ),
            (
                {"expected_revision": 0, "kgup_filer_label": "a@b.tr"},
                "kgup_filer_label",
                "Enter a role or team name on one line without contact details or links.",
            ),
            (
                {"expected_revision": 0, "outage_reporter_label": "0532 123 45 67"},
                "outage_reporter_label",
                "Enter a role or team name on one line without contact details or links.",
            ),
            (
                {"expected_revision": -1, "error_cost_bearer": ""},
                "expected_revision",
                "Enter a valid revision.",
            ),
        ]
        for body, field, message in role_bad:
            resp = client.post(roles_url, data=json.dumps(body), content_type="application/json")
            assert resp.status_code == 400
            _assert_no_store(resp)
            assert resp.json() == {"code": "invalid_request", "message": message, "field": field}

        crm_bad: list[tuple[dict[str, Any], str, str]] = [
            (
                {"expected_revision": 0, "call_note": "owner@private.tr"},
                "call_note",
                "Save email addresses and phone numbers in Contacts. "
                "Remove them from the call note.",
            ),
            (
                {"expected_revision": 0, "do_not_call": "yes"},
                "do_not_call",
                "Choose true or false for do_not_call.",
            ),
            (
                {"expected_revision": -1, "do_not_call": False},
                "expected_revision",
                "Enter a valid revision.",
            ),
        ]
        for body, field, message in crm_bad:
            resp = client.post(crm_url, data=json.dumps(body), content_type="application/json")
            assert resp.status_code == 400
            _assert_no_store(resp)
            assert resp.json() == {"code": "invalid_request", "message": message, "field": field}

        # 409 distinct messages on trial roles vs call record.
        roles_409 = client.post(
            roles_url,
            data=json.dumps({"expected_revision": 5, "error_cost_bearer": "plant"}),
            content_type="application/json",
        )
        assert roles_409.status_code == 409
        _assert_no_store(roles_409)
        assert roles_409.json() == {
            "code": "conflict",
            "message": "Trial roles have changed. Refresh the page and try again.",
        }

        crm_409 = client.post(
            crm_url,
            data=json.dumps({"expected_revision": 5, "do_not_call": True}),
            content_type="application/json",
        )
        assert crm_409.status_code == 409
        _assert_no_store(crm_409)
        assert crm_409.json() == {
            "code": "conflict",
            "message": "The call record has changed. Refresh the page and try again.",
        }

        # 404 across all three views.
        missing_roles = reverse("admin:workspace_tenant_trial_roles", args=(999_999_999,))
        missing_crm = reverse("admin:workspace_tenant_call_record", args=(999_999_999,))
        for url in (missing_roles, missing_crm, adoption_url):
            r404 = client.get(url)
            assert r404.status_code == 404
            _assert_no_store(r404)
            assert r404.json() == {
                "code": "not_found",
                "message": str(MESSAGES[ErrorCode.NOT_FOUND]),
            }

        # 503 timeout on trial adoption.
        def slow_read(*_args: Any, **_kwargs: Any) -> Any:
            raise OperationalError("canceling statement due to statement timeout")

        monkeypatch.setattr(
            "pyracast.platform_admin.trial_adoption.Plant.objects.filter", slow_read
        )
        r503 = client.get(adoption_url)
        assert r503.status_code == 503
        _assert_no_store(r503)
        assert r503.json() == {
            "code": "invalid_request",
            "message": "Reading this plant took too long. Try again.",
        }

        # 403 SUPPORT_READ_ONLY: ForbiddenError on GET vs DomainError on call-record POST.
        now = timezone.now()
        SupportVisit.objects.create(
            user=operator,
            tenant_id=system.tenant.pk,
            workspace=system.tenant.name,
            reason="Checking",
            session_digest="e" * 64,
            started_at=now,
            ends_at=now + timedelta(minutes=20),
        )
        for url in (roles_url, crm_url, adoption_url):
            r403 = client.get(url)
            assert r403.status_code == 403
            _assert_no_store(r403)
            assert r403.json() == {
                "code": "support_read_only",
                "message": str(MESSAGES[ErrorCode.SUPPORT_READ_ONLY]),
            }

        crm_post_403 = client.post(
            crm_url,
            data=json.dumps({"expected_revision": 0, "do_not_call": True}),
            content_type="application/json",
        )
        assert crm_post_403.status_code == 403
        _assert_no_store(crm_post_403)
        assert crm_post_403.json() == {
            "code": "support_read_only",
            "message": "End the support visit before editing the call record.",
        }

    # Verify exact Turkish translations are returned when language is active.
    with translation.override("tr"):
        tr_headers = {"Accept-Language": "tr"}
        tr_dup = client.post(
            roles_url,
            data='{"expected_revision": 0, "expected_revision": 0}',
            content_type="application/json",
            headers=tr_headers,
        )
        assert tr_dup.status_code == 400
        assert tr_dup.json()["message"] == translation.gettext("Duplicate keys are not allowed.")
        assert tr_dup.json()["message"] != "Duplicate keys are not allowed."

        tr_crm_403 = client.post(
            crm_url,
            data=json.dumps({"expected_revision": 0, "do_not_call": True}),
            content_type="application/json",
            headers=tr_headers,
        )
        assert tr_crm_403.status_code == 403
        assert tr_crm_403.json()["message"] == translation.gettext(
            "End the support visit before editing the call record."
        )
        assert (
            tr_crm_403.json()["message"] != "End the support visit before editing the call record."
        )

        tr_roles_403 = client.get(roles_url, headers=tr_headers)
        assert tr_roles_403.status_code == 403
        assert tr_roles_403.json()["message"] == str(MESSAGES[ErrorCode.SUPPORT_READ_ONLY])


def test_console_trial_setup_views_never_leak_exception_text_or_unknown_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    canary = "CANARY_INTERNAL_TRACE_9f2a"
    system = make_system()
    client, _operator = verified_admin()
    roles_url = reverse("admin:workspace_tenant_trial_roles", args=(system.tenant.pk,))
    crm_url = reverse("admin:workspace_tenant_call_record", args=(system.tenant.pk,))
    adoption_url = reverse(
        "admin:workspace_plant_trial_adoption", args=(system.tenant.pk, system.region.pk)
    )

    def raise_poisoned_forbidden(*_args: Any, **_kwargs: Any) -> Any:
        err = ForbiddenError(ErrorCode.SUPPORT_READ_ONLY)
        err.args = (canary,)
        raise err

    def raise_unknown_field_domain(*_args: Any, **_kwargs: Any) -> Any:
        raise DomainError(ErrorCode.INVALID_REQUEST, canary, field="secret_col", status=418)

    def raise_known_field_poisoned_message(*_args: Any, **_kwargs: Any) -> Any:
        raise DomainError(ErrorCode.INVALID_REQUEST, canary, field="call_note")

    def raise_cross_endpoint_field(*_args: Any, **_kwargs: Any) -> Any:
        raise DomainError(ErrorCode.INVALID_REQUEST, canary, field="call_note")

    monkeypatch.setattr(trial_setup_views, "workspace_trial_roles", raise_poisoned_forbidden)
    resp_forbidden = client.get(roles_url)
    assert resp_forbidden.status_code == 403
    _assert_no_store(resp_forbidden)
    assert canary not in resp_forbidden.content.decode()
    assert resp_forbidden.json() == {
        "code": "support_read_only",
        "message": str(MESSAGES[ErrorCode.SUPPORT_READ_ONLY]),
    }

    monkeypatch.setattr(
        trial_setup_views, "change_workspace_trial_roles", raise_unknown_field_domain
    )
    resp_unknown = client.post(
        roles_url,
        data=json.dumps({"expected_revision": 0}),
        content_type="application/json",
    )
    assert resp_unknown.status_code == 400
    _assert_no_store(resp_unknown)
    raw_unknown = resp_unknown.content.decode()
    assert canary not in raw_unknown
    assert "secret_col" not in raw_unknown
    assert resp_unknown.json() == {
        "code": "invalid_request",
        "message": str(MESSAGES[ErrorCode.INVALID_REQUEST]),
    }

    monkeypatch.setattr(
        trial_setup_views, "change_workspace_call_record", raise_known_field_poisoned_message
    )
    resp_known = client.post(
        crm_url,
        data=json.dumps({"expected_revision": 0}),
        content_type="application/json",
    )
    assert resp_known.status_code == 400
    _assert_no_store(resp_known)
    assert canary not in resp_known.content.decode()
    assert resp_known.json()["field"] == "call_note"

    monkeypatch.setattr(trial_setup_views, "trial_adoption", raise_cross_endpoint_field)
    resp_adoption = client.get(adoption_url)
    assert resp_adoption.status_code == 400
    _assert_no_store(resp_adoption)
    raw_adoption = resp_adoption.content.decode()
    assert canary not in raw_adoption
    assert "call_note" not in raw_adoption
    assert resp_adoption.json() == {
        "code": "invalid_request",
        "message": str(MESSAGES[ErrorCode.INVALID_REQUEST]),
    }
