"""What the reading process does with its order."""

from base64 import b64encode
from datetime import UTC, date, datetime
from time import monotonic, sleep
from typing import Any

from pyracast.openmeteo.client import OpenMeteoError

from ..runs import Road, Run
from ..values import packed
from .content import RenewalSlice
from .light import RefusedLightError
from .roads import read_run

PAUSE_SECONDS = 3


def answered(order: dict[str, Any]) -> dict[str, object]:
    """The run's values, or why there are none; with ``wait`` it asks until its time is up."""
    until = monotonic() + order["seconds"]
    while True:
        try:
            return _read(order, until - monotonic())
        except OpenMeteoError as error:
            if (
                not order["wait"]
                or until - monotonic() <= PAUSE_SECONDS
                or error.status_code in {429, 503}
            ):
                if isinstance(error, RefusedLightError):
                    return {"refused_light": error.summary}
                reply: dict[str, object] = {"failure": error.code}
                if error.status_code is not None:
                    reply["status_code"] = error.status_code
                if error.retry_after_seconds is not None:
                    reply["retry_after_seconds"] = error.retry_after_seconds
                return reply
        sleep(PAUSE_SECONDS)


def _read(order: dict[str, Any], seconds: float) -> dict[str, object]:
    first_seen_at = datetime.now(UTC)
    day = date.fromisoformat(order["day"]) if "day" in order else None
    content, downloaded_bytes = read_run(
        Run.of_job(order["job"]),
        Road(order["road"]),
        [(latitude, longitude) for latitude, longitude in order["points"]],
        seconds=seconds,
        day=day,
        **({"cached": RenewalSlice.decode(**order["cached"])} if "cached" in order else {}),
    )
    return {
        **({"renewal": content.renewal.encoded()} if content.renewal else {}),
        "published_at": str(content.published_at),
        "first_seen_at": first_seen_at.isoformat(),
        "downloaded_bytes": downloaded_bytes,
        "layout": dict(content.layout)
        | {"shape": list(content.values.shape), "per_unit": content.per_unit},
        "content": b64encode(packed(content.values, content.per_unit)).decode(),
    }
