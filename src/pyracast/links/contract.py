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
    open_time: datetime | None = None
    close_time: datetime | None = None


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

    def allowance(self, endpoint: str, stations: int, counts: dict[str, int]) -> int:
        """Calls allowed per five minutes for live readings or per day otherwise."""

    def login(self, username: str, secret: str) -> Login:
        """Session token, lifetime in seconds and any replacement credential."""

    def plants(self, page: int) -> tuple[list[Site], int]:
        """One page of stations with capacity in kWp and the total page count."""

    def inventory(self, codes: list[str]) -> list[Instrument]:
        """Station devices with maker addresses and rated power in kW."""

    def live(self, kind: str, addresses: list[str]) -> list[Sample]:
        """Instantaneous readings in the declared units, with time omitted if unstated."""

    def history(
        self, kind: str, addresses: list[str], start: datetime, end: datetime
    ) -> list[Sample]:
        """Timestamped samples in declared units from start inclusive to end exclusive."""

    def hourly(self, codes: list[str], start: datetime) -> list[Total]:
        """Station energy in kWh by hour start for one local day."""

    def daily(self, codes: list[str], start: datetime) -> list[Total]:
        """Station energy in kWh by day start for one local month."""


def reader(
    maker: str,
    host: str,
    token: str,
    client: httpx.Client,
    guard: Callable[[], None],
    *,
    allow_loopback: bool = False,
) -> Reader:
    if not re.fullmatch("[a-z][a-z0-9_]*", maker):
        raise ValueError
    module = import_module(f"pyracast.links.makers.{maker}")
    adapter: Reader = module.Adapter(host, token, client, guard, allow_loopback=allow_loopback)
    return adapter
