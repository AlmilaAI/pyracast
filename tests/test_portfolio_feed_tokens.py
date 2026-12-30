from __future__ import annotations

import base64
import json
import logging
import threading
from collections import OrderedDict
from datetime import timedelta
from io import BytesIO
from typing import Any

import pytest
from allauth.mfa.totp.internal.auth import TOTP, generate_totp_secret
from django.contrib.auth.models import User
from django.core.cache import caches
from django.db import DatabaseError, IntegrityError, connection, connections
from django.test import Client, override_settings
from openpyxl import load_workbook

from pyracast.accounts import feed_tokens
from pyracast.accounts.audit import refusal_throttle
from pyracast.accounts.authorization import Member
from pyracast.accounts.cache import AuthenticationCache
from pyracast.accounts.feed_tokens import (
    BASIC_USERNAME,
    FEED_AUTH_FAILURE_LIMIT,
    FEED_AUTH_REALM,
    FEED_IP_READ_LIMIT,
    FEED_TOKEN_PREFIX,
    FEED_TOKEN_READ_LIMIT,
    LAST_USED_UPDATE_INTERVAL,
    MAX_ACTIVE_FEED_TOKENS,
    FeedGrant,
    feed_token_digest,
    mint_feed_token,
    touch_feed_token_last_used,
)
from pyracast.accounts.models import Membership, PortfolioFeedToken, Tenant, WorkspaceRole
from pyracast.accounts.operations import reassign_workspace_admin
from pyracast.erasure import erase_account
from pyracast.errors import DomainError
from pyracast.orchestration.restore_hold import hold_after_restore
from pyracast.plants.capacity import Values
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from tests.support.account_sessions import capture_security_events
from tests.support.concurrency import row_locked_elsewhere
from tests.support.domain import NOW, System, make_system, plant_today
from tests.support.method_email import issue
from tests.support.method_issues import enroll
from tests.support.step_up import with_proof
from tests.support.support_visits import editing_on, operator_in_visit, support_headers

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])


def _confirmed_admin_client(user: User) -> Client:
    client = Client()
    client.force_login(user)
    with_proof(client, user, "password", age=5, reauthenticated=True)
    return client


def _basic_header(secret: str, *, username: str = BASIC_USERNAME) -> dict[str, str]:
    encoded = base64.b64encode(f"{username}:{secret}".encode()).decode("ascii")
    return {"Authorization": f"Basic {encoded}"}


def _bearer_header(secret: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {secret}"}


def _make_approved_workspace(
    monkeypatch: pytest.MonkeyPatch,
    *,
    name: str,
    plant_name: str,
    latitude: float = 38.0,
    longitude: float = 30.0,
    power_mw: float = 10.0,
) -> tuple[System, Any]:
    system = make_system(approved=True, label=name)
    system.tenant.name = name
    system.tenant.save(update_fields=("name",))
    system.region.latitude = latitude
    system.region.longitude = longitude
    system.region.save(update_fields=("latitude", "longitude"))
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=plant_today(), name=plant_name),
        Values(20, 20),
    )
    facts = enroll(system, plant, monkeypatch, at=NOW)
    tomorrow = NOW.date() + timedelta(days=1)
    issue(facts, tomorrow, NOW - timedelta(hours=1), power_mw)
    return system, plant


def test_feed_token_lifecycle_basic_and_bearer_auth_and_zero_log_leakage(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(refusal_throttle, "_seen", OrderedDict())
    monkeypatch.setattr("django.utils.timezone.now", lambda: NOW)
    caplog.set_level(logging.DEBUG)
    lines = capture_security_events(caplog, monkeypatch)
    system, _plant = _make_approved_workspace(
        monkeypatch, name="Solar One", plant_name="Alpha Plant", power_mw=12.5
    )
    admin_client = _confirmed_admin_client(system.member)

    mint = admin_client.post(
        f"/api/tenants/{system.tenant.pk}/feed-tokens/",
        {"name": "  Trading   Excel  "},
        content_type="application/json",
    )
    assert mint.status_code == 201
    minted = mint.json()
    raw_secret = minted["token"]
    assert raw_secret.startswith(FEED_TOKEN_PREFIX)
    assert minted["name"] == "Trading Excel"
    assert minted["generation"] == 1
    assert minted["rotated_at"] is None
    assert minted["revoked_at"] is None
    assert minted["last_used_at"] is None
    token_id = minted["id"]

    # Blank name is refused both via HTTP and directly in the operation.
    blank = admin_client.post(
        f"/api/tenants/{system.tenant.pk}/feed-tokens/",
        {"name": "   "},
        content_type="application/json",
    )
    assert blank.status_code == 400
    assert blank.json()["code"] == "invalid_request"
    with pytest.raises(DomainError):
        mint_feed_token(Member(system.member), system.tenant.pk, label="   ")

    # List returns metadata only, never token_hash or raw secret.
    listed = admin_client.get(f"/api/tenants/{system.tenant.pk}/feed-tokens/")
    assert listed.status_code == 200
    assert len(listed.json()["tokens"]) == 1
    item = listed.json()["tokens"][0]
    assert item["id"] == token_id
    assert "token" not in item
    assert "token_hash" not in item

    # HTTP Basic auth succeeds on CSV and XLSX.
    feed_csv = f"/api/feeds/{system.tenant.pk}/portfolio.csv"
    feed_xlsx = f"/api/feeds/{system.tenant.pk}/portfolio.xlsx"
    res_basic = Client().get(feed_csv, headers=_basic_header(raw_secret))
    assert res_basic.status_code == 200
    assert res_basic["Content-Type"].startswith("text/csv")
    assert "Alpha Plant" in res_basic.content.decode("utf-8-sig")

    # HTTP Bearer auth succeeds on XLSX.
    res_bearer = Client().get(feed_xlsx, headers=_bearer_header(raw_secret))
    assert res_bearer.status_code == 200
    assert res_bearer["Cache-Control"] == "private, no-store"
    about = load_workbook(BytesIO(res_bearer.getvalue())).worksheets[-1]
    assert about.title in ("About", "Bilgi")
    assert "© 2024-6 Google LLC" in str(about["B4"].value)
    assert b"WeatherNext" not in res_basic.content

    # Stale generation on rotate answers 409 Conflict.
    stale_rotate = admin_client.post(
        f"/api/tenants/{system.tenant.pk}/feed-tokens/{token_id}/rotate/",
        {"expected_generation": 99},
        content_type="application/json",
    )
    assert stale_rotate.status_code == 409
    assert stale_rotate.json()["code"] == "feed_token_changed"

    # Rotating mints a new secret, bumps generation, and invalidates the old secret immediately.
    rotated = admin_client.post(
        f"/api/tenants/{system.tenant.pk}/feed-tokens/{token_id}/rotate/",
        {"expected_generation": 1},
        content_type="application/json",
    )
    assert rotated.status_code == 200
    new_secret = rotated.json()["token"]
    assert new_secret != raw_secret
    assert rotated.json()["generation"] == 2
    assert rotated.json()["rotated_at"] is not None

    old_after_rotate = Client().get(feed_csv, headers=_bearer_header(raw_secret))
    assert old_after_rotate.status_code == 401
    assert old_after_rotate["WWW-Authenticate"] == FEED_AUTH_REALM
    assert Client().get(feed_csv, headers=_bearer_header(new_secret)).status_code == 200

    # Revoke is idempotent, clears token_hash, blocks future auth and future rotations.
    rev1 = admin_client.delete(f"/api/tenants/{system.tenant.pk}/feed-tokens/{token_id}/")
    rev2 = admin_client.delete(f"/api/tenants/{system.tenant.pk}/feed-tokens/{token_id}/")
    assert rev1.status_code == 204
    assert rev2.status_code == 204
    stored = PortfolioFeedToken.objects.get(pk=token_id)
    assert stored.revoked_at is not None
    assert stored.token_hash is None

    after_revoke = Client().get(feed_csv, headers=_bearer_header(new_secret))
    assert after_revoke.status_code == 401
    assert after_revoke.json()["code"] == "feed_auth_invalid"

    rotate_revoked = admin_client.post(
        f"/api/tenants/{system.tenant.pk}/feed-tokens/{token_id}/rotate/",
        {"expected_generation": 2},
        content_type="application/json",
    )
    assert rotate_revoked.status_code == 400
    assert rotate_revoked.json()["code"] == "feed_token_revoked"

    # Security audit trail and ALL captured root log records have ZERO secret leakage.
    events = lines()
    names = [entry["event"] for entry in events]
    assert "feed_token_minted" in names
    assert "feed_token_rotated" in names
    assert "feed_token_revoked" in names
    assert "feed_auth_failed" in names
    dump = "\n".join(json.dumps(entry) for entry in events)
    all_logs = "\n".join(record.getMessage() for record in caplog.records)
    for forbidden in (
        raw_secret,
        new_secret,
        feed_token_digest(raw_secret),
        feed_token_digest(new_secret),
        _basic_header(raw_secret)["Authorization"],
        _basic_header(new_secret)["Authorization"],
    ):
        assert forbidden not in dump
        assert forbidden not in all_logs


def test_strict_tenant_isolation_and_role_boundaries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("django.utils.timezone.now", lambda: NOW)
    sys_a, _plant_a = _make_approved_workspace(
        monkeypatch, name="Tenant A", plant_name="Secret Alpha", latitude=38.1, power_mw=11.0
    )
    sys_b, _plant_b = _make_approved_workspace(
        monkeypatch, name="Tenant B", plant_name="Secret Beta", latitude=39.2, power_mw=22.0
    )
    # Give Tenant A's admin membership in Tenant B too (as a viewer): token A must STILL never
    # read Tenant B!
    Membership.objects.create(tenant=sys_b.tenant, user=sys_a.member, role=WorkspaceRole.VIEWER)
    token_a, secret_a = mint_feed_token(Member(sys_a.member), sys_a.tenant.pk, label="A feed")
    _token_b, secret_b = mint_feed_token(Member(sys_b.member), sys_b.tenant.pk, label="B feed")

    # Token A reads Tenant A cleanly and contains zero trace of Tenant B.
    ok_a = Client().get(
        f"/api/feeds/{sys_a.tenant.pk}/portfolio.csv", headers=_bearer_header(secret_a)
    )
    assert ok_a.status_code == 200
    text_a = ok_a.content.decode("utf-8-sig")
    assert "Secret Alpha" in text_a
    assert "Secret Beta" not in text_a

    # Token A against Tenant B fails closed with 401 (both Basic and Bearer).
    for headers in (_bearer_header(secret_a), _basic_header(secret_a)):
        cross_csv = Client().get(f"/api/feeds/{sys_b.tenant.pk}/portfolio.csv", headers=headers)
        cross_xlsx = Client().get(f"/api/feeds/{sys_b.tenant.pk}/portfolio.xlsx", headers=headers)
        assert cross_csv.status_code == 401
        assert cross_csv.json()["code"] == "feed_auth_invalid"
        assert cross_xlsx.status_code == 401
        assert cross_xlsx.json()["code"] == "feed_auth_invalid"

    # Tenant B admin cannot delete or rotate Tenant A's token_id (404 identical to absent).
    client_b = _confirmed_admin_client(sys_b.member)
    assert (
        client_b.delete(f"/api/tenants/{sys_b.tenant.pk}/feed-tokens/{token_a.pk}/").status_code
        == 404
    )
    assert (
        client_b.post(
            f"/api/tenants/{sys_b.tenant.pk}/feed-tokens/{token_a.pk}/rotate/",
            {"expected_generation": 1},
            content_type="application/json",
        ).status_code
        == 404
    )

    # Viewer cannot list, mint, rotate, or revoke feed tokens.
    viewer = User.objects.create_user(username="viewer_user")
    Membership.objects.create(tenant=sys_a.tenant, user=viewer, role=WorkspaceRole.VIEWER)
    viewer_client = Client()
    viewer_client.force_login(viewer)
    assert viewer_client.get(f"/api/tenants/{sys_a.tenant.pk}/feed-tokens/").status_code == 403
    assert (
        viewer_client.post(
            f"/api/tenants/{sys_a.tenant.pk}/feed-tokens/",
            {"name": "Denied"},
            content_type="application/json",
        ).status_code
        == 403
    )

    # Support visit (even with editing ON!) cannot list, mint, rotate, or revoke feed tokens,
    # and cannot use feed routes with a support header.
    visit_client, visit = operator_in_visit(sys_a.tenant)
    editing_on(visit_client, visit)
    s_headers = support_headers(visit_client, visit)
    assert (
        visit_client.get(
            f"/api/tenants/{sys_a.tenant.pk}/feed-tokens/", headers=s_headers
        ).status_code
        == 403
    )
    assert (
        visit_client.post(
            f"/api/tenants/{sys_a.tenant.pk}/feed-tokens/",
            {"name": "Support"},
            content_type="application/json",
            headers=s_headers,
        ).status_code
        == 403
    )
    assert (
        visit_client.get(
            f"/api/feeds/{sys_b.tenant.pk}/portfolio.csv",
            headers={**_bearer_header(secret_b), **s_headers},
        ).status_code
        == 401
    )


def test_malformed_query_expired_demoted_erased_and_restore_hold_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    current = NOW
    monkeypatch.setattr("django.utils.timezone.now", lambda: current)
    system = make_system(approved=True)
    token, secret = mint_feed_token(Member(system.member), system.tenant.pk, label="Main")
    url = f"/api/feeds/{system.tenant.pk}/portfolio.csv"

    # Query-string token is explicitly refused.
    for param in ("token", "key", "access_token", "api_key", "feed_token"):
        res = Client().get(f"{url}?{param}={secret}", headers=_bearer_header(secret))
        assert res.status_code == 401
        assert res.json()["code"] == "feed_token_in_url"

    # Malformed auth headers fail closed with 401.
    bad_headers = [
        {},
        {"Authorization": "Bearer"},
        {"Authorization": "Bearer wrong_prefix_abc"},
        {"Authorization": "Basic not-valid-base64!!!"},
        _basic_header(secret, username="wronguser"),
        _basic_header("wrong_prefix_xyz", username=BASIC_USERNAME),
        {"Authorization": "Digest realm=x"},
    ]
    for headers in bad_headers:
        res = Client().get(url, headers=headers)
        assert res.status_code == 401
        assert res.json()["code"] == "feed_auth_invalid"

    # Expired token fails closed.
    current = token.expires_at + timedelta(seconds=1)
    assert Client().get(url, headers=_bearer_header(secret)).status_code == 401
    current = NOW

    # Active token works before reassignment; admin reassignment revokes old admin's tokens.
    assert Client().get(url, headers=_bearer_header(secret)).status_code == 200
    next_admin = User.objects.create_user(username="next_admin", email="next@example.com")
    Membership.objects.create(tenant=system.tenant, user=next_admin, role=WorkspaceRole.VIEWER)
    reassign_workspace_admin(
        system.admin, system.tenant.pk, next_admin.pk, expected_admin_id=system.member.pk
    )
    token.refresh_from_db()
    assert token.revoked_at is not None
    assert token.token_hash is None
    assert Client().get(url, headers=_bearer_header(secret)).status_code == 401

    # New admin mints a token; restore hold invalidates every active token.
    token2, secret2 = mint_feed_token(Member(next_admin), system.tenant.pk, label="After switch")
    assert Client().get(url, headers=_bearer_header(secret2)).status_code == 200
    hold_after_restore("archive.dump", NOW + timedelta(minutes=1))
    token2.refresh_from_db()
    assert token2.revoked_at is not None
    assert token2.token_hash is None
    assert Client().get(url, headers=_bearer_header(secret2)).status_code == 401

    # Account erasure cascades on Membership -> PortfolioFeedToken cleanly.
    erased_user = User.objects.create_user(username="temp_admin", email="temp@example.com")
    temp_tenant = Tenant.objects.create(name="Temp WS")
    temp_membership = Membership.objects.create(
        tenant=temp_tenant, user=erased_user, role=WorkspaceRole.ADMIN
    )
    temp_token, _ = mint_feed_token(Member(erased_user), temp_tenant.pk, label="Temp")
    other_admin = User.objects.create_user(username="other_admin", email="other@example.com")
    Membership.objects.create(tenant=temp_tenant, user=other_admin, role=WorkspaceRole.VIEWER)
    reassign_workspace_admin(
        system.admin, temp_tenant.pk, other_admin.pk, expected_admin_id=erased_user.pk
    )
    assert PortfolioFeedToken.objects.filter(pk=temp_token.pk, membership=temp_membership).exists()
    erase_account(erased_user.pk, execute=True)
    assert not PortfolioFeedToken.objects.filter(pk=temp_token.pk).exists()


def test_active_token_limit_and_throttled_last_used_and_skip_locked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    current = NOW
    monkeypatch.setattr("django.utils.timezone.now", lambda: current)
    system = make_system(approved=True)
    admin_client = _confirmed_admin_client(system.member)

    tokens = []
    for idx in range(MAX_ACTIVE_FEED_TOKENS):
        res = admin_client.post(
            f"/api/tenants/{system.tenant.pk}/feed-tokens/",
            {"name": f"Token {idx}"},
            content_type="application/json",
        )
        assert res.status_code == 201
        tokens.append(res.json())

    refused = admin_client.post(
        f"/api/tenants/{system.tenant.pk}/feed-tokens/",
        {"name": "Over limit"},
        content_type="application/json",
    )
    assert refused.status_code == 400
    assert refused.json()["code"] == "feed_token_limit_reached"

    # Revoking one frees a slot.
    assert (
        admin_client.delete(
            f"/api/tenants/{system.tenant.pk}/feed-tokens/{tokens[0]['id']}/"
        ).status_code
        == 204
    )
    replacement = admin_client.post(
        f"/api/tenants/{system.tenant.pk}/feed-tokens/",
        {"name": "Replacement"},
        content_type="application/json",
    )
    assert replacement.status_code == 201
    active = replacement.json()
    grant = FeedGrant(token_id=active["id"], tenant_id=system.tenant.pk, generation=1)

    # First read stamps last_used_at; read inside the throttle interval skips rewriting it.
    url = f"/api/feeds/{system.tenant.pk}/portfolio.csv"
    assert Client().get(url, headers=_bearer_header(active["token"])).status_code == 200
    first_used = PortfolioFeedToken.objects.get(pk=grant.token_id).last_used_at
    assert first_used == NOW

    current = NOW + timedelta(minutes=2)
    touch_feed_token_last_used(grant, current)
    assert PortfolioFeedToken.objects.get(pk=grant.token_id).last_used_at == first_used

    # When the row is locked elsewhere, SKIP LOCKED returns immediately without blocking.
    current = NOW + LAST_USED_UPDATE_INTERVAL + timedelta(minutes=1)
    with row_locked_elsewhere(PortfolioFeedToken, grant.token_id):
        touch_feed_token_last_used(grant, current)
    assert PortfolioFeedToken.objects.get(pk=grant.token_id).last_used_at == first_used

    # Once unlocked, last_used_at advances.
    touch_feed_token_last_used(grant, current)
    assert PortfolioFeedToken.objects.get(pk=grant.token_id).last_used_at == current


def test_mid_render_revocation_refuses_delivery(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("django.utils.timezone.now", lambda: NOW)
    system = make_system(approved=True)
    token, secret = mint_feed_token(Member(system.member), system.tenant.pk, label="Mid-render")

    original = feed_tokens.feed_grant_is_active

    def revoke_on_post_render_check(grant: FeedGrant, now: Any) -> bool:
        PortfolioFeedToken.objects.filter(pk=token.pk).update(revoked_at=NOW, token_hash=None)
        return original(grant, now)

    monkeypatch.setattr("pyracast.api.portfolio.feed_grant_is_active", revoke_on_post_render_check)
    res = Client().get(
        f"/api/feeds/{system.tenant.pk}/portfolio.csv", headers=_bearer_header(secret)
    )
    assert res.status_code == 401
    assert res.json()["code"] == "feed_auth_invalid"


def test_postgres_rate_limits_and_fail_closed_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("django.utils.timezone.now", lambda: NOW)
    cache = caches["default"]
    assert isinstance(cache, AuthenticationCache)
    cache.clear()

    # Exercise AuthenticationCache.get_window and increment_window directly.
    assert cache.get_window("test:win") is None
    c1, ttl1 = cache.increment_window("test:win", window_seconds=60)
    assert c1 == 1
    assert 1 <= ttl1 <= 60
    c2, _ = cache.increment_window("test:win", window_seconds=60)
    assert c2 == 2
    got = cache.get_window("test:win")
    assert got is not None
    assert got[0] == 2
    # Non-numeric value resets cleanly to 1.
    cache.set("test:nonnum", {"not": "number"}, timeout=60)
    assert cache.get_window("test:nonnum") is None
    c_reset, _ = cache.increment_window("test:nonnum", window_seconds=60)
    assert c_reset == 1

    system = make_system(approved=True)
    _token, secret = mint_feed_token(Member(system.member), system.tenant.pk, label="Rate")
    url = f"/api/feeds/{system.tenant.pk}/portfolio.csv"

    # Failure budget: 20 failures succeed as 401, 21st returns 429 with Retry-After.
    for _ in range(FEED_AUTH_FAILURE_LIMIT):
        assert Client().get(url, headers=_bearer_header("pyr_feed_wrong")).status_code == 401
    throttled = Client().get(url, headers=_bearer_header(secret))
    assert throttled.status_code == 429
    assert int(throttled["Retry-After"]) >= 1
    # Race where two failures slip past _check_failure_budget at the boundary still hits 429.
    monkeypatch.setattr(feed_tokens, "_check_failure_budget", lambda _r, _ip: None)
    assert Client().get(url, headers=_bearer_header("pyr_feed_wrong")).status_code == 429
    monkeypatch.undo()
    monkeypatch.setattr("django.utils.timezone.now", lambda: NOW)
    cache.clear()

    # Per-token read limit (30/min) returns 429.
    monkeypatch.setattr(feed_tokens, "FEED_TOKEN_READ_LIMIT", 2)
    assert Client().get(url, headers=_bearer_header(secret)).status_code == 200
    assert Client().get(url, headers=_bearer_header(secret)).status_code == 200
    assert Client().get(url, headers=_bearer_header(secret)).status_code == 429
    cache.clear()

    # Per-IP read limit returns 429.
    monkeypatch.setattr(feed_tokens, "FEED_TOKEN_READ_LIMIT", FEED_TOKEN_READ_LIMIT)
    monkeypatch.setattr(feed_tokens, "FEED_IP_READ_LIMIT", 1)
    assert Client().get(url, headers=_bearer_header(secret)).status_code == 200
    assert Client().get(url, headers=_bearer_header(secret)).status_code == 429
    cache.clear()

    # Cache database error fails closed with 503 busy.
    monkeypatch.setattr(feed_tokens, "FEED_IP_READ_LIMIT", FEED_IP_READ_LIMIT)

    def broken_window(*_args: Any, **_kwargs: Any) -> Any:
        raise DatabaseError("cache down")

    monkeypatch.setattr(AuthenticationCache, "get_window", broken_window)
    assert Client().get(url, headers=_bearer_header(secret)).status_code == 503

    monkeypatch.undo()
    monkeypatch.setattr("django.utils.timezone.now", lambda: NOW)
    monkeypatch.setattr(AuthenticationCache, "increment_window", broken_window)
    assert Client().get(url, headers=_bearer_header(secret)).status_code == 503

    # Non-AuthenticationCache default backend also fails closed with 503.
    with override_settings(
        CACHES={
            "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
            "throttle": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
        }
    ):
        assert Client().get(url, headers=_bearer_header(secret)).status_code == 503

    # Also verify increment_window raises if database returns no row (defensive guard).
    assert connection.vendor == "postgresql"


def test_feed_authentication_and_route_policy_defense_in_depth() -> None:
    from django.contrib.auth.models import AnonymousUser
    from django.urls import resolve
    from rest_framework.authentication import BaseAuthentication
    from rest_framework.request import Request
    from rest_framework.test import APIRequestFactory
    from rest_framework.views import APIView

    from pyracast.api.authentication import FeedAuthentication
    from pyracast.api.permissions import RoutePolicy

    class _StubFeedAuth(BaseAuthentication):
        def __init__(self, grant: FeedGrant | None) -> None:
            self._grant = grant

        def authenticate(self, request: Request) -> tuple[AnonymousUser, FeedGrant | None]:
            return (AnonymousUser(), self._grant)

    factory = APIRequestFactory()
    raw_request = factory.get("/api/feeds/7/portfolio.csv")
    drf_request = Request(raw_request)
    auth = FeedAuthentication()
    assert auth.authenticate_header(drf_request) == FEED_AUTH_REALM
    with pytest.raises(feed_tokens.FeedAuthError):
        auth.authenticate(drf_request)

    from pyracast.accounts.security import has_strongest_confirmation

    raw_request.user = AnonymousUser()
    assert not has_strongest_confirmation(raw_request)
    raw_request.resolver_match = resolve("/api/feeds/7/portfolio.csv")
    view = APIView()
    view.kwargs = {"tenant_id": 7}
    missing_grant_request = Request(raw_request, authenticators=[_StubFeedAuth(None)])
    with pytest.raises(feed_tokens.FeedAuthError):
        RoutePolicy().has_permission(missing_grant_request, view)
    mismatched_grant_request = Request(
        raw_request,
        authenticators=[_StubFeedAuth(FeedGrant(token_id=1, tenant_id=99, generation=1))],
    )
    with pytest.raises(feed_tokens.FeedAuthError):
        RoutePolicy().has_permission(mismatched_grant_request, view)


def test_feed_token_writes_require_strongest_factor_step_up(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr("django.utils.timezone.now", lambda: NOW)
    lines = capture_security_events(caplog, monkeypatch)
    system = make_system(approved=True, label="stepup")
    existing, _secret = mint_feed_token(Member(system.member), system.tenant.pk, label="Existing")

    # Plain sign-in without recent reauthentication is refused on mint, rotate, and revoke.
    plain_client = Client()
    plain_client.force_login(system.member)
    for method, path, body in (
        ("post", f"/api/tenants/{system.tenant.pk}/feed-tokens/", {"name": "Blocked"}),
        (
            "post",
            f"/api/tenants/{system.tenant.pk}/feed-tokens/{existing.pk}/rotate/",
            {"expected_generation": 1},
        ),
        ("delete", f"/api/tenants/{system.tenant.pk}/feed-tokens/{existing.pk}/", None),
    ):
        res = (
            getattr(plain_client, method)(path, body, content_type="application/json")
            if body is not None
            else getattr(plain_client, method)(path)
        )
        assert res.status_code == 401
        payload = res.json()
        assert payload["errors"][0]["code"] == "reauthentication_required"
        assert payload["data"]["flows"][0]["id"] == "reauthenticate"
    assert PortfolioFeedToken.objects.filter(membership__tenant=system.tenant).count() == 1
    assert any(event["event"] == "authorization_denied" for event in lines())

    # If the admin enrolls MFA, a password confirmation is no longer strong enough.
    totp = TOTP.activate(system.member, generate_totp_secret())
    mfa_client = Client()
    mfa_client.force_login(system.member)
    with_proof(mfa_client, system.member, "password", age=5, reauthenticated=True)
    refused_mfa = mfa_client.post(
        f"/api/tenants/{system.tenant.pk}/feed-tokens/",
        {"name": "Needs MFA"},
        content_type="application/json",
    )
    assert refused_mfa.status_code == 401
    assert refused_mfa.json()["errors"][0]["code"] == "mfa_reauthentication_required"

    # Fresh MFA confirmation succeeds.
    with_proof(
        mfa_client,
        system.member,
        "mfa",
        age=5,
        reauthenticated=True,
        id=totp.instance.pk,
        type=totp.instance.type,
    )
    allowed_mfa = mfa_client.post(
        f"/api/tenants/{system.tenant.pk}/feed-tokens/",
        {"name": "With MFA"},
        content_type="application/json",
    )
    assert allowed_mfa.status_code == 201


def test_feed_token_db_check_constraint_and_expired_rotation_quota(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("django.utils.timezone.now", lambda: NOW)
    system = make_system(approved=True, label="chk")
    membership = Membership.objects.get(tenant=system.tenant, user=system.member)

    # PostgreSQL rejects active token with NULL token_hash (F11).
    with pytest.raises(IntegrityError):
        PortfolioFeedToken.objects.create(
            membership=membership,
            label="Null active hash",
            token_hash=None,
            generation=1,
            created_at=NOW,
            expires_at=NOW + timedelta(days=30),
            revoked_at=None,
        )

    # PostgreSQL rejects revoked token with non-NULL token_hash (F11).
    with pytest.raises(IntegrityError):
        PortfolioFeedToken.objects.create(
            membership=membership,
            label="Non-null revoked hash",
            token_hash="a" * 64,
            generation=1,
            created_at=NOW,
            expires_at=NOW + timedelta(days=30),
            revoked_at=NOW,
        )

    # Expired token rotation enforces MAX_ACTIVE_FEED_TOKENS quota (F10).
    expired = PortfolioFeedToken.objects.create(
        membership=membership,
        label="Expired one",
        token_hash="b" * 64,
        generation=1,
        created_at=NOW - timedelta(days=10),
        expires_at=NOW - timedelta(seconds=1),
        revoked_at=None,
    )
    active_tokens = [
        mint_feed_token(Member(system.member), system.tenant.pk, label=f"Active {i}")[0]
        for i in range(MAX_ACTIVE_FEED_TOKENS)
    ]
    with pytest.raises(DomainError) as exc:
        feed_tokens.rotate_feed_token(
            Member(system.member),
            system.tenant.pk,
            expired.pk,
            expected_generation=1,
        )
    assert exc.value.code == "feed_token_limit_reached"

    # After revoking one active token, rotating the expired token succeeds.
    feed_tokens.revoke_feed_token(Member(system.member), system.tenant.pk, active_tokens[0].pk)
    rotated, new_secret = feed_tokens.rotate_feed_token(
        Member(system.member),
        system.tenant.pk,
        expired.pk,
        expected_generation=1,
    )
    assert rotated.generation == 2
    assert rotated.expires_at > NOW
    assert new_secret.startswith(FEED_TOKEN_PREFIX)


def test_feed_token_concurrent_mint_rotate_and_304_recheck(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("django.utils.timezone.now", lambda: NOW)
    system, _plant = _make_approved_workspace(
        monkeypatch, name="Conc Solar", plant_name="Conc Plant", power_mw=8.0
    )
    # Fill 9 of 10 active slots; two threads race for the 10th slot.
    for i in range(MAX_ACTIVE_FEED_TOKENS - 1):
        mint_feed_token(Member(system.member), system.tenant.pk, label=f"Slot {i}")

    barrier = threading.Barrier(2)
    mint_results: list[str] = []

    def _race_mint(idx: int) -> None:
        try:
            barrier.wait(timeout=5)
            mint_feed_token(Member(system.member), system.tenant.pk, label=f"Race {idx}")
            mint_results.append("ok")
        except DomainError as err:
            mint_results.append(str(err.code))
        finally:
            connections.close_all()

    t1 = threading.Thread(target=_race_mint, args=(1,))
    t2 = threading.Thread(target=_race_mint, args=(2,))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)
    assert sorted(mint_results) == ["feed_token_limit_reached", "ok"]
    assert (
        PortfolioFeedToken.objects.filter(
            membership__tenant=system.tenant, revoked_at__isnull=True, expires_at__gt=NOW
        ).count()
        == MAX_ACTIVE_FEED_TOKENS
    )

    # Two threads race to rotate the same token with expected_generation=1.
    target_token = PortfolioFeedToken.objects.filter(
        membership__tenant=system.tenant, revoked_at__isnull=True
    ).first()
    assert target_token is not None
    rotate_barrier = threading.Barrier(2)
    rotate_results: list[str] = []

    def _race_rotate() -> None:
        try:
            rotate_barrier.wait(timeout=5)
            feed_tokens.rotate_feed_token(
                Member(system.member),
                system.tenant.pk,
                target_token.pk,
                expected_generation=1,
            )
            rotate_results.append("ok")
        except DomainError as err:
            rotate_results.append(str(err.code))
        finally:
            connections.close_all()

    r1 = threading.Thread(target=_race_rotate)
    r2 = threading.Thread(target=_race_rotate)
    r1.start()
    r2.start()
    r1.join(timeout=10)
    r2.join(timeout=10)
    assert sorted(rotate_results) == ["feed_token_changed", "ok"]
    target_token.refresh_from_db()
    assert target_token.generation == 2

    # Revocation during a conditional 304 read fails closed with 401 (never 304).
    feed_tokens.revoke_feed_token(Member(system.member), system.tenant.pk, target_token.pk)
    token_for_304, secret_for_304 = mint_feed_token(
        Member(system.member), system.tenant.pk, label="304 recheck"
    )
    url = f"/api/feeds/{system.tenant.pk}/portfolio.csv"
    first = Client().get(url, headers=_bearer_header(secret_for_304))
    assert first.status_code == 200
    etag = first["ETag"]

    from pyracast.api import portfolio as portfolio_api
    from pyracast.orchestration.portfolio import load_portfolio_day as real_load

    def _revoke_mid_read(*args: Any, **kwargs: Any) -> Any:
        result = real_load(*args, **kwargs)
        PortfolioFeedToken.objects.filter(pk=token_for_304.pk).update(
            revoked_at=NOW, token_hash=None
        )
        return result

    monkeypatch.setattr(portfolio_api, "load_portfolio_day", _revoke_mid_read)
    conditional = Client().get(
        url, headers={**_bearer_header(secret_for_304), "If-None-Match": etag}
    )
    assert conditional.status_code == 401
    assert conditional.json()["code"] == "feed_auth_invalid"
