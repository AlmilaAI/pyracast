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
from pyracast.links.runtime import dispatch
from pyracast.links.schedule import pending
from pyracast.links.simulator import Simulator
from pyracast.retention import RETENTION
from pyracast.trash import purge_expired, trash_region
from tests.support.database_roles import collect
from tests.support.database_roles import links_role as links_role
from tests.support.database_roles import offline as offline
from tests.support.plant_operations import make_plant

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("links_role"),
]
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
    collect(account.pk, transport=httpx.MockTransport(lambda _: pytest.fail("disabled")))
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
    tick(monkeypatch, account, sim, NOON + timedelta(minutes=75))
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
        ("login", 20400, "login_refused"),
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
    sim = Simulator(refuse={"getDevRealKpi": 407, "getKpiStationHour": 20618})
    tick(monkeypatch, account, sim, NOON)
    assert account.pace["live"]["delay"] == 600
    assert account.pace["hourly"]["until"] == NOON.replace(hour=21, minute=0).timestamp()
    assert not DeviceDay.objects.exists()
    assert not LinkedHour.objects.exists()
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
    with pytest.raises(CommandError, match="at least one grant"):
        call_command("link_source", "fusionsolar", account.host, "reader")
    with pytest.raises(CommandError, match="alone"):
        call_command("link_source", "fusionsolar", "--retry", str(account.pk))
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
    assert sweep.run(NOON + timedelta(days=36)) == 8
    grant = SourceGrant.objects.get(external_id="NE=1")
    assert grant.granted_by
    region = grant.plant.region
    trash_region(Member(grant.granted_by.user), region.tenant_id, region.pk)
    assert purge_expired(NOON + timedelta(days=40))["plants"] == 1
    assert SourceGrant.objects.get().external_id == "NE=2"
    assert SourceAccount.objects.get().session
    assert LinkedHour.objects.filter(grant__external_id="NE=2").exists()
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
        assert "schema" in [entry.get("reason") for entry in account.pace.values()]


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
    assert DeviceDay.objects.exists()
    assert not DeviceDay.objects.filter(device__external_id="-11").exists()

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
    assert not account.pace["inventory"]["reason"]
    assert Device.objects.get(serial="changed").replaces_id


def test_backfill_stops_at_the_history_boundary(account: SourceAccount) -> None:
    grant = SourceGrant.objects.select_related("plant__region").first()
    assert grant
    grant.progress = {"past": "2025-06-15T00:00:00+03:00", "months": "2025-07-01T00:00:00+03:00"}
    with httpx.Client() as client:
        adapter = reader(account.maker, account.host, "", client, lambda: None)
        assert {t.endpoint for t in pending([grant], [], NOON, adapter)} == {
            "inventory",
            "hourly",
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


def test_station_refusal_leaves_other_owner_running(
    monkeypatch: pytest.MonkeyPatch, account: SourceAccount
) -> None:
    sim = Simulator()
    original = sim._data

    def limited(op: str, body: dict[str, object], now: datetime) -> httpx.Response:
        if op == "getDevList" and "NE=1" in str(body["stationCodes"]):
            return httpx.Response(200, json={"failCode": 20056})
        return original(op, body, now)

    monkeypatch.setattr(sim, "_data", limited)
    for minute in range(4):
        tick(monkeypatch, account, sim, NOON + timedelta(minutes=minute))
    assert account.status == "ready"
    assert SourceGrant.objects.get(external_id="NE=1").refusal == "owner_disabled"
    assert DeviceDay.objects.filter(device__grant__external_id="NE=2").exists()


def test_shared_code_requires_proof(
    monkeypatch: pytest.MonkeyPatch, account: SourceAccount
) -> None:
    sim = Simulator()
    tick(monkeypatch, account, sim, NOON)
    grant = SourceGrant.objects.get(external_id="NE=2")
    assert grant.granted_by
    args = [("NE=2", grant.plant_id, grant.granted_by.user_id)]
    staged = connect(account.maker, account.host, " reader", "typo", args)
    assert staged.pk == account.pk
    assert bytes(staged.secret) == bytes(account.secret)
    tick(monkeypatch, account, sim, NOON + timedelta(minutes=15))
    assert bytes(staged.secret) == bytes(account.secret)
    assert account.status == "ready"
    assert account.last_success == NOON + timedelta(minutes=15)


@pytest.mark.parametrize("code", [407, 503])
def test_login_backoff_and_recovery(
    monkeypatch: pytest.MonkeyPatch, account: SourceAccount, code: int
) -> None:
    sim = Simulator(refuse={"login": code})
    tick(monkeypatch, account, sim, NOON)
    assert account.status == "ready"
    assert account.due_at == NOON + timedelta(minutes=30)
    tick(monkeypatch, account, sim, account.due_at)
    assert account.due_at == NOON + timedelta(minutes=90)
    sim.refuse.clear()
    tick(monkeypatch, account, sim, account.due_at)
    assert account.last_success == NOON + timedelta(minutes=90)


def test_account_faults_include_silence_and_blocks(
    monkeypatch: pytest.MonkeyPatch, account: SourceAccount
) -> None:
    from pyracast.orchestration.delivery_health import link_issues

    assert not list(link_issues(NOON + timedelta(days=2)))
    with override_settings(PYRACAST_PLANT_LINKS=True):
        assert not list(link_issues(NOON))
        assert list(link_issues(NOON + timedelta(days=2)))
        tick(monkeypatch, account, Simulator(refuse={"login": 20400}), NOON)
        assert link_issues(NOON) == (account.pk,)


def test_last_revoke_forgets_the_login(
    monkeypatch: pytest.MonkeyPatch, account: SourceAccount
) -> None:
    tick(monkeypatch, account, Simulator(), NOON)
    for g in SourceGrant.objects.all():
        revoke(g.pk)
    account.refresh_from_db()
    assert not account.session
    assert not account.secret
    assert account.due_at is None


def test_link_key_rotation(monkeypatch: pytest.MonkeyPatch, account: SourceAccount) -> None:
    from django.conf import settings

    tick(monkeypatch, account, Simulator(), NOON)
    new = "next"
    with override_settings(SECRET_KEY=new, SECRET_KEY_FALLBACKS=[settings.SECRET_KEY]):
        with pytest.raises(CommandError) as caught:
            call_command("check_secrets", require_primary=True)
        assert caught.value.returncode == 2
        call_command("reencrypt_secrets", verify=True)
        with override_settings(SECRET_KEY_FALLBACKS=[]):
            call_command("check_secrets", require_primary=True)
            assert SourceReply.objects.get(grant__external_id="NE=1", endpoint="inventory").rows()


def test_push_and_two_stations_and_two_intervals(account: SourceAccount) -> None:
    grant = SourceGrant.objects.get(external_id="NE=1")
    SourceGrant.objects.create(account=account, plant=grant.plant, external_id="NE=3")
    for minutes in (15, 60):
        LinkedHour.objects.create(
            grant=grant,
            basis="export",
            minutes=minutes,
            start=NOON,
            revision=1,
            reported=0,
            expected=1,
            arrived_at=NOON,
            available_at=NOON,
            quality="incomplete",
        )
    SourceAccount.objects.update(due_at=None)
    with override_settings(PYRACAST_PLANT_LINKS=True):
        assert dispatch(MagicMock(), NOON) == 0


def test_empty_inventory_then_swap_move_and_late_serial(
    monkeypatch: pytest.MonkeyPatch, account: SourceAccount
) -> None:
    from pyracast.links import simulator

    sim = Simulator()
    rows = simulator.INVENTORY.copy()
    monkeypatch.setattr(simulator, "INVENTORY", [])
    tick(monkeypatch, account, sim, NOON)
    monkeypatch.setattr(simulator, "INVENTORY", [rows[0] | {"esnCode": ""}, *rows[1:]])
    tick(monkeypatch, account, sim, NOON + timedelta(minutes=5))
    first = Device.objects.get(external_id="-11")
    monkeypatch.setattr(
        simulator, "INVENTORY", [rows[0], rows[1] | {"stationCode": "NE=2"}, *rows[2:]]
    )
    tick(monkeypatch, account, sim, NOON + timedelta(days=1))
    first.refresh_from_db()
    assert first.serial == "S11"
    assert Device.objects.get(external_id="-12", retired_at=None).polled_at == NOON + timedelta(
        days=1
    )
    monkeypatch.setattr(simulator, "INVENTORY", [rows[0] | {"esnCode": "new"}, *rows[1:]])
    tick(monkeypatch, account, sim, NOON + timedelta(days=2))
    assert Device.objects.get(serial="new").replaces == first


def test_no_meter_no_export_and_changed_data_after_a_gap(
    monkeypatch: pytest.MonkeyPatch, account: SourceAccount
) -> None:
    from pyracast.links import simulator

    monkeypatch.setattr(
        simulator, "INVENTORY", [row for row in simulator.INVENTORY if row["devTypeId"] != 17]
    )
    sim = Simulator()
    tick(monkeypatch, account, sim, NOON)
    assert not LinkedHour.objects.filter(basis="export", mwh__isnull=False).exists()
    tick(monkeypatch, account, sim, NOON + timedelta(minutes=25))
    assert Device.objects.filter(fresh=True).count() == 4


@pytest.mark.parametrize(("stations", "limit"), [(1, 25), (50, 25), (101, 26), (500, 29)])
def test_quota_and_fair_hourly_turns(account: SourceAccount, stations: int, limit: int) -> None:
    from pyracast.links.schedule import plan

    grant = SourceGrant.objects.select_related("plant__region").get(external_id="NE=1")
    grants = [
        SourceGrant(
            pk=i + 1,
            plant=grant.plant,
            progress={
                "inventory": "2026-06-15",
                "past": (NOON - timedelta(days=i % 10 + 1)).isoformat(),
            },
        )
        for i in range(stations)
    ]
    with httpx.Client() as client:
        adapter = reader(account.maker, account.host, "", client, lambda: None)
        assert adapter.allowance("hourly", stations, {}) == limit
        assert adapter.lookback_days == 364
        calls = []
        for hour in range(2, 19):
            at = NOON.replace(hour=hour)
            for _ in range(6):
                task = plan(account, grants, [], at, adapter)
                if not task or task.endpoint != "hourly":
                    break
                calls.append(task)
                for g in task.grants:
                    g.progress["hourly"] = task.label
                    g.progress["asked_hourly"] = at.timestamp()
                account.pace["hourly"] = {"used": len(calls), "day": at.date().isoformat()}
        assert len(calls) == min(limit, 17 * ((stations + 99) // 100))
        assert calls[-1].start.date() <= NOON.date()
        assert all(g.progress.get("hourly") for g in grants)


def test_history_waits_for_all_batches_and_preserves_right_hours(
    monkeypatch: pytest.MonkeyPatch, account: SourceAccount
) -> None:
    from pyracast.links import simulator

    rows = simulator.INVENTORY
    extra = [rows[0] | {"id": i, "esnCode": f"E{i}"} for i in range(9)]
    monkeypatch.setattr(simulator, "INVENTORY", rows + extra)
    start = NOON.replace(hour=22, minute=30)
    sim = Simulator()
    for i in range(14):
        tick(monkeypatch, account, sim, start + timedelta(minutes=i))
    hours = LinkedHour.objects.filter(
        grant__external_id="NE=1", basis="inverter", start=NOON.replace(minute=0)
    )
    assert hours.order_by("-revision")[0].mwh == Decimal("0.4894")
    assert hours.order_by("-revision")[0].expected == 11
    monkeypatch.setattr(simulator, "INVENTORY", [*rows, rows[0] | {"id": 100, "esnCode": "late"}])
    tick(monkeypatch, account, sim, start + timedelta(hours=1))
    for i in range(8):
        tick(monkeypatch, account, sim, start + timedelta(days=1, minutes=i))
    assert not hours.filter(withdrawn_at__isnull=False).exists()
    assert hours.order_by("-revision")[0].expected == 11


def test_unsupported_history_does_not_stop_live(
    monkeypatch: pytest.MonkeyPatch, account: SourceAccount
) -> None:
    sim = Simulator(refuse={"getDevHistoryKpi": 20013})
    tick(monkeypatch, account, sim, NOON.replace(hour=22, minute=30))
    tick(monkeypatch, account, sim, NOON + timedelta(days=1))
    assert Device.objects.filter(point="inverter", polled_at__isnull=False).count() == 4


def test_slow_live_rotates_to_the_oldest(
    monkeypatch: pytest.MonkeyPatch, account: SourceAccount
) -> None:
    sim = Simulator(refuse={"getDevRealKpi": 407})
    tick(monkeypatch, account, sim, NOON)
    sim.refuse.clear()
    for minutes in (15, 30):
        tick(monkeypatch, account, sim, NOON + timedelta(minutes=minutes))
    assert Device.objects.filter(point="grid", polled_at__isnull=False).count() == 2


def test_spring_clock_change_counts_local_dates(account: SourceAccount) -> None:
    from zoneinfo import ZoneInfo

    from pyracast.links.schedule import Task
    from pyracast.links.storage import store

    zone = ZoneInfo("Europe/Berlin")
    today = datetime(2026, 3, 30, tzinfo=zone)
    grant = SourceGrant.objects.get(external_id="NE=1")
    with httpx.Client() as client:
        adapter = reader(account.maker, account.host, "", client, lambda: None)
        store(
            Task("gaps", (grant,), today - timedelta(days=1), today.isoformat()), [], today, adapter
        )
        assert grant.progress["gaps"] == {"1": today.isoformat()}


def test_one_past_batch_for_staggered_connections(
    monkeypatch: pytest.MonkeyPatch, account: SourceAccount
) -> None:
    sim = Simulator()
    SourceGrant.objects.filter(external_id="NE=2").update(
        progress={"past": "2026-06-12T00:00:00+03:00"}
    )
    for minutes in range(6):
        tick(monkeypatch, account, sim, NOON + timedelta(minutes=minutes))
    assert sum(n for (_, op, _), n in sim.calls.items() if op == "getKpiStationHour") == 2
    assert not SourceReply.objects.filter(endpoint="daily").exists()


def test_replacement_login_proves_new_grants_and_saves_renewal(
    monkeypatch: pytest.MonkeyPatch, account: SourceAccount
) -> None:
    from pyracast.encryption import secret_cipher
    from pyracast.links.contract import Login
    from pyracast.links.makers.fusionsolar import Adapter

    grant = SourceGrant.objects.get(external_id="NE=1")
    assert grant.granted_by
    args = [("NE=3", grant.plant_id, grant.granted_by.user_id)]
    cipher = secret_cipher(b"link-secret")
    SourceAccount.objects.update(secret=cipher.encrypt(b"obsolete"))
    staged = connect(
        account.maker, "region01eu5.fusionsolar.huawei.com", account.username, "simulation", args
    )
    assert staged.pk == account.pk
    assert SourceGrant.objects.get(external_id="NE=3").refusal == "pending"
    with pytest.raises(ValueError, match=r"^$"):
        connect(account.maker, account.host, account.username, "second", args)
    original = Adapter.login

    def refresh(self: Adapter, username: str, secret: str) -> Login:
        proven = original(self, username, secret)
        return Login(proven.token, proven.ttl, "renewed")

    monkeypatch.setattr(Adapter, "login", refresh)
    tick(monkeypatch, account, Simulator(), NOON)
    assert not account.candidate
    assert cipher.decrypt(bytes(account.secret)) == b"renewed"
    assert Device.objects.filter(grant__external_id="NE=3").exists()


def test_attempt_limit_survives_operator_retries(
    monkeypatch: pytest.MonkeyPatch, account: SourceAccount
) -> None:
    grant = SourceGrant.objects.get(external_id="NE=1")
    assert grant.granted_by
    args = [("NE=1", grant.plant_id, grant.granted_by.user_id)]
    sim = Simulator(refuse={"login": 20400})
    tick(monkeypatch, account, sim, NOON)
    for i in range(4):
        connect(account.maker, account.host, account.username, "wrong", args)
        tick(monkeypatch, account, sim, NOON + timedelta(minutes=i + 1))
        if i < 3:
            assert account.status == "blocked"
    assert account.candidate
    assert len(account.pace["login"]["recent"]) == 4
    tick(monkeypatch, account, sim, NOON + timedelta(minutes=11))
    assert account.status == "blocked"


def test_last_purge_erases_the_shared_login(
    monkeypatch: pytest.MonkeyPatch, account: SourceAccount
) -> None:
    tick(monkeypatch, account, Simulator(), NOON)
    for grant in SourceGrant.objects.all():
        assert grant.granted_by
        region = grant.plant.region
        trash_region(Member(grant.granted_by.user), region.tenant_id, region.pk)
    assert purge_expired(NOON + timedelta(days=40))["plants"] == 2
    assert not SourceAccount.objects.filter(pk=account.pk).exists()


def test_failed_rotation_and_missing_tables_fail_closed(
    account: SourceAccount, monkeypatch: pytest.MonkeyPatch
) -> None:
    from django.db import connection
    from django.db.migrations.recorder import MigrationRecorder

    from pyracast.links.rotation import link_secrets

    SourceAccount.objects.filter(pk=account.pk).update(candidate=b"damaged")
    for command in ("check_secrets", "reencrypt_secrets"):
        with pytest.raises(CommandError, match="links_sourceaccount") as failure:
            call_command(command)
        assert "damaged" not in str(failure.value)
    monkeypatch.setattr(
        connection.introspection, "table_names", lambda *args: ["django_migrations"]
    )
    assert list(link_secrets()) == [
        ("unreadable", "links_sourceaccount"),
        ("unreadable", "links_sourcereply"),
    ]
    monkeypatch.setattr(MigrationRecorder, "applied_migrations", lambda self: {})
    assert not list(link_secrets())


def test_loopback_grants_require_debug(account: SourceAccount) -> None:
    with override_settings(DEBUG=False), pytest.raises(ValueError, match=r"^$"):
        connect(account.maker, "127.0.0.1:8765", account.username, "simulation", [("NE=1", 1, 1)])


def test_empty_retries_spend_endpoint_allowance(
    monkeypatch: pytest.MonkeyPatch, account: SourceAccount
) -> None:
    from pyracast.links import simulator

    monkeypatch.setattr(
        simulator, "INVENTORY", [d for d in simulator.INVENTORY if d["devTypeId"] == 1]
    )
    sim = Simulator()
    original = sim._data

    def missing(op: str, body: dict[str, object], now: datetime) -> httpx.Response:
        if op == "getDevRealKpi":
            return httpx.Response(200, json={"success": True, "failCode": 0, "data": []})
        return original(op, body, now)

    monkeypatch.setattr(sim, "_data", missing)
    tick(monkeypatch, account, sim, NOON)
    assert account.pace["live"]["used"] == 1
    assert sum(n for (_, op, _), n in sim.calls.items() if op == "getDevRealKpi") == 1


@pytest.mark.parametrize("change", ["grant", "device"])
@override_settings(PYRACAST_PLANT_LINKS=True)
def test_commit_rechecks_each_active_identity(account: SourceAccount, change: str) -> None:
    sim = Simulator()

    def changed(request: httpx.Request) -> httpx.Response:
        answer = sim(request)
        if request.url.path.endswith("getDevRealKpi"):
            if change == "grant":
                revoke(SourceGrant.objects.get(external_id="NE=1").pk)
            else:
                Device.objects.filter(external_id="-11").update(retired_at=NOON)
        return answer

    collect(account.pk, transport=httpx.MockTransport(changed))
    assert not DeviceDay.objects.exists()
    assert not SourceReply.objects.filter(endpoint="live").exists()


def test_blocked_account_and_disabled_grants_stop_calls(
    monkeypatch: pytest.MonkeyPatch, account: SourceAccount
) -> None:
    sim = Simulator(refuse={"getDevList": 20002})
    tick(monkeypatch, account, sim, NOON)
    assert account.status == "blocked"
    SourceGrant.objects.update(refusal="owner_disabled")
    SourceAccount.objects.update(status="ready")
    tick(monkeypatch, account, sim, NOON + timedelta(hours=1))
    assert sum(sim.calls.values()) == 1


def test_complete_days_are_skipped_and_old_device_data_is_fenced(
    monkeypatch: pytest.MonkeyPatch, account: SourceAccount
) -> None:
    from zoneinfo import ZoneInfo

    from pyracast.links.contract import Sample, Total
    from pyracast.links.schedule import Task
    from pyracast.links.storage import store

    tick(monkeypatch, account, Simulator(), NOON)
    grant = SourceGrant.objects.get(external_id="NE=1")
    devices = tuple(Device.objects.filter(grant=grant, point="inverter"))
    begin = NOON.astimezone(ZoneInfo("Europe/Istanbul")).replace(hour=0, minute=0)
    end = begin + timedelta(days=1)
    samples = [
        Sample(
            grant.external_id,
            d.external_id,
            d.serial,
            (begin + timedelta(minutes=i)).astimezone(UTC),
            {"power_kw": 1.0},
            {},
        )
        for d in devices
        for i in range(0, 1440, 5)
    ]
    hours = [
        Total(
            grant.external_id,
            (begin + timedelta(hours=i)).astimezone(UTC),
            Decimal(2),
            Decimal(1),
            {},
        )
        for i in range(24)
    ]
    with httpx.Client() as client:
        adapter = reader(account.maker, account.host, "", client, lambda: None)
        store(
            Task("history", (grant,), begin, end.isoformat(), devices, end), samples, end, adapter
        )
        store(Task("gaps", (grant,), begin, end.isoformat()), hours, end, adapter)
        assert grant.progress["complete"] == [begin.date().isoformat()]
        same_night = list(pending([grant], list(devices), end + timedelta(hours=2), adapter))
        assert all(t.end == begin for t in same_night if t.endpoint == "history")
        following = end + timedelta(days=1, hours=2)
        tasks = list(pending([grant], list(devices), following, adapter))
        assert all(t.start != begin for t in tasks)
        assert all(t.end == begin or t.start >= end for t in tasks if t.endpoint == "history")
        recent = next(t for t in tasks if t.endpoint == "history")
        store(recent, [], following, adapter)
        older = next(
            t
            for t in pending([grant], list(devices), following, adapter)
            if t.endpoint == "history"
        )
        assert older.end == begin
        devices[0].present_from = end
        assert not store(
            Task("history", (grant,), begin, end.isoformat(), devices, end),
            samples[:1],
            end,
            adapter,
        )


def test_missing_serial_during_refresh_keeps_previous_identity(
    monkeypatch: pytest.MonkeyPatch, account: SourceAccount
) -> None:
    from pyracast.links import simulator

    sim = Simulator()
    tick(monkeypatch, account, sim, NOON)
    rows = simulator.INVENTORY
    monkeypatch.setattr(simulator, "INVENTORY", [rows[0] | {"esnCode": ""}, *rows[1:]])
    tick(monkeypatch, account, sim, NOON + timedelta(days=1))
    assert Device.objects.get(external_id="-11").serial == "S11"


@override_settings(PYRACAST_PLANT_LINKS=True)
@pytest.mark.parametrize("replacing", [False, True])
def test_revocation_during_login_leaves_the_other_owner_running(
    account: SourceAccount, monkeypatch: pytest.MonkeyPatch, replacing: bool
) -> None:
    if replacing:
        SourceAccount.objects.filter(pk=account.pk).update(candidate=account.secret)
    sim = Simulator()

    def interrupted(request: httpx.Request) -> httpx.Response:
        result = sim(request)
        if request.url.path.endswith("/login"):
            revoke(SourceGrant.objects.get(external_id="NE=1").pk)
        return result

    collect(account.pk, transport=httpx.MockTransport(interrupted))
    tick(monkeypatch, account, sim, NOON + timedelta(minutes=5))
    assert account.status == "ready"
    assert DeviceDay.objects.filter(device__grant__external_id="NE=2").exists()
    assert not SourceReply.objects.filter(grant__external_id="NE=1").exists()


def test_a_successful_envelope_without_measurements_does_not_end_silence(
    monkeypatch: pytest.MonkeyPatch, account: SourceAccount
) -> None:
    sim = Simulator()
    original = sim._data

    def empty(op: str, body: dict[str, object], now: datetime) -> httpx.Response:
        response = original(op, body, now)
        data = response.json()
        if op != "getDevList":
            for row in data["data"]:
                row["dataItemMap"] = {"active_power": None, "inverter_power": None}
        return httpx.Response(200, json=data)

    monkeypatch.setattr(sim, "_data", empty)
    tick(monkeypatch, account, sim, NOON)
    assert account.last_success is None


def test_cap_recovers_one_call_each_clean_day(
    monkeypatch: pytest.MonkeyPatch, account: SourceAccount
) -> None:
    from pyracast.links.schedule import budget

    sim = Simulator()
    tick(monkeypatch, account, sim, NOON)
    sim.refuse["getKpiStationHour"] = 20618
    tick(monkeypatch, account, sim, NOON + timedelta(minutes=2))
    state = account.pace["hourly"]
    assert state["cap"] == 1
    for day, expected in enumerate([1, 1, 2, 3, 4, 4]):
        now = NOON + timedelta(days=day)
        state = budget(state, now, "hourly", 4)
        assert state["limit"] == expected
        assert budget(state, now, "hourly", 4)["limit"] == expected
        if day:
            state.update(used=expected, reason="")


def test_inverter_needs_two_missing_dates_before_retirement(
    monkeypatch: pytest.MonkeyPatch, account: SourceAccount
) -> None:
    from pyracast.links import simulator

    sim = Simulator()
    tick(monkeypatch, account, sim, NOON)
    inverter = Device.objects.get(external_id="-12")
    fleet = simulator.INVENTORY
    reduced = [row for row in fleet if row["id"] != -12]
    monkeypatch.setattr(simulator, "INVENTORY", reduced)
    first = NOON + timedelta(days=1)
    tick(monkeypatch, account, sim, first)
    inverter.refresh_from_db()
    assert inverter.retired_at is None
    SourceGrant.objects.update(progress={})
    tick(monkeypatch, account, sim, first + timedelta(hours=2))
    inverter.refresh_from_db()
    assert inverter.retired_at is None
    hour = LinkedHour.objects.get(
        grant=inverter.grant, start=first.replace(minute=0), basis="inverter"
    )
    assert hour.expected == 2
    assert hour.mwh is None
    monkeypatch.setattr(simulator, "INVENTORY", fleet)
    tick(monkeypatch, account, sim, first + timedelta(days=1))
    monkeypatch.setattr(simulator, "INVENTORY", reduced)
    tick(monkeypatch, account, sim, first + timedelta(days=2))
    inverter.refresh_from_db()
    assert inverter.retired_at is None
    tick(monkeypatch, account, sim, first + timedelta(days=3))
    inverter.refresh_from_db()
    assert inverter.retired_at == first + timedelta(days=3)


def test_history_permission_keeps_station_repair_and_live(
    monkeypatch: pytest.MonkeyPatch, account: SourceAccount
) -> None:
    sim = Simulator(refuse={"getDevHistoryKpi": 401, "getDevFiveMinutes": 401})
    start = NOON.replace(hour=22, minute=30)
    tick(monkeypatch, account, sim, start)
    assert account.pace["history"]["reason"] == "permission"
    assert SourceGrant.objects.get(external_id="NE=1").progress["gaps"]["1"]
    assert LinkedHour.objects.filter(basis="export", mwh__isnull=False).exists()
    tick(monkeypatch, account, sim, NOON + timedelta(days=1))
    assert DeviceDay.objects.filter(step=15).exists()


@override_settings(PYRACAST_PLANT_LINKS=True)
def test_trashed_sites_do_not_raise_link_faults(account: SourceAccount) -> None:
    from pyracast.orchestration.delivery_health import link_issues

    later = NOON + timedelta(days=2)
    for grant in SourceGrant.objects.all():
        assert link_issues(later) == (account.pk,)
        assert grant.granted_by
        region = grant.plant.region
        trash_region(Member(grant.granted_by.user), region.tenant_id, region.pk)
    assert not link_issues(later)


def test_night_repair_reserves_yesterday_for_101_stations(account: SourceAccount) -> None:
    from pyracast.links.schedule import plan

    grant = SourceGrant.objects.select_related("plant__region").get(external_id="NE=1")
    grants = [
        SourceGrant(pk=i + 1, plant=grant.plant, progress={"inventory": "2026-06-15"})
        for i in range(101)
    ]
    night = NOON.replace(hour=22, minute=30)
    with httpx.Client() as client:
        adapter = reader(account.maker, account.host, "", client, lambda: None)
        seen = set()
        for used in range(2):
            task = plan(account, grants, [], night, adapter)
            assert task
            assert task.endpoint == "gaps"
            assert task.start.date() == NOON.date()
            for g in task.grants:
                g.progress["gaps"] = {"1": task.label}
                seen.add(g.pk)
            account.pace["hourly"]["used"] = used + 1
        assert len(seen) == 101
        assert not plan(account, grants, [], night, adapter)


def test_link_storage_contract(account: SourceAccount, monkeypatch: pytest.MonkeyPatch) -> None:
    from pyracast.links.storage import _arrays

    tick(monkeypatch, account, Simulator(), NOON)
    device = Device.objects.first()
    assert device
    key = (device.pk, NOON.date(), "total_kwh")
    _arrays({key: {1: 1_000_000_003.0}}, 15, {"total_kwh": "kWh"}, NOON)
    assert (
        DeviceDay.objects.get(device=device, quantity="total_kwh", step=15).values[1]
        == 1_000_000_003
    )
    for field, value in (
        ("sign", 0),
        ("scale", 0),
        ("scale", float("inf")),
        ("rated_kw", float("nan")),
    ):
        with pytest.raises(IntegrityError):
            Device.objects.filter(pk=device.pk).update(**{field: value})
    hour = LinkedHour.objects.first()
    assert hour
    hour.pk = None
    hour.revision += 10
    for column, invalid in (
        ("minutes", 5),
        ("basis", "bad"),
        ("quality", "bad"),
        ("stated_kwh", -1),
    ):
        previous = getattr(hour, column)
        setattr(hour, column, invalid)
        with pytest.raises(IntegrityError):
            hour.save(force_insert=True)
        setattr(hour, column, previous)
    hour.quality = "complete"
    hour.mwh = None
    with pytest.raises(IntegrityError):
        hour.save(force_insert=True)
    with pytest.raises(IntegrityError):
        DeviceDay.objects.update(step=3)
    with pytest.raises(IntegrityError):
        DeviceDay.objects.update(values=[1.0])


def test_units_never_mix(account: SourceAccount, monkeypatch: pytest.MonkeyPatch) -> None:
    from pyracast.links.contract import RefusalError
    from pyracast.links.storage import _arrays

    tick(monkeypatch, account, Simulator(), NOON)
    day = DeviceDay.objects.filter(quantity="power_kw").first()
    assert day
    with pytest.raises(RefusalError):
        _arrays(
            {(day.device_id, day.day, day.quantity): {1: 1.0}}, day.step, {"power_kw": "W"}, NOON
        )


def test_grant_tenant_guard(account: SourceAccount) -> None:
    a, b = SourceGrant.objects.order_by("pk")
    with pytest.raises(IntegrityError):
        SourceGrant.objects.filter(pk=a.pk).update(granted_by=b.granted_by)


@pytest.mark.parametrize("column", ["mwh", "stated_kwh"])
@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity"])
def test_hour_rejects_nonfinite_energy(account: SourceAccount, column: str, value: str) -> None:
    from django.db import DataError, connection

    grant = SourceGrant.objects.filter(account=account).first()
    assert grant
    with connection.cursor() as cursor, pytest.raises((DataError, IntegrityError)):
        cursor.execute(
            """INSERT INTO links_linkedhour
            (grant_id,basis,start,minutes,stated_kwh,mwh,reported,expected,quality,revision,arrived_at,available_at)
            VALUES (%s,'export',now(),60,%s,%s,1,1,'complete',1,now(),now())""",
            [
                grant.pk,
                value if column == "stated_kwh" else "1",
                value if column == "mwh" else "0.001",
            ],
        )
