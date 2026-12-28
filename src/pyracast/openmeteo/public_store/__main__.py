import json
import sys
import threading
from datetime import datetime

from pyracast.background.child import limit_child
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.public_store.child import CHILD_SECONDS
from pyracast.openmeteo.public_store.named_run import BATCH_STREAMS, read_named_runs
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


try:
    points = [Point(*point) for point in order["points"]]
    with store_client(connections=BATCH_STREAMS) as client:
        answers = read_named_runs(
            client,
            Model(order["model"]),
            points,
            datetime.fromisoformat(order["run"]),
            order["hours"],
        )
except OpenMeteoError as error:
    json.dump(_failure(error), sys.stdout)
else:
    json.dump(
        {
            "points": [
                _failure(answer) if isinstance(answer, OpenMeteoError) else answer
                for answer in answers
            ]
        },
        sys.stdout,
    )
