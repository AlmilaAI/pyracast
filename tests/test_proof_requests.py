import hashlib
import json
import re
import time
from copy import copy
from datetime import UTC, date, datetime, timedelta
from functools import partial
from html.parser import HTMLParser
from typing import Any

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core.cache import caches
from django.db import IntegrityError, connection, transaction
from django.test import Client
from django.utils import timezone

from pyracast import trash
from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.models import Membership, Tenant
from pyracast.accounts.operations import remove_workspace_member
from pyracast.erasure import erase_account
from pyracast.errors import DomainError, ErrorCode
from pyracast.metering.directory_models import DirectoryScope
from pyracast.outreach import proof_release
from pyracast.outreach.models import ProofRequest
from pyracast.outreach.proof_lifecycle import (
    erase_proof,
    expire_elapsed_proof_links,
    trim_expired_proof_payloads,
)
from pyracast.outreach.proof_preview import Selection
from pyracast.outreach.proof_release import Action, Authority, review_request
from pyracast.outreach.waiting import Task, waiting_lines
from pyracast.regions.models import Region
from pyracast.retention import RETENTION
from tests.support.account_sessions import capture_security_events
from tests.support.api import verified_admin
from tests.support.budgets import captured_statements
from tests.support.compared_month import (
    DAYS,
    OCTOBER,
    ComparedPlant,
    energies,
    planned_plant,
    record_settlement_receipt,
    team_member,
)
from tests.support.concurrency import (
    behind_held_statement,
    behind_open_transaction,
    paused_in,
    row_locked_elsewhere,
    short_lock_timeout,
)
from tests.support.domain import make_system
from tests.support.market_directory import hold_directory
from tests.support.plant_operations import make_plant
from tests.support.prepared_rows import prepared
from tests.support.provisional_measurements import SAMPLE_EIC
from tests.support.series_reads import SeriesReads
from tests.support.series_reads import series_reads_fixture as series_reads_fixture
from tests.support.support_visits import (
    confirm_with_passkey,
    open_path,
    operator_in_visit,
    operator_session,
)

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
QUEUE = "/admin/emails/proof-requests/"
VIEW = "/api/proofs/view/"
NOW = datetime(2026, 12, 30, 8, tzinfo=UTC)
OCT = {"first_day": "2026-10-01", "last_day": "2026-10-31"}
NOVEMBER = {"plant_id": "", "first_day": "2026-11-01", "last_day": "2026-11-30"}
CHECK = {
    "verification_method": "phone_callback",
    "verification_note": "Called the registered office.",
}


def submit(**changes: object) -> ProofRequest:
    data = {
        "plant_name": "Test Delta GES",
        "plant_eic": SAMPLE_EIC,
        "email": "owner@firm.example",
        "role": "plant_owner",
        "kvkk_notice_version": "2026-12-30",
        "kvkk_acknowledged": True,
        "company_name": "Example Trading",
        "language": "tr",
    } | changes
    response = Client().post("/api/proof-requests/", data, content_type="application/json")
    assert response.status_code == 202, response.content
    return ProofRequest.objects.latest("pk")


def operator() -> Client:
    client, user = verified_admin()
    confirm_with_passkey(client, user)
    return client


def path(row: ProofRequest) -> str:
    return f"{QUEUE}{row.pk}/"


def view(token: str, endpoint: str = VIEW, **extra: str) -> Any:
    return Client().post(endpoint, {"token": token, **extra}, content_type="application/json")


def unavailable(token: str, endpoint: str = VIEW) -> tuple[bytes, dict[str, str]]:
    response = view(token, endpoint)
    assert response.status_code == 404
    assert response.json()["code"] == "proof_unavailable"
    assert response["Cache-Control"] == "private, no-store"
    assert response["Referrer-Policy"] == "no-referrer"
    assert response["X-Robots-Tag"] == "noindex, nofollow"
    return response.content, dict(response.headers)


def digest(response: Any) -> str:
    match = re.search(r'name="preview_digest" value="([a-f0-9]{64})"', response.content.decode())
    assert match, response.content[-1200:]
    return match[1]


def link(response: Any) -> str:
    assert response.status_code == 200
    assert "no-store" in response["Cache-Control"]
    assert response["Referrer-Policy"] == "same-origin"
    assert response["X-Robots-Tag"] == "noindex, nofollow"
    match = re.search(r"/app/proof/#token=(pyr_proof_[\w-]{43})", response.content.decode())
    assert match
    return match[1]


@pytest.fixture
def measured(series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch) -> ComparedPlant:
    def build() -> ComparedPlant:
        tenant = series_reads.system.tenant
        tenant.name = "CanaryWorkspace"
        tenant.is_internal = True
        tenant.save()
        series_reads.plant.name = "CanaryPlant"
        series_reads.plant.save(update_fields=["name"])
        study = planned_plant(series_reads)
        for day in DAYS:
            study.issue(day, energies(2))
            study.measure(day, energies(), kind="settlement_injection")
        hold_directory([("Realtime name", "Realtime", SAMPLE_EIC)])
        hold_directory([("Amber Plain GES", "Amber", SAMPLE_EIC)], DirectoryScope.SETTLEMENT)
        return study

    plant = prepared("measured-proof", build)
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    return plant


def recheck(plant: ComparedPlant) -> None:
    record_settlement_receipt(plant, OCTOBER, DAYS[-1], acquired_at=NOW - timedelta(days=1))


def release_data(console: Client, row: ProofRequest, plant: ComparedPlant) -> dict[str, Any]:
    selection = OCT | {"plant_id": str(plant.read.plant.pk)}
    page = console.get(path(row), selection)
    assert page.status_code == 200
    assert b"Amber Plain GES" in page.content
    return selection | CHECK | {"expected_revision": row.revision, "preview_digest": digest(page)}


def test_two_simultaneous_views_of_a_live_link_both_count(measured: ComparedPlant) -> None:
    recheck(measured)
    console = operator()
    row = submit()
    token = link(console.post(path(row) + "release/", release_data(console, row, measured)))
    first, second = behind_open_transaction(lambda: view(token), lambda: view(token))
    assert first.status_code == second.status_code == 200
    row.refresh_from_db()
    assert row.view_count == 2
    assert caches["default"].get("proof:fail:127.0.0.1") is None


@pytest.mark.parametrize("change", ["demotion", "support_visit"])
def test_verification_rechecks_operator_access_under_lock(
    change: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    console, admin = verified_admin()
    confirm_with_passkey(console, admin)
    row = submit()
    data = NOVEMBER | CHECK | {"expected_revision": row.revision}

    def withdraw_access() -> None:
        if change == "demotion":
            assert User.objects.filter(pk=admin.pk).update(is_superuser=False) == 1
        else:
            other = operator_session(admin)
            response = other.post(open_path(make_system().tenant), {"reason": "Ticket 12"})
            assert response.status_code == 303

    response, _ = paused_in(
        monkeypatch,
        proof_release,
        "preview_customer_proof",
        lambda: console.post(path(row) + "verify/", data),
        withdraw_access,
        after=True,
    )
    assert response.status_code == 403
    row.refresh_from_db()
    assert row.revision == 1
    assert row.verified_at is None


def purge_trashed_region() -> None:
    for _ in range(8):
        if trash.purge_expired(NOW + timedelta(days=365))["regions"]:
            return
    pytest.fail("The region was not purged")


@pytest.mark.parametrize("change", ["purge", "move", "membership_ended"])
def test_release_rechecks_the_plant_and_workspace_after_preview(
    measured: ComparedPlant, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    recheck(measured)
    system = measured.read.system
    if change == "membership_ended":
        system.tenant.is_internal = False
        system.tenant.save()
    requester = team_member(measured)
    console = operator()
    row = submit(email=requester.email)
    data = release_data(console, row, measured)

    def change_mapping() -> None:
        access = Member(system.member)
        if change == "membership_ended":
            assert remove_workspace_member(access, system.tenant.pk, requester.pk)
        elif change == "move":
            other = Tenant.objects.create(name="Other", is_internal=True)
            assert Region.objects.filter(pk=system.region.pk).update(tenant=other) == 1
        else:
            trash.trash_region(access, system.tenant.pk, system.region.pk)
            purge_trashed_region()

    response, _ = paused_in(
        monkeypatch,
        proof_release,
        "preview_customer_proof",
        lambda: console.post(path(row) + "release/", data),
        change_mapping,
        after=True,
    )
    assert response.status_code == 409
    assert b"proof_request_changed" in response.content
    row.refresh_from_db()
    assert row.revision == 1
    assert row.verified_at is row.released_payload is row.token_hash is None


def test_erasure_keeps_a_request_when_another_account_verifies_its_address_while_locked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    row = submit()
    departing = User.objects.create_user("departing", email=row.requester_email)
    holder = User.objects.create_user("holder", email=row.requester_email)

    def verify_address() -> None:
        ProofRequest.objects.select_for_update().get(pk=row.pk)
        EmailAddress.objects.create(user=holder, email=holder.email, verified=True, primary=True)

    _, result = behind_open_transaction(
        verify_address, lambda: erase_account(departing.pk, execute=True), expect_waiter="blocks"
    )
    assert "outreach.ProofRequest" not in result.changes
    row.refresh_from_db()
    assert row.erased_at is None
    assert row.requester_email == holder.email


def test_waiting_without_a_mapping_requires_authority(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    console = operator()
    row = submit(email="owner@gmail.com")
    url = path(row)
    wait = url + "mark_insufficient_history/"
    data = OCT | {"plant_id": "", "expected_revision": "1"}
    for invalid in (
        {},
        CHECK | {"verification_note": " "},
        CHECK | {"verification_method": "domain_match"},
        CHECK | {"verification_method": "existing_workspace"},
    ):
        denied = console.post(wait, data | invalid)
        assert denied.status_code == 400
        assert b'id="reply"' not in denied.content
    assert console.post(wait, data | CHECK).status_code == 302
    row.refresh_from_db()
    assert row.status == "insufficient_history"
    assert row.plant_id is row.released_payload is row.token_hash is None
    assert row.verified_at == NOW
    assert row.verified_by_id is not None
    assert row.verification_note == CHECK["verification_note"]
    assert b'data-copy="reply"' in console.get(url).content
    with pytest.raises(IntegrityError), transaction.atomic():
        ProofRequest.objects.filter(pk=row.pk).update(
            verified_by=None, verified_at=None, verification_note="", verification_method=""
        )


@pytest.mark.parametrize(
    ("method", "note"),
    [("unknown", "Called"), ("phone_callback", "  "), ("phone_callback", "a" * 301)],
)
def test_review_requires_valid_authority_even_outside_the_console(
    monkeypatch: pytest.MonkeyPatch, method: str, note: str
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    row = submit()
    _, admin = verified_admin()
    with pytest.raises(DomainError) as refused:
        review_request(
            Platform(admin),
            row,
            row.revision,
            Selection(None, OCTOBER, DAYS[-1]),
            Action.VERIFY,
            authority=Authority(method, note, ""),
            preview_digest="",
            ttl_days=14,
        )
    assert refused.value.code == ErrorCode.INVALID_REQUEST
    row.refresh_from_db()
    assert row.status == "submitted"
    assert row.verified_at is None


@pytest.mark.parametrize(
    ("field", "value", "status", "code"),
    [
        ("first_day", "2026-11-31", 400, "invalid_request"),
        ("first_day", "2026-11-29", 409, "proof_not_ready"),
        ("expected_revision", "bad", 400, "invalid_request"),
    ],
)
def test_bad_period_or_revision_leaves_the_request_unverified(
    monkeypatch: pytest.MonkeyPatch, field: str, value: str, status: int, code: str
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    row = submit()
    data = NOVEMBER | CHECK | {"expected_revision": "1", field: value}
    response = operator().post(path(row) + "verify/", data)
    assert response.status_code == status
    assert response.context["code"] == code
    row.refresh_from_db()
    assert row.revision == 1
    assert row.verified_at is None


def test_no_preview_without_a_known_settlement_month(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2028, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    monkeypatch.setattr(time, "time", now.timestamp)
    page = operator().get(path(submit()))
    assert page.status_code == 409
    assert b"proof_not_ready" in page.content
    assert b"<iframe" not in page.content


@pytest.mark.parametrize("action", ["erase", "decline"])
def test_closed_requests_open_without_preview_or_verification(
    monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    console = operator()
    row = submit()
    data = {"expected_revision": row.revision, "decline_reason": "unsupported_plant"}
    assert console.post(f"{path(row)}{action}/", data).status_code == 302
    page = console.get(path(row))
    assert page.status_code == 200
    assert b"<iframe" not in page.content
    assert b'name="verification_method"' not in page.content
    assert (row.requester_email.encode() in page.content) == (action == "decline")


@pytest.mark.parametrize("action", ["verify", "revoke"])
def test_cannot_verify_a_released_request_or_revoke_an_elapsed_link(
    measured: ComparedPlant, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    recheck(measured)
    console = operator()
    row = submit()
    data = release_data(console, row, measured)
    token = link(console.post(path(row) + "release/", data))
    row.refresh_from_db()
    revision = row.revision
    if action == "revoke":
        assert row.expires_at is not None
        monkeypatch.setattr(timezone, "now", lambda: row.expires_at)
        console = operator()
    response = console.post(f"{path(row)}{action}/", data | {"expected_revision": revision})
    assert response.status_code == 409
    assert b"proof_request_changed" in response.content
    row.refresh_from_db()
    assert row.revision == revision
    assert row.revoked_at is None
    assert view(token).status_code == (404 if action == "revoke" else 200)


def test_a_refused_period_allows_verification_for_a_reply_only(measured: ComparedPlant) -> None:
    console = operator()
    row = submit()
    url = path(row)
    initial = console.get(url)
    assert initial.status_code == 200
    assert initial.context["period"].plant_id == measured.read.plant.pk
    assert initial.context["period"].first_day.isoformat() == "2026-11-01"
    assert initial.context["preview"].payload["status"] == "refused"
    assert b"<iframe" in initial.content
    assert b'id="reply"' not in initial.content
    november = NOVEMBER | {"plant_id": str(measured.read.plant.pk)}
    refused = november | CHECK | {"expected_revision": 1, "preview_digest": digest(initial)}
    for action in ("release", "mark_insufficient_history"):
        assert console.post(f"{url}{action}/", refused).status_code == 409
    assert console.post(url + "verify/", refused).status_code == 302
    assert (url + "verify/").encode() in initial.content
    row.refresh_from_db()
    assert row.status == "verified"
    assert row.released_payload is row.token_hash is None
    assert b'data-copy="reply"' in console.get(url).content
    assert b'data-copy="reply"' not in console.get(url, OCT | {"plant_id": ""}).content


def test_release_recomputes_the_exact_customer_page_and_serializes_rotation(
    measured: ComparedPlant, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    console = operator()
    events = capture_security_events(caplog, monkeypatch)
    row = submit(email="office@gmail.com")
    url = path(row)
    pending = release_data(console, row, measured)
    pending_page = console.post(url + "release/", pending | {"allow_provisional": 1})
    assert pending_page.status_code == 409
    assert pending_page.context["preview"].payload["status"] == "insufficient_history"
    assert b"<iframe" in pending_page.content
    assert b'data-copy="reply"' not in pending_page.content
    assert console.post(url + "mark_insufficient_history/", pending).status_code == 302
    row.refresh_from_db()
    assert (row.status, row.released_payload, row.token_hash) == (
        "insufficient_history",
        None,
        None,
    )
    assert b'data-copy="reply"' in console.get(url).content
    recheck(measured)
    data = release_data(console, row, measured)
    for invalid in (
        {"verification_method": ""},
        {"verification_note": "  "},
        {"verification_method": "domain_match"},
        {"verification_method": "existing_workspace"},
        {"ttl_days": 31},
    ):
        assert console.post(url + "release/", data | invalid).status_code == 400
    assert console.post(url + "release/", data | {"expected_revision": 1}).status_code == 409
    old = (
        console.get(url, OCT | {"plant_id": str(measured.read.plant.pk)}).context["preview"].payload
    )
    measured.measure(DAYS[1], energies(1), kind="settlement_injection", minute=30)
    stale = console.post(url + "release/", data | {"verification_note": "New check."})
    assert stale.status_code == 409
    assert b"proof_preview_stale" in stale.content
    assert stale.context["preview"].payload["metrics"] != old["metrics"]
    row.refresh_from_db()
    assert row.verification_note == CHECK["verification_note"]
    assert row.token_hash is None
    data["preview_digest"] = digest(stale)
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(seconds=2))
    other = operator()
    first, second = behind_held_statement(
        lambda sql: sql.startswith('UPDATE "outreach_proofrequest"'),
        lambda: console.post(url + "release/", data),
        lambda: other.post(url + "release/", data),
    )
    assert second.status_code == 409
    assert b"proof_request_changed" in second.content
    token = link(first)
    assert b"mailto:office@gmail.com" in first.content
    assert "Santraliniz için" in first.content.decode()
    row = ProofRequest.objects.get(pk=row.pk)
    assert row.token_hash == hashlib.sha256(token.encode()).hexdigest()
    assert row.released_by_id == row.verified_by_id
    assert row.released_at == NOW + timedelta(seconds=2)
    assert row.released_payload is not None
    assert row.released_payload["generated_at"] == row.released_at.isoformat()
    assert token not in str(vars(row))
    released = console.get(url)
    assert released.context["period"].first_day == OCTOBER
    assert token not in released.content.decode()
    assert [e["event"] for e in events()].count("proof_link_released") == 1
    assert token not in caplog.text
    before = unavailable("broken")
    assert unavailable("pyr_proof_" + "X" * 43) == before
    assert unavailable(token, VIEW + "?token=forbidden") == before
    read = view(token)
    read_data = read.json()
    assert set(read_data) == {"expires_at", "proof", "html"}
    assert read_data["proof"] == row.released_payload
    assert '<main class="proof-sheet" lang="tr">' in read_data["html"]
    for ext in ("html", "json"):
        export = view(token, "/api/proofs/export/", format=ext)
        assert export.status_code == 200
        assert "Amber Plain GES" in export.content.decode()
        if ext == "json":
            assert json.loads(export.content) == row.released_payload
        else:
            assert export.content.decode() == read_data["html"]
            assert "default-src 'none'" in export["Content-Security-Policy"]
            exported_html = export.content.decode()
            assert 'class="brand-mark"' in exported_html
            assert 'aria-hidden="true"' in exported_html
            assert "Pyracast" in exported_html
            assert "Georgia" not in exported_html
        for item in (read, export):
            text = item.content.decode() + str(item.headers)
            for private in (
                "CanaryWorkspace",
                "CanaryPlant",
                "tenant_id",
                "plant_id",
                "region_id",
                "is_internal",
                token,
                "office@gmail.com",
            ):
                assert private not in text
    row.refresh_from_db()
    assert row.view_count == 1
    first_view = row.first_viewed_at
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(seconds=5))
    rotated = link(console.post(url + "release/", data | {"expected_revision": row.revision}))
    assert unavailable(token) == before
    assert view(rotated).status_code == 200
    row.refresh_from_db()
    assert (row.first_viewed_at, row.view_count) == (first_view, 2)
    assert row.last_viewed_at == timezone.now()
    for key, limit in ((f"proof:read:tok:{row.pk}", 30), ("proof:read:ip:127.0.0.1", 60)):
        caches["default"].set(key, limit, timeout=300)
        assert view(rotated).status_code == 429
        caches["default"].delete(key)
    revoked, raced = behind_open_transaction(
        lambda: console.post(url + "revoke/", {"expected_revision": row.revision}),
        lambda: unavailable(rotated),
        expect_waiter="blocks",
    )
    assert revoked.status_code == 302
    assert raced == unavailable(rotated) == before
    row = ProofRequest.objects.get(pk=row.pk)
    assert (row.status, row.token_hash, row.view_count) == ("expired", None, 2)
    assert console.get(url).context["period"].first_day == OCTOBER
    sweep(timezone.now() + timedelta(days=30))
    row.refresh_from_db()
    assert row.released_payload is None
    assert row.erased_at is None


def test_only_the_right_code_and_workspace_can_be_proven(
    measured: ComparedPlant,
) -> None:
    recheck(measured)
    tenant = measured.read.system.tenant
    tenant.is_internal = False
    tenant.save()
    requester = team_member(measured)
    console = operator()
    row = submit(email=requester.email, plant_eic="", province="Konya", language="en")
    url = path(row)
    assert console.get(url).context["period"].plant_id is None
    data = release_data(console, row, measured) | {"verification_method": "existing_workspace"}
    assert console.post(url + "release/", data).status_code == 400
    data["confirmed_eic"] = SAMPLE_EIC
    assert console.post(url + "verify/", data).status_code == 302
    row.refresh_from_db()
    assert row.status == "verified"
    data["expected_revision"] = row.revision
    stranger = User.objects.create_user("unverified", email="other@firm.example")
    Membership.objects.create(user=stranger, tenant=tenant)
    another = submit(email=stranger.email)
    wrong = submit(email=requester.email, plant_eic="99W000000000001B")
    for refused in (another, wrong):
        assert console.get(path(refused), OCT | {"plant_id": str(row.plant_id)}).status_code == 409
        forged = data | CHECK | {"expected_revision": 1}
        assert console.post(path(refused) + "release/", forged).status_code == 409
    response = console.post(url + "release/", data)
    assert b"You can view" in response.content
    assert b"The comparison is in Turkish." in response.content
    token = link(response)
    with pytest.raises(IntegrityError), transaction.atomic():
        ProofRequest.objects.filter(pk=row.pk).update(verification_note=" ")
    with pytest.raises(IntegrityError), transaction.atomic():
        ProofRequest.objects.filter(pk=row.pk).update(verification_method="")
    with pytest.raises(IntegrityError), transaction.atomic():
        ProofRequest.objects.filter(pk=row.pk).update(released_payload={"kind": "evidence"})
    trash.trash_region(
        Member(measured.read.system.member), tenant.pk, measured.read.system.region.pk
    )
    purge_trashed_region()
    row.refresh_from_db()
    assert row.plant_id is None
    assert view(token).status_code == 200
    assert erase_account(requester.pk, execute=True).changes["outreach.ProofRequest"] == 2
    row.refresh_from_db()
    assert row.released_by_id is not None
    assert row.erased_at
    assert row.released_payload is None
    assert not any(
        (row.requester_email, row.requester_company, row.verification_note, row.token_hash)
    )
    assert unavailable(token) == unavailable("malformed")


def test_a_plant_purge_keeps_a_request_that_moved_to_another_plant(
    measured: ComparedPlant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, other = make_plant(monkeypatch, label="Other")
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system = measured.read.system
    row = submit()
    ProofRequest.objects.filter(pk=row.pk).update(plant=measured.read.plant)
    trash.trash_region(Member(system.member), system.tenant.pk, system.region.pk)

    behind_open_transaction(
        lambda: ProofRequest.objects.filter(pk=row.pk).update(plant=other),
        purge_trashed_region,
        expect_waiter="blocks",
    )
    row.refresh_from_db()
    assert row.plant_id == other.pk


@pytest.fixture
def releases(measured: ComparedPlant) -> tuple[ProofRequest, ProofRequest]:
    recheck(measured)
    console = operator()

    def release(days: int) -> ProofRequest:
        row = submit()
        data = release_data(console, row, measured) | {"ttl_days": days}
        link(console.post(path(row) + "release/", data))
        row.refresh_from_db()
        return row

    first, second = release(30), release(7)
    assert first.pk < second.pk
    return first, second


def test_plant_purge_locks_requests_in_account_erasure_order(
    measured: ComparedPlant, releases: tuple[ProofRequest, ProofRequest]
) -> None:
    system = measured.read.system
    trash.trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    with captured_statements() as statements:
        purge_trashed_region()
    for row in releases:
        row.refresh_from_db()
        assert row.plant_id is None
    assert_request_lock_order(statements)


def assert_request_lock_order(statements: list[str]) -> None:
    locks = [sql for sql in statements if "outreach_proofrequest" in sql and "FOR UPDATE" in sql]
    assert locks
    for sql in locks:
        assert re.search(r'ORDER BY (?:1|"outreach_proofrequest"\."id") ASC', sql), sql


@pytest.mark.parametrize("payload", [False, True])
def test_sweep_skips_held_request_and_retries_it(
    releases: tuple[ProofRequest, ProofRequest], payload: bool
) -> None:
    held, free = releases
    cutoff = NOW + timedelta(days=30)
    if payload:
        assert expire_elapsed_proof_links(cutoff, 2) == 2
    run = trim_expired_proof_payloads if payload else expire_elapsed_proof_links
    with row_locked_elsewhere(ProofRequest, held.pk), short_lock_timeout():
        with captured_statements() as statements:
            assert run(cutoff, 2) == 1
        assert_request_lock_order(statements)
        held.refresh_from_db()
        free.refresh_from_db()
        assert held.revision + 1 == free.revision
        assert (held.released_payload if payload else held.token_hash) is not None
        assert (free.released_payload if payload else free.token_hash) is None
    assert run(cutoff, 2) == 1
    assert run(cutoff, 2) == 0


@pytest.mark.parametrize("payload", [False, True])
def test_sweep_skips_both_sides_of_a_blocked_erasure(
    releases: tuple[ProofRequest, ProofRequest], payload: bool
) -> None:
    first, second = releases
    requester = User.objects.create_user("departing", email=first.requester_email)
    cutoff = NOW + timedelta(days=30)
    if payload:
        assert expire_elapsed_proof_links(cutoff, 2) == 2
    run = trim_expired_proof_payloads if payload else expire_elapsed_proof_links

    def sweep_while_erasing() -> None:
        with short_lock_timeout():
            assert run(cutoff, 2) == 0

    _, erased = behind_open_transaction(
        lambda: ProofRequest.objects.select_for_update().get(pk=second.pk),
        lambda: erase_account(requester.pk, execute=True),
        expect_waiter="blocks",
        before_release=sweep_while_erasing,
    )
    assert erased.changes["outreach.ProofRequest"] == 2


def test_idle_payload_check_skips_erased_history(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    row = submit()
    erase_proof(row, NOW, reason="retention")
    row.pk = None
    ProofRequest.objects.bulk_create(copy(row) for _ in range(4999))
    with connection.cursor() as cursor:
        cursor.execute("ANALYZE outreach_proofrequest")
        with captured_statements() as statements:
            assert trim_expired_proof_payloads(NOW, 500) == 0
        [query] = statements
        cursor.execute(f"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) {query}")
        [[[result]]] = cursor.fetchall()
    plan = result["Plan"]
    assert plan["Shared Hit Blocks"] + plan["Shared Read Blocks"] < 10, plan


def sweep(now: datetime) -> None:
    for entry in RETENTION:
        if "proof" in entry.rows:
            entry.run(now)


def test_overlapping_sweeps_expire_and_trim_each_release_only_once(measured: ComparedPlant) -> None:
    recheck(measured)
    console = operator()
    row = submit()
    link(console.post(path(row) + "release/", release_data(console, row, measured)))
    row.refresh_from_db()
    revision = row.revision
    assert row.expires_at is not None
    for name, when in (
        ("expired_proof_links", row.expires_at),
        ("expired_proof_payloads", row.expires_at + timedelta(days=30)),
    ):
        entry = next(entry for entry in RETENTION if entry.rows == name)
        run = partial(entry.run, when)
        assert behind_open_transaction(run, run, expect_waiter="returns") == (1, 0)
    row.refresh_from_db()
    assert row.revision == revision + 2
    assert row.token_hash is row.released_payload is None


def test_retention_order_including_a_missed_expiry(
    measured: ComparedPlant, monkeypatch: pytest.MonkeyPatch
) -> None:
    recheck(measured)
    console = operator()
    opened = submit()
    declined = submit(email="declined@firm.example")
    assert (
        console.post(
            path(declined) + "decline/",
            {"expected_revision": 1, "decline_reason": "unsupported_plant"},
        ).status_code
        == 302
    )
    released = submit(email="ready@firm.example")
    token = link(
        console.post(path(released) + "release/", release_data(console, released, measured))
    )
    missed = submit(email="missed@firm.example")
    old = link(
        console.post(
            path(missed) + "release/", release_data(console, missed, measured) | {"ttl_days": 30}
        )
    )
    expires = NOW + timedelta(days=14)
    monkeypatch.setattr(timezone, "now", lambda: expires)
    assert unavailable(token) == unavailable("broken")
    sweep(expires)
    released.refresh_from_db()
    assert released.status == "expired"
    assert released.released_payload
    assert not released.token_hash
    sweep(NOW + timedelta(days=120))
    for closed in (released, missed, declined):
        closed.refresh_from_db()
        assert closed.erased_at
        assert closed.released_payload is None
        assert closed.requester_email == ""
    assert unavailable(old) == unavailable(token)
    sweep(NOW + timedelta(days=180) - timedelta(microseconds=1))
    assert ProofRequest.objects.get(pk=opened.pk).requester_email
    sweep(NOW + timedelta(days=180))
    opened.refresh_from_db()
    assert opened.erased_at == NOW + timedelta(days=180)
    assert opened.requested_eic == ""


def test_every_route_requires_a_passkey_and_no_support_visit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system = make_system()
    ordinary = User.objects.create_user("viewer")
    Membership.objects.create(tenant=system.tenant, user=ordinary)
    viewer = Client()
    viewer.force_login(ordinary)
    member = Client()
    member.force_login(system.member)
    no_key, admin = verified_admin()
    without_proof, _ = verified_admin()
    confirm_with_passkey(operator_session(admin), admin)
    visiting, visit = operator_in_visit(system.tenant)
    confirm_with_passkey(visiting, visit.user)
    row = submit()
    for client in (Client(), viewer, member, no_key, without_proof, visiting):
        for page in (QUEUE, path(row)):
            answer = client.get(page)
            assert answer.status_code in (302, 403)
            assert row.requester_email.encode() not in answer.content
        assert client.post(path(row), OCT).status_code in (302, 403)
        for action in Action:
            answer = client.post(f"{path(row)}{action}/", {"expected_revision": 1})
            assert answer.status_code in (302, 403)
            assert row.requester_email.encode() not in answer.content
    row.refresh_from_db()
    assert row.revision == 1
    console = operator()
    assert console.get("/admin/emails/").context["proof_count"] == 1
    assert row.requester_email.encode() in console.get(QUEUE).content
    assert console.post(path(row) + "erase/", {"expected_revision": 1}).status_code == 302
    assert console.get("/admin/emails/").context["proof_count"] == 0


def test_waiting_returns_when_settlement_advances(monkeypatch: pytest.MonkeyPatch) -> None:
    now = NOW
    monkeypatch.setattr(timezone, "now", lambda: now)
    row = submit()
    data = NOVEMBER | CHECK | {"expected_revision": 1}
    assert operator().post(path(row) + "mark_insufficient_history/", data).status_code == 302
    for now, expected in (
        (NOW + timedelta(days=1), 0),
        (NOW.replace(year=2027, month=2, day=17), 1),
    ):
        console = operator()
        assert sum(line.task == Task.PROOF for line in waiting_lines(now)) == expected
        assert console.get("/admin/emails/").context["proof_count"] == expected
        assert console.get(QUEUE).content.count(b"Awaiting reply") == expected

    assert submit().pk == row.pk
    period = console.get(path(row)).context["period"]
    assert (period.first_day, period.last_day) == (date(2027, 1, 1), date(2027, 1, 31))


@pytest.mark.parametrize("last_day", ["2027-01-30", "2027-01-31"])
def test_waiting_for_an_unsettled_month_returns_when_it_settles(
    monkeypatch: pytest.MonkeyPatch,
    last_day: str,
) -> None:
    now = datetime(2027, 2, 5, 8, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    january = {"plant_id": "", "first_day": "2027-01-01", "last_day": last_day}
    row = submit()

    def wait(revision: int) -> None:
        data = january | CHECK | {"expected_revision": revision}
        assert operator().post(path(row) + "mark_insufficient_history/", data).status_code == 302

    def count() -> object:
        return operator().get("/admin/emails/").context["proof_count"]

    wait(1)
    assert count() == 0
    now = datetime(2027, 2, 15, 21, tzinfo=UTC)
    assert count() == 1
    wait(2)
    assert count() == 0


@pytest.mark.parametrize(
    "domain",
    [
        "windowslive.com",
        "mynet.com",
        "ymail.com",
        "live.com.tr",
        "gmx.com",
        "hotmail.co.uk",
        "yahoo.co.jp",
        "yandex.kz",
        "outlook.fr",
        "gmail.com",
        "icloud.com",
        "proton.me",
    ],
)
def test_public_mailboxes_cannot_prove_company_authority(
    domain: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    row = submit(email=f"desk@{domain}")
    data = NOVEMBER | CHECK | {"expected_revision": 1, "verification_method": "domain_match"}
    response = operator().post(path(row) + "verify/", data)
    assert response.status_code == 400
    assert b"Use a different check for a public mailbox." in response.content


@pytest.mark.parametrize(
    ("mapped", "reply"),
    [
        (False, "We do not yet have enough data to compare your plant for this period."),
        (True, "We cannot provide a comparison for this period."),
    ],
)
def test_english_reply_is_ready_to_copy(measured: ComparedPlant, mapped: bool, reply: str) -> None:
    row = submit(language="en")
    console = operator()
    data = (
        NOVEMBER
        | CHECK
        | {"expected_revision": 1, "plant_id": measured.read.plant.pk if mapped else ""}
    )
    assert console.post(path(row) + "verify/", data).status_code == 302
    page = console.post(path(row), data)
    assert page.content.decode().split('id="reply">')[1].split("</textarea>")[0] == reply


def test_verification_keeps_the_request_in_the_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    console = operator()
    row = submit(email="desk@live-energy.example")
    data = NOVEMBER | CHECK | {"expected_revision": 1, "verification_method": "domain_match"}
    assert console.post(path(row) + "verify/", data).status_code == 302
    row.refresh_from_db()
    assert row.status == "verified"
    assert console.get("/admin/emails/").context["proof_count"] == 1
    assert b"Awaiting reply" in console.get(QUEUE).content
    pending = submit()
    filtered = console.get(QUEUE, {"status": "verified"})
    assert row.requester_email.encode() in filtered.content
    assert pending.requester_email.encode() not in filtered.content


class _PostForms(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tokens: dict[str, str] = {}
        self.by_id: dict[str, str] = {}
        self.buttons: dict[str, str] = {}
        self._action: str | None = None
        self._form_id: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {key: value or "" for key, value in attrs}
        if tag == "form" and values.get("method", "get").lower() == "post":
            self._action = values.get("action", "")
            self._form_id = values.get("id") or None
        elif tag == "input" and self._action is not None:
            if values.get("name") == "csrfmiddlewaretoken":
                token = values.get("value", "")
                self.tokens[self._action] = token
                if self._form_id:
                    self.by_id[self._form_id] = token
        elif tag == "button" and "formaction" in values and values.get("form"):
            self.buttons[values["formaction"]] = values["form"]

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self._action = None
            self._form_id = None

    def token_for(self, action: str) -> str:
        if action in self.tokens:
            return self.tokens[action]
        return self.by_id[self.buttons[action]]


def _browser_headers(page: Any, page_path: str) -> dict[str, str]:
    policy = page.get("Referrer-Policy", "").strip().lower()
    origin = "https://testserver"
    if policy == "no-referrer":
        return {"Origin": "null"}
    if policy == "same-origin":
        return {"Origin": origin, "Referer": f"{origin}{page_path}"}
    raise AssertionError(f"Unexpected Referrer-Policy: {policy!r}")


def _post_form(
    client: Client,
    page: Any,
    page_path: str,
    action: str,
    data: dict[str, Any],
) -> Any:
    parser = _PostForms()
    parser.feed(page.content.decode())
    payload = {**data, "csrfmiddlewaretoken": parser.token_for(action)}
    return client.post(action, payload, secure=True, headers=_browser_headers(page, page_path))


def test_every_action_form_passes_csrf_under_the_pages_referrer_policy(
    measured: ComparedPlant,
) -> None:
    console, user = verified_admin(enforce_csrf_checks=True)
    confirm_with_passkey(console, user)

    plant_id = str(measured.read.plant.pk)
    selection = OCT | {"plant_id": plant_id}
    tested: set[Action] = set()

    row = submit()
    url = path(row)
    page = console.get(url, secure=True)
    assert page.status_code == 200
    preview_page = _post_form(console, page, url, url, selection)
    assert preview_page.status_code == 200

    wait_data = (
        selection
        | CHECK
        | {"expected_revision": row.revision, "preview_digest": digest(preview_page)}
    )
    waited = _post_form(console, preview_page, url, f"{url}{Action.WAIT}/", wait_data)
    assert waited.status_code == 302
    tested.add(Action.WAIT)
    row.refresh_from_db()
    assert row.status == "insufficient_history"

    page = console.get(url, selection, secure=True)
    verify_data = (
        selection | CHECK | {"expected_revision": row.revision, "preview_digest": digest(page)}
    )
    verified = _post_form(console, page, url, f"{url}{Action.VERIFY}/", verify_data)
    assert verified.status_code == 302
    tested.add(Action.VERIFY)
    row.refresh_from_db()
    assert row.status == "verified"

    recheck(measured)
    page = console.get(url, selection, secure=True)
    release_payload = (
        selection | CHECK | {"expected_revision": row.revision, "preview_digest": digest(page)}
    )
    released = _post_form(console, page, url, f"{url}{Action.RELEASE}/", release_payload)
    link(released)
    tested.add(Action.RELEASE)
    row.refresh_from_db()
    assert row.status == "released"

    page = console.get(url, secure=True)
    revoked = _post_form(
        console, page, url, f"{url}{Action.REVOKE}/", {"expected_revision": row.revision}
    )
    assert revoked.status_code == 302
    tested.add(Action.REVOKE)
    row.refresh_from_db()
    assert row.status == "expired"
    assert row.revoked_at is not None

    to_decline = submit(email="decline@firm.example")
    decline_url = path(to_decline)
    page = console.get(decline_url, secure=True)
    declined = _post_form(
        console,
        page,
        decline_url,
        f"{decline_url}{Action.DECLINE}/",
        {"expected_revision": to_decline.revision, "decline_reason": "unsupported_plant"},
    )
    assert declined.status_code == 302
    tested.add(Action.DECLINE)
    to_decline.refresh_from_db()
    assert to_decline.status == "declined"

    to_erase = submit(email="erase@firm.example")
    erase_url = path(to_erase)
    page = console.get(erase_url, secure=True)
    erased = _post_form(
        console,
        page,
        erase_url,
        f"{erase_url}{Action.ERASE}/",
        {"expected_revision": to_erase.revision},
    )
    assert erased.status_code == 302
    tested.add(Action.ERASE)
    to_erase.refresh_from_db()
    assert to_erase.erased_at is not None

    assert tested == set(Action)
    queue_page = console.get(QUEUE, secure=True)
    assert queue_page.status_code == 200
    assert queue_page["Referrer-Policy"] == "same-origin"
    assert "private" in queue_page["Cache-Control"]
    assert "no-store" in queue_page["Cache-Control"]
    assert queue_page["X-Robots-Tag"] == "noindex, nofollow"


def test_comparison_request_status_and_submitted_line_wording(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    make_system()
    row = submit()
    console = operator()
    for language, status_word, submitted_label, lead_prefix in (
        ("tr", "Yeni", "Başvuru:", "Yeni · Başvuru: 30 Aralık 2026 11:00"),  # noqa: RUF001 -- Turkish copy.
        ("en", "Submitted", "Submitted:", "Submitted · Submitted: 30 December 2026 11:00"),
    ):
        queue_html = console.get(QUEUE, HTTP_ACCEPT_LANGUAGE=language).content.decode()
        detail_html = console.get(path(row), HTTP_ACCEPT_LANGUAGE=language).content.decode()
        overview_html = console.get("/admin/", HTTP_ACCEPT_LANGUAGE=language).content.decode()
        assert f'<option value="submitted">{status_word}</option>' in queue_html
        assert f'<p class="lead">{lead_prefix}</p>' in detail_html
        assert f'<p class="row-meta">{submitted_label} <time' in overview_html
        assert "Başvuru tarihi:" not in queue_html + detail_html + overview_html


def test_plant_choice_shows_each_code_once(measured: ComparedPlant) -> None:
    row = submit(plant_eic="", province="Konya")
    console = operator()
    other = [("Unrelated", "Other", "40W000000000788C")]
    cases: list[tuple[list[tuple[str, str, str]] | None, str, str]] = [
        (None, f">{SAMPLE_EIC} · Amber Plain GES · Internal workspace</option>", "Amber Plain GES"),
        (
            [(f"Amber Plain GES-{SAMPLE_EIC}", "Amber", SAMPLE_EIC)],
            f">Amber Plain GES-{SAMPLE_EIC} · Internal workspace</option>",
            f"Amber Plain GES-{SAMPLE_EIC}",
        ),
        (other, f">{SAMPLE_EIC} · Internal workspace</option>", ""),
    ]
    for entries, expected_option, expected_name in cases:
        if entries is not None:
            hold_directory(entries, DirectoryScope.SETTLEMENT)
            if entries is other:
                hold_directory(other, DirectoryScope.REALTIME)
        html = console.get(path(row)).content.decode()
        options = html.split('id="plant">')[1].split("</select>")[0]
        assert expected_option in options
        if expected_name:
            assert expected_name in options
        assert options.count(SAMPLE_EIC) == 1
