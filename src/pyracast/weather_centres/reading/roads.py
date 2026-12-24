"""One run over one road, within one limit of time, requests and bytes."""

from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime
from functools import partial
from time import sleep

import httpx
import numpy as np

from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.public_store.child import NOT_READY
from pyracast.openmeteo.public_store.objects import (
    STORE_ADDRESS,
    Limits,
    ObjectMissingError,
    StoreObjects,
    store_client,
    unreadable,
)
from pyracast.outbound import TIMEOUT

from ..runs import Road, Run, Source
from .cloud_layers import read_cloud_layers
from .content import LEAST_LIGHT, MOST_LIGHT, Content, LateRunError
from .ensemble import read_ensemble
from .met_office import read_met_office

ADDRESSES = {
    (Source.ENSEMBLE, Road.GOOGLE): "https://storage.googleapis.com/ecmwf-open-data",
    (Source.ENSEMBLE, Road.AWS): "https://ecmwf-forecasts.s3.eu-central-1.amazonaws.com",
    (Source.MET_OFFICE, Road.AWS): (
        "https://met-office-atmospheric-model-data.s3.eu-west-2.amazonaws.com"
    ),
    (Source.MET_OFFICE, Road.AZURE): "https://ukmoeuwest.blob.core.windows.net/deterministic",
    (Source.CLOUD_LAYERS, Road.AWS): STORE_ADDRESS,
}
MET_OFFICE_FOLDERS = {Road.AWS: "global-deterministic-10km", Road.AZURE: "global/near-surface"}
# Azure gives everybody a read token for an hour, without an account.
TOKEN_ADDRESS = "https://planetarycomputer.microsoft.com/api/sas/v1/token/ukmoeuwest/deterministic"  # noqa: S105
_MEGABYTE = 1024 * 1024
_BUSY_PAUSE_SECONDS = 0.5


def limits(seconds: float) -> Limits:
    return Limits(
        requests=3000,
        bytes=160 * _MEGABYTE,
        part_bytes=4 * _MEGABYTE,
        seconds=seconds,
        pause=partial(sleep, _BUSY_PAUSE_SECONDS),
    )


def _public_token() -> httpx.QueryParams:
    try:
        answer = httpx.get(TOKEN_ADDRESS, timeout=TIMEOUT, trust_env=False)
        return httpx.QueryParams(str(answer.raise_for_status().json()["token"]))
    except httpx.HTTPError, ValueError, KeyError, TypeError:
        raise OpenMeteoError("provider_request_failed", retryable=True) from None


def read_run(
    run: Run, road: Road, points: Sequence[tuple[float, float]], *, by: datetime, seconds: float
) -> tuple[Content, int]:
    """The run's values and the bytes read for them; refused if it was published after `by`."""
    token = _public_token() if road == Road.AZURE else None
    with store_client(ADDRESSES[run.source, road], token) as client:
        objects = StoreObjects(client, limits(seconds))
        try:
            match run.source:
                case Source.ENSEMBLE:
                    content = read_ensemble(objects, run)
                case Source.MET_OFFICE:
                    content = read_met_office(objects, run, MET_OFFICE_FOLDERS[road], by)
                case _:
                    content = read_cloud_layers(objects, run, points)
        except ObjectMissingError:
            raise OpenMeteoError(NOT_READY, retryable=True) from None
    values = content.values
    if content.published_at is None or not ((values >= LEAST_LIGHT) & (values <= MOST_LIGHT)).all():
        raise unreadable()
    if content.published_at > by:
        raise LateRunError(content.published_at)
    return replace(content, values=np.maximum(values, 0)), objects.bytes
