from base64 import b64decode
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from pyracast.background.child import program
from pyracast.openmeteo.light import log_refusal
from pyracast.openmeteo.public_store.child import CHILD_SECONDS, answer_apart

from ..runs import HOSTED_SOURCES, Road, Run, Source
from .content import RenewalSlice
from .light import RefusedLightError

MOST_SECONDS = 160.0
# Half a gigabyte in summer over a slow line; it is read hours before the forecast needs it.
MOST_ICON_SECONDS = 420.0
# Loading the program comes on top of the time that it is given.
_LOADING_SECONDS = 5
PROGRAM = program(__package__)


def most_seconds(source: Source) -> float:
    if source == Source.ICON:
        return MOST_ICON_SECONDS
    if source in HOSTED_SOURCES:
        return float(CHILD_SECONDS)
    return MOST_SECONDS


@dataclass(frozen=True, slots=True)
class ReadRun:
    published_at: datetime
    first_seen_at: datetime
    downloaded_bytes: int
    layout: Mapping[str, Any]
    content: bytes
    renewal: RenewalSlice | None = None


def read_apart(
    run: Run,
    road: Road,
    points: Sequence[tuple[float, float]],
    *,
    seconds: float,
    wait: bool = False,
    day: date | None = None,
    cached: RenewalSlice | None = None,
) -> ReadRun:
    """The run over one road, read at low priority by a process that ends with its time."""
    # The limit of a hosted source is that of the public store's reader, which is not used here.
    most = MOST_SECONDS if run.source in HOSTED_SOURCES else most_seconds(run.source)
    seconds = min(seconds, most)
    order: dict[str, Any] = {
        "job": run.job,
        "road": road.value,
        "points": points,
        "seconds": seconds - _LOADING_SECONDS,
        "wait": wait,
    }
    if day is not None:
        order["day"] = day.isoformat()
    if cached is not None:
        order["cached"] = cached.encoded()
    answer: dict[str, Any] = answer_apart(PROGRAM, order, seconds)
    if refused := answer.get("refused_light"):
        log_refusal(run.source.name, run.starts_at.isoformat(), *refused)
        raise RefusedLightError(tuple(refused))
    if refused := answer["layout"].pop("refused_light", None):
        log_refusal(run.source.name, run.starts_at.isoformat(), *refused)
    return ReadRun(
        datetime.fromisoformat(answer["published_at"]),
        datetime.fromisoformat(answer["first_seen_at"]),
        answer["downloaded_bytes"],
        answer["layout"],
        b64decode(answer["content"]),
        RenewalSlice.decode(**answer["renewal"]) if "renewal" in answer else None,
    )
