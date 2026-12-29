"""The stored runs of the weather centres at a plant, as the forecast of one day reads them."""

from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from functools import cached_property
from hashlib import sha256
from typing import Any

import numpy as np

from pyracast.forecast_method.contract import Site
from pyracast.openmeteo.series import Point
from pyracast.regions.models import Region, approved_at_current_revision
from pyracast.shared_correction.centre_light import DAY_HOURS, CentreWeather, MetOfficeLight
from pyracast.shared_correction.centre_version import CENTRE_VERSIONS
from pyracast.stored_data import decoding
from pyracast.weather_centres.models import CentreRun
from pyracast.weather_centres.reads import (
    Place,
    RunValues,
    place_in_run,
    refresh_point_target,
    runs_by_day,
    stamp_versioned_run,
    versioned_runs,
)
from pyracast.weather_centres.runs import Source

from . import kept_light
from .kept_light import Light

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
        held = versioned_runs().defer("content").in_bulk(self.ids)
        runs = []
        for number in self.ids:
            with decoding("centre_run", number):
                runs.append(held[number])
        return runs

    def of(self, source: Source) -> list[CentreRun]:
        return [run for run in self._runs if run.source == source]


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


def _at_the_plant(row: RunValues, place: Place) -> Light | None:
    values = row.at(place)
    if values is None:
        return None
    run = row.run
    values.setflags(write=False)
    if run.source == Source.ENSEMBLE:
        return values
    if run.source == Source.MET_OFFICE:
        total, direct = values
        return MetOfficeLight(total, direct, run.layout["light_is"] == "at_the_stamp")
    # A cloud layer hour takes the instant it ends at.
    hours_end = "instants_utc" if run.source == Source.CLOUD_LAYERS else "hours_end_utc"
    ends = np.array(run.layout[hours_end])
    hours = np.full((*values.shape[:-1], DAY_HOURS), np.nan)
    inside = (ends >= 1) & (ends <= DAY_HOURS)
    hours[..., ends[inside] - 1] = values[..., inside]
    hours.setflags(write=False)
    return hours


@dataclass(frozen=True)
class SourceReading:
    """The runs of one source, without their values until the plant's are asked for. Those of a
    recorded issue are always read as they are stored."""

    runs: list[CentreRun]
    site: Site

    @cached_property
    def _point(self) -> Point:
        return Point(self.site.latitude, self.site.longitude)

    def _decode_stored_run(self, run: CentreRun) -> Iterator[tuple[RunValues, Place, Light]]:
        stamp_versioned_run(run)
        with decoding("centre_run", run.pk):
            row = RunValues(run)
            place = place_in_run(run, self._point)
            light = _at_the_plant(row, place)
        if light is not None:
            yield row, place, light

    def _refreshed_target(
        self, refresh: Callable[[], CentreRun | None]
    ) -> Iterator[tuple[RunValues, Place, Light]]:
        replacement = refresh()
        if replacement is None:
            return
        yield from self._decode_stored_run(replacement)

    def _stored(self, runs: list[CentreRun]) -> Iterator[tuple[RunValues, Place, Light]]:
        # With their values the runs of a year are a hundred megabytes.
        warm_checks: dict[int, tuple[CentreRun, Callable[[], CentreRun | None]]] = {
            run.id: (run, run.__dict__.pop("_warm_target_refresh"))
            for run in runs
            if "_warm_target_refresh" in run.__dict__
        }
        held = versioned_runs().filter(pk__in=[run.pk for run in runs])
        for run in held.iterator(chunk_size=_AT_ONCE):
            if (checked := warm_checks.pop(run.id, None)) is not None:
                expected, refresh = checked
                if (run.sha256, run.row_version) != (expected.sha256, expected.row_version):
                    yield from self._refreshed_target(refresh)
                    continue
                expected.content = None if run.content is None else bytes(run.content)
                expected.__dict__["_tx_has_writes"] = run.__dict__.get("_tx_has_writes", False)
                stamp_versioned_run(expected)
            yield from self._decode_stored_run(run)
        for _, refresh in warm_checks.values():
            yield from self._refreshed_target(refresh)

    @cached_property
    def by_day(self) -> Mapping[date, Any]:
        return {row.run.day: light for row, _, light in self._stored(self.runs)}


class _ChosenReading(SourceReading):
    """Of runs that the calculation chose itself: each is unpacked once in the process, for every
    plant."""

    @cached_property
    def by_day(self) -> Mapping[date, Any]:
        by_day: dict[date, Light] = {}
        missing = []
        for run in self.runs:
            with decoding("centre_run", run.pk):
                light = kept_light.get(run, place_in_run(run, self._point))
            if light is None:
                missing.append(run)
            else:
                by_day[run.day] = light
        if not missing:
            return by_day

        regions = Region.objects.active().filter(approved_at_current_revision())
        plants = regions.values_list("latitude", "longitude")
        for row, asked, light in self._stored(missing):
            by_day[row.run.day] = light
            places = {asked: light}
            for lat, lon in plants:
                try:
                    place = place_in_run(row.run, Point(lat, lon))
                    if place not in places and (other := _at_the_plant(row, place)) is not None:
                        places[place] = other
                except LookupError, TypeError, ValueError, ArithmeticError:
                    # A missing or damaged neighbour must not withhold this plant's forecast.
                    continue
            kept_light.keep(row.run, places)
        return by_day


def _has_warm_target_refresh(runs: Iterable[CentreRun]) -> bool:
    return any("_warm_target_refresh" in run.__dict__ for run in runs)


class _ReadingRuns(list[CentreRun]):
    """Run list of a chosen reading; a pending target refresh belongs only to its own day."""

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _ReadingRuns) and (
            _has_warm_target_refresh(self) or _has_warm_target_refresh(other)
        ):
            return self is other
        return super().__eq__(other)

    def __ne__(self, other: object) -> bool:
        return not self == other


def _replace_day_run(runs: list[CentreRun], day: date, replacement: CentreRun | None) -> None:
    kept = [run for run in runs if run.day != day]
    if replacement is not None:
        kept.append(replacement)
    runs[:] = kept


def _attach_warm_target_refresh(
    target_run: CentreRun,
    *,
    runs: list[CentreRun],
    source: Source,
    day: date,
    known_at: datetime,
    place: Point,
    include_bid: bool,
    include_today: bool,
    missing: set[date] | None,
) -> None:
    def refresh() -> CentreRun | None:
        winner = refresh_point_target(
            source,
            day,
            known_at,
            place,
            include_bid=include_bid,
            include_today=include_today,
            missing=missing,
        )
        _replace_day_run(runs, day, winner)
        return winner

    target_run.__dict__["_warm_target_refresh"] = refresh


def read_source(
    source: Source,
    site: Site,
    first: date,
    day: date,
    *,
    known_at: datetime,
    recorded: RecordedRuns | None = None,
    include_bid: bool = False,
    include_today: bool = False,
    missing: set[date] | None = None,
) -> SourceReading:
    """The newest runs that had come by `known_at` for the days from `first` until `day`; those
    that an issue recorded where its version reads the source."""
    if recorded is not None and source in recorded.sources:
        return SourceReading(recorded.of(source), site)
    since = day if source == Source.CLOUD_LAYERS else first
    place = Point(site.latitude, site.longitude)
    shared = recorded is None
    held = runs_by_day(
        source,
        since,
        day,
        known_at,
        include_bid=include_bid,
        include_today=include_today,
        place=place,
        missing=missing,
        shared=shared,
    )
    if not shared:
        return SourceReading(list(held.values()), site)
    runs = _ReadingRuns(held.values())
    target_run = held.get(day)
    if (
        target_run is not None
        and source in (Source.WEATHERNEXT, Source.CLOUD_LAYERS)
        and "content" not in target_run.__dict__
    ):
        _attach_warm_target_refresh(
            target_run,
            runs=runs,
            source=source,
            day=day,
            known_at=known_at,
            place=place,
            include_bid=include_bid,
            include_today=include_today,
            missing=missing,
        )
    return _ChosenReading(runs, site)


def centre_weather(readings: Mapping[Source, SourceReading]) -> CentreWeather:
    def by_day(source: Source) -> Mapping[date, Any]:
        return readings[source].by_day if source in readings else {}

    return CentreWeather(
        by_day(Source.ENSEMBLE),
        by_day(Source.MET_OFFICE),
        by_day(Source.CLOUD_LAYERS),
        by_day(Source.WEATHERNEXT),
    )
