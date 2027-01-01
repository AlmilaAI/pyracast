from datetime import UTC, datetime, timedelta
from decimal import Decimal
from http.server import HTTPServer
from threading import Thread
from typing import Any

import httpx
import pytest
from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone

from pyracast.links.contract import RefusalError, reader
from pyracast.links.makers.fusionsolar import STATE, Adapter
from pyracast.links.simulator import Simulator

HOST = "eu5.fusionsolar.huawei.com"
NOON = datetime(2026, 6, 15, 9, 12, tzinfo=UTC)


@pytest.mark.parametrize("legacy", [False, True])
def test_read_pages_live_history_and_totals(legacy: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOON)
    sim = Simulator(legacy=legacy)
    with httpx.Client(transport=httpx.MockTransport(sim)) as client:
        api = reader("fusionsolar", HOST, "", client, lambda: None)
        assert api.login("reader", "simulation").ttl == 1800
        sites, pages = api.plants(1)
        assert pages == 2
        assert sites[0].capacity_kwp == 1200
        assert sites[0].latitude == 40
        assert api.plants(2)[0][0].code == "NE=3"
        codes = [sites[0].code]
        devices = api.inventory(codes)
        assert devices[0].address == "-11"
        assert devices[-1].point == "inventory"
        live = api.live("1", ["-11"])[0]
        assert live.at is None
        assert live.values["power_kw"] == 56
        assert STATE[512] == "running"
        assert STATE[513] == "limited"
        assert STATE[771] == "disconnected"
        assert api.live("17", ["-13"])[0].values["power_raw"] == -1897
        with pytest.raises(RefusalError, match="throttle"):
            api.live("1", ["-11"])
        start = NOON.replace(minute=0)
        assert api.history("1", ["-11"], start, NOON)[0].at == start
        assert (
            api.history("1", ["-11"], start - timedelta(hours=10), start - timedelta(hours=9)) == []
        )
        with pytest.raises(ValueError, match=r"^$"):
            api.history("1", ["-11"], start - 4 * timedelta(days=1), start)
        assert api.hourly(codes, start)[-1].export_kwh is None
        assert api.daily(codes, start.replace(day=1))[0].inverter_kwh == Decimal("489.4")
        with pytest.raises(RefusalError, match="too_old"):
            api.daily(codes, start - timedelta(days=400))
        with pytest.raises(RefusalError, match="inventory_changed"):
            api.history("1", ["-13"], start, NOON)
        with pytest.raises(RefusalError, match="unsupported"):
            api.history("62", ["-14"], start, NOON)


def test_simulator_expiry_caps_and_bad_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOON)
    with httpx.Client(
        transport=httpx.MockTransport(Simulator()), base_url="https://localhost/thirdData/"
    ) as client:
        api = Adapter(HOST, "", client, lambda: None)
        with pytest.raises(RefusalError, match="login_refused"):
            api.login("reader", "wrong")
        old = api.login("reader", "simulation").token
        new = api.login("reader", "simulation").token
        assert new != old
        displaced = client.post("stations", json={}, headers={"xsrf-token": old})
        assert displaced.json()["failCode"] == 305
        client.headers["xsrf-token"] = new
        assert client.post("stations", json={}).status_code == 400
        for _ in range(25):
            assert api.inventory(["NE=99"]) == []
        with pytest.raises(RefusalError, match="daily_cap"):
            api.inventory(["NE=1"])
        assert (
            client.post("getStationRealKpi", json={"stationCodes": "NE=1"}).json()["data"][0][
                "dataItemMap"
            ]["day_power"]
            == "3420.5"
        )
        assert (
            client.post("getAlarmList", json={"stationCodes": "NE=1"}).json()["data"][0]["alarmId"]
            == 2032
        )
        for ids, end, code in [("1," * 11, 1, 30031), ("-11", 300000000, 30032)]:
            assert (
                client.post(
                    "getDevHistoryKpi",
                    json={"devTypeId": 1, "devIds": ids, "startTime": 0, "endTime": end},
                ).json()["failCode"]
                == code
            )
        assert client.post("logout", json={}).json()["success"]
        for _ in range(3):
            api.login("reader", "simulation")
        with pytest.raises(RefusalError, match="throttle"):
            api.login("reader", "simulation")
        night = NOON + timedelta(hours=12)
        monkeypatch.setattr(timezone, "now", lambda: night)
        with pytest.raises(RefusalError, match="expired"):
            api.plants(1)
        api.login("reader", "simulation")
        assert api.live("1", ["-11"])[0].values["power_kw"] is None
        with pytest.raises(RefusalError, match="throttle"):
            api.live("1", ["-99"])


def test_local_command_serves_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    original = HTTPServer.serve_forever

    def serve(server: HTTPServer) -> None:
        thread = Thread(target=original, args=(server, 0.01))
        thread.start()
        try:
            with override_settings(DEBUG=True), httpx.Client(trust_env=False) as client:
                api = reader(
                    "fusionsolar", "127.0.0.1:8765", "", client, lambda: None, allow_loopback=True
                )
                api.login("reader", "simulation")
                assert api.plants(2)[0][0].code == "NE=3"
                with pytest.raises(RefusalError, match="busy"):
                    api.inventory(["NE=1"])
        finally:
            server.shutdown()
            thread.join(5)

    monkeypatch.setattr(HTTPServer, "serve_forever", serve)
    call_command("fusionsolar_simulator", "--legacy", "--refuse", "getDevList", "429")


@pytest.mark.parametrize(
    ("status", "data", "reason"),
    [
        (200, [], "schema"),
        (200, {"success": True}, "schema"),
        (200, {"success": True, "failCode": 0, "data": None}, "login_refused"),
        (200, {"failCode": "20056"}, "owner_disabled"),
        (200, {"failCode": "306"}, "expired"),
        (200, {"failCode": "bad"}, "refused"),
        (200, {"failCode": []}, "refused"),
        (400, None, "parameters"),
        (429, None, "busy"),
        (302, None, "unavailable"),
        (200, None, "unavailable"),
    ],
)
def test_refusals_are_bounded(status: int, data: object, reason: str) -> None:
    with (
        httpx.Client(
            transport=httpx.MockTransport(lambda _: httpx.Response(status, json=data))
        ) as client,
        pytest.raises(RefusalError, match=reason),
    ):
        Adapter(HOST, "", client, lambda: None).login("reader", "simulation")


def test_unknown_fields_and_ambiguous_yield() -> None:
    data: Any = None

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "data": data, "failCode": 0})

    with httpx.Client(transport=httpx.MockTransport(answer)) as client:
        api = Adapter(HOST, "", client, lambda: None)
        with pytest.raises(RefusalError, match="schema"):
            api.plants(1)
        with pytest.raises(RefusalError, match="schema"):
            api.live("1", ["1"])
        data = [{"devId": "1", "dataItemMap": {"radiant_line": "0", "horiz_radiant_line": "nan"}}]
        assert api.live("10", ["1"])[0].values == {"poa": 0.0, "ghi": None}
        assert api.live("39", ["1"])[0].values == {}
        data = [
            {
                "stationCode": "NE=1",
                "collectTime": NOON.timestamp() * 1000,
                "dataItemMap": {"PVYield": "2", "inverterYield": 3},
            }
        ]
        assert api.hourly(["NE=1"], NOON)[0].inverter_kwh is None
        data = [{"stationCode": "NE=1", "collectTime": 123}]
        with pytest.raises(RefusalError, match="schema"):
            api.hourly(["NE=1"], NOON)
        data[0]["dataItemMap"] = {}
        assert api.hourly(["NE=1"], NOON) == []
        data = [{"id": True}]
        with pytest.raises(RefusalError, match="schema"):
            api.inventory(["NE=1"])
        data = []
        assert api.live("1", ["1"]) == []


def test_station_counters_and_alarm_clock_are_distinct(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOON)
    with httpx.Client(transport=httpx.MockTransport(Simulator())) as client:
        api = Adapter(HOST, "", client, lambda: None)
        api.login("reader", "simulation")
        assert api.station_live(["NE=1"])["NE=1"] == {
            "day_kwh": 3420.5,
            "month_kwh": None,
            "total_kwh": None,
            "health": 3,
        }
        assert api.alarms(["NE=1"], NOON - timedelta(hours=1), NOON) == [
            ("NE=1", NOON, "2032", "1")
        ]
        api.logout()
        assert not api.token


def test_history_keeps_only_readings_and_skips_empty_maps() -> None:
    row = {
        "devId": -1,
        "stationCode": "NE=1",
        "collectTime": NOON.timestamp() * 1000,
        "dataItemMap": {"active_power": "32", "pv1": "x" * 3000000},
    }
    data = [row | {"dataItemMap": None}, row]

    def reply(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "failCode": 0, "data": data})

    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        api = Adapter(HOST, "", client, lambda: None)
        readings = api.history("1", ["-1"], NOON, NOON + timedelta(hours=1))
        assert len(readings) == 1
        assert readings[0].raw["dataItemMap"] == {"active_power": "32"}
        assert len(api.live("1", ["-1"])) == 1
        assert len(api.hourly(["NE=1"], NOON)) == 1
        data.extend([row] * 5)
        with pytest.raises(RefusalError, match="unavailable"):
            api.history("1", ["-1"], NOON, NOON + timedelta(hours=1))


def test_rating_comes_from_the_type_and_login_may_renew_a_code() -> None:
    from pyracast.links.makers.fusionsolar import instrument

    base = {"stationCode": "NE=1", "devTypeId": 1, "id": -1, "ratedPower": 84200}
    assert instrument(base | {"invType": "SUN2000-100KTL-M2"}).rated_kw == 100
    assert instrument(base | {"invType": "SUN2000-3.68KTL-L1"}).rated_kw == 3.68
    assert instrument(base).rated_kw is None
    with httpx.Client(transport=httpx.MockTransport(Simulator())) as client:
        assert Adapter(HOST, "", client, lambda: None).login("reader", "simulation").renewed is None


def test_empty_rows_and_unrelated_fields_do_not_survive_intake() -> None:
    base = {
        "stationCode": "NE=1",
        "collectTime": NOON.timestamp() * 1000,
        "devId": -1,
        "id": -1,
        "devTypeId": 1,
        "unused": 42,
    }

    def mixed(_: httpx.Request) -> httpx.Response:
        payload = [
            None,
            {},
            base | {"dataItemMap": {"active_power": "20", "inverter_power": "23", "extra": 14}},
        ]
        return httpx.Response(200, json={"success": True, "failCode": 0, "data": payload})

    with httpx.Client(transport=httpx.MockTransport(mixed)) as client:
        api = Adapter(HOST, "", client, lambda: None)
        assert "unused" not in api.inventory(["NE=1"])[0].raw
        assert "unused" not in api.live("1", ["-1"])[0].raw
        assert api.hourly(["NE=1"], NOON)[0].raw["dataItemMap"] == {"inverter_power": "23"}


def test_bad_times_leave_other_rows_intact() -> None:
    good = {
        "devId": 1,
        "stationCode": "NE=1",
        "collectTime": NOON.timestamp() * 1000,
        "raiseTime": NOON.timestamp() * 1000,
        "alarmId": 4,
        "status": 1,
        "dataItemMap": {"active_power": 8},
    }
    data = [good | {"collectTime": 0, "raiseTime": "bad"}, good]
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json={"success": True, "failCode": 0, "data": data})
        )
    ) as client:
        api = Adapter(HOST, "", client, lambda: None)
        assert len(api.live("1", ["1"])) == 1
        assert len(api.history("1", ["1"], NOON, NOON + timedelta(hours=1))) == 1
        assert len(api.hourly(["NE=1"], NOON)) == 1
        assert len(api.alarms(["NE=1"], NOON, NOON + timedelta(hours=1))) == 1


def test_production_cannot_open_a_simulator_even_from_a_saved_account() -> None:
    with override_settings(DEBUG=False), httpx.Client() as client:
        for host in (
            "127.0.0.1:8765",
            "elseeu5.fusionsolar.huawei.com",
            "eu5.fusionsolar.huawei.com@127.0.0.1:8765",
        ):
            with pytest.raises(ValueError, match=r"^$"):
                reader("fusionsolar", host, "", client, lambda: None)
