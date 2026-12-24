import json
import logging
import subprocess
import sys
from collections.abc import Mapping, Sequence
from datetime import datetime

from pyracast.background.deadlines import HTTP_BODY_SECONDS

from ..client import OpenMeteoError
from ..series import Model, Point

# Loading the program and decoding after the last byte come on top of the reader's own limit.
CHILD_SECONDS = HTTP_BODY_SECONDS + 10
# The service may hold a run that its store lacks, so this is no evidence of absence.
NOT_READY = "provider_run_not_ready"
# Isolated: neither the environment nor the working directory changes what it runs.
PROGRAM = (sys.executable, "-I", "-m", __package__)
_ENVIRONMENT = {"OPENBLAS_NUM_THREADS": "1", "MALLOC_ARENA_MAX": "2"}
logger = logging.getLogger(__name__)


def read_run_apart(
    model: Model, point: Point, run: datetime, hours: int, seconds: float = CHILD_SECONDS
) -> dict[str, object]:
    """One named run, read by a process of its own: damaged bytes can crash the file decoder."""
    order = {
        "model": model.value,
        "latitude": point.latitude,
        "longitude": point.longitude,
        "run": run.isoformat(),
        "hours": hours,
    }
    return answer_apart(PROGRAM, order, min(seconds, CHILD_SECONDS))


def answer_apart(
    program: Sequence[str], order: Mapping[str, object], seconds: float
) -> dict[str, object]:
    try:
        child = subprocess.run(  # noqa: S603 -- our own module; the order goes in as JSON.
            program,
            input=json.dumps(order).encode(),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=_ENVIRONMENT,
            timeout=seconds,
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
