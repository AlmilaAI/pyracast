import json
import logging
import resource
import subprocess
import sys
from datetime import datetime

from pyracast.background.deadlines import HTTP_BODY_SECONDS

from ..client import OpenMeteoError
from ..series import Model, Point
from .named_run import read_named_run
from .objects import ADDRESS, store_client

# Loading the program and decoding after the last byte come on top of the reader's own limit.
CHILD_SECONDS = HTTP_BODY_SECONDS + 10
CHILD_MEMORY_BYTES = 512 * 1024 * 1024
_ENVIRONMENT = {"OPENBLAS_NUM_THREADS": "1", "MALLOC_ARENA_MAX": "2"}
logger = logging.getLogger(__name__)


def read_run_apart(
    model: Model, point: Point, run: datetime, hours: int, *, address: str = ADDRESS
) -> dict[str, object]:
    """One named run, read by a process of its own: damaged bytes can crash the file decoder."""
    order = {
        "address": address,
        "model": model.value,
        "latitude": point.latitude,
        "longitude": point.longitude,
        "run": run.isoformat(),
        "hours": hours,
    }
    try:
        child = subprocess.run(
            [sys.executable, "-I", "-m", __package__],
            input=json.dumps(order).encode(),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=_ENVIRONMENT,
            timeout=CHILD_SECONDS,
            check=True,
        )
    except (subprocess.SubprocessError, OSError) as error:
        logger.warning(
            "weather_store_reader_lost reason=%s status=%s",
            type(error).__name__,
            getattr(error, "returncode", None),
        )
        raise OpenMeteoError("provider_request_failed", retryable=True) from None
    answer: dict[str, object] = json.loads(child.stdout)
    if "failure" in answer:
        raise OpenMeteoError(str(answer["failure"]), retryable=True)
    return answer


def main() -> None:
    for kind, limit in (
        (resource.RLIMIT_AS, CHILD_MEMORY_BYTES),
        (resource.RLIMIT_CPU, CHILD_SECONDS),
        (resource.RLIMIT_CORE, 0),
    ):
        resource.setrlimit(kind, (limit, limit))
    order = json.load(sys.stdin)
    try:
        with store_client(order["address"]) as client:
            answer = read_named_run(
                client,
                Model(order["model"]),
                Point(order["latitude"], order["longitude"]),
                datetime.fromisoformat(order["run"]),
                order["hours"],
            )
    except OpenMeteoError as error:
        answer = {"failure": error.code}
    json.dump(answer, sys.stdout)
