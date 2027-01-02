import json
import math
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, ClassVar

import httpx

from pyracast.links.contract import Instrument, Login, RefusalError, Row, Sample, Site, Total
from pyracast.outbound import UnboundedResponseError, read_bounded

EU_HOSTS = {
    f"{prefix}.fusionsolar.huawei.com"
    for prefix in ("eu5", "region01eu5", *(f"uni00{i}eu5" for i in range(1, 6)))
}
HOSTS = (
    EU_HOSTS
    | {"openapi.monitor.energyorb.com"}
    | {f"{prefix}.fusionsolar.huawei.com" for prefix in ("sg5", "la5", "au7", "jp5", "cn")}
)
REFUSALS: dict[float, str] = {
    305: "expired",
    306: "expired",
    401: "permission",
    403: "busy",
    407: "throttle",
    429: "busy",
    503: "unavailable",
    20001: "unknown_account",
    20002: "blocked",
    20003: "expired_account",
    20006: "inventory_changed",
    20013: "unsupported",
    20026: "too_old",
    20056: "owner_disabled",
    20400: "login_refused",
    20618: "daily_cap",
    30031: "batch_size",
    30032: "window",
    400: "parameters",
}
POINTS = {
    "1": "inverter",
    "38": "inverter",
    "10": "weather",
    "17": "grid",
    "47": "grid",
    "23070": "grid",
    "39": "storage",
    "41": "storage",
}
STATES = {
    "running": {256, 512, 515, 1025, 1026, 1027, 1028, 1029, 2560},
    "limited": {513, 514, 772},
    "shutdown": {768, 769, 770, 773, 774, 775, 776, 777, 778},
    "grid_check": {3},
    "standby": {0, 1, 2, 1280, 1281, 1536, 1792, 2048, 2304},
    "dark": {40960, 40961},
    "disconnected": {771, 45056, 49152},
}
STATE = {code: state for state, codes in STATES.items() for code in codes}


def number(value: object) -> float | None:
    if not isinstance(value, str | int | float) or isinstance(value, bool):
        return None
    try:
        n = float(value)
    except OverflowError, ValueError:
        return None
    return n if math.isfinite(n) and abs(n) < 1e15 else None


def identifier(value: object) -> str:
    if (
        not isinstance(value, str | int)
        or not re.fullmatch(r"[-a-zA-Z0-9_=.:]{1,128}", str(value))
        or isinstance(value, bool)
    ):
        raise RefusalError("schema")
    return str(value)


def rows(data: Any) -> list[Row]:
    if not isinstance(data, list) or not all(
        item is None or isinstance(item, dict) for item in data
    ):
        raise RefusalError("schema")
    return [row for row in data if row]


def keep(row: Row, *names: str) -> Row:
    return {key: row[key] for key in names if key in row}


def stamp(value: Any) -> datetime | None:
    ms = number(value)
    if ms is None or not 1e12 <= ms < 4e12:
        return None
    return datetime.fromtimestamp(ms / 1000, UTC)


def site(row: Row, legacy: bool) -> Site:
    kwp = number(row.get("capacity"))
    prefix = "station" if legacy else "plant"
    return Site(
        identifier(row.get(prefix + "Code")),
        str(row.get(prefix + "Name") or ""),
        kwp * 1000 if legacy and kwp is not None else kwp,
        number(row.get("latitude")),
        number(row.get("longitude")),
    )


def instrument(row: Row) -> Instrument:
    kind = identifier(row.get("devTypeId"))
    address = identifier(row.get("id"))
    model = str(row.get("invType") or "")[:128]
    rating = re.search(r"-(\d+(?:\.\d+)?)K(?:TL|W)?(?:-|$)", model.upper())
    return Instrument(
        identifier(row.get("stationCode")),
        address,
        identifier(row.get("esnCode") or address),
        kind,
        POINTS.get(kind, "inventory"),
        model,
        number(rating[1]) if rating else None,
        keep(row, "stationCode", "id", "esnCode", "devTypeId", "invType"),
    )


def items(row: Row) -> Row:
    data = row.get("dataItemMap")
    if not isinstance(data, dict):
        raise RefusalError("schema")
    return data


def sample(row: Row, kind: str, *, live: bool) -> Sample | None:
    data = items(row)
    keys = {"connected": "run_state"}
    match POINTS.get(kind):
        case "inverter":
            keys.update(
                power_kw="active_power",
                state="inverter_state",
                day_kwh="day_cap",
                total_kwh="total_cap",
            )
        case "grid":
            # Some meters send W under the kW key. Counter direction can also reverse.
            keys.update(
                power_raw="active_power",
                forward_raw="active_cap",
                reverse_raw="reverse_active_cap",
                meter_state="meter_status",
            )
        case "weather":
            keys.update(poa="radiant_line", ghi="horiz_radiant_line", temperature="temperature")
    at = stamp(row.get("collectTime"))
    if at is None and (not live or row.get("collectTime") is not None):
        return None
    times = keep(data, "open_time", "close_time") if live and POINTS.get(kind) == "inverter" else {}
    return Sample(
        row.get("stationCode"),
        identifier(row.get("devId")),
        identifier(row["sn"]) if row.get("sn") else "",
        at,
        {key: number(data[name]) for key, name in keys.items() if name in data},
        keep(row, "stationCode", "devId", "sn", "collectTime")
        | {"dataItemMap": keep(data, *keys.values()) | times},
        stamp(times.get("open_time")),
        stamp(times.get("close_time")),
    )


def energy(data: Row, *names: str) -> Decimal | None:
    quantities = {
        Decimal(str(n))
        for key in names
        if (n := number(data.get(key))) is not None and 0 <= n < 1e11
    }
    return quantities.pop() if len(quantities) == 1 else None


def total(row: Row) -> Total | None:
    data = items(row)
    at = stamp(row.get("collectTime"))
    if at is None:
        return None
    gross = ("inverter_power", "PVYield", "inverterYield")
    return Total(
        identifier(row.get("stationCode")),
        at,
        energy(data, *gross),
        energy(data, "ongrid_power"),
        keep(row, "stationCode", "collectTime")
        | {"dataItemMap": keep(data, *gross, "ongrid_power")},
    )


class Adapter:
    # The small account allows 25 whole days per day. Keep seven for night repairs
    # and one for older history so the hourly reads last through sunset in Türkiye.
    current_hours = range(5, 22)
    lookback_days = 364
    live_limit = site_limit = 100
    history_limit = 10
    history_step = 5
    history_days = 3
    units: ClassVar[dict[str, str]] = {
        "connected": "code",
        "power_kw": "kW",
        "state": "code",
        "day_kwh": "kWh",
        "total_kwh": "kWh",
        "power_raw": "undecided",
        "forward_raw": "kWh undecided",
        "reverse_raw": "kWh undecided",
        "meter_state": "code",
        "poa": "W/m²",
        "ghi": "W/m²",
        "temperature": "°C",
    }

    def allowance(self, endpoint: str, stations: int, counts: dict[str, int]) -> int:
        if endpoint == "stations":
            return 24 + 10 * max(1, math.ceil(stations / self.site_limit))
        if endpoint == "live":
            return sum(math.ceil(n / self.live_limit) for n in counts.values())
        if endpoint == "history":
            return 24 + sum(math.ceil(n / self.history_limit) for n in counts.values())
        return 24 + math.ceil(stations / self.site_limit)

    def __init__(
        self,
        host: str,
        token: str,
        client: httpx.Client,
        guard: Callable[[], None],
        *,
        allow_loopback: bool = False,
    ) -> None:
        if allow_loopback and host == "127.0.0.1:8765":
            self.base = httpx.URL(scheme="http", host="127.0.0.1", port=8765)
        elif host in HOSTS:
            self.base = httpx.URL(scheme="https", host=host)
        else:
            raise ValueError
        self.account_host = "eu5.fusionsolar.huawei.com" if self.base.host in EU_HOSTS else host
        self.token = token
        self.client = client
        self.guard = guard

    def _post(self, op: str, body: Row) -> Any:
        self.guard()
        start = time.monotonic()
        headers = {"xsrf-token": self.token} if self.token else {}
        try:
            with self.client.stream(
                "POST",
                f"{self.base}/thirdData/{op}",
                json=body,
                headers=headers,
                follow_redirects=False,
            ) as response:
                if response.status_code != 200:
                    raise RefusalError(REFUSALS.get(response.status_code, "unavailable"))
                reply = json.loads(read_bounded(response, start, limit=16 * 1024 * 1024))
        except ValueError, RecursionError, UnboundedResponseError, httpx.HTTPError:
            raise RefusalError("unavailable") from None
        if not isinstance(reply, dict) or ("data" not in reply and reply.get("success") is True):
            raise RefusalError("schema")
        code = number(reply.get("failCode"))
        if reply.get("success") is not True or code != 0:
            raise RefusalError(REFUSALS.get(code or 0, "refused"))
        if op == "login":
            self.token = response.headers.get("xsrf-token", "")
            if not self.token:
                raise RefusalError("login_refused")
        return reply["data"]

    def login(self, username: str, secret: str) -> Login:
        self._post("login", {"userName": username, "systemCode": secret})
        return Login(self.token, 30 * 60)

    def _compatible(
        self, current: str, legacy: str, body: Row, **extra: object
    ) -> tuple[Any, bool]:
        try:
            return self._post(current, body), False
        except RefusalError as exc:
            if exc.reason != "permission":
                raise
            return self._post(legacy, body | extra), True

    def plants(self, page: int) -> tuple[list[Site], int]:
        data, legacy = self._compatible(
            "stations", "getStationList", {"pageNo": page}, pageSize=100
        )
        if not isinstance(data, dict) or number(data.get("pageNo")) != page:
            raise RefusalError("schema")
        return [site(row, legacy) for row in rows(data.get("list"))], int(
            number(data.get("pageCount")) or 0
        )

    def inventory(self, codes: list[str]) -> list[Instrument]:
        return [
            instrument(row)
            for row in rows(self._post("getDevList", {"stationCodes": ",".join(codes)}))
        ]

    def live(self, kind: str, addresses: list[str]) -> list[Sample]:
        body = {"devIds": ",".join(addresses), "devTypeId": int(kind)}
        data = rows(self._post("getDevRealKpi", body))
        if not data:
            data = rows(self._post("getDevRealKpi", body | {"devTypeId": kind}))
        return [
            point
            for row in data
            if row.get("dataItemMap", {}) is not None and (point := sample(row, kind, live=True))
        ]

    def history(
        self, kind: str, addresses: list[str], start: datetime, end: datetime
    ) -> list[Sample]:
        if len(addresses) > 10 or not timedelta(0) < end.astimezone(UTC) - start.astimezone(
            UTC
        ) <= timedelta(days=3):
            raise ValueError
        data, _ = self._compatible(
            "getDevHistoryKpi",
            "getDevFiveMinutes",
            {
                "devIds": ",".join(addresses),
                "devTypeId": int(kind),
                "startTime": round(start.timestamp() * 1000),
                "endTime": round(end.timestamp() * 1000),
            },
        )
        return [
            point
            for row in rows(data)
            if row.get("dataItemMap", {}) is not None and (point := sample(row, kind, live=False))
        ]

    def _totals(self, op: str, codes: list[str], start: datetime) -> list[Total]:
        data = self._post(
            op, {"stationCodes": ",".join(codes), "collectTime": round(start.timestamp() * 1000)}
        )
        return [
            value
            for row in rows(data)
            if row.get("dataItemMap", {}) is not None and (value := total(row))
        ]

    def hourly(self, codes: list[str], start: datetime) -> list[Total]:
        return self._totals("getKpiStationHour", codes, start)

    def daily(self, codes: list[str], start: datetime) -> list[Total]:
        return self._totals("getKpiStationDay", codes, start)

    def station_live(self, codes: list[str]) -> dict[str, dict[str, float | None]]:
        data = rows(self._post("getStationRealKpi", {"stationCodes": ",".join(codes)}))
        keys = {
            "day_kwh": "day_power",
            "month_kwh": "month_power",
            "total_kwh": "total_power",
            "health": "real_health_state",
        }
        return {
            identifier(row.get("stationCode")): {
                key: number(items(row).get(name)) for key, name in keys.items()
            }
            for row in data
        }

    def alarms(
        self, codes: list[str], start: datetime, end: datetime
    ) -> list[tuple[str, datetime, str, str]]:
        data = rows(
            self._post(
                "getAlarmList",
                {
                    "stationCodes": ",".join(codes),
                    "language": "en_US",
                    "beginTime": round(start.timestamp() * 1000),
                    "endTime": round(end.timestamp() * 1000),
                },
            )
        )
        return [
            (
                identifier(row.get("stationCode")),
                at,
                identifier(row.get("alarmId")),
                identifier(row.get("status")),
            )
            for row in data
            if (at := stamp(row.get("raiseTime")))
        ]

    def logout(self) -> None:
        self._post("logout", {"xsrfToken": self.token})
        self.token = ""
