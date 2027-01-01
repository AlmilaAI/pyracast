import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from importlib import import_module
from typing import Any, Protocol

import httpx

type Row = dict[str, Any]
type Values = dict[str, float | None]


class RefusalError(Exception):
    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True)
class Site:
    code: str
    name: str
    capacity_kwp: float | None
    latitude: float | None
    longitude: float | None


@dataclass(frozen=True)
class Instrument:
    code: str
    address: str
    serial: str
    kind: str
    point: str
    model: str
    rated_kw: float | None
    raw: Row = field(repr=False)


@dataclass(frozen=True)
class Sample:
    code: str | None
    address: str
    serial: str
    at: datetime | None
    values: Values
    raw: Row = field(repr=False)


@dataclass(frozen=True)
class Total:
    code: str
    start: datetime
    inverter_kwh: Decimal | None
    export_kwh: Decimal | None
    raw: Row = field(repr=False)


@dataclass(frozen=True)
class Login:
    token: str = field(repr=False)
    ttl: int
    renewed: str | None = field(default=None, repr=False)


class Reader(Protocol):
    account_host: str
    units: dict[str, str]
    current_hours: range
    lookback_days: int
    live_limit: int
    site_limit: int
    history_limit: int
    history_step: int
    history_days: int

    def allowance(self, endpoint: str, stations: int, counts: dict[str, int]) -> int: ...
    def login(self, username: str, secret: str) -> Login: ...
    def plants(self, page: int) -> tuple[list[Site], int]: ...
    def inventory(self, codes: list[str]) -> list[Instrument]: ...
    def live(self, kind: str, addresses: list[str]) -> list[Sample]: ...
    def history(
        self, kind: str, addresses: list[str], start: datetime, end: datetime
    ) -> list[Sample]: ...
    def hourly(self, codes: list[str], start: datetime) -> list[Total]: ...
    def daily(self, codes: list[str], start: datetime) -> list[Total]: ...


def reader(
    maker: str, host: str, token: str, client: httpx.Client, guard: Callable[[], None]
) -> Reader:
    if not re.fullmatch("[a-z][a-z0-9_]*", maker):
        raise ValueError
    module = import_module(f"pyracast.links.makers.{maker}")
    adapter: Reader = module.Adapter(host, token, client, guard)
    return adapter
