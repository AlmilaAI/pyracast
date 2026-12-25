"""The stored runs of the weather centres at a plant, as the forecast of one day reads them."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from hashlib import sha256
from typing import Any

import numpy as np

from pyracast.forecast_method.contract import FloatArray, Site
from pyracast.hosted_weather.points import rounded_point
from pyracast.shared_correction.centre_light import CentreWeather, MetOfficeLight
from pyracast.stored_data import decoding
from pyracast.weather_centres.models import CentreRun
from pyracast.weather_centres.reads import clouds_at, light_at, runs_by_day
from pyracast.weather_centres.runs import Source

# Cells around the plant's own whose mean is its light: one cell of ten kilometres misses clouds.
_MET_OFFICE_RING = 2
_AT_ONCE = 20


@dataclass(frozen=True)
class CentreReading:
    weather: CentreWeather
    pins: dict[str, object]


def _runs_for(first: date, day: date, known_at: datetime) -> list[CentreRun]:
    """No forecast waits for a run. The clouds are read for the day itself."""
    return [
        *runs_by_day(Source.ENSEMBLE, first, day, known_at).values(),
        *runs_by_day(Source.MET_OFFICE, first, day, known_at).values(),
        *runs_by_day(Source.CLOUD_LAYERS, day, day, known_at).values(),
    ]


def _pinned_runs(ids: list[int]) -> list[CentreRun]:
    held = CentreRun.objects.defer("content").in_bulk(ids)
    runs = []
    for number in ids:
        with decoding("centre_run", number):
            runs.append(held[number])
    return runs


def _pins(runs: Iterable[CentreRun], day: date) -> dict[str, object]:
    held = sorted(runs, key=lambda run: run.pk)
    lines = "".join(f"{run.pk}:{run.sha256}\n" for run in held)
    return {
        "ids": [run.pk for run in held],
        "sha256": sha256(lines.encode()).hexdigest(),
        "target": {
            Source(run.source).name.lower(): {
                "id": run.pk,
                "starts_at": run.starts_at.isoformat(),
                "road": run.road,
                "sha256": run.sha256,
            }
            for run in held
            if run.day == day
        },
    }


def _met_office_light(run: CentreRun, site: Site) -> MetOfficeLight:
    total, direct = light_at(run, site.latitude, site.longitude, ring=_MET_OFFICE_RING)
    return MetOfficeLight(total, direct, run.layout["light_is"] == "at_the_stamp")


def _cloud_cover(run: CentreRun, site: Site) -> FloatArray | None:
    """By layer and hour of the day; an hour takes the instant it ends at."""
    point = rounded_point(site.latitude, site.longitude)  # as the weather points are kept
    clouds = clouds_at(run, point.latitude, point.longitude)
    if clouds is None:
        return None
    ends = np.array(run.layout["instants_utc"])
    hours = np.full((len(clouds), 24), np.nan)
    inside = (ends >= 1) & (ends <= 24)
    hours[:, ends[inside] - 1] = clouds[:, inside]
    return hours


def read_centre(
    site: Site,
    first: date,
    day: date,
    *,
    known_at: datetime,
    pinned: Mapping[str, Any] | None = None,
) -> CentreReading:
    """The newest runs that had come by `known_at` for the days from `first` until `day`, or those
    that an issue recorded."""
    runs = _runs_for(first, day, known_at) if pinned is None else _pinned_runs(pinned["ids"])
    ensemble, met_office, clouds = {}, {}, {}
    # With their values the runs of a year are a hundred megabytes.
    held = CentreRun.objects.filter(pk__in=[run.pk for run in runs])
    for run in held.iterator(chunk_size=_AT_ONCE):
        with decoding("centre_run", run.pk):
            match Source(run.source):
                case Source.ENSEMBLE:
                    ensemble[run.day] = light_at(run, site.latitude, site.longitude)
                case Source.MET_OFFICE:
                    met_office[run.day] = _met_office_light(run, site)
                case Source.CLOUD_LAYERS if (cover := _cloud_cover(run, site)) is not None:
                    clouds[run.day] = cover
    return CentreReading(CentreWeather(ensemble, met_office, clouds), _pins(runs, day))
