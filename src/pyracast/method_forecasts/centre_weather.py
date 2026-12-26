"""The stored runs of the weather centres at a plant, as the forecast of one day reads them."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from functools import cached_property
from hashlib import sha256
from typing import Any

import numpy as np

from pyracast.forecast_method.contract import FloatArray, Site
from pyracast.hosted_weather.points import rounded_point
from pyracast.shared_correction.centre_light import DAY_HOURS, CentreWeather, MetOfficeLight
from pyracast.shared_correction.centre_version import CENTRE_VERSIONS
from pyracast.stored_data import decoding
from pyracast.weather_centres.models import CentreRun
from pyracast.weather_centres.reads import light_at, runs_by_day, values_at_point
from pyracast.weather_centres.runs import Source

# Cells around the plant's own whose mean is its light: one cell of ten kilometres misses clouds.
_MET_OFFICE_RING = 2
_AT_ONCE = 20
_SOURCES = (Source.ENSEMBLE, Source.MET_OFFICE, Source.CLOUD_LAYERS)


def sources_of(version: str) -> tuple[Source, ...]:
    """What a version reads; none where only a later release knows it."""
    known = CENTRE_VERSIONS.get(version)
    if known is None:
        return ()
    return (*_SOURCES, Source.WEATHERNEXT) if known.reads_last_days else _SOURCES


@dataclass(frozen=True)
class RecordedRuns:
    """The runs that an issue recorded, of the sources that its version reads."""

    ids: list[int]
    sources: tuple[Source, ...]

    @cached_property
    def _runs(self) -> list[CentreRun]:
        held = CentreRun.objects.defer("content").in_bulk(self.ids)
        runs = []
        for number in self.ids:
            with decoding("centre_run", number):
                runs.append(held[number])
        return runs

    def of(self, source: Source) -> list[CentreRun]:
        return [run for run in self._runs if run.source == source]


def _runs_for(
    source: Source,
    site: Site,
    first: date,
    day: date,
    known_at: datetime,
    *,
    include_bid: bool = False,
) -> list[CentreRun]:
    """No forecast waits for a run. The clouds are read for the day itself."""
    since = day if source == Source.CLOUD_LAYERS else first
    point = rounded_point(site.latitude, site.longitude)
    return list(
        runs_by_day(
            source,
            since,
            day,
            known_at,
            include_bid=include_bid,
            point=(point.latitude, point.longitude)
            if source in (Source.CLOUD_LAYERS, Source.WEATHERNEXT)
            else None,
        ).values()
    )


def pins_of(readings: Iterable[SourceReading], day: date) -> dict[str, object]:
    """The runs that an issue for the day records."""
    held = sorted((run for reading in readings for run in reading.runs), key=lambda run: run.pk)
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


def _at_the_point(run: CentreRun, site: Site, hours_end: str) -> FloatArray | None:
    """By hour of the day, the last axis of the values, whose hours end as the layout names."""
    point = rounded_point(site.latitude, site.longitude)  # as the weather points are kept
    values = values_at_point(run, point.latitude, point.longitude)
    if values is None:
        return None
    ends = np.array(run.layout[hours_end])
    hours = np.full((*values.shape[:-1], DAY_HOURS), np.nan)
    inside = (ends >= 1) & (ends <= DAY_HOURS)
    hours[..., ends[inside] - 1] = values[..., inside]
    return hours


def _at_the_plant(run: CentreRun, site: Site) -> FloatArray | MetOfficeLight | None:
    """None for a point that came after the reading."""
    match Source(run.source):
        case Source.ENSEMBLE:
            return light_at(run, site.latitude, site.longitude)
        case Source.MET_OFFICE:
            return _met_office_light(run, site)
        case Source.CLOUD_LAYERS:  # An hour takes the instant it ends at.
            return _at_the_point(run, site, "instants_utc")
    return _at_the_point(run, site, "hours_end_utc")


@dataclass(frozen=True)
class SourceReading:
    """The runs of one source, without their values until the plant's are asked for."""

    runs: list[CentreRun]
    site: Site

    @cached_property
    def by_day(self) -> Mapping[date, Any]:
        """What each day's run says at the plant."""
        by_day = {}
        # With their values the runs of a year are a hundred megabytes.
        held = CentreRun.objects.filter(pk__in=[run.pk for run in self.runs])
        for run in held.iterator(chunk_size=_AT_ONCE):
            with decoding("centre_run", run.pk):
                if (said := _at_the_plant(run, self.site)) is not None:
                    by_day[run.day] = said
        return by_day


def read_source(
    source: Source,
    site: Site,
    first: date,
    day: date,
    *,
    known_at: datetime,
    recorded: RecordedRuns | None = None,
    include_bid: bool = False,
) -> SourceReading:
    """The newest runs that had come by `known_at` for the days from `first` until `day`; those
    that an issue recorded where its version reads the source."""
    if recorded is not None and source in recorded.sources:
        runs = recorded.of(source)
    else:
        runs = _runs_for(source, site, first, day, known_at, include_bid=include_bid)
    return SourceReading(runs, site)


def centre_weather(readings: Mapping[Source, SourceReading]) -> CentreWeather:
    def by_day(source: Source) -> Mapping[date, Any]:
        return readings[source].by_day if source in readings else {}

    return CentreWeather(
        by_day(Source.ENSEMBLE),
        by_day(Source.MET_OFFICE),
        by_day(Source.CLOUD_LAYERS),
        by_day(Source.WEATHERNEXT),
    )
