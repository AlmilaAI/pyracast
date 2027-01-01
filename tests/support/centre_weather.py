"""Invented runs of the weather centres: clear sky with a share for each day."""

from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime, timedelta
from functools import cache

import numpy as np
from django.db.models import Max

from pyracast.forecast_method.contract import FloatArray, Site
from pyracast.hosted_weather.points import rounded_point
from pyracast.shared_correction.centre_light import CentreWeather, HourSky, MetOfficeLight
from pyracast.weather_centres import point_history
from pyracast.weather_centres.models import CentreRun, Gap
from pyracast.weather_centres.reading.content import EAST, NORTH, SOUTH, WEST
from pyracast.weather_centres.runs import (
    HISTORY_DAYS,
    ROADS,
    Run,
    Source,
    cloud_run,
    ensemble_run,
    morning_run,
    weathernext_runs,
)
from pyracast.weather_centres.schedule import FIRST_DELAY
from pyracast.weather_centres.values import digest, packed

DAY = timedelta(days=1)
type Share = Callable[[date], float]


@cache
def _clear_day(site: Site, day: date) -> FloatArray:
    return HourSky.over(site, np.array([day], "datetime64[s]")).clear


def cloud_of(day: date) -> float:
    return 0.45 + 0.5 * ((day.toordinal() * 7) % 10) / 10


def weather_hour(
    site: Site, start: datetime, factor: float
) -> tuple[float, float, float, float, float]:
    """GHI, DNI, DHI, temperature and wind of an hour under the same clouds."""
    at = start.astimezone(UTC)
    share = min(cloud_of(at.date()) * factor, 1.0)
    clear = float(_clear_day(site, at.date())[at.hour])
    return clear * share, 700 * share * (clear > 0), 0.3 * clear * share, 10.0, 3.0


def ensemble_light(site: Site, day: date, share: float) -> FloatArray:
    """W/m² of five blocks of three hours from 03 UTC by ten members."""
    blocks = _clear_day(site, day).reshape(8, 3).mean(axis=1)[1:6]
    light: FloatArray = blocks[:, None] * share * np.linspace(0.9, 1.1, 10)
    return light


def met_office_light(site: Site, day: date, share: float) -> MetOfficeLight:
    total = _clear_day(site, day)[3:18] * share
    return MetOfficeLight(total, 0.6 * total, at_the_stamp=False)


def weathernext_light(site: Site, day: date, share: float) -> FloatArray:
    light: FloatArray = _clear_day(site, day) * share
    return light


def centre_weather(site: Site, days: Iterable[date], share: Share = cloud_of) -> CentreWeather:
    held = tuple(days)
    return CentreWeather(
        {day: ensemble_light(site, day, share(day)) for day in held},
        {day: met_office_light(site, day, share(day)) for day in held},
        {held[-1]: np.full((3, 24), 40.0)},
    )


def _axis(first: float, last: float, step: float) -> dict[str, float]:
    return {"first": first, "step": step, "count": round((last - first) / step) + 1}


def _row(run: Run, values: FloatArray, layout: dict[str, object], per_unit: int) -> CentreRun:
    content = packed(values, per_unit)
    published_at = run.starts_at + FIRST_DELAY[run.source]
    return CentreRun(
        source=run.source,
        starts_at=run.starts_at,
        day=run.day,
        road=ROADS[run.source][0].value,
        published_at=published_at,
        first_seen_at=published_at + timedelta(minutes=1),
        read_at=published_at + timedelta(minutes=2),
        layout={**layout, "shape": list(values.shape), "per_unit": per_unit},
        sha256=digest(content),
        content=content,
    )


def _over_the_box(light: FloatArray) -> tuple[FloatArray, dict[str, object]]:
    axes = {"latitudes": _axis(SOUTH, NORTH, 0.5), "longitudes": _axis(WEST, EAST, 0.5)}
    shape = (*light.shape, axes["latitudes"]["count"], axes["longitudes"]["count"])
    return np.broadcast_to(light[..., None, None], shape), dict(axes)


def stored_run(site: Site, run: Run, share: float) -> CentreRun:
    if run.source == Source.CLOUD_LAYERS:
        point = rounded_point(site.latitude, site.longitude)
        instants = list(range(-3, 22))
        layout: dict[str, object] = {
            "points": [[point.latitude, point.longitude]],
            "instants_utc": instants,
        }
        return _row(run, np.full((1, 3, len(instants)), 40.0), layout, 1)
    if run.source == Source.WEATHERNEXT:
        point = rounded_point(site.latitude, site.longitude)
        layout = {
            "points": [[point.latitude, point.longitude]],
            "hours_end_utc": list(range(1, 25)),
        }
        return _row(run, weathernext_light(site, run.day, share)[None], layout, 1)
    if run.source == Source.ENSEMBLE:
        values, layout = _over_the_box(ensemble_light(site, run.day, share))
        return _row(run, values, layout, 16)
    light = met_office_light(site, run.day, share)
    values, layout = _over_the_box(np.stack([light.total, light.direct]))
    return _row(run, values, layout | {"light_is": "mean_of_the_hour_from_the_stamp"}, 16)


def keep(site: Site, *runs: Run, share: Share = cloud_of) -> list[CentreRun]:
    return CentreRun.objects.bulk_create([stored_run(site, run, share(run.day)) for run in runs])


def light_for_today(site: Site, run: Run, share: float) -> CentreRun:
    """What a run of Met Office says of the day before its own."""
    row = stored_run(site, Run(run.source, run.starts_at - DAY), share)
    row.starts_at = run.starts_at
    row.published_at = run.starts_at + FIRST_DELAY[run.source]
    row.first_seen_at = row.published_at + timedelta(minutes=1)
    row.read_at = row.published_at + timedelta(minutes=2)
    return row


def keep_history(site: Site, first: date, last: date) -> None:
    """Both sources of light for every day and the clouds of the last."""
    days = [first + offset * DAY for offset in range((last - first).days + 1)]
    keep(site, *(ensemble_run(day) for day in days), *(morning_run(day) for day in days))
    keep(site, cloud_run(last))


def keep_point_history_gaps(
    latitude: float, longitude: float, now: datetime, *, without_clouds: date | None = None
) -> None:
    point = rounded_point(latitude, longitude)
    latest_part = {
        (source, starts_at): part
        for source, starts_at, part in CentreRun.objects.filter(
            source__in=point_history.POINT_SOURCES, day__lte=now.date()
        )
        .values("source", "starts_at")
        .annotate(part_number=Max("part"))
        .values_list("source", "starts_at", "part_number")
    }
    rows = []
    for offset in range(HISTORY_DAYS):
        day = now.date() - offset * DAY
        for run in (cloud_run(day), *weathernext_runs(day)):
            if run.source == Source.CLOUD_LAYERS and day == without_clouds:
                continue
            rows.append(
                CentreRun(
                    source=run.source,
                    starts_at=run.starts_at,
                    part=latest_part.get((run.source, run.starts_at), -1) + 1,
                    day=day,
                    read_at=now,
                    gap=Gap.MISSING,
                    layout={"points": [[point.latitude, point.longitude]]}
                    if run.source == Source.CLOUD_LAYERS
                    else {"archive_gap": True},
                )
            )
    CentreRun.objects.bulk_create(rows)
