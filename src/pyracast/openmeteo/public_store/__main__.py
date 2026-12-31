import json
import sys
import threading
from datetime import datetime

from pyracast.background.child import limit_child
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.public_store.child import CHILD_SECONDS
from pyracast.openmeteo.public_store.named_run import (
    MANY_RUNS_STREAMS,
    HeldCells,
    PointAnswer,
    RunOrder,
    read_orders,
)
from pyracast.openmeteo.public_store.objects import store_client
from pyracast.openmeteo.series import Model, Point

# A reading takes 0.3 GB of address space, of which about 100 MB are in use.
_ADDRESS_SPACE_BYTES = 512 * 1024 * 1024

limit_child(address_space_bytes=_ADDRESS_SPACE_BYTES, cpu_seconds=CHILD_SECONDS)
# The default Linux stacks alone would exceed the address-space limit.
threading.stack_size(512 * 1024)
order = json.load(sys.stdin)


def _failure(error: OpenMeteoError) -> dict[str, object]:
    payload: dict[str, object] = {"failure": error.code}
    if error.status_code is not None:
        payload["status_code"] = error.status_code
    if error.retry_after_seconds is not None:
        payload["retry_after_seconds"] = error.retry_after_seconds
    return payload


def _points(answer: list[PointAnswer] | OpenMeteoError) -> dict[str, object]:
    if isinstance(answer, OpenMeteoError):
        return _failure(answer)
    return {
        "points": [
            _failure(point) if isinstance(point, OpenMeteoError) else point for point in answer
        ]
    }


runs = [
    RunOrder(
        Model(run["model"]),
        tuple(Point(*point) for point in run["points"]),
        datetime.fromisoformat(run["run"]),
        run["hours"],
        HeldCells(**run["held"]) if "held" in run else None,
    )
    for run in order["runs"]
]
with store_client(connections=MANY_RUNS_STREAMS) as client:
    json.dump({"runs": [_points(answer) for answer in read_orders(client, runs)]}, sys.stdout)
