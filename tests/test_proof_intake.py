import re
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from django.conf import LazySettings
from django.core.cache import caches
from django.db import DatabaseError, connection, connections
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast.accounts.cache import AuthenticationCache
from pyracast.epias import EpiasPlant
from pyracast.metering.directory_models import DirectoryEntry, DirectoryScope
from pyracast.outreach.models import ProofRequest
from pyracast.outreach.proof_limits import charge_submission
from tests.support.account_sessions import capture_security_events
from tests.support.api import verified_admin
from tests.support.concurrency import behind_open_transaction
from tests.support.market_directory import hold_directory
from tests.support.metering import FixtureClient, connect
from tests.support.plant_operations import make_plant
from tests.support.support_visits import confirm_with_passkey

database = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])

SUBMIT = "/api/proof-requests/"
VIEW = "/api/proofs/view/"
EXPORT = "/api/proofs/export/"
CODES = ("99W000000000000D", "99W000000000001B", "99W0000000000029", "99W0000000000037")
FORM: dict[str, object] = {
    "plant_name": "  Mavi   Kemer   GES ",
    "plant_eic": CODES[0].lower(),
    "email": "Desk@Firm.Example",
    "role": "aggregator",
    "kvkk_notice_version": "2026-12-30",
    "kvkk_acknowledged": True,
}
NOW = datetime(2027, 1, 15, tzinfo=UTC)


@pytest.fixture(autouse=True)
def notice_published(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)


def submit(*, ip: str = "127.0.0.1", **changes: object) -> Any:
    return Client().post(SUBMIT, FORM | changes, content_type="application/json", REMOTE_ADDR=ip)


EXPECTED_RECEIPT = {
    "tr": (
        "Önce santral adına yetkinizi ve uzlaştırma verisini kontrol ederiz. "  # noqa: RUF001 -- Turkish copy.
        "Karşılaştırma hazırlanırsa bağlantısını iş e-postanıza göndeririz."  # noqa: RUF001 -- Turkish copy.
    ),
    "en": (
        "We first check your authority for the plant and its settled data. "
        "If a comparison is prepared, we send its link to your work email."
    ),
}


@database
def test_an_older_notice_is_kept_as_seen() -> None:
    response = submit(capacity_mw="0.050", language="tr")
    assert response.status_code == 202
    assert response.json() == {"status": "received", "message": EXPECTED_RECEIPT["tr"]}
    row = ProofRequest.objects.get()
    assert row.requested_eic == CODES[0]
    assert row.requested_plant_name == "Mavi Kemer GES"
    assert row.requested_capacity_mw == Decimal("0.050")
    assert row.language == "tr"
    assert row.requester_email == "desk@firm.example"
    assert row.kvkk_notice_version == "2026-12-30"
    assert row.kvkk_acknowledged_at == row.submitted_at == NOW
    english = submit(plant_eic="", province="Antalya", capacity_mw=5000, language="en")
    assert english.status_code == 202
    assert english.json() == {"status": "received", "message": EXPECTED_RECEIPT["en"]}
    duplicate = submit(plant_eic="", province="Antalya", plant_name="MAVİ KEMER GES", language="en")
    assert duplicate.status_code == 202
    assert duplicate.json() == {"status": "received", "message": EXPECTED_RECEIPT["en"]}
    assert ProofRequest.objects.count() == 2


@database
def test_accept_language_localizes_anonymous_errors_while_signed_in_csrf_stays_enforced() -> None:
    bad = FORM | {"kvkk_acknowledged": False}
    tr_error = Client().post(
        SUBMIT, bad, content_type="application/json", HTTP_ACCEPT_LANGUAGE="tr"
    )
    en_error = Client().post(
        SUBMIT,
        bad,
        content_type="application/json",
        HTTP_ACCEPT_LANGUAGE="en",
        HTTP_CF_IPCOUNTRY="TR",
    )
    assert tr_error.status_code == en_error.status_code == 400
    assert (
        tr_error.json()["fields"]["kvkk_acknowledged"]
        != en_error.json()["fields"]["kvkk_acknowledged"]
    )
    signed_in, _admin = verified_admin()
    csrf_client = Client(enforce_csrf_checks=True)
    csrf_client.cookies = signed_in.cookies
    refused = csrf_client.post(SUBMIT, FORM, content_type="application/json")
    assert refused.status_code == 403
    assert refused.json()["code"] == "csrf_failed"


class Meters(FixtureClient):
    def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
        return tuple(EpiasPlant(i + 1, code, "Kemer GES", "Kemer") for i, code in enumerate(CODES))


@database
def test_every_submission_has_the_same_public_answer_and_table_set(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    meters = Meters()
    for label, identity in zip(("internal", "customer"), meters.list_plants()[:2], strict=True):
        system, plant = make_plant(monkeypatch, label=label)
        system.tenant.is_internal = label == "internal"
        system.tenant.save(update_fields=("is_internal",))
        connect(plant, system.admin, meters, identity=identity)
    hold_directory([("Kemer GES", "Kemer", CODES[2])])
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    events = capture_security_events(caplog, monkeypatch)
    answers = []
    cases = [{"plant_eic": code} for code in CODES] + [{}, {"website": "spam", "plant_eic": ""}]
    for case in cases:
        with (
            CaptureQueriesContext(connection) as main,
            CaptureQueriesContext(connections["auth_cache"]) as counters,
        ):
            response = submit(province="Burdur", **case)
        tables = {
            name
            for query in [*main, *counters]
            for name in re.findall(r'\b(?:FROM|INTO|JOIN|UPDATE) "?([a-z_]+)', query["sql"])
        }
        assert tables == {"outreach_proofrequest", "pyracast_authentication_cache"}
        assert response.status_code == 202
        assert response["Referrer-Policy"] == "no-referrer"
        assert response["Cache-Control"] == "private, no-store"
        assert response["X-Robots-Tag"] == "noindex, nofollow"
        answers.append((response.content, dict(response.headers)))
    assert all(answer == answers[0] for answer in answers)
    assert response.json() == {"status": "received", "message": EXPECTED_RECEIPT["en"]}
    assert ProofRequest.objects.count() == len(CODES)
    assert [line["event"] for line in events()] == [
        *(["proof_request_submitted"] * len(CODES)),
        "proof_request_spam_dropped",
    ]
    assert "desk@firm.example" not in str(events()).lower()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("kvkk_acknowledged", None),
        ("kvkk_acknowledged", False),
        ("kvkk_acknowledged", "true"),
        ("kvkk_notice_version", "2026-12-29"),
        ("kvkk_notice_version", "2027-01-16"),
        ("kvkk_notice_version", "20261230"),
        ("plant_name", " G "),
        ("plant_name", 42),
        ("plant_name", "Kemer\n"),
        ("company_name", "Firm\u200d"),
        ("plant_eic", "99W000000000000E"),
        ("province", ""),
        ("email", '"user"@example.com'),
        ("capacity_mw", "0.049"),
        ("capacity_mw", "5000.001"),
    ],
)
def test_invalid_submission_is_refused(field: str, value: object) -> None:
    form = FORM | {field: value}
    if value is None:
        del form[field]
    if field == "province":
        form["plant_eic"] = ""
    response = Client().post(SUBMIT, form, content_type="application/json")
    assert response.status_code == 400
    assert response.json()["code"] == "invalid_request"
    assert field in response.json()["fields"]


@database
def test_concurrent_submissions_are_one_request() -> None:
    def send() -> int:
        return int(submit().status_code)

    assert behind_open_transaction(send, send, expect_waiter="blocks") == (202, 202)
    assert ProofRequest.objects.count() == 1


def throttled(response: Any, window: int) -> None:
    assert response.status_code == 429
    assert response.json()["code"] == "throttled"
    assert 0 < int(response["Retry-After"]) <= window
    assert response["Retry-After"] == str(response.json()["retry_after"])
    assert response["Referrer-Policy"] == "no-referrer"


@database
def test_submission_limits_count_duplicates_and_honeypots_across_workers() -> None:
    for suffix in range(1, 21):
        assert submit(ip=f"2001:db8::{suffix}").status_code == 202
    caches["throttle"].clear()
    throttled(submit(ip="2001:db8::21"), 3600)
    assert submit(ip="2001:db8:0:1::1").status_code == 202
    cache = caches["default"]
    cache.set("proof:req:ipd:127.0.0.1", 49, timeout=86400)
    assert submit().status_code == 202
    caches["throttle"].clear()
    throttled(submit(), 86400)
    cache.set("proof:req:global", 1_998, timeout=86400)
    assert submit(ip="192.0.2.1", website="spam").status_code == 202
    assert submit(ip="192.0.2.2").status_code == 202
    caches["throttle"].clear()
    throttled(submit(ip="192.0.2.3", plant_eic=CODES[3]), 86400)
    assert ProofRequest.objects.count() == 1


@database
def test_mapped_and_native_ipv4_submissions_share_the_hourly_limit() -> None:
    caches["default"].set("proof:req:ip:192.0.2.1", 19, timeout=3600)
    charge_submission("::ffff:192.0.2.1")
    throttled(submit(ip="192.0.2.1"), 3600)
    assert submit(ip="192.0.2.2").status_code == 202


@database
def test_failed_reads_share_one_budget() -> None:
    client = Client()
    refused = []
    for body in [b"{", b"null", b"[]", b'{"token": 123}'] * 5:
        response = client.post(VIEW, body, content_type="application/json")
        assert response.status_code == 404
        assert response.json()["code"] == "proof_unavailable"
        refused.append((response.content, dict(response.headers)))
    assert all(answer == refused[0] for answer in refused)
    caches["throttle"].clear()
    throttled(client.post(EXPORT, {}, content_type="application/json"), 300)


@pytest.mark.parametrize("backend", ["database_error", "local_memory"])
def test_cache_errors_fail_closed(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, backend: str
) -> None:
    client = Client()

    def unavailable(*args: Any, **kwargs: Any) -> None:
        raise DatabaseError

    if backend == "local_memory":
        settings.CACHES = settings.CACHES | {
            "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}
        }
    else:
        monkeypatch.setattr(AuthenticationCache, "get_window", unavailable)
        monkeypatch.setattr(AuthenticationCache, "increment_window", unavailable)
    for response in (
        client.post(VIEW, {}, content_type="application/json"),
        client.post(EXPORT, b"{", content_type="application/json"),
        submit(),
    ):
        assert response.status_code == 503
        assert response.json()["code"] == "busy"


@database
def test_one_ipv6_allocation_cannot_spend_the_shared_daily_budget() -> None:
    for subnet in range(200):
        assert submit(ip=f"2001:db8:1:{subnet:x}::1", website="spam").status_code == 202
    caches["default"].set("proof:req:global", 1_999, timeout=86400)
    throttled(submit(ip="2001:db8:1:ffff::1"), 86400)
    assert submit(ip="2001:db8:2::1").status_code == 202
    throttled(submit(ip="192.0.2.1"), 86400)


@database
def test_only_the_shared_submission_limit_alerts_the_operator(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    events = capture_security_events(caplog, monkeypatch)
    caches["default"].set("proof:req:ipd:127.0.0.1", 50, timeout=86400)
    throttled(submit(), 86400)
    caches["default"].set("proof:req:global", 1_999, timeout=86400)
    assert submit(ip="192.0.2.1").status_code == 202
    throttled(submit(ip="192.0.2.2"), 86400)
    assert [e["event"] for e in events()].count("proof_intake_full") == 1


@database
def test_operator_can_match_codes_to_public_names_in_one_directory_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    meters = Meters()
    for identity in meters.list_plants():
        system, plant = make_plant(monkeypatch, label=str(identity.id))
        system.tenant.is_internal = True
        system.tenant.save(update_fields=("is_internal",))
        connect(plant, system.admin, meters, identity=identity)
    hold_directory([(f"Public {i}", "Short", code) for i, code in enumerate(CODES)])
    hold_directory(
        [
            ("Settled name", "Short", CODES[0]),
            ("A" * 201, "Short name", CODES[1]),
            ("B" * 201, "Hidden\u200dname", CODES[2]),
        ],
        DirectoryScope.SETTLEMENT,
    )
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    assert submit(plant_eic="", province="Bursa").status_code == 202
    client, admin = verified_admin()
    confirm_with_passkey(client, admin)
    row = ProofRequest.objects.get()
    with CaptureQueriesContext(connection) as queries:
        page = client.get(f"/admin/emails/proof-requests/{row.pk}/")
    options = page.content.decode().split('id="plant">')[1].split("</select>")[0]
    for code, name in zip(
        CODES, ("Settled name", "Short name", "Public 2", "Public 3"), strict=True
    ):
        assert f"{code} · {name}" in options
    assert sum(DirectoryEntry._meta.db_table in q["sql"] for q in queries) == 1
