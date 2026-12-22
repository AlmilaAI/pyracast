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


def can_complete(
    model: Model,
    run_time: datetime,
    fetched_at: datetime,
    missing_daylight: Iterable[datetime],
) -> bool:
    if fetched_at - run_time >= SETTLED_AFTER:
        return False
    first = run_time + LEADING_GAP[model]
    end = run_time + timedelta(hours=72)
    return any(first <= hour < end for hour in missing_daylight)
