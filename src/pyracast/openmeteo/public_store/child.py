import json
import logging
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import cast

from pyracast.background.child import program, run_child
from pyracast.background.deadlines import HTTP_BODY_SECONDS

from ..client import OpenMeteoError
from ..series import Model, Point

# Loading the program and decoding after the last byte come on top of the reader's own limit.
CHILD_SECONDS = HTTP_BODY_SECONDS + 10
MAX_BATCH_POINTS = 200
# Runs that one reader is given at a time; they share its connections, its memory and its limits.
RUNS_SIDE_BY_SIDE = 16
# The service may hold a run that its store lacks, so this is no evidence of absence.
NOT_READY = "provider_run_not_ready"
# The steps that came along give no weather; the store beside them did its part.
HELD_UNUSABLE = "held_run_unusable"
PROGRAM = program(__package__)
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class HeldSteps:
    """A run's own steps at the cells around a point, which need not be read from the store.

    `steps` holds each of the store's variables by row, column and step from the run on.
    """

    row: int
    column: int
    steps: Mapping[str, list[list[list[float]]]]
    # Whose files they are from.
    host: str


def read_run_apart(
    model: Model, point: Point, run: datetime, hours: int, seconds: float = CHILD_SECONDS
) -> dict[str, object]:
    return point_answer(read_runs_apart(model, (point,), run, hours, seconds)[0])


def read_runs_apart(
    model: Model, points: Sequence[Point], run: datetime, hours: int, seconds: float
) -> list[dict[str, object]]:
    order = {"runs": [_order(model, points, run, hours)]}
    answer = answer_apart(PROGRAM, order, min(seconds, CHILD_SECONDS))
    (read,) = cast("list[dict[str, object]]", answer["runs"])
    return cast("list[dict[str, object]]", point_answer(read)["points"])


def read_many_runs_apart(
    point: Point,
    runs: Sequence[tuple[Model, datetime]],
    hours: int,
    seconds: float,
    held: Mapping[tuple[Model, datetime], HeldSteps] = MappingProxyType({}),
) -> list[dict[str, object]]:
    """One point's answer from each run, by one reader; `point_answer` raises what a run lacks."""
    order = {
        "runs": [
            _order(model, (point,), run, hours) | _held(held.get((model, run)))
            for model, run in runs
        ]
    }
    answer = answer_apart(PROGRAM, order, min(seconds, CHILD_SECONDS))
    return [
        read if "failure" in read else cast("list[dict[str, object]]", read["points"])[0]
        for read in cast("list[dict[str, object]]", answer["runs"])
    ]


def _order(model: Model, points: Sequence[Point], run: datetime, hours: int) -> dict[str, object]:
    return {
        "model": model.value,
        "points": [(point.latitude, point.longitude) for point in points],
        "run": run.isoformat(),
        "hours": hours,
    }


def _held(steps: HeldSteps | None) -> dict[str, object]:
    if steps is None:
        return {}
    return {"held": {"row": steps.row, "column": steps.column, "steps": steps.steps}}


def point_answer(answer: dict[str, object]) -> dict[str, object]:
    if "failure" in answer:
        status = answer.get("status_code")
        retry_after = answer.get("retry_after_seconds")
        raise OpenMeteoError(
            str(answer["failure"]),
            retryable=True,
            status_code=status if isinstance(status, int) else None,
            retry_after_seconds=retry_after if isinstance(retry_after, int) else None,
        )
    return answer


def answer_apart(
    program_args: Sequence[str], order: Mapping[str, object], seconds: float
) -> dict[str, object]:
    try:
        child = run_child(program_args, json.dumps(order).encode(), seconds)
        child.check_returncode()
    except (subprocess.SubprocessError, OSError) as error:
        logger.warning(
            "weather_store_reader_lost reason=%s status=%s",
            type(error).__name__,
            getattr(error, "returncode", None),
        )
        raise OpenMeteoError("provider_request_failed", retryable=True) from None
    return point_answer(json.loads(child.stdout))
