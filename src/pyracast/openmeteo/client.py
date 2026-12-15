import json
import logging
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from time import monotonic

import httpx

from pyracast.outbound import TIMEOUT, UnboundedResponseError, read_bounded
from pyracast.provider_retry import retry_after_seconds as parse_retry_after
from pyracast.provider_retry import retryable_status

from .access import Access, Mode, sensitive_variables

MAX_QUERY_HOURS = 336
FORECAST_PATH = "/v1/forecast"
FIXED_PARAMS = (
    ("timezone", "GMT"),
    ("wind_speed_unit", "ms"),
    ("timeformat", "iso8601"),
    ("cell_selection", "land"),
)
_REDIRECT_TARGET = "pyracast_openmeteo_redirect_target"


class Endpoint(StrEnum):
    FORECAST = "forecast"
    PREVIOUS_RUNS = "previous_runs"
    SINGLE_RUNS = "single_runs"
    SATELLITE = "satellite"


HOSTS: Mapping[tuple[Mode, Endpoint], str] = {
    (Mode.FREE, Endpoint.FORECAST): "api.open-meteo.com",
    (Mode.FREE, Endpoint.PREVIOUS_RUNS): "previous-runs-api.open-meteo.com",
    (Mode.FREE, Endpoint.SINGLE_RUNS): "single-runs-api.open-meteo.com",
    (Mode.FREE, Endpoint.SATELLITE): "satellite-api.open-meteo.com",
    (Mode.PAID, Endpoint.SATELLITE): "customer-satellite-api.open-meteo.com",
    (Mode.PAID, Endpoint.FORECAST): "customer-api.open-meteo.com",
    (Mode.PAID, Endpoint.PREVIOUS_RUNS): "customer-previous-runs-api.open-meteo.com",
    (Mode.PAID, Endpoint.SINGLE_RUNS): "customer-single-runs-api.open-meteo.com",
}


class OpenMeteoError(Exception):
    def __init__(
        self,
        code: str,
        *,
        retryable: bool,
        retry_after_seconds: int | None = None,
        status_code: int | None = None,
        reason: str | None = None,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.retryable = retryable
        self.retry_after_seconds = retry_after_seconds
        self.status_code = status_code
        self.reason = reason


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


def open_client(transport: httpx.BaseTransport | None) -> httpx.Client:
    return httpx.Client(
        timeout=TIMEOUT,
        follow_redirects=False,
        transport=transport,
        headers={"User-Agent": "pyracast/1", "Accept-Encoding": "identity"},
        event_hooks={"response": [_detach_redirect_target]},
    )


def get_json(
    client: httpx.Client,
    access: Access,
    endpoint: Endpoint,
    path: str,
    params: tuple[tuple[str, str], ...],
    now: Callable[[], datetime],
) -> tuple[object, RequestRecord]:
    fetched_at = now()
    if fetched_at.tzinfo != UTC:
        raise ValueError("The fetch clock must return UTC.")
    record = RequestRecord(
        access.mode,
        endpoint,
        HOSTS[access.mode, endpoint],
        path,
        params,
        fetched_at,
        fetched_at,
        1.0,
    )
    result = _exchange(client, access, record)
    if isinstance(result, OpenMeteoError):
        raise result
    received_at = now()
    if received_at.tzinfo != UTC:
        raise ValueError("The receipt clock must return UTC.")
    return result, replace(record, received_at=max(received_at, fetched_at))


@sensitive_variables()
def _exchange(client: httpx.Client, access: Access, record: RequestRecord) -> object:
    key = access.key
    params = dict(record.params)
    if key:
        params["apikey"] = key

    with _wire_key.set(key):
        started = monotonic()
        status: int | None = None
        retry_after = None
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
                status = response.status_code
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

    if key and key.encode() in body:
        return OpenMeteoError("unsafe_provider_response", retryable=False)
    payload = _decode_json(body)
    if key and _contains_key(payload, key):
        return OpenMeteoError("unsafe_provider_response", retryable=False)
    if not 200 <= status < 300:
        return _status_error(status, retry_after, payload, key)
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


def _status_error(
    status: int, retry_after: str | None, payload: object, key: str
) -> OpenMeteoError:
    if retryable_status(status):
        seconds = parse_retry_after(retry_after) if status in {429, 503} else None
        return OpenMeteoError(
            "provider_request_failed",
            retryable=True,
            status_code=status,
            retry_after_seconds=seconds,
        )
    if status in {401, 403}:
        return OpenMeteoError("provider_access_denied", retryable=False, status_code=status)
    reason = _extract_400_reason(payload, key) if status == 400 else None
    return OpenMeteoError("provider_refused", retryable=False, status_code=status, reason=reason)
