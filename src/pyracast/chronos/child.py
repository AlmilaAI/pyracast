import io
import logging
import subprocess
import sys
from enum import StrEnum

import numpy as np
from django.conf import settings

from .network import HOURS_AHEAD
from .weights import Floats

# Isolated: neither the environment nor the working directory changes what it runs.
PROGRAM = (sys.executable, "-I", "-m", __package__)
NO_WEIGHTS_STATUS = 3
_ENVIRONMENT = {"OPENBLAS_NUM_THREADS": "1", "MALLOC_ARENA_MAX": "2"}
_NUMBER = np.dtype("<f4")
logger = logging.getLogger(__name__)


class Fault(StrEnum):
    TOO_LATE = "too_late"
    LOST = "lost"
    NO_WEIGHTS = "no_weights"
    NOT_FINITE = "not_finite"


class ChronosError(Exception):
    def __init__(self, fault: Fault) -> None:
        super().__init__(fault.value)
        self.fault = fault


def ask(series: Floats, seconds: float) -> Floats:
    """`median_ahead`, by a process of its own, which can neither outlast nor outgrow the worker."""
    order = io.BytesIO()
    np.save(order, series)
    try:
        child = subprocess.run(  # noqa: S603 -- our own module; the numbers go in as bytes.
            PROGRAM,
            input=order.getvalue(),
            capture_output=True,
            env={**_ENVIRONMENT, "PYRACAST_CHRONOS_WEIGHTS": settings.PYRACAST_CHRONOS_WEIGHTS},
            timeout=seconds,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise _failed(Fault.TOO_LATE) from None
    except OSError as error:
        raise _failed(Fault.LOST, reason=type(error).__name__) from None
    if child.returncode:
        fault = Fault.NO_WEIGHTS if child.returncode == NO_WEIGHTS_STATUS else Fault.LOST
        last_words = child.stderr.decode(errors="replace").strip().rpartition("\n")[2]
        raise _failed(fault, child.returncode, last_words)
    if len(child.stdout) != HOURS_AHEAD * _NUMBER.itemsize:
        raise _failed(Fault.LOST, reason=f"{len(child.stdout)} bytes")
    answer = np.frombuffer(child.stdout, _NUMBER)
    if not np.isfinite(answer).all():
        raise _failed(Fault.NOT_FINITE)
    return answer


def _failed(fault: Fault, status: int | None = None, reason: str = "") -> ChronosError:
    logger.warning("chronos_failed fault=%s status=%s reason=%s", fault, status, reason[:200])
    return ChronosError(fault)
