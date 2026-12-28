from collections.abc import Callable
from datetime import datetime
from functools import lru_cache
from threading import Thread, current_thread

from pyracast.hosted_weather.selection import held_named_runs
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.public_store.child import point_answer, read_runs_apart
from pyracast.openmeteo.series import Model, Point

from .morning_schedule import waiting_store_points


@lru_cache(maxsize=2 * len(Model))
def _answers(
    worker: Thread, check: datetime, model: Model, run: datetime, hours: int
) -> dict[Point, dict[str, object]]:
    return {}


def read_waiting_run(
    model: Model,
    point: Point,
    run: datetime,
    hours: int,
    remaining: Callable[[], float],
    *,
    reference: datetime,
    check: datetime,
    now: Callable[[], datetime],
) -> dict[str, object]:
    held = _answers(current_thread(), check, model, run, hours)
    if point not in held:
        sampled = now()
        others = waiting_store_points(reference, check, sampled, point)
        candidates = tuple(other for other in others if other not in held)
        already = (
            held_named_runs(((model, run),), candidates, sampled).get((model, run), ())
            if candidates
            else ()
        )
        points = (point, *(other for other in candidates if other not in already))
        seconds = remaining() * (2 / 3 if len(points) > 1 else 1 / 2)
        if seconds <= 0:
            raise OpenMeteoError("provider_request_failed", retryable=True)
        try:
            answers = read_runs_apart(model, points, run, hours, seconds)
        except OpenMeteoError as error:
            held.update({other: {"failure": error.code} for other in points[1:]})
            raise
        held.update(zip(points, answers, strict=True))
    return point_answer(held.pop(point))
