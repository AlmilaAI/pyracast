"""One run over one road, within one limit of time, requests and bytes."""

import json
import logging
import re
from collections.abc import Callable, Generator, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from functools import partial
from threading import Lock, local
from time import monotonic, sleep
from urllib.parse import quote

import httpx

from pyracast.background.deadlines import HTTP_BODY_SECONDS, HTTP_CONNECT_SECONDS
from pyracast.openmeteo.access import sensitive_variables
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.public_store.child import NOT_READY
from pyracast.openmeteo.public_store.objects import (
    STORE_ADDRESS,
    Limits,
    ObjectMissingError,
    SharedObjects,
    StoreObjects,
    store_client,
    unreadable,
)
from pyracast.outbound import UnboundedResponseError, read_bounded

from ..runs import Road, Run, Source
from .cloud_layers import read_cloud_layers
from .content import Content
from .ensemble import read_ensemble
from .icon import read_icon
from .light import screen
from .met_office import read_met_office
from .weathernext_files import PART_BYTES, read_weathernext_files

ADDRESSES = {
    (Source.ENSEMBLE, Road.AZURE): "https://ai4edataeuwest.blob.core.windows.net/ecmwf",
    (Source.ENSEMBLE, Road.GOOGLE): "https://storage.googleapis.com/ecmwf-open-data",
    (Source.ENSEMBLE, Road.AWS): "https://ecmwf-forecasts.s3.eu-central-1.amazonaws.com",
    (Source.MET_OFFICE, Road.AWS): (
        "https://met-office-atmospheric-model-data.s3.eu-west-2.amazonaws.com"
    ),
    (Source.MET_OFFICE, Road.AZURE): "https://ukmoeuwest.blob.core.windows.net/deterministic",
    (Source.CLOUD_LAYERS, Road.AWS): STORE_ADDRESS,
    (Source.ICON, Road.DWD): "https://opendata.dwd.de/weather/nwp/v1/m/icon/p",
    (Source.WEATHERNEXT, Road.GOOGLE): (
        "https://wn.dynamical.org/chunks/weathernext_3_0_0_statistics"
    ),
}
MET_OFFICE_FOLDERS = {Road.AWS: "global-deterministic-10km", Road.AZURE: "global/near-surface"}
# Azure gives everybody a read token for an hour, without an account.
TOKEN_ADDRESSES = {
    (Source.ENSEMBLE, Road.AZURE): (
        "https://planetarycomputer.microsoft.com/api/sas/v1/token/ai4edataeuwest/ecmwf"
    ),
    (Source.MET_OFFICE, Road.AZURE): (
        "https://planetarycomputer.microsoft.com/api/sas/v1/token/ukmoeuwest/deterministic"
    ),
}
TOKEN_RENEW_BEFORE = timedelta(minutes=5)
_TOKEN_SECONDS = 10.0
_TOKEN_BYTES = 16 * 1024
# Ensemble Azure has Google and AWS right behind it: recover a brief hiccup, then move on fast.
_ENSEMBLE_AZURE_PART_SECONDS = 2.0
_MEGABYTE = 1024 * 1024
_BUSY_PAUSE_SECONDS = 0.5
# Connections of the German service can sink to 20 kB/s and stay there.
# A slow but steady line needs about ten seconds for a part, while eight are read side by side.
STALLED_AFTER_SECONDS = 15
# Three tries of a part that stalls, of 15, 30 and 45 seconds: the last begins within this time.
PART_SECONDS = 60
_SAS_QUERY = re.compile(r"\?[^\s'\"\]\)>]*?(?:(?<=\?)|&)sig=[^\s'\"\]\)>]*", re.IGNORECASE)
_WIRE_LOGGERS = (
    "httpx",
    "httpcore.connection",
    "httpcore.http11",
    "httpcore.http2",
    "httpcore.proxy",
    "httpcore.socks",
)


@dataclass(frozen=True, slots=True)
class _SasToken:
    params: httpx.QueryParams = field(repr=False)
    expires_at: datetime
    renew_at: datetime
    secrets: frozenset[str] = field(repr=False)


_token_lock = Lock()
_secrets_lock = Lock()
_tokens: dict[str, _SasToken] = {}
_active_secrets: dict[str, frozenset[str]] = {}


class _TokenRedactionFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        redacted = _SAS_QUERY.sub("?***", message)
        with _secrets_lock:
            secrets = tuple(secret for values in _active_secrets.values() for secret in values)
        for secret in secrets:
            redacted = redacted.replace(secret, "***")
        if redacted != message:
            record.msg = redacted
            record.args = ()
        return True


_token_filter = _TokenRedactionFilter()
for _logger in _WIRE_LOGGERS:
    logging.getLogger(_logger).addFilter(_token_filter)


def _now() -> datetime:
    return datetime.now(UTC)


def limits(seconds: float) -> Limits:
    return Limits(
        requests=3000,
        bytes=160 * _MEGABYTE,
        part_bytes=4 * _MEGABYTE,
        seconds=seconds,
        pause=partial(sleep, _BUSY_PAUSE_SECONDS),
    )


def _limits_for(
    run: Run, road: Road, seconds: float, *, renew_auth: Callable[[], bool] | None = None
) -> Limits:
    if run.source == Source.WEATHERNEXT:
        # A run takes some 400 MB: every hour's globe is read from the South Pole to the points.
        return replace(limits(seconds), bytes=700 * _MEGABYTE, part_bytes=PART_BYTES)
    if run.source == Source.ICON:
        return replace(
            limits(seconds),
            bytes=400 * _MEGABYTE,
            stalled_after_seconds=STALLED_AFTER_SECONDS,
            part_seconds=PART_SECONDS,
        )
    if (run.source, road) == (Source.ENSEMBLE, Road.AZURE):
        return replace(
            limits(seconds), part_seconds=_ENSEMBLE_AZURE_PART_SECONDS, renew_auth=renew_auth
        )
    return replace(limits(seconds), renew_auth=renew_auth) if renew_auth else limits(seconds)


def _utc_timestamp(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        moment = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return moment.astimezone(UTC) if moment.tzinfo is not None else None


@sensitive_variables()
def _parse_token(payload: object, fetched_at: datetime) -> _SasToken | None:
    if not isinstance(payload, dict):
        return None
    raw = payload.get("token")
    if (
        not isinstance(raw, str)
        or not raw
        or "#" in raw
        or any(ord(char) < 32 or ord(char) == 127 for char in raw)
    ):
        return None
    params = httpx.QueryParams(raw)
    sig = params.get("sig", "")
    expires_at = _utc_timestamp(payload.get("msft:expiry"))
    if not sig or expires_at is None:
        return None
    if "se" in params:
        signed_end = _utc_timestamp(params["se"])
        if signed_end is None:
            return None
        expires_at = min(expires_at, signed_end)
    if expires_at <= fetched_at:
        return None
    renew_at = expires_at - min(TOKEN_RENEW_BEFORE, (expires_at - fetched_at) / 2)
    secrets = frozenset({raw, str(params), sig, quote(sig, safe="")})
    return _SasToken(params=params, expires_at=expires_at, renew_at=renew_at, secrets=secrets)


@sensitive_variables()
def _request_token(address: str, seconds: float) -> _SasToken | None:
    budget = min(seconds, _TOKEN_SECONDS)
    if budget <= 0:
        return None
    deadline = monotonic() + budget
    timeout = httpx.Timeout(budget, connect=min(budget, HTTP_CONNECT_SECONDS))
    try:
        with (
            httpx.Client(timeout=timeout, follow_redirects=False, trust_env=False) as client,
            client.stream("GET", address, headers={"Accept-Encoding": "identity"}) as response,
        ):
            if response.status_code != 200 or monotonic() > deadline:
                return None
            body = read_bounded(response, deadline - HTTP_BODY_SECONDS, limit=_TOKEN_BYTES)
            payload = json.loads(body)
    except httpx.HTTPError, httpx.InvalidURL, UnboundedResponseError, ValueError:
        return None
    return _parse_token(payload, _now())


def _fetch_token(address: str, seconds: float) -> _SasToken:
    token = _request_token(address, seconds)
    if token is None:
        raise OpenMeteoError("provider_request_failed", retryable=True)
    return token


class _SasTokenAuth(httpx.Auth):
    def __init__(self, address: str, until: float) -> None:
        self._address = address
        self._until = until
        self._fetched_here: _SasToken | None = None
        self._used = local()

    @sensitive_variables()
    def _current(self) -> _SasToken:
        with _token_lock:
            held = _tokens.get(self._address)
            if held is not None and _now() < held.renew_at:
                return held
            _tokens.pop(self._address, None)
            token = _fetch_token(self._address, self._until - monotonic())
            _tokens[self._address] = token
            with _secrets_lock:
                _active_secrets[self._address] = token.secrets | (
                    held.secrets if held is not None else frozenset()
                )
            self._fetched_here = token
            return token

    def renew_after_forbidden(self) -> bool:
        used: _SasToken = self._used.token
        with _token_lock:
            if _tokens.get(self._address) is used:
                _tokens.pop(self._address, None)
            return used is not self._fetched_here

    @sensitive_variables()
    def sync_auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response]:
        token = self._current()
        self._used.token = token
        request.url = request.url.copy_merge_params(token.params)
        yield request


def read_run(
    run: Run,
    road: Road,
    points: Sequence[tuple[float, float]],
    *,
    seconds: float,
    day: date | None = None,
) -> tuple[Content, int]:
    """The run's values and the bytes read for them."""
    token_address = TOKEN_ADDRESSES.get((run.source, road))
    auth = _SasTokenAuth(token_address, monotonic() + seconds) if token_address else None
    renew_auth = auth.renew_after_forbidden if auth is not None else None
    missing = False
    with store_client(ADDRESSES[run.source, road], auth) as client:
        # Points near each other read the same parts of the ground and of a run.
        reader = SharedObjects if run.source == Source.CLOUD_LAYERS else StoreObjects
        objects = reader(client, _limits_for(run, road, seconds, renew_auth=renew_auth))
        try:
            match run.source:
                case Source.ENSEMBLE:
                    content = read_ensemble(objects, run)
                case Source.MET_OFFICE:
                    content = read_met_office(objects, run, MET_OFFICE_FOLDERS[road])
                case Source.ICON:
                    with store_client(ADDRESSES[Source.CLOUD_LAYERS, Road.AWS]) as store:
                        places = SharedObjects(store, _limits_for(run, road, seconds))
                        content = read_icon(objects, places, run, points)
                case Source.WEATHERNEXT:
                    content = read_weathernext_files(objects, run, points, day=day)
                case _:
                    content = read_cloud_layers(objects, run, points)
        except ObjectMissingError:
            missing = True
    if missing:
        raise OpenMeteoError(NOT_READY, retryable=True)
    if content.published_at is None:
        raise unreadable()
    return screen(run, content, day=day), objects.bytes
