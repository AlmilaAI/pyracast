"""Light of Google's WeatherNext 3 at points, over the paid weather service.

The service holds only its newest run and does not name it beside the values, so the run is
inferred: the service's note has to name it before and after the answer.
"""

from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from typing import cast

import numpy as np

from pyracast.background.deadlines import LAST_REQUEST_START
from pyracast.openmeteo.access import Access
from pyracast.openmeteo.client import ExchangeMeter, OpenMeteoError, open_client
from pyracast.openmeteo.ensemble_mean import HOURS, EnsembleMean, RunNote, unreadable
from pyracast.openmeteo.light import log_refusal
from pyracast.openmeteo.public_store.child import NOT_READY

from ..runs import Run
from ..values import packed
from .child import ReadRun
from .content import MOST_LIGHT, Content
from .light import RefusedLightError, screen

# The service's servers take a new run one after the other.
SETTLED_AFTER = timedelta(minutes=10)
_PER_UNIT = 1


class RunReplacedError(Exception):
    """The service holds a later run, so the wanted one cannot be had any more."""


def _checked(note: RunNote, run: Run, asked_at: datetime) -> RunNote:
    if note.starts_at > run.starts_at:
        raise RunReplacedError
    if note.starts_at < run.starts_at or asked_at < note.available_at + SETTLED_AFTER:
        raise OpenMeteoError(NOT_READY, retryable=True)
    return note


def read_weathernext(
    run: Run,
    points: Sequence[tuple[float, float]],
    access: Access,
    meter: ExchangeMeter,
    now: Callable[[], datetime],
) -> ReadRun:
    """The run at every point whose day is whole."""
    with open_client(None, meter=meter) as client:
        first_seen_at = now()
        service = EnsembleMean(client, access, now, meter, first_seen_at + LAST_REQUEST_START)
        note = _checked(service.note(), run, first_seen_at)
        light = service.light(points, run.day)
        try:
            _checked(service.note(), run, first_seen_at)
        except OpenMeteoError as error:
            # Light was already bought on this road; do not fall back and buy it again.
            raise OpenMeteoError(
                "provider_note_unverified",
                retryable=error.retryable,
                status_code=error.status_code,
                retry_after_seconds=error.retry_after_seconds,
            ) from error
    whole = {
        point: hours
        for point, hours in zip(points, light, strict=True)
        if all(value is not None and value <= MOST_LIGHT for value in hours)
    }
    if not whole:
        raise unreadable()
    raw = Content(
        np.array(list(whole.values()), dtype=np.float64),
        {"points": [list(point) for point in whole], "hours_end_utc": list(range(1, HOURS + 1))},
        note.available_at,
        per_unit=_PER_UNIT,
    )
    try:
        checked = screen(run, raw)
    except RefusedLightError as error:
        log_refusal(run.source.name, run.starts_at.isoformat(), *error.summary)
        raise
    layout = dict(checked.layout)
    if summary := cast(tuple[int, str] | None, layout.pop("refused_light", None)):
        log_refusal(run.source.name, run.starts_at.isoformat(), *summary)
        layout["refused_points"] = summary[0]
    return ReadRun(
        published_at=note.available_at,
        first_seen_at=first_seen_at,
        downloaded_bytes=0,
        layout=layout | {"shape": list(checked.values.shape), "per_unit": _PER_UNIT},
        content=packed(checked.values, _PER_UNIT),
    )
