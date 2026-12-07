from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta

from pyracast.openmeteo.series import Model

LEADING_GAP: Mapping[Model, timedelta] = {
    Model.ICON_GLOBAL: timedelta(),
    Model.GFS_GLOBAL: timedelta(),
    Model.ECMWF_IFS025: timedelta(hours=1),
    Model.ECMWF_AIFS025_SINGLE: timedelta(hours=3),
}
SETTLED_AFTER = timedelta(hours=24)


def _unsettled(run_time: datetime, fetched_at: datetime) -> bool:
    return fetched_at - run_time < SETTLED_AFTER


def recovery_window_open(run_time: datetime, fetched_at: datetime, *, before: datetime) -> bool:
    return fetched_at < before and _unsettled(run_time, fetched_at)


def awaits_completion(
    model: Model,
    run_time: datetime,
    fetched_at: datetime,
    missing_daylight: Iterable[datetime],
    *,
    before: datetime,
) -> bool:
    return recovery_window_open(run_time, fetched_at, before=before) and _has_fillable_daylight(
        model, run_time, missing_daylight
    )


def can_complete(
    model: Model,
    run_time: datetime,
    fetched_at: datetime,
    missing_daylight: Iterable[datetime],
) -> bool:
    return _unsettled(run_time, fetched_at) and _has_fillable_daylight(
        model, run_time, missing_daylight
    )


def _has_fillable_daylight(
    model: Model, run_time: datetime, missing_daylight: Iterable[datetime]
) -> bool:
    first = run_time + LEADING_GAP[model]
    end = run_time + timedelta(hours=72)
    return any(first <= hour < end for hour in missing_daylight)
