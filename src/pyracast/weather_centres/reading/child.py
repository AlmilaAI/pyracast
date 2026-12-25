import sys
from base64 import b64decode
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from pyracast.openmeteo.public_store.child import answer_apart

from ..runs import Road, Run, Source

MOST_SECONDS = 160.0
# Half a gigabyte in summer over a slow line; it is read hours before the forecast needs it.
MOST_ICON_SECONDS = 420.0
# Loading the program comes on top of the time that it is given.
_LOADING_SECONDS = 5
# Isolated: neither the environment nor the working directory changes what it runs.
PROGRAM = (sys.executable, "-I", "-m", __package__)


def most_seconds(source: Source) -> float:
    return MOST_ICON_SECONDS if source == Source.ICON else MOST_SECONDS


@dataclass(frozen=True, slots=True)
class ReadRun:
    published_at: datetime
    first_seen_at: datetime
    downloaded_bytes: int
    layout: Mapping[str, Any]
    content: bytes


@dataclass(frozen=True, slots=True)
class LateRun:
    """The run came to the source after the last look it was meant for."""

    published_at: datetime


def read_apart(
    run: Run,
    road: Road,
    points: Sequence[tuple[float, float]],
    *,
    by: datetime,
    seconds: float,
    wait: bool = False,
) -> ReadRun | LateRun:
    """The run over one road, read at low priority by a process that ends with its time."""
    seconds = min(seconds, most_seconds(run.source))
    order = {
        "job": run.job,
        "road": road.value,
        "points": points,
        "by": by.isoformat(),
        "seconds": seconds - _LOADING_SECONDS,
        "wait": wait,
    }
    answer: dict[str, Any] = answer_apart(PROGRAM, order, seconds)
    if "late" in answer:
        return LateRun(datetime.fromisoformat(answer["late"]))
    return ReadRun(
        datetime.fromisoformat(answer["published_at"]),
        datetime.fromisoformat(answer["first_seen_at"]),
        answer["downloaded_bytes"],
        answer["layout"],
        b64decode(answer["content"]),
    )
