from collections.abc import Generator
from contextlib import closing
from datetime import date, datetime
from typing import cast

from pyracast.connections.models import SiteBinding
from pyracast.forecasts.actuals import first_complete_actuals, single_snapshot_actual_queryset
from pyracast.forecasts.models import ForecastSnapshot
from pyracast.irradiance import local_day_bounds

HISTORY_SELECTION_POLICY = "native-then-authorized-scale-complete-actuals-v4"


def select_actual_snapshot(
    binding: SiteBinding, target_date: date, as_of: datetime
) -> ForecastSnapshot | None:
    start, end = local_day_bounds(target_date, binding.timezone)
    candidates = cast(
        Generator[ForecastSnapshot],
        single_snapshot_actual_queryset(
            (binding,), start, end, collected_from=end, as_of=as_of
        ).iterator(),
    )
    # A cursor the garbage collector closes during another query of the connection deadlocks.
    with closing(candidates):
        return first_complete_actuals(candidates, target_date, binding.timezone)
