import hashlib
import json
import logging
import re
import time
from abc import abstractmethod
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from hashlib import sha256
from http import HTTPStatus
from math import isfinite
from threading import Lock
from typing import Literal, NoReturn, Protocol
from zoneinfo import ZoneInfo

import httpx

from pyracast import provider_retry
from pyracast.outbound import TIMEOUT, UnboundedResponseError, read_bounded

logger = logging.getLogger(__name__)
MAX_MARKET_ID = 2**63 - 1
AUTH_URL = "https://giris.epias.com.tr/cas/v1/tickets"
# A plant list holds up to 100,000 plants.
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
SERVICE_URL = "https://seffaflik.epias.com.tr/electricity-service/v1"
BASE_URL = f"{SERVICE_URL}/generation/data"
PMS_URL = f"{SERVICE_URL}/markets/data"
DAY_AHEAD_URL = f"{SERVICE_URL}/markets/dam/data"
BALANCING_URL = f"{SERVICE_URL}/markets/bpm/data"
SCHEDULE_ORG_BATCH = 500
FINAL_PLAN_BATCH = 200
MAX_SCHEDULE_ORGANIZATIONS = 10_000
TIMEZONE = ZoneInfo("Europe/Istanbul")
FIRST_KGUP_ENDPOINT = "dpp-first-version"
ALLOWANCE_LOG_SECONDS = 10 * 60
# The last calls of a window belong to live work: ten, or a sixth of a small limit.
LIVE_CALLS = 10
LIVE_SHARE = 6
# A month has at most 744 hours.
WHOLE_PERIOD_ROWS = 1000
SIZE_REFUSALS = (
    HTTPStatus.BAD_REQUEST,
    HTTPStatus.CONTENT_TOO_LARGE,
    HTTPStatus.UNPROCESSABLE_CONTENT,
    HTTPStatus.INTERNAL_SERVER_ERROR,
)
SourceKind = Literal["realtime_generation", "settlement_injection"]
Direction = Literal["short", "surplus", "balanced"]
Transport = Literal["timeout", "network", "too_large", "slow_body"]
CREDENTIALS_MISSING = "epias_credentials_missing"
CREDENTIALS_REJECTED = "epias_credentials_rejected"
# A wrong password must not lock the account: at most 15 sign-ins a day.
SIGN_IN_PAUSE_SECONDS = 15 * 60
LONGEST_SIGN_IN_PAUSE_SECONDS = 2 * 60 * 60


class EpiasCall(StrEnum):
    REALTIME_DIRECTORY = "realtime_directory"
    SETTLEMENT_DIRECTORY = "settlement_directory"
    REALTIME_GENERATION = "realtime_generation"
    SETTLEMENT_INJECTION = "settlement_injection"
    SIGN_IN = "sign_in"
    PLANT_LIST = "plant_list"
    UNITS_BY_PLANT = "units_by_plant"
    UNITS_BY_ORG = "units_by_org"
    ORGANIZATION_LIST = "organization_list"
    UNIT_CHECK = "unit_check"
    PLAN = "plan"
    DAY_AHEAD_PRICE = "day_ahead_price"
    SYSTEM_MARGINAL = "system_marginal"
    SYSTEM_DIRECTION = "system_direction"


class EpiasError(Exception):
    def __init__(
        self,
        code: str,
        *,
        retry_after_seconds: int | None = None,
        retryable: bool = True,
        http_status: int | None = None,
        call: EpiasCall | None = None,
        transport: Transport | None = None,
        received: bool = False,
    ) -> None:
        super().__init__(code)
        self.retry_after_seconds = retry_after_seconds
        self.retryable = retryable
        self.http_status = http_status
        self.call = call
        self.transport = transport
        self.received = received
        self.pages: tuple[EpiasPageEvidence, ...] = ()


RESPONSE_CHANGED_CODES = frozenset(
    {
        "epias_response_changed",
        "epias_energy_implausible",
        "invalid_epias_schema",
        "invalid_epias_interval",
        "invalid_epias_energy",
        "invalid_epias_price",
        "invalid_epias_direction",
        "invalid_epias_pagination",
        "epias_page_revision_mismatch",
        "duplicate_epias_timestamps",
        "invalid_epias_plant",
        "invalid_epias_schedule_identity",
        "ambiguous_epias_schedule_identity",
    }
)


def barred_status(status: int) -> bool:
    """The service itself answers data with 200 and a wrong request with 400: another success, a
    redirect or a 403 comes from what stands before it."""
    return status == 403 or status < 400


def response_changed(error: Exception) -> bool:
    return (
        isinstance(error, EpiasError) and error.received and error.args[0] in RESPONSE_CHANGED_CODES
    )


@contextmanager
def _answer(call: EpiasCall) -> Iterator[None]:
    try:
        yield
    except EpiasError as error:
        raise EpiasError(
            error.args[0],
            retry_after_seconds=error.retry_after_seconds,
            retryable=error.retryable,
            http_status=error.http_status,
            call=call,
            transport=error.transport,
            received=True,
        ) from None


class AnswerObserver(Protocol):
    @abstractmethod
    def signed_in(self) -> None:
        """Report a fresh ticket only after it passes validation."""

    @abstractmethod
    def answered(self, call: EpiasCall, payload: object) -> None:
        """Observe decoded data after the secret check and before schema validation."""


PLAN_OTHER_SOURCES = (
    "akarsu",
    "barajli",
    "biokutle",
    "diger",
    "dogalgaz",
    "fuelOil",
    "ithalKomur",
    "jeotermal",
    "linyit",
    "nafta",
    "ruzgar",
    "tasKomur",
)
_UNIT_KEYS = ("id", "eic", "name")
_DIRECTORY_KEYS = ("id", "eic", "name", "shortName")
_PLANT_ID_KEYS = ("powerplantId", "powerPlantId")
READ_KEYS: Mapping[EpiasCall, tuple[str, ...]] = {
    EpiasCall.REALTIME_DIRECTORY: _DIRECTORY_KEYS,
    EpiasCall.SETTLEMENT_DIRECTORY: _DIRECTORY_KEYS,
    EpiasCall.REALTIME_GENERATION: ("date", "hour", "total", "sun", *_PLANT_ID_KEYS),
    EpiasCall.SETTLEMENT_INJECTION: ("date", "hour", "total", "sun", *_PLANT_ID_KEYS),
    EpiasCall.PLANT_LIST: ("id", "eic"),
    EpiasCall.UNITS_BY_PLANT: _UNIT_KEYS,
    EpiasCall.UNITS_BY_ORG: _UNIT_KEYS,
    EpiasCall.ORGANIZATION_LIST: ("organizationId",),
    EpiasCall.UNIT_CHECK: ("orgId", *_UNIT_KEYS),
    EpiasCall.PLAN: (
        "date",
        "time",
        "toplam",
        "gunes",
        "organizationId",
        "uevcbId",
        *PLAN_OTHER_SOURCES,
    ),
    EpiasCall.DAY_AHEAD_PRICE: ("date", "hour", "price"),
    EpiasCall.SYSTEM_MARGINAL: ("date", "hour", "systemMarginalPrice"),
    EpiasCall.SYSTEM_DIRECTION: ("date", "hour", "systemDirection", "smpDirectionId"),
}
# The value keys each data reader accepts as absent from a row; absent from every row, the
# answer changed shape rather than lacking hours.
TOLERATED_KEYS: Mapping[EpiasCall, tuple[str, ...]] = {
    EpiasCall.REALTIME_GENERATION: ("total",),
    EpiasCall.SETTLEMENT_INJECTION: ("total",),
    EpiasCall.PLAN: ("toplam", "gunes"),
    EpiasCall.DAY_AHEAD_PRICE: ("price",),
    EpiasCall.SYSTEM_MARGINAL: ("systemMarginalPrice",),
    EpiasCall.SYSTEM_DIRECTION: ("systemDirection", "smpDirectionId"),
}


class _TolerantKeyPresence:
    def __init__(self, call: EpiasCall) -> None:
        self._never_seen = set(TOLERATED_KEYS[call])
        self._rows = 0

    def add(self, row: Mapping[str, object]) -> None:
        self._rows += 1
        self._never_seen -= row.keys()

    def require_each_key(self) -> None:
        if self._rows and self._never_seen:
            raise EpiasError("epias_response_changed", retryable=False)


class EpiasCredentialsError(EpiasError):
    def __init__(
        self, code: str, *, call: EpiasCall | None = None, http_status: int | None = None
    ) -> None:
        super().__init__(code, retryable=False, call=call, http_status=http_status)


@dataclass(frozen=True)
class EpiasPlant:
    id: int
    eic: str | None
    name: str
    short_name: str


def matching_plants(plants: tuple[EpiasPlant, ...], eic: str | None) -> tuple[EpiasPlant, ...]:
    return tuple(plant for plant in plants if plant.eic == eic)


def canonical_decimal(value: Decimal) -> str:
    if not value:
        return "0"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


@dataclass(frozen=True)
class EpiasPageEvidence:
    number: int
    size: int
    item_count: int
    reported_total: int | None
    http_status: int
    body_bytes: int
    body_sha256: str


@dataclass(frozen=True)
class EpiasReading:
    timestamp: datetime
    hour: str
    total: Decimal | None
    sun: Decimal | None
    total_present: bool = True
    sun_present: bool = False
    echoed_identifier: int | None = None

    @property
    def period_start(self) -> datetime:
        return self.timestamp

    @property
    def period_end(self) -> datetime:
        return self.timestamp + timedelta(hours=1)


@dataclass(frozen=True)
class EpiasDay:
    plant: EpiasPlant
    day: date
    readings: tuple[EpiasReading, ...]
    collected_at: datetime
    raw_payload: str
    endpoint: str = f"{BASE_URL}/realtime-generation"
    source_kind: SourceKind = "realtime_generation"
    end_day: date | None = None
    pages: tuple[EpiasPageEvidence, ...] = ()
    supplied_revision: str = ""


@dataclass(frozen=True, slots=True)
class EpiasPrice:
    starts_at: datetime
    price: Decimal


@dataclass(frozen=True, slots=True)
class EpiasDirection:
    starts_at: datetime
    direction: Direction


@dataclass(frozen=True)
class EpiasScheduleUnit:
    id: int
    eic: str | None
    name: str | None


@dataclass(frozen=True)
class OfficialKgupHour:
    interval_start: datetime
    planned_mwh: Decimal


def kgup_items(hours: tuple[OfficialKgupHour, ...]) -> list[list[str]]:
    return [[hour.interval_start.isoformat(), format(hour.planned_mwh, ".6f")] for hour in hours]


@dataclass(frozen=True)
class OfficialKgupDay:
    organization_id: int | None
    uevcb_id: int
    target_date: date
    retrieved_at: datetime
    hours: tuple[OfficialKgupHour, ...]
    page_count: int
    page_digests: tuple[str, ...]
    provider_revision_token: str | None = None


@dataclass(frozen=True, slots=True)
class EpiasPmsPlant:
    id: int
    eic: str


def matching_pms_plant(plants: tuple[EpiasPmsPlant, ...], plant_eic: str) -> int:
    matches = [plant.id for plant in plants if plant.eic == plant_eic]
    if not matches:
        raise EpiasError(
            "epias_schedule_discovery_unmatched",
            retryable=False,
            call=EpiasCall.PLANT_LIST,
            received=True,
        )
    if len(matches) != 1:
        raise EpiasError(
            "epias_schedule_discovery_ambiguous",
            retryable=False,
            call=EpiasCall.PLANT_LIST,
            received=True,
        )
    return matches[0]


@dataclass(frozen=True, slots=True)
class PlanPage:
    items: list[object]
    digest: str
    revision: str | None = None


def publication_digest(payload: object) -> str:
    return sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


def kgup_day_bounds(target_date: date) -> tuple[datetime, datetime]:
    return (
        datetime.combine(target_date, datetime.min.time(), TIMEZONE),
        datetime.combine(target_date + timedelta(days=1), datetime.min.time(), TIMEZONE),
    )


@dataclass(frozen=True)
class SendEvent:
    call: EpiasCall
    page_number: int | None = None
    page_size: int | None = None


@dataclass(frozen=True, slots=True)
class CallAllowance:
    """What the source still allows this server for one kind of call until its count restarts."""

    limit: int
    remaining: int
    resets_in_seconds: int

    @property
    def nearly_spent(self) -> bool:
        return self.remaining < max(1, min(LIVE_CALLS, self.limit // LIVE_SHARE))


def stated_allowance(headers: httpx.Headers) -> CallAllowance | None:
    # The source writes the limit with its window in seconds: "60;w=60".
    stated = re.fullmatch(
        r"(\d{1,9});w=(\d{1,9}) (\d{1,9}) (\d{1,9})",
        " ".join(headers.get(f"ratelimit-{name}", "") for name in ("limit", "remaining", "reset")),
        re.ASCII,
    )
    if stated is None:
        return None
    limit, window, remaining, reset = map(int, stated.groups())
    # A longer wait than the window is a date or another unit.
    return CallAllowance(limit, remaining, reset) if reset <= window else None


@dataclass(frozen=True)
class RequestGuard:
    check: Callable[[], None]
    on_send: Callable[[SendEvent], None] | None
    on_refusal: Callable[[EpiasError], None] | None = None
    on_nearly_spent: Callable[[CallAllowance], None] | None = None
    on_allowance: Callable[[CallAllowance | None], None] | None = None


_request_guard: ContextVar[RequestGuard | None] = ContextVar("epias_request_guard", default=None)


@contextmanager
def guard_requests(
    check: Callable[[], None],
    on_send: Callable[[SendEvent], None] | None = None,
    on_refusal: Callable[[EpiasError], None] | None = None,
    on_nearly_spent: Callable[[CallAllowance], None] | None = None,
    on_allowance: Callable[[CallAllowance | None], None] | None = None,
) -> Iterator[None]:
    with _request_guard.set(
        RequestGuard(check, on_send, on_refusal, on_nearly_spent, on_allowance)
    ):
        yield


@contextmanager
def _refusals_reported() -> Iterator[None]:
    try:
        yield
    except EpiasError as error:
        guard = _request_guard.get()
        if guard and guard.on_refusal:
            guard.on_refusal(error)
        raise


def _named_wait(response: httpx.Response) -> int | None:
    named = provider_retry.retry_after_within_a_day(response.headers.get("Retry-After"), "market")
    if named is not None or response.status_code != HTTPStatus.TOO_MANY_REQUESTS:
        return named
    allowance = stated_allowance(response.headers)
    return allowance.resets_in_seconds if allowance else None


def _report_allowance(call: EpiasCall | None, response: httpx.Response) -> None:
    guard = _request_guard.get()
    allowance = stated_allowance(response.headers)
    if guard and guard.on_allowance and call != EpiasCall.SIGN_IN:
        guard.on_allowance(allowance)
    if guard and guard.on_nearly_spent and allowance and allowance.nearly_spent:
        guard.on_nearly_spent(allowance)


def _before(deadline: float | None, *, send: SendEvent | None = None) -> None:
    guard = _request_guard.get()
    if guard:
        guard.check()
    if deadline is not None and time.monotonic() >= deadline:
        raise EpiasError("epias_deadline_exceeded")
    if guard and guard.on_send and send:
        guard.on_send(send)


def _has_secret(value: object, secrets: tuple[str, ...]) -> bool:
    if isinstance(value, str):
        return any(secret in value for secret in secrets)
    if isinstance(value, list):
        return any(_has_secret(item, secrets) for item in value)
    if isinstance(value, dict):
        return any(
            _has_secret(key, secrets) or _has_secret(item, secrets) for key, item in value.items()
        )
    return False


def _object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise EpiasError("invalid_epias_schema")
    return value


def _integer(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise EpiasError("invalid_epias_schema")
    return value


def _check_single_page(page: dict[str, object], count: int) -> None:
    expected = {"total": count, "totalElements": count, "number": 1, "pageNumber": 0}
    if (
        any(_integer(page.get(key, value)) != value for key, value in expected.items())
        or _integer(page.get("totalPages", 1)) not in ((1,) if count else (0, 1))
        or _integer(page.get("size", count)) < count
        or page.get("hasNext")
        or page.get("next")
    ):
        raise EpiasError("invalid_epias_pagination")


def _text(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise EpiasError("invalid_epias_schema")
    return value


def _optional_text(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise EpiasError("invalid_epias_schema")
    return value if value.strip() else None


def _label(row: dict[str, object], key: str) -> str:
    value = row.get(key, False)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise EpiasError("invalid_epias_schema")
    return value


def _energy(value: object) -> Decimal | None:
    energy = _signed_energy(value)
    if energy is not None and energy < 0:
        raise EpiasError("invalid_epias_energy")
    return energy


def _signed_energy(value: object) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float | Decimal):
        raise EpiasError("invalid_epias_energy")
    result = Decimal(str(value))
    # Readers decode stored totals with float(). Underflow would turn production into zero.
    numeric = float(result)
    if not isfinite(numeric) or (result != 0 and numeric == 0):
        raise EpiasError("invalid_epias_energy")
    return result


def _price(value: object) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise EpiasError("invalid_epias_price")
    price = Decimal(str(value))
    if not price.is_finite() or abs(price) >= Decimal("1e6") or price != round(price, 6):
        raise EpiasError("invalid_epias_price")
    return price


def _hour_start(value: object, day: date, end_day: date) -> datetime:
    try:
        start = datetime.fromisoformat(_text(value))
    except ValueError:
        raise EpiasError("invalid_epias_interval") from None
    if start.utcoffset() is None:
        raise EpiasError("invalid_epias_interval")
    start = start.astimezone(TIMEZONE)
    if not day <= start.date() <= end_day or start.minute or start.second or start.microsecond:
        raise EpiasError("invalid_epias_interval")
    return start


def _reading(
    row: dict[str, object],
    day: date,
    plant: EpiasPlant,
    source_kind: SourceKind = "realtime_generation",
    end_day: date | None = None,
) -> EpiasReading:
    start = _hour_start(row.get("date"), day, end_day or day)
    settlement = source_kind == "settlement_injection"
    hour = _integer(row.get("hour")) if settlement else row.get("hour")
    if hour != (start.hour if settlement else start.strftime("%H:%M")):
        raise EpiasError("invalid_epias_interval")
    returned_id = None
    for key in _PLANT_ID_KEYS:
        if row.get(key) is not None:
            returned_id = _integer(row[key])
            if returned_id != plant.id:
                raise EpiasError("invalid_epias_plant")
    return EpiasReading(
        start,
        start.strftime("%H:%M"),
        _signed_energy(row.get("total")),
        _signed_energy(row.get("sun")),
        "total" in row,
        "sun" in row,
        returned_id,
    )


def _schedule_id(value: object) -> int:
    identity = _integer(value)
    if not 1 <= identity < 2**63:
        raise EpiasError("invalid_epias_schedule_identity")
    return identity


def _catalog_rows(payload: dict[str, object]) -> list[object]:
    items = payload.get("items")
    if not isinstance(items, list) or len(items) > 100_000:
        raise EpiasError("invalid_epias_schema")
    if (page := payload.get("page")) is not None:
        metadata = _object(page)
        if "total" not in metadata:
            raise EpiasError("invalid_epias_schema")
        _check_single_page(metadata, len(items))
    return items


def _market_rows(payload: dict[str, object]) -> list[object]:
    """The rows of a list of the whole market, which is never empty."""
    rows = _catalog_rows(payload)
    if not rows:
        raise EpiasError("epias_request_failed")
    return rows


def _catalog_unit(row: dict[str, object]) -> EpiasScheduleUnit:
    return EpiasScheduleUnit(
        _schedule_id(row.get("id")),
        _optional_text(row.get("eic")),
        _optional_text(row.get("name")),
    )


def _day_query(target_date: date) -> dict[str, object]:
    start, end = kgup_day_bounds(target_date)
    return {
        "startDate": start.isoformat(),
        "endDate": (end.astimezone(UTC) - timedelta(hours=1)).astimezone(TIMEZONE).isoformat(),
    }


def _check_plan_owner(row: dict[str, object], organization_id: int, uevcb_id: int) -> None:
    if any(
        _schedule_id(row[key]) != expected
        for key, expected in (("organizationId", organization_id), ("uevcbId", uevcb_id))
        if key in row
    ):
        raise EpiasError("epias_schedule_identity_mismatch")


def _kgup_hour(
    row: dict[str, object], target_date: date, organization_id: int, uevcb_id: int
) -> OfficialKgupHour | None:
    _check_plan_owner(row, organization_id, uevcb_id)
    try:
        stamp = datetime.fromisoformat(_text(row.get("date")))
    except ValueError:
        raise EpiasError("invalid_epias_interval") from None
    clock = row.get("time")
    if (
        stamp.utcoffset() is None
        or not isinstance(clock, str)
        or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):00", clock)
    ):
        raise EpiasError("invalid_epias_interval")
    stamp = stamp.astimezone(TIMEZONE)
    if stamp.date() != target_date or stamp.minute or stamp.second or stamp.microsecond:
        raise EpiasError("invalid_epias_interval")
    if stamp.hour == 0:
        stamp = stamp.replace(hour=int(clock[:2]))
    elif stamp.strftime("%H:%M") != clock:
        raise EpiasError("invalid_epias_interval")
    total = _energy(row.get("toplam"))
    solar = _energy(row.get("gunes"))
    if any(_energy(row.get(key)) not in (None, 0) for key in PLAN_OTHER_SOURCES) or (
        total is not None and solar is not None and total != solar
    ):
        raise EpiasError("epias_schedule_not_solar_only", retryable=False)
    if solar is None or total is None:
        return None
    if solar >= Decimal("1e9") or solar != solar.quantize(Decimal("0.000001")):
        raise EpiasError("invalid_epias_energy")
    return OfficialKgupHour(stamp.astimezone(UTC), solar)


# What one day's rows say about that day alone, not about the answer they came in.
_DAY_VERDICTS = frozenset({"epias_official_schedule_partial", "epias_schedule_not_solar_only"})


def _hours_between(start: datetime, stop: datetime) -> int:
    return (stop.astimezone(UTC) - start.astimezone(UTC)) // timedelta(hours=1)


def _bulk_owner(items: list[object], expected: int | None) -> int | None:
    if expected is not None or not items:
        return expected
    with _answer(EpiasCall.PLAN):
        owners = {_schedule_id(_object(item).get("orgId")) for item in items}
        if len(owners) != 1:
            raise EpiasError("epias_schedule_identity_mismatch")
    return next(iter(owners))


def _kgup_day(
    pages: Iterable[PlanPage],
    organization_id: int,
    uevcb_id: int,
    target_date: date,
    *,
    bulk: bool = False,
) -> OfficialKgupDay:
    expected = _hours_between(*kgup_day_bounds(target_date))
    hours: dict[datetime, OfficialKgupHour] = {}
    presence = _TolerantKeyPresence(EpiasCall.PLAN)
    seen = 0
    digests: list[str] = []
    revision = None
    for page in pages:
        items = page.items
        with _answer(EpiasCall.PLAN):
            if digests and page.revision != revision:
                raise EpiasError("epias_page_revision_mismatch", retryable=False)
            digests.append(page.digest)
            revision = page.revision
            for item in items:
                row = _object(item)
                presence.add(row)
                if bulk and "orgId" in row and _schedule_id(row["orgId"]) != organization_id:
                    raise EpiasError("epias_schedule_identity_mismatch")
                hour = _kgup_hour(row, target_date, organization_id, uevcb_id)
                if hour is not None:
                    if hour.interval_start in hours:
                        raise EpiasError("duplicate_epias_timestamps")
                    hours[hour.interval_start] = hour
        seen += len(items)
    with _answer(EpiasCall.PLAN):
        presence.require_each_key()
        if seen and len(hours) != expected and (hours or not bulk):
            raise EpiasError("epias_official_schedule_partial")
    return OfficialKgupDay(
        organization_id,
        uevcb_id,
        target_date,
        datetime.now(UTC),
        tuple(hours[stamp] for stamp in sorted(hours)),
        len(digests),
        tuple(digests),
        revision,
    )


def _whole_day_items(payload: dict[str, object]) -> list[object]:
    items = payload.get("items")
    if not isinstance(items, list):
        raise EpiasError("invalid_epias_schema")
    page = payload.get("page")
    if page is not None and (
        isinstance(total := _object(page).get("total"), bool) or total not in (None, len(items))
    ):
        raise EpiasError("invalid_epias_pagination")
    return items


def _whole_days[T](
    items: Iterable[object],
    first: date,
    last: date,
    call: EpiasCall,
    read_row: Callable[[dict[str, object], datetime], T | None],
    starts_at: Callable[[T], datetime],
) -> dict[date, tuple[T, ...]]:
    presence = _TolerantKeyPresence(call)
    seen: set[datetime] = set()
    days: dict[date, list[T]] = {}
    for item in items:
        row = _object(item)
        presence.add(row)
        start = _hour_start(row.get("date"), first, last)
        entry = read_row(row, start)
        instant = start.astimezone(UTC)
        if instant in seen:
            raise EpiasError("duplicate_epias_timestamps")
        seen.add(instant)
        if entry is not None:
            days.setdefault(start.date(), []).append(entry)
    presence.require_each_key()
    return {
        day: tuple(sorted(entries, key=starts_at))
        for day, entries in days.items()
        if len(entries) == _hours_between(*kgup_day_bounds(day))
    }


_SYSTEM_DIRECTIONS: Mapping[tuple[str, int], Direction] = {
    ("Enerji Aç\u0131ğ\u0131", 1): "short",
    ("Dengede", 2): "balanced",
    ("Enerji Fazlas\u0131", 3): "surplus",
}


def _direction(name: object, code: object) -> Direction | None:
    if name is None and code is None:
        return None
    if not isinstance(name, str) or type(code) is not int:
        raise EpiasError("invalid_epias_direction")
    direction = _SYSTEM_DIRECTIONS.get((name, code))
    if direction is None:
        raise EpiasError("invalid_epias_direction")
    return direction


def _day_ahead_price_row(row: dict[str, object], start: datetime) -> EpiasPrice | None:
    if row.get("hour") != start.strftime("%H:%M"):
        raise EpiasError("invalid_epias_interval")
    price = _price(row.get("price"))
    return EpiasPrice(start.astimezone(UTC), price) if price is not None else None


def _system_marginal_row(
    row: dict[str, object], start: datetime, first: date, last: date
) -> EpiasPrice | None:
    # Unlike mcp, the balancing price service sends a full date-time in `hour`.
    if _hour_start(row.get("hour"), first, last) != start:
        raise EpiasError("invalid_epias_interval")
    price = _price(row.get("systemMarginalPrice"))
    return EpiasPrice(start.astimezone(UTC), price) if price is not None else None


def _system_direction_row(row: dict[str, object], start: datetime) -> EpiasDirection | None:
    if row.get("hour") != start.strftime("%H:%M"):
        raise EpiasError("invalid_epias_interval")
    if "systemDirection" not in row or "smpDirectionId" not in row:
        return None
    direction = _direction(row["systemDirection"], row["smpDirectionId"])
    return EpiasDirection(start.astimezone(UTC), direction) if direction is not None else None


def _wire_decimal(value: Decimal) -> float | str:
    numeric = float(value)
    return numeric if Decimal(str(numeric)) == value else str(value)


def _meter_page(
    payload: dict[str, object],
    number: int,
    size: int,
    seen: int,
    total: int | None,
    expected_hours: int,
) -> tuple[list[object], int]:
    items = payload.get("items")
    page = _object(payload.get("page"))
    if _integer(page.get("number")) != number or _integer(page.get("size")) != size:
        raise EpiasError("invalid_epias_pagination")
    current_total = (
        0
        if number == 1 and "total" in page and page["total"] is None and items == []
        else _integer(page.get("total"))
    )
    if current_total > expected_hours or (total is not None and current_total != total):
        raise EpiasError("invalid_epias_pagination")
    if not isinstance(items, list) or len(items) != min(size, current_total - seen):
        raise EpiasError("invalid_epias_pagination")
    return items, current_total


def _meter_rows(
    pages: Iterable[list[object]],
    plant: EpiasPlant,
    day: date,
    end_day: date,
    source_kind: SourceKind,
) -> tuple[tuple[EpiasReading, ...], list[dict[str, object]]]:
    call = EpiasCall(source_kind)
    presence = _TolerantKeyPresence(call)
    readings: list[EpiasReading] = []
    safe_rows: list[dict[str, object]] = []
    for items in pages:
        with _answer(call):
            for item in items:
                row = _object(item)
                presence.add(row)
                readings.append(_reading(row, day, plant, source_kind, end_day))
                safe_rows.append({key: row[key] for key in READ_KEYS[call] if key in row})
    ordered = tuple(sorted(readings, key=lambda reading: reading.timestamp))
    with _answer(call):
        presence.require_each_key()
        if len({reading.timestamp for reading in ordered}) != len(ordered):
            raise EpiasError("duplicate_epias_timestamps")
    return ordered, safe_rows


class EpiasClient:
    def __init__(
        self,
        client: httpx.Client,
        *,
        username: str,
        password: str,
        page_size: int = 100,
        observer: AnswerObserver | None = None,
    ) -> None:
        if not username or not password:
            raise EpiasCredentialsError(CREDENTIALS_MISSING)
        if isinstance(page_size, bool) or not 1 <= page_size <= 100:
            raise EpiasError("invalid_epias_page_size")
        self._client = client
        self._username = username
        self._password = password
        self._page_size = page_size
        self._whole_months = True
        self._ticket = ""
        self._ticket_expires = 0.0
        self._ticket_lock = Lock()
        self._allowance_log_after: dict[EpiasCall | None, float] = {}
        self._sign_in_pause = 0
        self._sign_in_after = 0.0
        self._observer = observer

    def _request(
        self,
        method: str,
        url: str,
        *,
        call: EpiasCall | None,
        headers: dict[str, str],
        body: dict[str, object] | None = None,
        form: dict[str, str] | None = None,
        expected_status: int = 200,
    ) -> bytes:
        started = time.monotonic()
        try:
            with self._client.stream(
                method,
                url,
                headers=headers,
                json=body,
                data=form,
                timeout=TIMEOUT,
                follow_redirects=False,
                auth=None,
            ) as response:
                self._log_allowance(call, response, refused=response.status_code != expected_status)
                if response.status_code != expected_status:
                    self._refuse(url, response, call)
                _report_allowance(call, response)
                return read_bounded(response, started, limit=MAX_RESPONSE_BYTES)
        except UnboundedResponseError as error:
            raise EpiasError(
                "epias_response_too_large" if error.too_large else "epias_request_failed",
                retryable=not error.too_large,
                call=call,
                transport="too_large" if error.too_large else "slow_body",
            ) from None
        except httpx.HTTPError as error:
            raise EpiasError(
                "epias_request_failed",
                call=call,
                transport="timeout" if isinstance(error, httpx.TimeoutException) else "network",
            ) from None

    def _log_allowance(
        self, call: EpiasCall | None, response: httpx.Response, *, refused: bool
    ) -> None:
        """The documentation names no limit for data; only an answer's headers can state one."""
        now = time.monotonic()
        if not refused:
            if now < self._allowance_log_after.get(call, now):
                return
            self._allowance_log_after[call] = now + ALLOWANCE_LOG_SECONDS
        stated = " ".join(
            f"{name}={value}"
            for name, value in response.headers.items()
            if "ratelimit" in name or name == "retry-after"
        )
        logger.info(
            "market_allowance call=%s status=%s stated=%s",
            call,
            response.status_code,
            stated[:1000] or "-",
        )

    def _refuse(self, url: str, response: httpx.Response, call: EpiasCall | None) -> NoReturn:
        if response.status_code in (401, 403):
            self._ticket = ""
            if url == AUTH_URL:
                self._sign_in_pause = min(
                    max(2 * self._sign_in_pause, SIGN_IN_PAUSE_SECONDS),
                    LONGEST_SIGN_IN_PAUSE_SECONDS,
                )
                self._sign_in_after = time.monotonic() + self._sign_in_pause
                raise EpiasCredentialsError(
                    CREDENTIALS_REJECTED, call=call, http_status=response.status_code
                )
        raise EpiasError(
            "epias_request_failed",
            retryable=provider_retry.retryable_status(response.status_code)
            or response.status_code == 401
            or barred_status(response.status_code),
            http_status=response.status_code,
            call=call,
            retry_after_seconds=_named_wait(response),
        )

    def _tgt(self, deadline: float | None) -> str:
        with self._ticket_lock:
            if time.monotonic() < self._sign_in_after:
                raise EpiasCredentialsError(CREDENTIALS_REJECTED, call=EpiasCall.SIGN_IN)
            if self._ticket and time.monotonic() < self._ticket_expires:
                return self._ticket
            _before(deadline, send=SendEvent(EpiasCall.SIGN_IN))
            answer = self._request(
                "POST",
                AUTH_URL,
                call=EpiasCall.SIGN_IN,
                headers={"Accept": "text/plain"},
                form={"username": self._username, "password": self._password},
                expected_status=201,
            )
            ticket = answer.decode("utf-8", "replace").strip()
            if not re.fullmatch(r"TGT-[A-Za-z0-9._-]{1,4090}", ticket):
                raise EpiasError("invalid_epias_ticket", call=EpiasCall.SIGN_IN)
            if self._observer is not None:
                self._observer.signed_in()
            self._sign_in_pause = 0
            self._ticket = ticket
            self._ticket_expires = time.monotonic() + 7140
            return ticket

    @_refusals_reported()
    def _data(
        self,
        endpoint: str,
        body: dict[str, object] | None = None,
        deadline: float | None = None,
        *,
        call: EpiasCall,
        base: str = BASE_URL,
        evidence: list[EpiasPageEvidence] | None = None,
    ) -> dict[str, object]:
        """``deadline`` is a ``time.monotonic()`` value after which no request is sent."""
        _before(deadline)
        ticket = self._tgt(deadline)
        page = body.get("page") if body else None
        number = page.get("number") if isinstance(page, dict) else None
        size = page.get("size") if isinstance(page, dict) else None
        _before(deadline, send=SendEvent(call, number, size))
        answer = self._request(
            "GET" if body is None else "POST",
            f"{base}/{endpoint}",
            call=call,
            headers={"TGT": ticket, "Accept": "application/json"},
            body=body,
        )
        if evidence is not None:
            evidence.append(
                EpiasPageEvidence(
                    _integer(number),
                    _integer(size),
                    0,
                    None,
                    200,
                    len(answer),
                    hashlib.sha256(answer).hexdigest(),
                )
            )
        try:
            payload: object = json.loads(
                answer, parse_float=Decimal if evidence is not None else float
            )
        except ValueError, UnicodeDecodeError, InvalidOperation:
            raise EpiasError("invalid_epias_json", call=call) from None
        if _has_secret(payload, (self._username, self._password, ticket)):
            raise EpiasError("unsafe_epias_response", call=call)
        if self._observer is not None:
            self._observer.answered(call, payload)
        if evidence is not None and isinstance(payload, dict):
            items = payload.get("items")
            meta = payload.get("page")
            total = meta.get("total") if isinstance(meta, dict) else None
            evidence[-1] = replace(
                evidence[-1],
                item_count=len(items) if isinstance(items, list) else 0,
                reported_total=total if type(total) is int else None,
            )
        with _answer(call):
            data = _object(payload)
            if data.get("errors") or data.get("error"):
                raise EpiasError("epias_request_failed")
            return data

    def schedule_units(
        self, organization_id: int, target_date: date, *, deadline: float | None = None
    ) -> tuple[EpiasScheduleUnit, ...]:
        start = datetime.combine(target_date, datetime.min.time(), TIMEZONE)
        payload = self._data(
            "uevcb-list",
            {"organizationId": _schedule_id(organization_id), "startDate": start.isoformat()},
            deadline,
            call=EpiasCall.UNITS_BY_ORG,
        )
        units: dict[int, EpiasScheduleUnit] = {}
        with _answer(EpiasCall.UNITS_BY_ORG):
            for item in _catalog_rows(payload):
                unit = _catalog_unit(_object(item))
                if unit.id in units:
                    raise EpiasError("ambiguous_epias_schedule_identity")
                units[unit.id] = unit
        return tuple(units.values())

    def pms_plant_id(
        self, plant_eic: str, target_date: date, *, deadline: float | None = None
    ) -> int:
        return matching_pms_plant(self.pms_plants(target_date, deadline=deadline), plant_eic)

    def pms_plants(
        self, target_date: date, *, deadline: float | None = None
    ) -> tuple[EpiasPmsPlant, ...]:
        payload = self._data(
            "power-plant-list-by-organization-id",
            _day_query(target_date),
            deadline,
            call=EpiasCall.PLANT_LIST,
            base=PMS_URL,
        )
        with _answer(EpiasCall.PLANT_LIST):
            plants = []
            for item in _market_rows(payload):
                row = _object(item)
                if eic := _optional_text(row.get("eic")):
                    plants.append(EpiasPmsPlant(_schedule_id(row.get("id")), eic))
            return tuple(plants)

    def pms_schedule_units(
        self, pms_plant_id: int, target_date: date, *, deadline: float | None = None
    ) -> tuple[EpiasScheduleUnit, ...]:
        start = datetime.combine(target_date, datetime.min.time(), TIMEZONE)
        payload = self._data(
            "uevcb-list-by-power-plant-id",
            {"powerPlantId": _schedule_id(pms_plant_id), "startDate": start.isoformat()},
            deadline,
            call=EpiasCall.UNITS_BY_PLANT,
            base=PMS_URL,
        )
        with _answer(EpiasCall.UNITS_BY_PLANT):
            return tuple(_catalog_unit(_object(item)) for item in _catalog_rows(payload))

    def schedule_organizations(
        self, target_date: date, *, deadline: float | None = None
    ) -> tuple[int, ...]:
        payload = self._data(
            "organization-list", _day_query(target_date), deadline, call=EpiasCall.ORGANIZATION_LIST
        )
        with _answer(EpiasCall.ORGANIZATION_LIST):
            entries = _market_rows(payload)
            if len(entries) > MAX_SCHEDULE_ORGANIZATIONS:
                raise EpiasError("epias_schedule_discovery_budget_exceeded", retryable=False)
            organizations = tuple(
                _schedule_id(_object(item).get("organizationId")) for item in entries
            )
            if len(set(organizations)) != len(organizations):
                raise EpiasError("epias_schedule_discovery_ambiguous", retryable=False)
        return organizations

    def bulk_schedule_units(
        self,
        organization_ids: tuple[int, ...],
        target_date: date,
        *,
        deadline: float | None = None,
    ) -> tuple[tuple[int, EpiasScheduleUnit], ...]:
        ids = {_schedule_id(identifier) for identifier in organization_ids}
        if not 1 <= len(ids) == len(organization_ids) <= SCHEDULE_ORG_BATCH:
            raise EpiasError("invalid_epias_schedule_identity", retryable=False)
        start = datetime.combine(target_date, datetime.min.time(), TIMEZONE)
        payload = self._data(
            "uevcb-list-bulk",
            {"organizationIds": list(organization_ids), "startDate": start.isoformat()},
            deadline,
            call=EpiasCall.UNIT_CHECK,
        )
        result = []
        with _answer(EpiasCall.UNIT_CHECK):
            for item in _catalog_rows(payload):
                row = _object(item)
                organization_id = _schedule_id(row.get("orgId"))
                if organization_id not in ids:
                    raise EpiasError("epias_schedule_identity_mismatch")
                result.append((organization_id, _catalog_unit(row)))
        return tuple(result)

    def final_kgup(
        self,
        owners: Mapping[int, int | None],
        target_date: date,
        *,
        deadline: float | None = None,
    ) -> dict[int, OfficialKgupDay | EpiasError]:
        if not 1 <= len(owners) <= FINAL_PLAN_BATCH:
            raise EpiasError("invalid_epias_schedule_identity", retryable=False)
        body: dict[str, object] = {
            "date": kgup_day_bounds(target_date)[0].isoformat(),
            "region": "TR1",
            "uevcbIds": sorted(_schedule_id(unit) for unit in owners),
        }
        payload = self._data("dpp-bulk", body, deadline, call=EpiasCall.PLAN)
        rows: dict[int, list[object]] = {unit: [] for unit in owners}
        with _answer(EpiasCall.PLAN):
            items = _catalog_rows(payload)
        for item in items:
            try:
                unit = _schedule_id(_object(item).get("uevcbId"))
                rows[unit].append(item)
            except EpiasError, KeyError:
                # An unassignable row says nothing about the other requested units.
                continue
        digest = publication_digest(payload)
        result: dict[int, OfficialKgupDay | EpiasError] = {}
        for unit, items in rows.items():
            try:
                if len(items) > 24:
                    raise EpiasError(
                        "duplicate_epias_timestamps", call=EpiasCall.PLAN, received=True
                    )
                owner = _bulk_owner(items, owners[unit])
                result[unit] = (
                    OfficialKgupDay(None, unit, target_date, datetime.now(UTC), (), 1, (digest,))
                    if owner is None
                    else _kgup_day((PlanPage(items, digest),), owner, unit, target_date, bulk=True)
                )
            except EpiasError as error:
                result[unit] = error
        return result

    def first_kgup(
        self,
        organization_id: int,
        uevcb_id: int,
        target_date: date,
        *,
        deadline: float | None = None,
    ) -> OfficialKgupDay:
        start, end = kgup_day_bounds(target_date)
        body: dict[str, object] = {
            "startDate": start.isoformat(),
            "endDate": (end.astimezone(UTC) - timedelta(hours=1)).astimezone(TIMEZONE).isoformat(),
            "region": "TR1",
            "organizationId": _schedule_id(organization_id),
            "uevcbId": _schedule_id(uevcb_id),
        }
        pages = self._plan_pages(body, _hours_between(start, end), deadline)
        return _kgup_day(pages, organization_id, uevcb_id, target_date)

    def first_kgup_days(
        self,
        organization_id: int,
        uevcb_id: int,
        first: date,
        last: date,
        *,
        deadline: float | None = None,
    ) -> dict[date, OfficialKgupDay]:
        """The whole days of a range, asked in one answer without pages.

        A day that is missing, cut or not solar only is left out: only its own answer can say why.
        """
        start, end = kgup_day_bounds(first)[0], kgup_day_bounds(last)[1]
        payload = self._data(
            FIRST_KGUP_ENDPOINT,
            {
                "startDate": start.isoformat(),
                "endDate": (end - timedelta(hours=1)).isoformat(),
                "region": "TR1",
                "organizationId": _schedule_id(organization_id),
                "uevcbId": _schedule_id(uevcb_id),
            },
            deadline,
            call=EpiasCall.PLAN,
        )
        by_day: dict[date, list[object]] = {}
        with _answer(EpiasCall.PLAN):
            for item in _catalog_rows(payload):
                row = _object(item)
                _check_plan_owner(row, organization_id, uevcb_id)
                day = _hour_start(row.get("date"), first, last).date()
                by_day.setdefault(day, []).append(row)
            if any(
                len(rows) > _hours_between(*kgup_day_bounds(day)) for day, rows in by_day.items()
            ):
                raise EpiasError("invalid_epias_pagination")
        digest = publication_digest(payload)
        days = {}
        for day, rows in by_day.items():
            try:
                days[day] = _kgup_day([PlanPage(rows, digest)], organization_id, uevcb_id, day)
            except EpiasError as error:
                if str(error) not in _DAY_VERDICTS:
                    raise
        return days

    def _plan_pages(
        self, body: dict[str, object], expected: int, deadline: float | None
    ) -> Iterator[PlanPage]:
        seen = 0
        number = 1
        total: int | None = None
        while True:
            body["page"] = {"number": number, "size": self._page_size}
            payload = self._data(FIRST_KGUP_ENDPOINT, body, deadline, call=EpiasCall.PLAN)
            items = payload.get("items")
            if number == 1 and payload.get("page") is None and items == []:
                return
            with _answer(EpiasCall.PLAN):
                page = _object(payload.get("page"))
                count = page.get("total")
                if number == 1 and count is None and items == []:
                    count = 0
                count = _integer(count)
                if (
                    _integer(page.get("number")) != number
                    or _integer(page.get("size")) != self._page_size
                    or count > expected
                    or (total is not None and count != total)
                    or not isinstance(items, list)
                    or len(items) != min(self._page_size, count - seen)
                ):
                    raise EpiasError("invalid_epias_pagination")
            total = count
            yield PlanPage(items, publication_digest(payload))
            seen += len(items)
            if seen == total:
                return
            number += 1

    def _market_days[T](
        self,
        endpoint: str,
        first: date,
        last: date,
        deadline: float | None,
        *,
        call: EpiasCall,
        base: str,
        read_row: Callable[[dict[str, object], datetime], T | None],
        starts_at: Callable[[T], datetime],
    ) -> dict[date, tuple[T, ...]]:
        payload = self._data(
            endpoint,
            # Unlike the plan service, these take whole days: both ends at midnight.
            {
                "startDate": kgup_day_bounds(first)[0].isoformat(),
                "endDate": kgup_day_bounds(last)[0].isoformat(),
            },
            deadline,
            call=call,
            base=base,
        )
        with _answer(call):
            return _whole_days(_whole_day_items(payload), first, last, call, read_row, starts_at)

    def day_ahead_prices(
        self, first: date, last: date, *, deadline: float | None = None
    ) -> dict[date, tuple[EpiasPrice, ...]]:
        """Final prices in TL/MWh by delivery day; a day with a missing hour is left out.

        The provider lists prices still open to objection in a service of its own, `interim-mcp`.
        """
        return self._market_days(
            "mcp",
            first,
            last,
            deadline,
            call=EpiasCall.DAY_AHEAD_PRICE,
            base=DAY_AHEAD_URL,
            read_row=_day_ahead_price_row,
            starts_at=lambda price: price.starts_at,
        )

    def system_marginal_prices(
        self, first: date, last: date, *, deadline: float | None = None
    ) -> dict[date, tuple[EpiasPrice, ...]]:
        """Hourly balancing prices in TL/MWh by delivery day; an incomplete day is left out."""
        return self._market_days(
            "system-marginal-price",
            first,
            last,
            deadline,
            call=EpiasCall.SYSTEM_MARGINAL,
            base=BALANCING_URL,
            read_row=lambda row, start: _system_marginal_row(row, start, first, last),
            starts_at=lambda price: price.starts_at,
        )

    def system_directions(
        self, first: date, last: date, *, deadline: float | None = None
    ) -> dict[date, tuple[EpiasDirection, ...]]:
        """Hourly balancing system directions by delivery day; an incomplete day is left out."""
        return self._market_days(
            "system-direction",
            first,
            last,
            deadline,
            call=EpiasCall.SYSTEM_DIRECTION,
            base=BALANCING_URL,
            read_row=_system_direction_row,
            starts_at=lambda entry: entry.starts_at,
        )

    def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
        return self._list_plants("powerplant-list", EpiasCall.REALTIME_DIRECTORY, deadline)

    def list_settlement_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
        return self._list_plants(
            "injection-quantity-powerplant-list", EpiasCall.SETTLEMENT_DIRECTORY, deadline
        )

    def resolve_settlement_plant(self, eic: str) -> EpiasPlant | None:
        matches = matching_plants(self.list_settlement_plants(), eic)
        if len(matches) > 1:
            raise EpiasError("ambiguous_epias_eic")
        return matches[0] if matches else None

    def _list_plants(
        self, endpoint: str, call: EpiasCall, deadline: float | None
    ) -> tuple[EpiasPlant, ...]:
        payload = self._data(endpoint, deadline=deadline, call=call)
        items = payload.get("items")
        result: list[EpiasPlant] = []
        ids: set[int] = set()
        with _answer(call):
            if not isinstance(items, list) or len(items) > 100_000:
                raise EpiasError("invalid_epias_schema")
            if payload.get("page") is not None:
                _check_single_page(_object(payload["page"]), len(items))
            for item in items:
                row = _object(item)
                plant = EpiasPlant(
                    _integer(row.get("id")),
                    _optional_text(row.get("eic")),
                    _label(row, "name"),
                    _label(row, "shortName"),
                )
                if not 1 <= plant.id <= MAX_MARKET_ID or plant.id in ids:
                    raise EpiasError("invalid_epias_plant")
                ids.add(plant.id)
                result.append(plant)
        return tuple(result)

    def fetch_day(self, plant: EpiasPlant, day: date, *, deadline: float | None = None) -> EpiasDay:
        return self._fetch_period(plant, day, day, "realtime_generation", deadline)

    def fetch_settlement(
        self,
        plant: EpiasPlant,
        start_day: date,
        end_day: date,
        *,
        deadline: float | None = None,
        whole: bool = False,
    ) -> EpiasDay:
        """`whole` asks for the period in one page. An answer that does not hold up fails the call,
        for the caller to ask again in pages, and this client asks in pages from then on."""
        if end_day < start_day or (end_day - start_day).days > 30:
            raise EpiasError("invalid_epias_period")
        return self._fetch_period(
            plant,
            start_day,
            end_day,
            "settlement_injection",
            deadline,
            whole=whole and self._whole_months,
        )

    def _fetch_period(
        self,
        plant: EpiasPlant,
        day: date,
        end_day: date,
        source_kind: SourceKind,
        deadline: float | None,
        *,
        whole: bool = False,
    ) -> EpiasDay:
        if _integer(plant.id) == 0:
            raise EpiasError("invalid_epias_plant")
        start = datetime.combine(day, datetime.min.time(), TIMEZONE)
        stop = datetime.combine(end_day + timedelta(days=1), datetime.min.time(), TIMEZONE)
        settlement = source_kind == "settlement_injection"
        endpoint = "injection-quantity" if settlement else "realtime-generation"
        query: dict[str, object] = {
            "startDate": start.isoformat(),
            "endDate": (stop - timedelta(hours=1)).isoformat(),
            "powerplantId" if settlement else "powerPlantId": plant.id,
        }
        evidence: list[EpiasPageEvidence] = []
        read = self._whole_period if whole else self._meter_pages
        pages = read(
            endpoint, query, EpiasCall(source_kind), _hours_between(start, stop), deadline, evidence
        )
        try:
            readings, safe_rows = _meter_rows(pages, plant, day, end_day, source_kind)
        except EpiasError as exc:
            exc.pages = tuple(evidence)
            raise
        return EpiasDay(
            plant,
            day,
            readings,
            datetime.now(UTC),
            json.dumps(
                {"items": safe_rows}, ensure_ascii=False, allow_nan=False, default=_wire_decimal
            ),
            endpoint=f"{BASE_URL}/{endpoint}",
            source_kind=source_kind,
            end_day=end_day if settlement else None,
            pages=tuple(evidence),
        )

    def _whole_period(
        self,
        endpoint: str,
        query: dict[str, object],
        call: EpiasCall,
        expected_hours: int,
        deadline: float | None,
        evidence: list[EpiasPageEvidence],
    ) -> Iterator[list[object]]:
        try:
            payload = self._data(
                endpoint,
                {**query, "page": {"number": 1, "size": WHOLE_PERIOD_ROWS}},
                deadline,
                call=call,
                evidence=evidence,
            )
            with _answer(call):
                items, total = _meter_page(payload, 1, WHOLE_PERIOD_ROWS, 0, None, expected_hours)
                # A source that caps its pages without saying so ends on a round count of rows.
                if 0 < total < expected_hours and total % 100 == 0:
                    raise EpiasError("invalid_epias_pagination")
        except EpiasError as error:
            limited = error.http_status == HTTPStatus.TOO_MANY_REQUESTS
            if not (error.received or limited or error.http_status in SIZE_REFUSALS):
                raise
            self._whole_months = False
            logger.warning(
                "epias_whole_period_refused code=%s status=%s", error.args[0], error.http_status
            )
            if limited:
                raise
            raise EpiasError(
                "epias_request_failed", http_status=error.http_status, call=call
            ) from None
        yield items

    def _meter_pages(
        self,
        endpoint: str,
        query: dict[str, object],
        call: EpiasCall,
        expected_hours: int,
        deadline: float | None,
        evidence: list[EpiasPageEvidence],
    ) -> Iterator[list[object]]:
        seen = 0
        number = 1
        total: int | None = None
        while True:
            payload = self._data(
                endpoint,
                {**query, "page": {"number": number, "size": self._page_size}},
                deadline,
                call=call,
                evidence=evidence,
            )
            with _answer(call):
                items, total = _meter_page(
                    payload, number, self._page_size, seen, total, expected_hours
                )
            yield items
            seen += len(items)
            if seen == total:
                return
            number += 1
