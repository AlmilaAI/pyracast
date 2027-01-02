import json
from collections import Counter
from datetime import datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
from django.utils import timezone

from pyracast.links.contract import Row
from pyracast.regions.zones import ISTANBUL_ZONE

ZONE = ZoneInfo(ISTANBUL_ZONE)
SITES = ("NE=1", "NE=2", "NE=3")


def _inventory(sites: tuple[str, ...]) -> list[Row]:
    return [
        {
            "stationCode": code,
            "devTypeId": kind,
            "id": -(10 * i + n),
            "esnCode": f"S{i}{n}",
            "invType": "SUN2000-100KTL-M2" if kind == 1 else None,
        }
        for i, code in enumerate(sites, 1)
        for n, kind in enumerate((1, 1, 17, 62), 1)
    ]


INVENTORY = _inventory(SITES)


def _reply(
    data: object = None, code: int = 0, headers: dict[str, str] | None = None
) -> httpx.Response:
    return httpx.Response(
        200, json={"success": code == 0, "failCode": code, "data": data}, headers=headers
    )


def _reading(device: Row, at: datetime, *, stuck: bool) -> Row:
    sun = 6 <= at.hour < 19
    values: Row = {"active_power": None, "run_state": int(sun), "inverter_state": None}
    if device["devTypeId"] == 17:
        values = {"active_power": -1897, "total_apparent_power": 3.728}
    elif sun:
        values.update(
            active_power="84.2" if stuck else str(50 + at.minute // 2),
            inverter_state=512,
            day_cap=58 if stuck else at.hour * 50 + at.minute,
        )
    return {"devId": device["id"], "sn": device["esnCode"], "dataItemMap": values}


class Simulator:
    def __init__(
        self,
        *,
        legacy: bool = False,
        setup: bool = False,
        sites: int = 3,
        stuck: bool = False,
        late: int = 20,
        refuse: dict[str, int] | None = None,
    ) -> None:
        self.setup = setup
        self.sites = tuple(f"NE={i + 1}" for i in range(sites))
        self.fleet = _inventory(self.sites) if sites != len(SITES) else None
        self.legacy = legacy
        self.stuck = stuck
        self.late = late
        self.refuse = refuse or {}
        self.sessions: dict[str, tuple[str, datetime]] = {}
        self.calls: Counter[tuple[str, str, int]] = Counter()

    @property
    def inventory(self) -> list[Row]:
        return self.fleet if self.fleet is not None else INVENTORY

    def _limit(self, user: str, op: str, now: datetime) -> int:
        seconds, limit = {
            "login": (600, 5),
            "getDevRealKpi": (300, 2),
            "getStationRealKpi": (300, 1),
            "stations": (86400, 34),
            "getDevHistoryKpi": (86400, 26),
        }.get(op, (86400, 25))
        key = (user, op, (int(now.timestamp()) + 10800) // seconds)
        self.calls[key] += 1
        return (20618 if seconds == 86400 else 407) if self.calls[key] > limit else 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        now = timezone.now().astimezone(ZONE)
        op = request.url.path.removeprefix("/thirdData/")
        if op in self.refuse:
            return _reply(code=self.refuse[op])
        try:
            body = json.loads(request.content)
            if op == "login":
                user = body["userName"]
                if body["systemCode"] != "simulation" and not self.setup:
                    return _reply(code=20400)
                if code := self._limit(user, op, now):
                    return _reply(code=code)
                token = uuid4().hex
                self.sessions[user] = (token, now + timedelta(minutes=30))
                return _reply(headers={"xsrf-token": token})
            user = next(
                (
                    u
                    for u, (key, end) in self.sessions.items()
                    if key == request.headers.get("xsrf-token") and now < end
                ),
                "",
            )
            if not user:
                return _reply(code=305)
            if code := self._limit(user, op, now):
                return _reply(code=code)
            if op == "logout":
                del self.sessions[user]
                return _reply()
            return self._data(op, body, now)
        except KeyError, AttributeError, TypeError, ValueError, OverflowError:
            return httpx.Response(400, json={"exceptionType": "ROA_EXFRAME_EXCEPTION"})

    def _data(self, op: str, body: Row, now: datetime) -> httpx.Response:
        if self.legacy and op in {"stations", "getDevHistoryKpi"}:
            return _reply(code=401)
        if op in {"stations", "getStationList"}:
            page = body["pageNo"]
            size = 2 if len(self.sites) == 3 else 100
            start = (page - 1) * size
            prefix = "plant" if op == "stations" else "station"
            sites = [
                {
                    prefix + "Code": s,
                    prefix + "Name": s,
                    "latitude": "40",
                    "longitude": 29,
                    "capacity": 1200 if prefix == "plant" else 1.2,
                }
                for s in self.sites[start : start + size]
            ]
            return _reply(
                {
                    "list": sites,
                    "pageCount": (len(self.sites) + size - 1) // size,
                    "pageNo": page,
                    "total": len(self.sites),
                    "pageSize": size,
                }
            )
        if op == "getDevList":
            return _reply(
                [d for d in self.inventory if d["stationCode"] in body["stationCodes"].split(",")]
            )
        if op in {"getDevRealKpi", "getDevHistoryKpi", "getDevFiveMinutes"}:
            return self._devices(op, body, now)
        codes = body["stationCodes"].split(",")
        if op == "getStationRealKpi":
            return _reply(
                [
                    {
                        "stationCode": s,
                        "dataItemMap": {"day_power": "3420.5", "real_health_state": "3"},
                    }
                    for s in codes
                ]
            )
        if op == "getAlarmList":
            return _reply(
                [
                    {
                        "stationCode": code,
                        "raiseTime": round(now.timestamp() * 1000),
                        "alarmId": 2032,
                        "status": 1,
                    }
                    for code in codes
                ]
            )
        start = datetime.fromtimestamp(body["collectTime"] / 1000, ZONE).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        if start < now - timedelta(days=365):
            return _reply(code=20026)
        daily = op == "getKpiStationDay"
        step = timedelta(hours=24 if daily else 1)
        return _reply(
            [
                {
                    "stationCode": s,
                    "collectTime": round(at.timestamp() * 1000),
                    "dataItemMap": {
                        "inverter_power": "489.4",
                        "ongrid_power": 478.1
                        if at + step + timedelta(minutes=self.late) <= now
                        else None,
                    },
                }
                for i in range(31 if daily else 24)
                if (at := start + i * step).month == start.month and at + step <= now
                for s in codes
            ]
        )

    def _devices(self, op: str, body: Row, now: datetime) -> httpx.Response:
        kind = int(body["devTypeId"])
        if kind == 62:
            return _reply(code=20013)
        ids = body["devIds"].split(",")
        devices = [d for d in self.inventory if str(d["id"]) in ids]
        if any(d["devTypeId"] != kind for d in devices):
            return _reply(code=20006)
        if op == "getDevRealKpi":
            return _reply([_reading(d, now, stuck=self.stuck) for d in devices])
        start, end = body["startTime"], body["endTime"]
        if len(ids) > 10:
            return _reply(code=30031)
        if end - start > 259200000:
            return _reply(code=30032)
        return _reply(
            [
                _reading(d, at, stuck=False) | {"collectTime": ms}
                for ms in range(start, end, 300000)
                if 6 <= (at := datetime.fromtimestamp(ms / 1000, ZONE)).hour < 19
                for d in devices
            ]
        )
