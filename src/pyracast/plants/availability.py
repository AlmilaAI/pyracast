from collections.abc import Sequence
from datetime import date, datetime
from typing import Any

from pyracast.forecasts.actuals import select_archived_actual_source
from pyracast.forecasts.models import ForecastSnapshot
from pyracast.forecasts.sources import snapshot_rows
from pyracast.plants.capacity import Row, capacity_rows, in_force, latest_capacity, local_day
from pyracast.plants.models import PlantConfiguration
from pyracast.plants.numerics import PowerInterval
from pyracast.plants.transfer import reference_power_mw, transfer_model


def reference_intervals(
    configuration: PlantConfiguration,
    day: date,
    as_of: datetime,
    *,
    rows: tuple[Row, ...] | None = None,
) -> tuple[PowerInterval, ...]:
    source = select_archived_actual_source(configuration.binding, day, as_of)
    if source is None:
        return ()
    if rows is None:
        revision = latest_capacity(configuration.plant_id, as_of=as_of)
        rows = capacity_rows(revision) if revision is not None else ()
    return actual_power_intervals(
        source.snapshot,
        configuration,
        model_version=transfer_model(configuration, None, rows),
        source_intervals=source.intervals,
        rows=rows,
    )


def actual_power_intervals(
    snapshot: ForecastSnapshot,
    configuration: PlantConfiguration,
    *,
    model_version: str,
    source_intervals: Sequence[dict[str, Any]] | None = None,
    rows: tuple[Row, ...] | None = None,
) -> tuple[PowerInterval, ...]:
    if rows is None:
        revision = latest_capacity(configuration.plant_id, as_of=snapshot.collected_at)
        rows = capacity_rows(revision) if revision is not None else ()
    result = []
    for row in snapshot_rows(snapshot) if source_intervals is None else source_intervals:
        power = row.get("power_kw")
        if power is None or power < 0:
            continue
        start = datetime.fromisoformat(row["start"])
        end = datetime.fromisoformat(row["end"])
        capacity = in_force(rows, local_day(start, configuration.timezone))
        if capacity is None:
            continue
        result.append(
            PowerInterval(
                start,
                end,
                reference_power_mw(
                    configuration,
                    start,
                    end,
                    power,
                    model_version=model_version,
                    dc_capacity_mw=capacity.dc_capacity_mw,
                    rows=rows,
                ),
            )
        )
    return tuple(sorted(result, key=lambda interval: interval.start))
