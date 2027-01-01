import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from io import StringIO
from threading import Event
from unittest.mock import MagicMock

import httpx
import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, connections
from django.test import override_settings
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.links.accounts import connect, revoke
from pyracast.links.contract import reader
from pyracast.links.models import (
    Device,
    DeviceDay,
    LinkedHour,
    SourceAccount,
    SourceGrant,
    SourceReply,
)
from pyracast.links.runtime import collect, dispatch
from pyracast.links.schedule import pending
from pyracast.links.simulator import Simulator
from pyracast.retention import RETENTION
from pyracast.trash import purge_expired, trash_region
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)
NOON = datetime(2026, 6, 15, 9, 12, tzinfo=UTC)


@pytest.fixture
def account(monkeypatch: pytest.MonkeyPatch) -> SourceAccount:
    grants = []
    for number in (1, 2):
        system, plant = make_plant(monkeypatch, label=str(number))
        grants += ["--grant", f"NE={number}", str(plant.pk), str(system.member.pk)]
    monkeypatch.setattr(timezone, "now", lambda: NOON)
    monkeypatch.setattr("sys.stdin", StringIO("simulation\n"))
    call_command("link_source", "fusionsolar", "eu5.fusionsolar.huawei.com", "reader", *grants)
    return SourceAccount.objects.get()


def test_default_off(account: SourceAccount) -> None:
    collect(account.pk)
    assert not SourceReply.objects.exists()
    assert b"simulation" not in account.secret


@override_settings(PYRACAST_PLANT_LINKS=True)
def test_split_by_grant_before_storage(account: SourceAccount) -> None:
    sim = Simulator()
    collect(account.pk, transport=httpx.MockTransport(sim))
    assert SourceGrant.objects.count() == 2
    assert set(Device.objects.values_list("grant__external_id", flat=True)) == {"NE=1", "NE=2"}
    for reply in SourceReply.objects.select_related("grant"):
        assert "NE=3" not in str(reply.rows())
        assert all(
            row.get("stationCode", reply.grant.external_id) == reply.grant.external_id
            for row in reply.rows()
        )
    assert DeviceDay.objects.filter(quantity="power_kw", step=15).count() == 4
    assert LinkedHour.objects.filter(basis="export", mwh="0.4781").exists()
    assert not LinkedHour.objects.filter(basis="inverter", mwh__isnull=False).exists()
    assert not Device.objects.filter(fresh=True).exists()


@override_settings(PYRACAST_PLANT_LINKS=True)
def test_lease_and_revoke_during_read(account: SourceAccount) -> None:
    started, finish = Event(), Event()
    sim = Simulator()

    def slow(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/getDevList"):
            assert "NE=3" not in json.loads(request.content)["stationCodes"]
            started.set()
            assert finish.wait(10)
        return sim(request)

    def run() -> None:
        try:
            collect(account.pk, transport=httpx.MockTransport(slow))
        finally:
            connections.close_all()

    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(run)
        try:
            assert started.wait(10)
            collect(account.pk, transport=httpx.MockTransport(lambda _: pytest.fail("duplicate")))
            for grant in SourceGrant.objects.all():
                revoke(grant.pk)
        finally:
            finish.set()
        waiting.result(10)
    assert not Device.objects.exists()
    assert not SourceReply.objects.filter(endpoint="inventory").exists()


def tick(
    monkeypatch: pytest.MonkeyPatch, account: SourceAccount, sim: Simulator, now: datetime
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: now)
    with override_settings(PYRACAST_PLANT_LINKS=True):
        collect(account.pk, transport=httpx.MockTransport(sim))
    account.refresh_from_db()


def test_poll_time_movement_and_late_hour(
    monkeypatch: pytest.MonkeyPatch, account: SourceAccount
) -> None:
    sim = Simulator(stuck=True)
    tick(monkeypatch, account, sim, NOON)
    inverter = Device.objects.get(external_id="-11")
    assert inverter.polled_at == NOON
    assert inverter.sample_at is None
    assert DeviceDay.objects.get(device=inverter, quantity="time_stated").values[36] == 0
    meter = DeviceDay.objects.get(device__external_id="-13", quantity="power_raw")
    assert meter.values[36] == -1897
    assert meter.unit == "undecided"
    latest = LinkedHour.objects.filter(
        grant=inverter.grant, basis="export", start=NOON.replace(minute=0) - timedelta(hours=1)
    ).order_by("revision")
    assert latest.get().mwh is None
    tick(monkeypatch, account, sim, NOON + timedelta(minutes=15))
    assert not Device.objects.filter(fresh=True).exists()
    sim.stuck = False
    tick(monkeypatch, account, sim, NOON + timedelta(hours=1))
    assert Device.objects.filter(fresh=True).count() == 4
    assert list(latest.values_list("mwh", flat=True)) == [None, Decimal("0.4781")]
    sim.late = 180
    tick(monkeypatch, account, sim, NOON + timedelta(hours=2))
    assert latest.get(revision=3).withdrawn_at == NOON + timedelta(hours=2)
    with pytest.raises(IntegrityError, match="immutable"):
        latest.update(reported=0)


def test_nightly_history_and_gap_replay(
    monkeypatch: pytest.MonkeyPatch, account: SourceAccount
) -> None:
    sim = Simulator(legacy=True)
    start = NOON.replace(hour=22, minute=30)
    tick(monkeypatch, account, sim, start - timedelta(hours=1))
    for i in range(9):
        tick(monkeypatch, account, sim, start + timedelta(minutes=i))
    assert not Device.objects.filter(polled_at__isnull=False).exists()
    grant = SourceGrant.objects.get(external_id="NE=1")
    assert len(grant.progress["gaps"]) == 7
    assert grant.progress["past"].startswith("2026-06-09")
    row = DeviceDay.objects.get(
        device__external_id="-11", quantity="power_kw", step=5, day=NOON.date()
    )
    assert len(row.values) == 288
    assert row.values[0] is None
    assert row.values[108] == 50
    hour = LinkedHour.objects.filter(grant=grant, basis="inverter", start=NOON.replace(minute=0))
    assert hour.get(revision=1).mwh is None
    assert hour.get(revision=2).mwh == Decimal("0.4894")
    assert hour.get(revision=2).reported == 2
    tick(monkeypatch, account, sim, start + timedelta(days=1))
    row.refresh_from_db()
    assert row.revision == 1
    assert not SourceReply.objects.filter(endpoint="live").exists()


@pytest.mark.parametrize(
    ("op", "code", "reason"),
    [
        ("login", 407, "throttle"),
        ("login", 20400, "login_refused"),
        ("getDevList", 20056, "owner_disabled"),
        ("getDevList", 305, "session_lost"),
    ],
)
def test_terminal_refusals(
    monkeypatch: pytest.MonkeyPatch, account: SourceAccount, op: str, code: int, reason: str
) -> None:
    sim = Simulator(refuse={op: code})
    tick(monkeypatch, account, sim, NOON)
    assert account.status == "blocked"
    assert account.refusal == reason
    if code == 305:
        assert sum(sim.calls.values()) == 2
    assert not account.session
    sim.refuse.clear()
    tick(monkeypatch, account, sim, NOON + timedelta(days=1))
    assert not SourceReply.objects.exists()


def test_displaced_session_renews_once(
    monkeypatch: pytest.MonkeyPatch, account: SourceAccount
) -> None:
    sim = Simulator()
    tick(monkeypatch, account, sim, NOON)
    first = bytes(account.session)
    sim.sessions.clear()
    tick(monkeypatch, account, sim, NOON + timedelta(minutes=15))
    assert account.status == "ready"
    assert account.last_success == NOON + timedelta(minutes=15)
    assert bytes(account.session) != first
    assert not account.renewing
    assert sum(n for (_, op, _), n in sim.calls.items() if op == "login") == 2


def test_throttles_are_endpoint_local(
    monkeypatch: pytest.MonkeyPatch, account: SourceAccount
) -> None:
    sim = Simulator(refuse={"getDevRealKpi": 407, "getKpiStationDay": 20618})
    tick(monkeypatch, account, sim, NOON)
    assert account.pace["live"]["delay"] == 600
    assert account.pace["daily"]["until"] == NOON.replace(hour=21, minute=0).timestamp()
    assert not DeviceDay.objects.exists()
    assert LinkedHour.objects.exists()
    tick(monkeypatch, account, sim, NOON + timedelta(minutes=1))
    assert account.pace["live"]["delay"] == 600
    tick(monkeypatch, account, sim, NOON + timedelta(minutes=15))
    assert account.pace["live"]["delay"] == 1200
    sim.refuse.clear()
    tick(monkeypatch, account, sim, NOON + timedelta(days=2))
    assert account.pace["live"]["delay"] == 600
    assert DeviceDay.objects.exists()


@pytest.mark.parametrize("code", [20006, 20013])
def test_device_refusals(
    monkeypatch: pytest.MonkeyPatch, account: SourceAccount, code: int
) -> None:
    sim = Simulator(refuse={"getDevRealKpi": code})
    tick(monkeypatch, account, sim, NOON)
    assert not DeviceDay.objects.exists()
    assert SourceReply.objects.filter(endpoint="inventory").count() == 2
    sim.refuse.clear()
    tick(monkeypatch, account, sim, NOON + timedelta(minutes=15))
    if code == 20006:
        assert SourceReply.objects.filter(endpoint="inventory").count() == 4
        assert Device.objects.filter(polled_at__isnull=False).count() == 6
    else:
        assert not Device.objects.filter(point="inverter", polled_at__isnull=False).exists()
        assert Device.objects.filter(point="grid", polled_at__isnull=False).count() == 2


@override_settings(PYRACAST_PLANT_LINKS=True)
@pytest.mark.parametrize("op", ["login", "getDevList"])
def test_expired_lease_fences_inflight_answer(
    monkeypatch: pytest.MonkeyPatch, account: SourceAccount, op: str
) -> None:
    sim = Simulator()
    later = NOON + timedelta(minutes=6)

    def delayed(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/" + op):
            monkeypatch.setattr(timezone, "now", lambda: later)
        return sim(request)

    collect(account.pk, transport=httpx.MockTransport(delayed))
    assert not Device.objects.exists()
    tick(monkeypatch, account, sim, later)
    if op == "login":
        assert account.refusal == "login_uncertain"
        assert not account.session
    else:
        assert Device.objects.count() == 8


def test_authorization_and_stdin(account: SourceAccount, monkeypatch: pytest.MonkeyPatch) -> None:
    a, b = SourceGrant.objects.order_by("pk")
    assert a.granted_by
    assert b.granted_by
    assert a.plant.region.tenant_id != b.plant.region.tenant_id
    for maker, host, code, user, secret in [
        ("../bad", account.host, "NE=4", a.granted_by.user_id, "simulation"),
        ("fusionsolar", "intl.fusionsolar.huawei.com", "NE=4", a.granted_by.user_id, "simulation"),
        ("fusionsolar", account.host, "NE=4", a.granted_by.user_id, ""),
        ("fusionsolar", account.host, "NE=4,NE=5", a.granted_by.user_id, "simulation"),
        ("fusionsolar", account.host, "NE=4", b.granted_by.user_id, "simulation"),
    ]:
        monkeypatch.setattr("sys.stdin", StringIO(secret))
        with pytest.raises(CommandError, match="administrator"):
            call_command(
                "link_source", maker, host, "reader", "--grant", code, str(a.plant_id), str(user)
            )
    assert SourceGrant.objects.count() == 2


def test_dispatch_retention_and_purge(
    monkeypatch: pytest.MonkeyPatch, account: SourceAccount
) -> None:
    actor = MagicMock()
    assert dispatch(actor, NOON) == 0
    with override_settings(PYRACAST_PLANT_LINKS=True):
        actor.send.side_effect = OSError("publish")
        with pytest.raises(OSError, match="publish"):
            dispatch(actor, NOON)
        actor.send.side_effect = None
        assert dispatch(actor, NOON) == 1
        actor.send.assert_called_with(account.pk)
        assert dispatch(actor, NOON) == 0
    tick(monkeypatch, account, Simulator(), NOON)
    sweep = next(entry for entry in RETENTION if entry.rows == "source_replies")
    assert not sweep.run(NOON + timedelta(days=35))
    assert sweep.run(NOON + timedelta(days=36)) == 10
    grant = SourceGrant.objects.get(external_id="NE=1")
    assert grant.granted_by
    region = grant.plant.region
    trash_region(Member(grant.granted_by.user), region.tenant_id, region.pk)
    assert purge_expired(NOON + timedelta(days=40))["plants"] == 1
    assert SourceGrant.objects.get().external_id == "NE=2"
    assert Device.objects.count() == 4


@override_settings(PYRACAST_PLANT_LINKS=True)
def test_unrequested_devices_and_bad_times_are_isolated(
    account: SourceAccount, caplog: pytest.LogCaptureFixture
) -> None:
    sim = Simulator()

    def answer(request: httpx.Request) -> httpx.Response:
        reply = sim(request)
        op = request.url.path.split("/")[-1]
        body = reply.json()
        if op == "getDevList":
            body["data"].append(
                {"id": 55, "stationCode": "NE=3", "esnCode": "hidden", "devTypeId": 1}
            )
        if op == "getDevRealKpi" and json.loads(request.content)["devTypeId"] == 1:
            row = body["data"][0]
            row["dataItemMap"]["active_power"] = 121
            body["data"] = [
                row,
                row | {"devId": 55, "sn": "hidden"},
                row | {"sn": "hidden"},
                row | {"stationCode": "NE=3"},
                row | {"collectTime": (NOON.timestamp() + 100) * 1000},
            ]
        return httpx.Response(
            200, json=body, headers={"xsrf-token": reply.headers.get("xsrf-token", "")}
        )

    collect(account.pk, transport=httpx.MockTransport(answer))
    assert not Device.objects.filter(serial="hidden").exists()
    assert not Device.objects.get(external_id="-12").latest
    assert Device.objects.get(external_id="-11").latest["power_kw"] is None
    assert "hidden" not in caplog.text
    assert "simulation" not in caplog.text
    for reply in SourceReply.objects.all():
        assert "hidden" not in str(reply.rows())
        assert "NE=3" not in str(reply.rows())


@override_settings(PYRACAST_PLANT_LINKS=True)
@pytest.mark.parametrize(
    "op", ["getDevList", "getDevRealKpi", "getKpiStationHour", "getDevHistoryKpi"]
)
def test_duplicate_or_misaligned_points_do_not_overwrite(
    account: SourceAccount, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    sim = Simulator()
    if op == "getDevHistoryKpi":
        monkeypatch.setattr(timezone, "now", lambda: NOON.replace(hour=22, minute=30))

    def answer(request: httpx.Request) -> httpx.Response:
        reply = sim(request)
        if not request.url.path.endswith("/" + op):
            return reply
        body = reply.json()
        if op == "getDevHistoryKpi":
            for row in body["data"]:
                row["collectTime"] += 1000
        else:
            body["data"].append(body["data"][0])
        return httpx.Response(200, json=body)

    collect(account.pk, transport=httpx.MockTransport(answer))
    account.refresh_from_db()
    if op == "getDevHistoryKpi":
        assert not DeviceDay.objects.filter(step=5).exists()
    else:
        assert "schema" in [entry["reason"] for entry in account.pace.values()]


@override_settings(PYRACAST_PLANT_LINKS=True)
def test_account_cannot_change_during_claim_and_deadline_stops_next_read(
    account: SourceAccount, monkeypatch: pytest.MonkeyPatch
) -> None:
    sim = Simulator()

    def slow(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/login")
        with pytest.raises(ValueError, match=r"^$"):
            connect(account.maker, account.host, account.username, "simulation", [("NE=1", 1, 1)])
        monkeypatch.setattr(timezone, "now", lambda: NOON + timedelta(minutes=2))
        return sim(request)

    collect(account.pk, transport=httpx.MockTransport(slow))
    assert not Device.objects.exists()
    assert SourceAccount.objects.get().status == "ready"


@override_settings(PYRACAST_PLANT_LINKS=True)
def test_reused_device_address_is_never_assigned_to_a_new_plant(
    account: SourceAccount, monkeypatch: pytest.MonkeyPatch
) -> None:
    sim = Simulator()

    def overlap(request: httpx.Request) -> httpx.Response:
        reply = sim(request)
        if not request.url.path.endswith("/getDevList"):
            return reply
        body = reply.json()
        body["data"][4]["id"] = body["data"][0]["id"]
        return httpx.Response(200, json=body)

    collect(account.pk, transport=httpx.MockTransport(overlap))
    assert not DeviceDay.objects.exists()

    def moved(request: httpx.Request) -> httpx.Response:
        reply = sim(request)
        if not request.url.path.endswith("/getDevList"):
            return reply
        body = reply.json()
        body["data"][0]["esnCode"] = "changed"
        return httpx.Response(200, json=body)

    monkeypatch.setattr(timezone, "now", lambda: NOON + timedelta(days=1))
    collect(account.pk, transport=httpx.MockTransport(moved))
    account.refresh_from_db()
    assert account.pace["inventory"]["reason"] == "inventory_changed"
    assert not Device.objects.filter(serial="changed").exists()


def test_backfill_stops_at_the_history_boundary(account: SourceAccount) -> None:
    grant = SourceGrant.objects.select_related("plant__region").first()
    assert grant
    grant.progress = {"past": "2025-06-15T00:00:00+03:00", "months": "2025-07-01T00:00:00+03:00"}
    with httpx.Client() as client:
        adapter = reader(account.maker, account.host, "", client, lambda: None)
        assert {t.endpoint for t in pending([grant], [], NOON, adapter)} == {
            "inventory",
            "hourly",
            "daily",
        }


def test_past_never_uses_the_last_daylight_call(
    monkeypatch: pytest.MonkeyPatch, account: SourceAccount
) -> None:
    sim = Simulator()
    midnight = NOON.replace(hour=21, minute=0)
    for minute in sorted({0, *range(90, 100), *range(12, 1440, 60), *range(15, 1440, 60)}):
        tick(monkeypatch, account, sim, midnight + timedelta(minutes=minute))
    assert sum(n for (_, op, _), n in sim.calls.items() if op == "getKpiStationHour") == 25
    assert account.pace["hourly"]["reason"] == ""
    assert (
        SourceReply.objects.filter(
            endpoint="hourly", arrived_at=midnight + timedelta(hours=21, minutes=12)
        ).count()
        == 2
    )
    assert (
        LinkedHour.objects.filter(
            start=midnight + timedelta(hours=19), basis="export", mwh="0.4781"
        ).count()
        == 2
    )
