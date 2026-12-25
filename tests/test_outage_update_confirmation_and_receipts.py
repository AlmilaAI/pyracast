from datetime import timedelta
from uuid import uuid4

import pytest
from django.contrib.auth.models import User
from django.test import Client

from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.change_requests.models import ChangeRequest
from pyracast.errors import ErrorCode
from pyracast.incidents.models import OutageCandidate, OutageCandidateEvidence, PlantIncident
from pyracast.local_time import local_day_bounds
from tests.support.domain import make_system
from tests.support.series_reads import SeriesReads, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture
from tests.support.support_visits import editing_on, operator_in_visit, support_headers

pytestmark = pytest.mark.django_db(transaction=True)


def _outages_url(read: SeriesReads, suffix: str = "") -> str:
    return (
        f"/api/tenants/{read.system.tenant.pk}/regions/{read.system.region.pk}"
        f"/plants/{read.plant.pk}/outages/{suffix}"
    )


def _proposal_url(read: SeriesReads) -> str:
    return (
        f"/api/tenants/{read.system.tenant.pk}/regions/{read.system.region.pk}"
        f"/plants/{read.plant.pk}/change-requests/incidents/"
    )


def test_atomic_409_confirmation_above_31_changed_days_receipts_and_retired_morning_update(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    zone = read.system.region.timezone
    # Seed 35 consecutive live forecast days (offsets -35 .. -1).
    for offset in range(-35, 0):
        day = local_day(offset)
        day_start, _ = local_day_bounds(day, zone)
        read.issue(offset, issued_at=day_start - timedelta(hours=15), power_mw=40)

    # 1. GET .../outages/ must omit retired morning_update.
    listed = read.client.get(_outages_url(read))
    assert listed.status_code == 200
    assert "morning_update" not in listed.json(), "Retired morning_update must be removed"

    # 2. POST .../outages/ covering 35 live days without confirm_large_update returns 409.
    first_day = local_day(-35)
    last_day = local_day(-1)
    start_iso = local_day_bounds(first_day, zone)[0].isoformat()
    idem = str(uuid4())
    payload: dict[str, object] = {
        "kind": "panels",
        "title": "Long panel loss",
        "notes": "",
        "starts_at": start_iso,
        "ends_at": None,
        "effect": "reduced_capacity",
        "stations_out": [],
        "available_dc_mw": 60.0,
        "idempotency_key": idem,
    }
    resp = read.client.post(_outages_url(read), payload, content_type="application/json")
    assert resp.status_code == 409, (
        f"Expected 409 confirmation, got {resp.status_code}: {resp.content.decode()}"
    )
    body = resp.json()
    assert body["code"] == "outage_update_confirmation_required"
    assert body["changed_days"] == 35
    assert body["first_date"] == first_day.isoformat()
    assert body["last_date"] == last_day.isoformat()
    assert PlantIncident.objects.filter(plant=read.plant).count() == 0

    # 3. Re-sending with confirm_large_update=True and the same idempotency_key succeeds.
    confirmed = read.client.post(
        _outages_url(read),
        {**payload, "confirm_large_update": True},
        content_type="application/json",
    )
    assert confirmed.status_code == 201, confirmed.content
    created = confirmed.json()
    assert "forecast_update" in created
    assert created["forecast_update"]["changed_days"] >= 35
    assert created["forecast_update"]["first_date"] == first_day.isoformat()
    assert created["forecast_update"]["last_date"] == last_day.isoformat()
    inc_id = created["id"]
    rev = created["revision"]

    # 4. Viewer proposal >31 days returns 409 until confirmed; detail exposes impact.
    from django.contrib.auth.models import User

    viewer = User.objects.create_user("viewer_confirm")
    Membership.objects.create(user=viewer, tenant=read.system.tenant, role=WorkspaceRole.VIEWER)
    vclient = Client()
    vclient.force_login(viewer)
    prop_idem = str(uuid4())
    prop_body = {
        "action": "cancel",
        "idempotency_key": prop_idem,
        "reason": "Entered in error",
        "incident_id": inc_id,
        "expected_revision": rev,
    }
    prop_409 = vclient.post(_proposal_url(read), prop_body, content_type="application/json")
    assert prop_409.status_code == 409, prop_409.content
    assert prop_409.json()["code"] == "outage_update_confirmation_required"
    assert prop_409.json()["changed_days"] == 35

    prop_ok = vclient.post(
        _proposal_url(read),
        {**prop_body, "confirm_large_update": True},
        content_type="application/json",
    )
    assert prop_ok.status_code == 201, prop_ok.content
    req_id = prop_ok.json()["id"]

    detail = read.client.get(f"/api/tenants/{read.system.tenant.pk}/change-requests/{req_id}/")
    assert detail.status_code == 200
    assert detail.json()["forecast_update_impact"] == {
        "changed_days": 35,
        "first_date": first_day.isoformat(),
        "last_date": last_day.isoformat(),
    }


def test_two_periods_of_one_request_are_confirmed_and_answered_together(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    zone = read.system.region.timezone
    for offset in range(-35, 0):
        day_start, _ = local_day_bounds(local_day(offset), zone)
        read.issue(offset, issued_at=day_start - timedelta(hours=15), power_mw=40)

    def period(first: int, end: int) -> dict[str, str]:
        starts, ends = (local_day_bounds(local_day(offset), zone)[0] for offset in (first, end))
        return {"starts_at": starts.isoformat(), "ends_at": ends.isoformat()}

    body = {
        "kind": "panels",
        "title": "Panels away twice",
        "effect": "reduced_capacity",
        "available_dc_mw": 60.0,
        **period(-35, -18),
        "further_periods": [period(-17, 0)],
    }
    refused = read.client.post(_outages_url(read), body, content_type="application/json")
    assert refused.status_code == 409, refused.content
    assert refused.json()["code"] == ErrorCode.OUTAGE_UPDATE_CONFIRMATION_REQUIRED
    assert refused.json()["changed_days"] == 34
    assert not PlantIncident.objects.exists()

    confirmed = read.client.post(
        _outages_url(read), {**body, "confirm_large_update": True}, content_type="application/json"
    )
    assert confirmed.status_code == 201, confirmed.content
    assert PlantIncident.objects.count() == 2
    update = confirmed.json()["forecast_update"]
    assert (update["first_date"], update["last_date"]) == (
        local_day(-35).isoformat(),
        local_day(-1).isoformat(),
    )


def test_full_stop_and_unknown_effect_overlay_spans_drive_409_confirmation_without_replay_receipt(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    zone = read.system.region.timezone
    for offset in range(-33, 0):
        day = local_day(offset)
        day_start, _ = local_day_bounds(day, zone)
        read.issue(offset, issued_at=day_start - timedelta(hours=15), power_mw=40)

    first_day = local_day(-33)
    last_day = local_day(-1)
    start_iso = local_day_bounds(first_day, zone)[0].isoformat()
    base_payload: dict[str, object] = {
        "kind": "grid",
        "title": "Long unknown outage",
        "notes": "",
        "starts_at": start_iso,
        "ends_at": None,
        "effect": "unknown",
        "stations_out": [],
        "available_dc_mw": None,
        "idempotency_key": str(uuid4()),
    }
    resp_409 = read.client.post(_outages_url(read), base_payload, content_type="application/json")
    assert resp_409.status_code == 409, resp_409.content
    assert resp_409.json()["changed_days"] == 33
    assert resp_409.json()["first_date"] == first_day.isoformat()
    assert resp_409.json()["last_date"] == last_day.isoformat()

    # Full stop overlapping the same 33 days also triggers 409 confirmation.
    stop_payload = {
        **base_payload,
        "title": "Long full stop",
        "effect": "plant_stopped",
        "idempotency_key": str(uuid4()),
    }
    stop_409 = read.client.post(_outages_url(read), stop_payload, content_type="application/json")
    assert stop_409.status_code == 409, stop_409.content
    assert stop_409.json()["changed_days"] == 33

    # Confirming the unknown-effect outage succeeds (zero changed replay days when outside tail).
    confirmed = read.client.post(
        _outages_url(read),
        {**base_payload, "confirm_large_update": True},
        content_type="application/json",
    )
    assert confirmed.status_code == 201, confirmed.content


def test_confirmation_and_authorization_matrix_across_roles_support_foreign_stale_and_idempotency(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    zone = read.system.region.timezone
    for offset in range(-35, 0):
        day = local_day(offset)
        day_start, _ = local_day_bounds(day, zone)
        read.issue(offset, issued_at=day_start - timedelta(hours=15), power_mw=40)

    long_start = local_day_bounds(local_day(-35), zone)[0].isoformat()
    short_start = local_day_bounds(local_day(-2), zone)[0].isoformat()
    early_resolve_end = local_day_bounds(local_day(-34), zone)[0].isoformat()

    def create_body(starts_at: str, idem: str, *, confirm: bool = False) -> dict[str, object]:
        body: dict[str, object] = {
            "kind": "panels",
            "title": "Matrix panel loss",
            "notes": "",
            "starts_at": starts_at,
            "ends_at": None,
            "effect": "reduced_capacity",
            "stations_out": [],
            "available_dc_mw": 60.0,
            "idempotency_key": idem,
        }
        if confirm:
            body["confirm_large_update"] = True
        return body

    # 1. Admin POST: 409 leaves idempotency_key unconsumed so a shortened range succeeds.
    idem_short = str(uuid4())
    refused_create = read.client.post(
        _outages_url(read), create_body(long_start, idem_short), content_type="application/json"
    )
    assert refused_create.status_code == 409
    assert refused_create.json()["code"] == ErrorCode.OUTAGE_UPDATE_CONFIRMATION_REQUIRED
    assert PlantIncident.objects.filter(plant=read.plant).count() == 0

    shortened_ok = read.client.post(
        _outages_url(read), create_body(short_start, idem_short), content_type="application/json"
    )
    assert shortened_ok.status_code == 201, shortened_ok.content

    # Admin POST: 409 followed by confirm_large_update=True with same key succeeds.
    idem_long = str(uuid4())
    refused_long = read.client.post(
        _outages_url(read), create_body(long_start, idem_long), content_type="application/json"
    )
    assert refused_long.status_code == 409
    assert refused_long.json()["code"] == ErrorCode.OUTAGE_UPDATE_CONFIRMATION_REQUIRED
    created_long = read.client.post(
        _outages_url(read),
        create_body(long_start, idem_long, confirm=True),
        content_type="application/json",
    )
    assert created_long.status_code == 201, created_long.content
    inc_id = created_long.json()["id"]
    rev = created_long.json()["revision"]

    # 2. Admin PUT: 409 without confirm, 200 with confirm, stale revision wins first.
    edit_body: dict[str, object] = {
        "kind": "panels",
        "title": "Matrix panel loss edited",
        "notes": "",
        "starts_at": long_start,
        "ends_at": None,
        "effect": "reduced_capacity",
        "stations_out": [],
        "available_dc_mw": 55.0,
        "expected_revision": rev,
    }
    put_409 = read.client.put(
        _outages_url(read, f"{inc_id}/"), edit_body, content_type="application/json"
    )
    assert put_409.status_code == 409
    assert put_409.json()["code"] == ErrorCode.OUTAGE_UPDATE_CONFIRMATION_REQUIRED

    put_ok = read.client.put(
        _outages_url(read, f"{inc_id}/"),
        {**edit_body, "confirm_large_update": True},
        content_type="application/json",
    )
    assert put_ok.status_code == 200, put_ok.content
    assert put_ok.json()["forecast_update"]["changed_days"] >= 35
    rev2 = put_ok.json()["revision"]
    assert rev2 > rev

    stale_put = read.client.put(
        _outages_url(read, f"{inc_id}/"),
        {**edit_body, "expected_revision": rev},
        content_type="application/json",
    )
    assert stale_put.status_code == 409
    assert stale_put.json()["code"] == ErrorCode.INCIDENT_REVISION_CHANGED
    assert "current" in stale_put.json()

    stale_resolve = read.client.post(
        _outages_url(read, f"{inc_id}/resolve/"),
        {"expected_revision": rev, "ends_at": early_resolve_end},
        content_type="application/json",
    )
    assert stale_resolve.status_code == 409
    assert stale_resolve.json()["code"] == ErrorCode.INCIDENT_REVISION_CHANGED

    stale_cancel = read.client.post(
        _outages_url(read, f"{inc_id}/cancel/"),
        {"expected_revision": rev},
        content_type="application/json",
    )
    assert stale_cancel.status_code == 409
    assert stale_cancel.json()["code"] == ErrorCode.INCIDENT_REVISION_CHANGED

    # 3. Admin resolve and cancel require 409 confirmation above 31 changed days.
    # Ending at -34 frees 34 days (-34..-1) -> 409 until confirmed.
    resolve_409 = read.client.post(
        _outages_url(read, f"{inc_id}/resolve/"),
        {"expected_revision": rev2, "ends_at": early_resolve_end},
        content_type="application/json",
    )
    assert resolve_409.status_code == 409
    assert resolve_409.json()["code"] == ErrorCode.OUTAGE_UPDATE_CONFIRMATION_REQUIRED
    resolve_ok = read.client.post(
        _outages_url(read, f"{inc_id}/resolve/"),
        {"expected_revision": rev2, "ends_at": early_resolve_end, "confirm_large_update": True},
        content_type="application/json",
    )
    assert resolve_ok.status_code == 200, resolve_ok.content

    # Create a second ongoing 35-day outage to exercise cancel >31 changed days.
    cancel_target = read.client.post(
        _outages_url(read),
        create_body(long_start, str(uuid4()), confirm=True),
        content_type="application/json",
    )
    assert cancel_target.status_code == 201, cancel_target.content
    cancel_id = cancel_target.json()["id"]
    cancel_rev = cancel_target.json()["revision"]

    cancel_409 = read.client.post(
        _outages_url(read, f"{cancel_id}/cancel/"),
        {"expected_revision": cancel_rev},
        content_type="application/json",
    )
    assert cancel_409.status_code == 409
    assert cancel_409.json()["code"] == ErrorCode.OUTAGE_UPDATE_CONFIRMATION_REQUIRED
    cancel_ok = read.client.post(
        _outages_url(read, f"{cancel_id}/cancel/"),
        {"expected_revision": cancel_rev, "confirm_large_update": True},
        content_type="application/json",
    )
    assert cancel_ok.status_code == 200, cancel_ok.content
    rev3 = resolve_ok.json()["revision"]

    # 4. Viewer: direct endpoints return 403; proposal 409 leaves idempotency_key unconsumed.
    viewer = User.objects.create_user("matrix_viewer")
    Membership.objects.create(user=viewer, tenant=read.system.tenant, role=WorkspaceRole.VIEWER)
    viewer_client = Client()
    viewer_client.force_login(viewer)
    for method, url, body in (
        ("post", _outages_url(read), create_body(long_start, str(uuid4()))),
        ("put", _outages_url(read, f"{inc_id}/"), {**edit_body, "expected_revision": rev3}),
        (
            "post",
            _outages_url(read, f"{inc_id}/resolve/"),
            {"expected_revision": rev3, "ends_at": early_resolve_end},
        ),
        ("post", _outages_url(read, f"{inc_id}/cancel/"), {"expected_revision": rev3}),
    ):
        resp = getattr(viewer_client, method)(url, body, content_type="application/json")
        assert resp.status_code == 403, (method, url, resp.status_code, resp.content)
        assert resp.json()["code"] != ErrorCode.OUTAGE_UPDATE_CONFIRMATION_REQUIRED

    prop_idem = str(uuid4())
    prop_values: dict[str, object] = {
        "kind": "panels",
        "title": "Viewer long drop",
        "notes": "",
        "starts_at": long_start,
        "ends_at": None,
        "effect": "reduced_capacity",
        "stations_out": [],
        "available_dc_mw": 55.0,
    }
    prop_long: dict[str, object] = {
        "action": "create",
        "idempotency_key": prop_idem,
        "reason": "Observed long drop",
        "values": prop_values,
    }
    prop_409 = viewer_client.post(_proposal_url(read), prop_long, content_type="application/json")
    assert prop_409.status_code == 409
    assert prop_409.json()["code"] == ErrorCode.OUTAGE_UPDATE_CONFIRMATION_REQUIRED
    assert ChangeRequest.objects.filter(plant=read.plant).count() == 0

    # Reusing prop_idem with a shortened range proves the 409 did not consume the key.
    prop_short = {
        **prop_long,
        "values": {**prop_values, "starts_at": short_start},
    }
    prop_short_ok = viewer_client.post(
        _proposal_url(read), prop_short, content_type="application/json"
    )
    assert prop_short_ok.status_code == 201, prop_short_ok.content

    # 5. Platform admin without membership receives 403 (never 409) on direct and proposal routes.
    platform_admin = User.objects.create_user(
        "matrix_platform_admin", is_staff=True, is_superuser=True
    )
    staff_client = Client()
    staff_client.force_login(platform_admin)
    for url, body in (
        (_outages_url(read), create_body(long_start, str(uuid4()))),
        (_proposal_url(read), {**prop_long, "idempotency_key": str(uuid4())}),
    ):
        resp = staff_client.post(url, body, content_type="application/json")
        assert resp.status_code == 403, (url, resp.status_code, resp.content)
        assert resp.json()["code"] != ErrorCode.OUTAGE_UPDATE_CONFIRMATION_REQUIRED

    # 6. Support visit: read-only returns 403 support_read_only without consuming idempotency_key;
    #    edit-enabled visit gets 409 confirmation first and succeeds with confirm_large_update=True.
    op_client, visit = operator_in_visit(read.system.tenant)
    support_idem = str(uuid4())
    ro_resp = op_client.post(
        _outages_url(read),
        create_body(long_start, support_idem),
        content_type="application/json",
        headers=support_headers(op_client, visit),
    )
    assert ro_resp.status_code == 403, ro_resp.content
    assert ro_resp.json()["code"] == ErrorCode.SUPPORT_READ_ONLY

    editing_on(op_client, visit)
    edit_headers = support_headers(op_client, visit)
    sup_409 = op_client.post(
        _outages_url(read),
        create_body(long_start, support_idem),
        content_type="application/json",
        headers=edit_headers,
    )
    assert sup_409.status_code == 409, sup_409.content
    assert sup_409.json()["code"] == ErrorCode.OUTAGE_UPDATE_CONFIRMATION_REQUIRED
    sup_ok = op_client.post(
        _outages_url(read),
        create_body(long_start, support_idem, confirm=True),
        content_type="application/json",
        headers=edit_headers,
    )
    assert sup_ok.status_code == 201, sup_ok.content

    # 7. Foreign workspace admin receives 403/404 (never 409 or impact leak).
    foreign = make_system(approved=True, label="matrix_foreign")
    foreign_client = Client()
    foreign_client.force_login(foreign.member)
    for url, body in (
        (_outages_url(read), create_body(long_start, str(uuid4()))),
        (_proposal_url(read), {**prop_long, "idempotency_key": str(uuid4())}),
    ):
        resp = foreign_client.post(url, body, content_type="application/json")
        assert resp.status_code in (403, 404), (url, resp.status_code, resp.content)
        assert "changed_days" not in resp.json()


def test_several_periods_and_a_candidate_are_confirmed_by_their_whole_effect(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    zone = read.system.region.timezone
    for offset in range(-40, 0):
        start = local_day_bounds(local_day(offset), zone)[0]
        read.issue(offset, issued_at=start - timedelta(hours=15), power_mw=40)

    def start_of(offset: int) -> str:
        return local_day_bounds(local_day(offset), zone)[0].isoformat()

    def send(path: str, body: dict[str, object]) -> tuple[int, dict[str, object]]:
        answer = read.client.post(read.path(path), body, content_type="application/json")
        return answer.status_code, answer.json()

    stop = {"kind": "grid", "title": "Grid", "effect": "plant_stopped"}
    halves: dict[str, object] = {
        **stop,
        "starts_at": start_of(-40),
        "ends_at": start_of(-20),
        "further_periods": [{"starts_at": start_of(-20), "ends_at": start_of(0)}],
    }
    status, refused = send("outages", halves)
    assert (status, refused["code"], refused["changed_days"]) == (
        409,
        ErrorCode.OUTAGE_UPDATE_CONFIRMATION_REQUIRED,
        40,
    )
    assert not PlantIncident.objects.exists()

    first, last = (
        local_day_bounds(local_day(-40), zone)[0],
        local_day_bounds(local_day(-1), zone)[1],
    )
    candidate = OutageCandidate.objects.create(
        plant=read.plant,
        kind="full_stop",
        status="recovered",
        priority="red",
        starts_at=first,
        ends_at=last,
        observed_through=last,
        actual_mwh=0,
        expected_mwh=100,
        severity=1,
        evidence={},
        evidence_start=first,
        evidence_end=last,
        tracked_from=first,
        tracked_through=last,
        tracked_support=[[first.isoformat(), last.isoformat()]],
        algorithm_version="stops-1",
        evaluated_at=last,
    )
    OutageCandidateEvidence.objects.create(
        candidate=candidate, revision=1, support=candidate.tracked_support
    )
    whole = {**stop, "starts_at": start_of(-40), "ends_at": start_of(0), "expected_revision": 1}
    path = f"outage-candidates/{candidate.pk}/confirm"
    status, refused = send(path, whole)
    assert (status, refused["changed_days"]) == (409, 40)
    status, confirmed = send(path, {**whole, "confirm_large_update": True})
    assert (status, confirmed["review_status"]) == (200, "confirmed")
# Run once beside this change.
