"""What the past days of one request read alike, read once for a pass over them, newest day first.

Every day of a request knows what was known when the request was made. Two requests never share."""

from bisect import bisect_left
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from functools import cached_property
from hashlib import sha256
from math import copysign
from typing import Unpack

from django.db.models import Count, Max, Model, QuerySet, prefetch_related_objects
from django.db.models.functions import TruncHour

from pyracast.epias import TIMEZONE
from pyracast.forecast_method.contract import Member, MemberRun, MeterHour, Site
from pyracast.forecast_method.weather_selection import RunSummary, hours_on
from pyracast.incidents.evidence import IncidentEvidence, pinned_incidents
from pyracast.metering.models import EpiasSnapshot, MeterWithdrawal
from pyracast.plants.measurement_policy import MEASUREMENT_POLICY
from pyracast.plants.measurements import MeterHourPolicy, PairedReadings
from pyracast.plants.models import PlantCapacity, ProductionObservation
from pyracast.shared_correction.pass_base import PassBase
from pyracast.update_clock import morning_reference
from pyracast.weather_centres.runs import Source

from . import assemble
from .assemble import (
    SelectedHistoryRun,
    SharedWeather,
    StoredWeather,
    WeatherSelection,
    canonical_json,
    materialize_history,
    materialize_targets,
)
from .centre_weather import HistoryRuns, RunsBefore, SourceOptions, SourceReading, read_source
from .gate import cycle_at, gate_run, run_relation
from .inputs import (
    MeterAsked,
    MeterRead,
    MeterWindow,
    SharedWork,
    WeatherSite,
    oldest_visible_run,
    visible_weather_snapshot,
)

_HOUR = timedelta(hours=1)
_TICK = timedelta(microseconds=1)


def _meter_state(plant_id: int) -> dict[str, int]:
    """Another one after every reading that is stored, taken back or deleted."""
    kinds: dict[str, QuerySet[Model]] = {
        "snapshots": EpiasSnapshot.objects.filter(job__plant_id=plant_id),
        "entered": ProductionObservation.objects.filter(plant_id=plant_id),
        "withdrawals": MeterWithdrawal.objects.all(),
    }
    state: dict[str, int] = {}
    for kind, rows in kinds.items():
        found = rows.aggregate(count=Count("pk"), newest=Max("pk"))
        state |= {f"{kind}_{name}": value or 0 for name, value in found.items()}
    return state


@dataclass(frozen=True)
class _Meter:
    """The readings of the newest window asked for, from which those of an older one are cut."""

    plant_id: int
    window: MeterWindow
    asked: MeterAsked
    read: MeterRead

    def until(self, window: MeterWindow) -> MeterRead | None:
        """None where the older window would not simply hold less, so that it is read itself."""
        if window == self.window:
            return self.read
        if (window.start, window.cutoff) != (self.window.start, self.window.cutoff) or (
            window.end > self.window.end
        ):
            return None
        end, last_day = window.end, (window.end - _TICK).astimezone(TIMEZONE).date()
        if not self._is_cut_at_any_midnight or end.astimezone(TIMEZONE).time() != time.min:
            return None
        if any(row.starts_at < end and (row.ends_at or end) > end for row in self._plans):
            # The readings of its later hours say which part of a planned stop took place.
            return None
        rows, _, evidence = self.read
        if evidence.snapshot_ids and not any(
            day <= last_day and published for day, published in self._snapshots.values()
        ):
            return None

        def on_time(numbers: set[int]) -> set[int]:
            return {pk for pk in numbers if self._snapshots[pk][0] <= last_day}

        dropped = [start for start in evidence.dropped if start < end]
        return (
            rows[: bisect_left(rows, end, key=lambda row: row.starts_at)],
            len(dropped),
            replace(
                evidence,
                unpublished_ids=on_time(evidence.unpublished_ids),
                snapshot_ids=on_time(evidence.snapshot_ids),
                outage_hours={hour for hour in evidence.outage_hours if hour < end},
                dropped=dropped,
                paired=_paired_until(evidence.paired, end, last_day),
            ),
        )

    @cached_property
    def _is_cut_at_any_midnight(self) -> bool:
        _, _, evidence = self.read
        plain = (
            self.asked.snapshot_ids is None
            and self.asked.policy == MEASUREMENT_POLICY
            and self.asked.meter_policy == MeterHourPolicy.COMPLETE_HOURS
        )
        if not plain or evidence.withdrawal_ids:
            return False
        entered = ProductionObservation.objects.filter(plant_id=self.plant_id)
        within_an_hour = entered.filter(ends_at__lte=TruncHour("starts_at") + _HOUR)
        return within_an_hour.count() == entered.count()

    @cached_property
    def _plans(self) -> tuple[IncidentEvidence, ...]:
        revisions = list(self.asked.incident_revision_ids or ())
        return tuple(row for row in pinned_incidents(self.plant_id, revisions) if row.planned)

    @cached_property
    def _snapshots(self) -> dict[int, tuple[date, bool]]:
        """The market day of each, and whether it was published."""
        _, _, evidence = self.read
        rows = EpiasSnapshot.objects.filter(pk__in=evidence.snapshot_ids | evidence.unpublished_ids)
        return {
            pk: (day, publication is not None)
            for pk, day, publication in rows.values_list(
                "pk", "target_date", "meter_publication_id"
            )
        }


def _paired_until(
    paired: PairedReadings | None, end: datetime, last_day: date
) -> PairedReadings | None:
    if paired is None:
        return None
    return PairedReadings(
        paired.configurations,
        paired.identity,
        {
            kind: {hour: value for hour, value in hours.items() if hour < end}
            for kind, hours in paired.hours.items()
        },
        {(kind, day) for kind, day in paired.invalid if day <= last_day},
    )


@dataclass(frozen=True)
class _Catalogue:
    """The weather runs that the newest slot asked for sees; an older one sees fewer."""

    asked: tuple[object, ...]
    oldest: datetime
    slot: datetime
    rows: tuple[RunSummary, ...]

    def at(self, oldest: datetime, slot: datetime) -> tuple[RunSummary, ...] | None:
        if oldest < self.oldest or slot > self.slot:
            return None
        return tuple(row for row in self.rows if oldest <= row.first_hour <= slot)


type _DayChoices = dict[date, tuple[SelectedHistoryRun, ...]]


class _PassWeather(SharedWeather):
    """The runs of a past day are the same for every slot that reads them at the same lead."""

    choices: _DayChoices

    def select_history_day(
        self, day: date, daylight_on_day: frozenset[datetime]
    ) -> tuple[SelectedHistoryRun, ...]:
        last_hour = hours_on(day, self.zone)[-1]
        if cycle_at(last_hour.date(), 0) > self.slot_utc:
            return super().select_history_day(day, daylight_on_day)
        if day not in self.choices:
            self.choices[day] = super().select_history_day(day, daylight_on_day)
        self._history_by_day[day] = self.choices[day]
        return self.choices[day]


@dataclass
class _HistoryRun:
    chosen: SelectedHistoryRun
    run: MemberRun

    @cached_property
    def json(self) -> str:
        return canonical_json(vars(self.run) | {"hours": [vars(hour) for hour in self.run.hours]})


def _joined_digest(items: list[str]) -> str:
    """As the digest of the list whose items these are in canonical JSON."""
    return sha256(f"[{','.join(items)}]".encode()).hexdigest()


class PassWork(SharedWork):
    """Holds one record of the plant, however many days are computed. `start` reads again what
    is stored; what was computed stays, as it is compared with the hours that it rests on."""

    def __init__(self, plant_id: int) -> None:
        super().__init__()
        self.base = PassBase()
        self._plant_id = plant_id
        self._capacity: PlantCapacity | None = None
        self._meter: _Meter | None = None
        self._catalogue: _Catalogue | None = None
        self._choices: dict[tuple[object, ...], _DayChoices] = {}
        self._history: dict[tuple[Member, date], _HistoryRun] = {}
        self._meter_json: dict[datetime, tuple[tuple[float, float], str]] = {}
        self._centre_runs: dict[Source, HistoryRuns] = {}

    def start(self) -> None:
        self._meter = self._catalogue = None
        self._centre_runs.clear()

    def capacity(self, held: PlantCapacity) -> PlantCapacity:
        """The same version with its rows, which a day asks for many times."""
        if self._capacity is None or self._capacity.pk != held.pk:
            prefetch_related_objects([held], "rows__arrays", "rows__stations")
            self._capacity = held
        return self._capacity

    def next_day(self) -> None:
        self.follow_meter(_meter_state(self._plant_id))

    def _meter_in(
        self, window: MeterWindow, asked: MeterAsked, read: Callable[[], MeterRead]
    ) -> MeterRead:
        held = self._meter
        if held is not None and held.asked == asked and (known := held.until(window)) is not None:
            return known
        found = read()
        if held is None or held.asked != asked or window.end > held.window.end:
            self._meter = _Meter(self._plant_id, window, asked, found)
        return found

    def follow_meter(self, state: Mapping[str, int]) -> None:
        if state != self._meter_state:
            self._meter = None
        super().follow_meter(state)

    def visible_weather_snapshot(
        self, site: WeatherSite, *, as_of: datetime, weather_ids: list[int] | None = None
    ) -> tuple[RunSummary, ...]:
        if weather_ids is not None:
            return super().visible_weather_snapshot(site, as_of=as_of, weather_ids=weather_ids)
        asked = (site.point, site.mode, as_of)
        oldest = oldest_visible_run(site)
        held = self._catalogue
        if held is not None and held.asked == asked:
            seen = held.at(oldest, site.slot)
            if seen is not None:
                return seen
        rows = visible_weather_snapshot(site, as_of=as_of)
        self._catalogue = _Catalogue(asked, oldest, site.slot, rows)
        # The choices rest on these rows.
        self._choices.clear()
        return rows

    def shared_weather(
        self, site: WeatherSite, *, as_of: datetime, weather_ids: list[int] | None = None
    ) -> tuple[tuple[RunSummary, ...], SharedWeather]:
        if weather_ids is not None:
            return super().shared_weather(site, as_of=as_of, weather_ids=weather_ids)
        rows = self.visible_weather_snapshot(site, as_of=as_of)
        zone, morning = site.plant.timezone, morning_reference(site.slot)
        weather = _PassWeather(
            site.plant.site,
            zone,
            site.slot,
            rows,
            as_of=as_of,
            calculate=assemble.daylight_starts,
        )
        leads = tuple(
            run_relation(gate_run(member, morning), weather.live_days[0]) for member in Member
        )
        weather.choices = self._choices.setdefault((site.plant.site, zone, leads), {})
        return rows, weather

    def member_runs(
        self, selection: WeatherSelection, zone: str
    ) -> tuple[tuple[tuple[MemberRun, StoredWeather], ...], tuple[MemberRun, ...]]:
        """The same objects for the same runs, whose checks and numbers `PassBase` keeps."""
        kept = {
            (chosen.member, chosen.day): held
            for chosen in selection.history
            if (held := self._history.get((chosen.member, chosen.day))) and held.chosen == chosen
        }
        new = [row for row in selection.history if (row.member, row.day) not in kept]
        wanted = selection.target_ids | {run.id for chosen in new for run in chosen.runs}
        weather = {row.id: row for row in self.read_weather_rows(wanted)}
        self._weather.clear()
        for chosen, run in zip(new, materialize_history(new, weather, zone), strict=True):
            kept[chosen.member, chosen.day] = _HistoryRun(chosen, run)
        self._history = kept
        return (
            materialize_targets(selection.targets, weather, zone),
            tuple(kept[chosen.member, chosen.day].run for chosen in selection.history),
        )

    def history_digest(self, history: tuple[MemberRun, ...]) -> str:
        return _joined_digest([self._history[run.member, run.day].json for run in history])

    def meter_digest(self, meter: tuple[MeterHour, ...]) -> str:
        return _joined_digest([self._json_of(hour) for hour in meter])

    def _json_of(self, hour: MeterHour) -> str:
        # Zero and minus zero are equal and written differently.
        energy = (hour.energy_mwh, copysign(1, hour.energy_mwh))
        held = self._meter_json.get(hour.start)
        if held is None or held[0] != energy:
            self._meter_json[hour.start] = held = (energy, canonical_json(vars(hour)))
        return held[1]

    def read_source(
        self,
        source: Source,
        site: Site,
        first: date,
        day: date,
        **options: Unpack[SourceOptions],
    ) -> SourceReading:
        """The day's own run follows the rule of a target and is chosen for each day."""
        if options.get("recorded") is not None or source == Source.CLOUD_LAYERS:
            return super().read_source(source, site, first, day, **options)
        known_at = options["known_at"]
        held = self._centre_runs.get(source)
        if held is None or held.asked != (site, first, known_at) or held.until < day:
            held = HistoryRuns(source, site, first, day, known_at)
            self._centre_runs[source] = held
        held.follow_store()
        return read_source(source, site, first, day, **options, earlier=RunsBefore(held, day))
