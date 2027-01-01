import json
import logging
import re
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from time import monotonic
from typing import Protocol

import httpx

from pyracast.outbound import TIMEOUT, UnboundedResponseError, read_bounded
from pyracast.provider_retry import retry_after_within_a_day, retryable_status

from .access import Access, Mode, Road, sensitive_variables

MAX_QUERY_HOURS = 336
FORECAST_PATH = "/v1/forecast"
FIXED_PARAMS = (
    ("timezone", "GMT"),
    ("wind_speed_unit", "ms"),
    ("timeformat", "iso8601"),
    ("cell_selection", "land"),
)
_REDIRECT_TARGET = "pyracast_openmeteo_redirect_target"
# Sent with status 400 for a key the service does not know or no longer accepts.
UNKNOWN_KEY_REASON = "The supplied API key is invalid."
OVER_QUOTA_REASON = "Your API key is over quota."


class Endpoint(StrEnum):
    FORECAST = "forecast"
    PREVIOUS_RUNS = "previous_runs"
    SINGLE_RUNS = "single_runs"
    SATELLITE = "satellite"
    ENSEMBLE = "ensemble"


HOSTS: Mapping[tuple[Road, Endpoint], str] = {
    (Road.FREE, Endpoint.FORECAST): "api.open-meteo.com",
    (Road.FREE, Endpoint.PREVIOUS_RUNS): "previous-runs-api.open-meteo.com",
    (Road.FREE, Endpoint.SINGLE_RUNS): "single-runs-api.open-meteo.com",
    (Road.FREE, Endpoint.SATELLITE): "satellite-api.open-meteo.com",
    (Road.FREE, Endpoint.ENSEMBLE): "ensemble-api.open-meteo.com",
    (Road.STORE, Endpoint.SINGLE_RUNS): "openmeteo.s3.amazonaws.com",
    (Road.DWD, Endpoint.SINGLE_RUNS): "opendata.dwd.de",
    (Road.PAID, Endpoint.SATELLITE): "customer-satellite-api.open-meteo.com",
    (Road.PAID, Endpoint.FORECAST): "customer-api.open-meteo.com",
    (Road.PAID, Endpoint.PREVIOUS_RUNS): "customer-previous-runs-api.open-meteo.com",
    (Road.PAID, Endpoint.SINGLE_RUNS): "customer-single-runs-api.open-meteo.com",
    (Road.PAID, Endpoint.ENSEMBLE): "customer-ensemble-api.open-meteo.com",
}
# ECMWF's own files, from which older runs are kept for the whole country (weather_centres).
CENTRE_FILE_HOSTS = (
    "storage.googleapis.com",
    "ecmwf-forecasts.s3.eu-central-1.amazonaws.com",
)


class ExchangeKind(StrEnum):
    FORECAST = "forecast"
    PREVIOUS_RUNS = "previous_runs"
    SINGLE_RUNS = "single_runs"
    METADATA = "metadata"
    SATELLITE = "satellite"
    ENSEMBLE = "ensemble"


@dataclass(frozen=True)
class ExchangeSpec:
    mode: Mode
    endpoint: Endpoint
    kind: ExchangeKind
    path: str
    variable_count: int
    hour_count: int
    model_count: int = 1
    location_count: int = 1


@dataclass
class ExchangeOutcome:
    status_code: int | None = None
    reported_cost: Decimal | None = None
    reported_cost_invalid: bool = False
    retry_after_seconds: int | None = None
    error_code: str = ""


class ExchangeHandle(Protocol):
    def before_send(self) -> None:
        """Recheck the reservation at the transport boundary and raise to prevent a send."""

    def finish(self, outcome: ExchangeOutcome, received_at: datetime) -> None:
        """Settle the exchange even when transport failed without a response."""


class ExchangeMeter(Protocol):
    def prepare(self, spec: ExchangeSpec, at: datetime) -> ExchangeHandle:
        """Reserve capacity for one physical request before it can be sent."""


class RequestNotSentError(Exception):
    pass


class RefusalReasonClass(StrEnum):
    NON_400_REFUSAL = "non_400_refusal"
    MISSING_ERROR_PAYLOAD = "missing_error_payload"
    ENDPOINT_UNVERIFIED = "endpoint_unverified"
    LITERAL_MISMATCH = "literal_mismatch"
    DOMAIN_MISMATCH = "domain_mismatch"
    RUN_MISMATCH = "run_mismatch"


type ExpectedRun = tuple[tuple[str, ...], datetime]


class OpenMeteoError(Exception):
    def __init__(
        self,
        code: str,
        *,
        retryable: bool,
        retry_after_seconds: int | None = None,
        status_code: int | None = None,
        reason: str | None = None,
        refusal_reason_class: RefusalReasonClass | None = None,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.retryable = retryable
        self.retry_after_seconds = retry_after_seconds
        self.status_code = status_code
        self.reason = reason
        self.refusal_reason_class = refusal_reason_class
        self.quota_exceeded = code == "provider_quota_exceeded"
        self.reported_cost: Decimal | None = None
        self.reported_cost_invalid = False

    @property
    def log_fields(self) -> dict[str, object]:
        """What the provider said, for a log line; the reason is redacted where it is read."""
        return {"code": self.code, "status": self.status_code, "reason": self.reason}


@dataclass(frozen=True)
class RequestRecord:
    mode: Mode
    endpoint: Endpoint
    host: str
    path: str
    params: tuple[tuple[str, str], ...]
    fetched_at: datetime
    received_at: datetime
    call_weight: float
    reported_cost: Decimal | None = None
    reported_cost_invalid: bool = False


def call_weight(variables: int, hours: int) -> float:
    return max(variables / 10, 1.0) * max(hours / MAX_QUERY_HOURS, 1.0)


_wire_key: ContextVar[str] = ContextVar("openmeteo_wire_key", default="")


def _redact(message: str, key: str) -> str:
    return message.replace(key, "***") if key else message


class _WireKeyFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if key := _wire_key.get():
            record.msg = _redact(record.getMessage(), key)
            record.args = ()
        return True


_wire_filter = _WireKeyFilter()
# Logger filters run at the source, where HTTPX emits URLs and HTTPCore traces response headers.
for _logger in (
    "httpx",
    "httpcore.connection",
    "httpcore.http11",
    "httpcore.proxy",
    "httpcore.socks",
):
    logging.getLogger(_logger).addFilter(_wire_filter)


def _detach_redirect_target(response: httpx.Response) -> None:
    # HTTPX constructs a redirect request even with follow_redirects disabled.
    if response.has_redirect_location:
        response.extensions[_REDIRECT_TARGET] = response.headers.pop("Location")


class KeptConnections(httpx.BaseTransport):
    """Connections that the requests of one job share; `release` closes them, no client does."""

    def __init__(self, count: int) -> None:
        self._held = httpx.HTTPTransport(
            limits=httpx.Limits(max_connections=count, max_keepalive_connections=count)
        )

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        return self._held.handle_request(request)

    def release(self) -> None:
        self._held.close()


def open_client(
    transport: httpx.BaseTransport | None,
    *,
    before_send: Callable[[], None] | None = None,
    meter: ExchangeMeter | None = None,
    kept: KeptConnections | None = None,
) -> httpx.Client:
    if transport is None and before_send is None and meter is None:
        raise OpenMeteoError("admission_required", retryable=False)
    return httpx.Client(
        timeout=TIMEOUT,
        follow_redirects=False,
        transport=transport or kept,
        headers={"Accept-Encoding": "identity"},
        event_hooks={
            "request": [lambda _: before_send()] if before_send else [],
            "response": [_detach_redirect_target],
        },
    )


def get_json(
    client: httpx.Client,
    access: Access,
    endpoint: Endpoint,
    path: str,
    params: tuple[tuple[str, str], ...],
    now: Callable[[], datetime],
    *,
    expected_run_absence: ExpectedRun | None = None,
    meter: ExchangeMeter | None = None,
    spec: ExchangeSpec | None = None,
) -> tuple[object, RequestRecord]:
    if access.road == Road.PAID and not access.key:
        raise OpenMeteoError("paid_mode_required", retryable=False)
    fetched_at = now()
    if fetched_at.tzinfo != UTC:
        raise ValueError("The fetch clock must return UTC.")
    record = RequestRecord(
        access.mode,
        endpoint,
        HOSTS[access.road, endpoint],
        path,
        params,
        fetched_at,
        fetched_at,
        1.0,
    )
    outcome = ExchangeOutcome()
    handle = None
    if meter is not None:
        if spec is None:
            raise ValueError("Missing exchange specification.")
        handle = meter.prepare(spec, fetched_at)

        def arm(request: httpx.Request) -> None:
            handle.before_send()

        client.event_hooks["request"].append(arm)
    try:
        result = _exchange(
            client,
            access,
            record,
            expected_run_absence if endpoint == Endpoint.SINGLE_RUNS else None,
            outcome,
        )
    finally:
        if handle is not None:
            client.event_hooks["request"].remove(arm)
    if isinstance(result, OpenMeteoError):
        result.reported_cost = outcome.reported_cost
        result.reported_cost_invalid = outcome.reported_cost_invalid
        outcome.error_code = result.code
        outcome.retry_after_seconds = result.retry_after_seconds
        if handle:
            handle.finish(outcome, now())
        raise result
    received_at = now()
    if handle:
        handle.finish(outcome, received_at)
    if received_at.tzinfo != UTC:
        raise ValueError("The receipt clock must return UTC.")
    return result, replace(
        record,
        received_at=max(received_at, fetched_at),
        reported_cost=outcome.reported_cost,
        reported_cost_invalid=outcome.reported_cost_invalid,
    )


def _cost(headers: httpx.Headers, outcome: ExchangeOutcome) -> None:
    values = headers.get_list("X-RateLimit-Cost")
    if not values:
        return
    if len(values) == 1 and re.fullmatch(r"[0-9]{1,5}(?:\.[0-9]{1,4})?", values[0]):
        value = Decimal(values[0])
        if value <= 10000:
            outcome.reported_cost = value
            return
    outcome.reported_cost_invalid = True


@sensitive_variables()
def _exchange(
    client: httpx.Client,
    access: Access,
    record: RequestRecord,
    expected: ExpectedRun | None,
    outcome: ExchangeOutcome,
) -> object:
    key = access.key
    params = dict(record.params)
    if key:
        params["apikey"] = key

    started = monotonic()

    def leaves(_: httpx.Request) -> None:
        # The hooks before this one may wait for a place, which is no part of the answer's time.
        nonlocal started
        started = monotonic()

    with _wire_key.set(key):
        status: int | None = None
        retry_after = None
        client.event_hooks["request"].append(leaves)
        try:
            with client.stream(
                "GET", f"https://{record.host}{record.path}", params=params
            ) as response:
                redirect_target = response.extensions.get(_REDIRECT_TARGET, "")
                if key and (
                    key in redirect_target
                    or any(
                        key in part for header in response.headers.multi_items() for part in header
                    )
                ):
                    return OpenMeteoError("unsafe_provider_response", retryable=False)
                status = outcome.status_code = response.status_code
                _cost(response.headers, outcome)
                retry_after = response.headers.get("Retry-After")
                body = read_bounded(response, started)
        except (UnboundedResponseError, httpx.HTTPError, httpx.InvalidURL) as error:
            if status is not None and not 200 <= status < 300:
                return _status_error(status, retry_after, None, key)
            if isinstance(error, UnboundedResponseError) and error.too_large:
                return OpenMeteoError("provider_response_too_large", retryable=False)
            if isinstance(error, httpx.DecodingError):
                return OpenMeteoError("invalid_provider_schema", retryable=False)
            return OpenMeteoError("provider_request_failed", retryable=True)
        finally:
            client.event_hooks["request"].remove(leaves)

    return _response_body(body, status, retry_after, key, expected)


@sensitive_variables()
def _response_body(
    body: bytes, status: int, retry_after: str | None, key: str, expected: ExpectedRun | None
) -> object:
    if key and key.encode() in body:
        return OpenMeteoError("unsafe_provider_response", retryable=False)
    payload = _decode_json(body)
    if key and _contains_key(payload, key):
        return OpenMeteoError("unsafe_provider_response", retryable=False)
    if not 200 <= status < 300:
        return _status_error(status, retry_after, payload, key, expected)
    return payload


def _decode_json(body: bytes) -> object:
    try:
        return json.loads(body.decode("utf-8"))
    except ValueError, RecursionError:
        return None


def _contains_key(payload: object, key: str) -> bool:
    pending = [payload]
    while pending:
        value = pending.pop()
        if isinstance(value, str) and key in value:
            return True
        if isinstance(value, dict):
            pending.extend(value)
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    return False


def _extract_400_reason(payload: object, key: str) -> str | None:
    if isinstance(payload, dict) and payload.get("error") is True:
        text = payload.get("reason")
        if isinstance(text, str):
            printable = "".join(character for character in text if character.isprintable())
            return _redact(printable, key)[:300]
    return None


def _refusal(
    status: int, payload: object, expected: ExpectedRun | None
) -> RefusalReasonClass | None:
    if status != 400:
        return RefusalReasonClass.NON_400_REFUSAL
    if (
        not isinstance(payload, dict)
        or payload.get("error") is not True
        or not isinstance(reason := payload.get("reason"), str)
    ):
        return RefusalReasonClass.MISSING_ERROR_PAYLOAD
    if expected is None:
        return RefusalReasonClass.ENDPOINT_UNVERIFIED
    prefix = "The requested model run is not available. Model: "
    domain, separator, stamp = reason.removeprefix(prefix).partition(", run: ")
    if not reason.startswith(prefix) or not separator:
        return RefusalReasonClass.LITERAL_MISMATCH
    domains, run = expected
    if domain not in domains:
        return RefusalReasonClass.DOMAIN_MISMATCH
    if stamp != run.strftime("%Y-%m-%dT%H:%MZ"):
        return RefusalReasonClass.RUN_MISMATCH
    return None


def _states(payload: object, reason: str) -> bool:
    return (
        isinstance(payload, dict)
        and payload.get("error") is True
        and payload.get("reason") == reason
    )


def _status_error(
    status: int,
    retry_after: str | None,
    payload: object,
    key: str,
    expected: ExpectedRun | None = None,
) -> OpenMeteoError:
    if retryable_status(status):
        seconds = retry_after_within_a_day(retry_after, "weather") if status in {429, 503} else None
        return OpenMeteoError(
            "provider_request_failed",
            retryable=True,
            status_code=status,
            retry_after_seconds=seconds,
        )
    if status == 401 or (status == 400 and _states(payload, UNKNOWN_KEY_REASON)):
        return OpenMeteoError("provider_authentication_failed", retryable=False, status_code=status)
    if status in (402, 403):
        if _states(payload, OVER_QUOTA_REASON):
            return OpenMeteoError("provider_quota_exceeded", retryable=False, status_code=status)
        return OpenMeteoError("provider_access_denied", retryable=False, status_code=status)
    if status == 404 and payload is None:
        # A gateway's own page: the provider refuses in JSON.
        return OpenMeteoError("invalid_provider_schema", retryable=False, status_code=status)
    reason = _extract_400_reason(payload, key) if status == 400 else None
    refusal = _refusal(status, payload, expected)
    return OpenMeteoError(
        "provider_refused" if refusal else "provider_run_unavailable",
        retryable=False,
        status_code=status,
        reason=reason,
        refusal_reason_class=refusal,
    )
