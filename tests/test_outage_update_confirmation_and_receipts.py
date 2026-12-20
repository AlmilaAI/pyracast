from datetime import timedelta
from uuid import uuid4

import pytest
from django.test import Client

from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.incidents.models import PlantIncident
from pyracast.irradiance import local_day_bounds
from tests.support.series_reads import SeriesReads, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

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
