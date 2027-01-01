"""One run over one road, within one limit of time, requests and bytes."""

import json
from collections.abc import Sequence
from dataclasses import replace
from datetime import date
from functools import partial
from time import monotonic, sleep

import httpx

from pyracast.background.deadlines import HTTP_BODY_SECONDS, HTTP_CONNECT_SECONDS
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
from pyracast.provider_retry import retry_after_within_a_day

from ..country import COUNTRY_ROADS, COUNTRY_SOURCES
from ..runs import Road, Run, Source
from .cloud_layers import read_cloud_layers
from .content import Content, RenewalSlice
from .country_run import read_country_run
from .ensemble import read_ensemble
from .icon import read_icon
from .light import RefusedLightError, screen
from .met_office import read_met_office
from .weathernext_files import PART_BYTES, read_weathernext_files

ADDRESSES = {
    (Source.ENSEMBLE, Road.AZURE): "https://ai4edataeuwest.blob.core.windows.net/ecmwf",
    **{
        (source, road): address
        for source in (Source.ENSEMBLE, *COUNTRY_SOURCES)
        for road, address in COUNTRY_ROADS.items()
    },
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
_TOKEN_SECONDS = 10.0
_TOKEN_BYTES = 16 * 1024
# Ensemble Azure has Google and AWS behind it: recover a brief hiccup, then move on.
_ENSEMBLE_AZURE_PART_SECONDS = 2.0
_MEGABYTE = 1024 * 1024
_BUSY_PAUSE_SECONDS = 0.5
# Connections of the German service can sink to 20 kB/s and stay there.
# A slow but steady line needs about ten seconds for a part, while eight are read side by side.
STALLED_AFTER_SECONDS = 15
# Three tries of a part that stalls, of 15, 30 and 45 seconds: the last begins within this time.
PART_SECONDS = 60


def limits(seconds: float) -> Limits:
    return Limits(
        requests=3000,
        bytes=160 * _MEGABYTE,
        part_bytes=4 * _MEGABYTE,
        seconds=seconds,
        pause=partial(sleep, _BUSY_PAUSE_SECONDS),
    )


def _limits_for(run: Run, road: Road, seconds: float) -> Limits:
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
        return replace(limits(seconds), part_seconds=_ENSEMBLE_AZURE_PART_SECONDS)
    return limits(seconds)


def _public_token(address: str, seconds: float) -> httpx.QueryParams:
    budget = min(seconds, _TOKEN_SECONDS)
    if budget <= 0:
        raise OpenMeteoError("provider_request_failed", retryable=True)
    deadline = monotonic() + budget
    timeout = httpx.Timeout(budget, connect=min(budget, HTTP_CONNECT_SECONDS))
    try:
        with (
            httpx.Client(timeout=timeout, follow_redirects=False, trust_env=False) as client,
            client.stream("GET", address, headers={"Accept-Encoding": "identity"}) as response,
        ):
            if response.status_code in {429, 503}:
                retry_after = retry_after_within_a_day(
                    response.headers.get("Retry-After"), "weather_store"
                )
                raise OpenMeteoError(
                    "provider_request_failed",
                    retryable=True,
                    status_code=response.status_code,
                    retry_after_seconds=retry_after,
                )
            if response.status_code != 200 or monotonic() > deadline:
                raise ValueError
            body = read_bounded(response, deadline - HTTP_BODY_SECONDS, limit=_TOKEN_BYTES)
        payload = json.loads(body)
        token = payload.get("token") if isinstance(payload, dict) else None
        if not isinstance(token, str) or not token:
            raise ValueError
        return httpx.QueryParams(token)
    except httpx.HTTPError, httpx.InvalidURL, UnboundedResponseError, ValueError:
        raise OpenMeteoError("provider_request_failed", retryable=True) from None


def read_run(
    run: Run,
    road: Road,
    points: Sequence[tuple[float, float]],
    *,
    seconds: float,
    day: date | None = None,
    cached: RenewalSlice | None = None,
) -> tuple[Content, int]:
    """The run's values and the bytes read for them."""
    token_address = TOKEN_ADDRESSES.get((run.source, road))
    token = _public_token(token_address, seconds) if token_address else None
    with store_client(ADDRESSES[run.source, road], token) as client:
        # Points near each other read the same parts of the ground and of a run.
        reader = SharedObjects if run.source == Source.CLOUD_LAYERS else StoreObjects
        objects = reader(client, _limits_for(run, road, seconds))
        try:
            match run.source:
                case Source.ENSEMBLE:
                    content = read_ensemble(objects, run)
                case Source.MET_OFFICE:
                    content = read_met_office(objects, run, MET_OFFICE_FOLDERS[road], day=day)
                case Source.ICON:
                    with store_client(ADDRESSES[Source.CLOUD_LAYERS, Road.AWS]) as store:
                        places = SharedObjects(store, _limits_for(run, road, seconds))
                        content = read_icon(objects, places, run, points)
                case Source.IFS | Source.AIFS:
                    content = read_country_run(objects, run)
                case Source.WEATHERNEXT:
                    content = read_weathernext_files(objects, run, points, day=day, cached=cached)
                case _:
                    content = read_cloud_layers(objects, run, points)
        except ObjectMissingError:
            raise OpenMeteoError(NOT_READY, retryable=True) from None
    if content.published_at is None:
        raise unreadable()
    if run.source in COUNTRY_SOURCES:
        return content, objects.bytes
    try:
        return screen(run, content, day=day), objects.bytes
    except RefusedLightError as error:
        if content.renewal is None:
            raise
        # Keep even an entirely refused slice for version checks on the next attempt.
        return replace(
            content,
            values=content.values[:0],
            layout={**content.layout, "points": [], "refused_light": error.summary},
        ), objects.bytes
