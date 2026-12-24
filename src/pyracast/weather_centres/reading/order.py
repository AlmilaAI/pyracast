"""What the reading process does with its order."""

from base64 import b64encode
from datetime import UTC, datetime
from time import monotonic, sleep
from typing import Any

from pyracast.openmeteo.client import OpenMeteoError

from ..runs import Road, Run
from ..values import packed
from .content import LateRunError
from .roads import read_run

PAUSE_SECONDS = 3


def answered(order: dict[str, Any]) -> dict[str, object]:
    """The run's values, or why there are none; with ``wait`` it asks until its time is up."""
    until = monotonic() + order["seconds"]
    while True:
        try:
            return _read(order, until - monotonic())
        except LateRunError as late:
            return {"late": late.published_at.isoformat()}
        except OpenMeteoError as error:
            if not order["wait"] or until - monotonic() <= PAUSE_SECONDS:
                return {"failure": error.code}
        sleep(PAUSE_SECONDS)


def _read(order: dict[str, Any], seconds: float) -> dict[str, object]:
    first_seen_at = datetime.now(UTC)
    content, downloaded_bytes = read_run(
        Run.of_job(order["job"]),
        Road(order["road"]),
        [(latitude, longitude) for latitude, longitude in order["points"]],
        by=datetime.fromisoformat(order["by"]),
        seconds=seconds,
    )
    return {
        "published_at": str(content.published_at),
        "first_seen_at": first_seen_at.isoformat(),
        "downloaded_bytes": downloaded_bytes,
        "layout": dict(content.layout)
        | {"shape": list(content.values.shape), "per_unit": content.per_unit},
        "content": b64encode(packed(content.values, content.per_unit)).decode(),
    }
