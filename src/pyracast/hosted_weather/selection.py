from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import TypedDict

import numpy as np

from pyracast.forecast_method.contract import Site
from pyracast.forecast_method.sun import daylight_hours
from pyracast.openmeteo.access import Mode
from pyracast.openmeteo.series import Model, Point

from .completeness import awaits_completion, recovery_window_open
from .models import HostedRun
from .plan import HistoryItem
from .points import coordinate_decimal


def _missing_daylight(row: HostedRun, point: Point) -> Iterator[datetime]:
    missing = tuple(
        row.first_hour + timedelta(hours=index)
        for index, values in enumerate(
            zip(row.ghi, row.dni, row.dhi, row.temperature_2m, strict=True)
        )
        if None in values
    )
    if missing:
        site = Site(point.latitude, point.longitude, row.elevation_m)
        epochs = np.array([int(hour.timestamp()) for hour in missing], dtype="datetime64[s]")
        for hour, sun_up in zip(missing, daylight_hours(site, epochs), strict=True):
            if sun_up:
                yield hour


def _next_version(row: HostedRun, point: Point, before: datetime) -> int | None:
    if row.run_time is not None and awaits_completion(
        Model(row.model), row.run_time, row.fetched_at, _missing_daylight(row, point), before=before
    ):
        return row.version + 1
    return None


def pending_items(
    plan: tuple[HistoryItem, ...], point: Point, mode: Mode, before: datetime
) -> list[tuple[HistoryItem, int]]:
    if not plan:
        return []
    keys = {(item.model, item.kind, item.window.start) for item in plan}
    hours = [item.window.start for item in plan]
    run_key = ("model", "kind", "first_hour")
    rows = (
        HostedRun.objects.filter(
            latitude=coordinate_decimal(point.latitude),
            longitude=coordinate_decimal(point.longitude),
            mode=mode,
            first_hour__range=(min(hours), max(hours)),
        )
        .order_by(*run_key, "-version")
        .distinct(*run_key)
        .only(*run_key, "version", "run_time", "fetched_at")
    )
    held: dict[tuple[str, str, datetime], int | None] = {}
    eligible_ids: list[int] = []
    for row in rows.iterator(chunk_size=100):
        key = (row.model, row.kind, row.first_hour)
        if key not in keys:
            continue
        held[key] = None
        if row.run_time is not None and recovery_window_open(
            row.run_time, row.fetched_at, before=before
        ):
            eligible_ids.append(row.pk)
    eligible = HostedRun.objects.filter(pk__in=eligible_ids).only(
        *run_key,
        "version",
        "run_time",
        "fetched_at",
        "elevation_m",
        "ghi",
        "dni",
        "dhi",
        "temperature_2m",
    )
    for row in eligible.iterator(chunk_size=100):
        held[row.model, row.kind, row.first_hour] = _next_version(row, point, before)
    return [
        (item, version)
        for item in plan
        if (version := held.get((item.model, item.kind, item.window.start), 1)) is not None
    ]


class SetAsideEntry(TypedDict, total=False):
    recovered_at: str
    deferred_until: str
    recheck_at: str


def history_item_key(item: HistoryItem) -> str:
    first_hour = item.window.start.astimezone(UTC)
    return f"{item.model}/{item.kind}/{first_hour.isoformat()}"


def marker_time(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value)
