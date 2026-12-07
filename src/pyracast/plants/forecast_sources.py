from datetime import datetime
from typing import cast

from pyracast.forecasts.composition import (
    ForecastComposition,
    ForecastVintage,
    compose_forecasts,
)
from pyracast.forecasts.models import ForecastSnapshot
from pyracast.forecasts.sources import snapshot_rows


def compose_snapshots(
    snapshots: list[ForecastSnapshot], start: datetime, end: datetime
) -> ForecastComposition:
    return compose_forecasts(
        [
            ForecastVintage(
                snapshot.pk,
                cast(datetime, snapshot.coverage_start),
                cast(datetime, snapshot.coverage_end),
                snapshot_rows(snapshot),
            )
            for snapshot in snapshots
        ],
        start,
        end,
    )
