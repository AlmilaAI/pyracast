"""One run over one road, within one limit of time, requests and bytes."""

from collections.abc import Sequence
from dataclasses import replace
from datetime import date
from functools import partial
from time import sleep

import httpx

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
from pyracast.outbound import TIMEOUT

from ..runs import Road, Run, Source
from .cloud_layers import read_cloud_layers
from .content import Content
from .ensemble import read_ensemble
from .icon import read_icon
from .light import screen
from .met_office import read_met_office
from .weathernext_files import PART_BYTES, read_weathernext_files

ADDRESSES = {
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
TOKEN_ADDRESS = "https://planetarycomputer.microsoft.com/api/sas/v1/token/ukmoeuwest/deterministic"  # noqa: S105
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


def _limits_for(run: Run, seconds: float) -> Limits:
    if run.source == Source.WEATHERNEXT:
        # A run takes some 400 MB: every hour's globe is read from the South Pole to the points.
        return replace(limits(seconds), bytes=700 * _MEGABYTE, part_bytes=PART_BYTES)
    if run.source != Source.ICON:
        return limits(seconds)
    return replace(
        limits(seconds),
        bytes=400 * _MEGABYTE,
        stalled_after_seconds=STALLED_AFTER_SECONDS,
        part_seconds=PART_SECONDS,
    )


def _public_token() -> httpx.QueryParams:
    try:
        answer = httpx.get(TOKEN_ADDRESS, timeout=TIMEOUT, trust_env=False)
        return httpx.QueryParams(str(answer.raise_for_status().json()["token"]))
    except httpx.HTTPError, ValueError, KeyError, TypeError:
        raise OpenMeteoError("provider_request_failed", retryable=True) from None


def read_run(
    run: Run,
    road: Road,
    points: Sequence[tuple[float, float]],
    *,
    seconds: float,
    day: date | None = None,
) -> tuple[Content, int]:
    """The run's values and the bytes read for them."""
    token = _public_token() if road == Road.AZURE else None
    with store_client(ADDRESSES[run.source, road], token) as client:
        # Points near each other read the same parts of the ground and of a run.
        reader = SharedObjects if run.source == Source.CLOUD_LAYERS else StoreObjects
        objects = reader(client, _limits_for(run, seconds))
        try:
            match run.source:
                case Source.ENSEMBLE:
                    content = read_ensemble(objects, run)
                case Source.MET_OFFICE:
                    content = read_met_office(objects, run, MET_OFFICE_FOLDERS[road])
                case Source.ICON:
                    with store_client(ADDRESSES[Source.CLOUD_LAYERS, Road.AWS]) as store:
                        places = SharedObjects(store, _limits_for(run, seconds))
                        content = read_icon(objects, places, run, points)
                case Source.WEATHERNEXT:
                    content = read_weathernext_files(objects, run, points, day=day)
                case _:
                    content = read_cloud_layers(objects, run, points)
        except ObjectMissingError:
            raise OpenMeteoError(NOT_READY, retryable=True) from None
    if content.published_at is None:
        raise unreadable()
    return screen(run, content, day=day), objects.bytes
