import json
from bisect import bisect_left
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from functools import cache, cached_property
from hashlib import sha256
from typing import TYPE_CHECKING, Any, Literal, Required, TypedDict, Unpack, cast

from django.db.models import Exists, F, OuterRef, Q, QuerySet, Subquery, Value
from django.db.models.functions import Coalesce

from pyracast.forecast_method.contract import (
    DayForecast,
    Member,
    MemberRun,
    MeterHour,
    MethodInput,
    PlantFacts,
    Site,
    WeatherHour,
)
from pyracast.forecast_method.levels import METER_LAG_DAYS
from pyracast.forecast_method.open_blend import in_force_on
from pyracast.forecast_method.weather_selection import RunSummary
from pyracast.hosted_weather.models import HostedRun
from pyracast.hosted_weather.points import (
    rounded_point,
)
from pyracast.hosted_weather.selection import admissible_runs, at_point, summaries, summary
from pyracast.incidents.capacity_in_service import facts_on_timeline
from pyracast.incidents.capacity_timeline import (
    CapacityPeriod,
    CapacityTimeline,
    capacity_timeline,
)
from pyracast.incidents.evidence import (
    IncidentEvidence,
    false_zeros,
    partial_outages,
    pinned_incidents,
    producing_line,
    select_incidents,
)
from pyracast.links import hours as linked_hours
from pyracast.local_time import local_day_bounds
from pyracast.openmeteo.access import Mode
from pyracast.openmeteo.series import Point
from pyracast.outage_engine.stops import Span
from pyracast.plants.capacity import Row, begun_by, capacity_rows, history_start, latest_capacity
from pyracast.plants.false_zeros import ExplainedZeros, explained_zeros
from pyracast.plants.incident_policy import excludes_meter_hours, for_meter
from pyracast.plants.layout import canonical_layout_rows, dated_layouts
from pyracast.plants.measurement_policy import (
    LEGACY_MEASUREMENT_POLICY,
    LINKED_POLICY,
    MEASUREMENT_POLICIES,
    MEASUREMENT_POLICY,
    LinkedPin,
    prefers_complete_meter_snapshots,
)
from pyracast.plants.measurements import (
    Measurement,
    MeterEvidence,
    MeterHourPolicy,
    PairedReadings,
    filed_hours,
    meter_configuration_snapshot,
    meter_configurations_at,
    pre_exclusion_meter_evidence,
    select_configuration_meter,
)
from pyracast.plants.models import (
    MeasurementBasis,
    MethodFactsOrigin,
    MethodIssue,
    Plant,
    PlantCapacity,
    PlantCapacityRow,
    PlantConfiguration,
    PlantFactsValidity,
    PlantMethodFacts,
)
from pyracast.plants.standing import ProducingLine
from pyracast.regions.models import LocationChangeStatus, Region, RegionLocationChangeRequest
from pyracast.shared_correction.base_record import (
    BaseRecord,
    InverterAcInService,
    PanelDcInService,
)
from pyracast.shared_correction.centre_light import CentreWeather
from pyracast.shared_correction.centre_version import DayPast
from pyracast.shared_correction.part_out import PartInService
from pyracast.shared_correction.repaired_base import SharedBase
from pyracast.update_clock import is_morning, is_refresh_slot, morning_reference
from pyracast.weather_centres.reads import recorded_publications
from pyracast.weather_centres.runs import HOSTED_MODELS, Source
from pyracast.weather_centres.schedule import GAP_AFTER

from . import assemble
from .assemble import (
    HistoryCoverageRefusal,
    HistoryThresholds,
    SharedWeather,
    StoredWeather,
    WeatherSelection,
    canonical_json,
    facts_digest,
    history_digest,
    layout_digest,
    materialize_history,
    materialize_targets,
    meter_digest,
    select_weather,
)
from .assemble import (
    history_refusal as assemble_history_refusal,
)
from .calculation import Calculation, recorded_calculation
from .centre_weather import (
    RecordedRuns,
    SourceOptions,
    SourceReading,
    centre_weather,
    pins_of,
    read_source,
    sources_of,
)
from .clock_evidence import ClockMask, Sun
from .gate import HOUR, Closing, cycle_at, history_candidates, horizons, slot_day
from .learnt_readings import LiveReadings, MeterAtPlant, learning_mask
from .models import RetrospectiveRequest
from .part_out import LossesOnDays
from .price_stop_limits import days_with_limit
from .standing_hours import LeftOut, hours_touched, interruptions, stood_hours

_HOSTED_MEMBERS = {
    Source.ICON: Member.ICON_GLOBAL,
    **{source: Member(model) for source, model in HOSTED_MODELS.items()},
}
# Recorded together; an issue made before them holds neither and reads outages by receipt time.
_READ_PINS = ("incident_revision_ids", "facts_sha256")


@dataclass(frozen=True)
class WeatherSite:
    plant: PlantFacts
    facts: PlantMethodFacts
    capacity: PlantCapacity
    slot: datetime
    mode: Mode
    measurement_basis: str | None

    @property
    def point(self) -> Point:
        return rounded_point(self.plant.site.latitude, self.plant.site.longitude)


@dataclass
class DayCalculations:
    made: dict[date, DayPast] = field(default_factory=dict)
    applied: dict[date, tuple[Calculation, DayForecast]] = field(default_factory=dict)
    source: dict[date, str] = field(default_factory=dict)
    keep: bool = True


@dataclass(frozen=True, kw_only=True)
class _Prepared:
    """Shared read-only access for both full preparation and weather-evidence-only preparation."""

    meter_sources: tuple[Measurement, ...] = ()
    ordinary: tuple[Measurement, ...] = ()
    clock_by_day: Mapping[date, ClockMask | None] = field(default_factory=dict)
    capacity_periods: tuple[CapacityPeriod, ...] = ()
    # The weather centres' runs that an issue recorded; else those that had come are read.
    centre_runs: RecordedRuns | None = None
    closing: Closing | None = None
    recorded: Calculation | None = None
    # Whose readings came but teach the forecast nothing: those of an outage or a proven stop.
    unlearnt_hours: frozenset[datetime] = frozenset()
    # Yesterday, where the forecast of its one target day may learn from it.
    read_through: date | None = None
    # MWh of its hours as they were filed; None for a recorded issue, which was judged when made.
    filed: Mapping[datetime, float] | None = field(default=None, compare=False, repr=False)
    arrivals: dict[str, datetime] = field(default_factory=dict)
    missing_points: set[date] = field(default_factory=set, compare=False)
    _sources: dict[tuple[date, Source], SourceReading] = field(
        default_factory=dict, compare=False, repr=False
    )
    _shared: SharedWork | None = field(default=None, compare=False, repr=False)
    days: DayCalculations | None = field(default=None, compare=False, repr=False)
    stops_known_at: datetime | None = field(default=None, compare=False, repr=False)

    if TYPE_CHECKING:

        @property
        def manifest(self) -> dict[str, object]:
            raise NotImplementedError

        @property
        def target_runs(self) -> dict[str, dict[str, dict[str, object]]]:
            raise NotImplementedError

        @property
        def elevations(self) -> dict[str, dict[str, float]]:
            raise NotImplementedError

        @property
        def dropped_meter(self) -> int:
            raise NotImplementedError

        @property
        def weather_selection(self) -> WeatherSelection | None:
            raise NotImplementedError

        @property
        def history_start(self) -> date | None:
            raise NotImplementedError

        @property
        def plant(self) -> PlantFacts:
            raise NotImplementedError

        @property
        def slot_at(self) -> datetime:
            raise NotImplementedError

        @property
        def target_days(self) -> tuple[date, ...]:
            raise NotImplementedError

        @property
        def runs(self) -> tuple[MemberRun, ...]:
            raise NotImplementedError

        @property
        def meter(self) -> tuple[MeterHour, ...]:
            raise NotImplementedError

    @property
    def first_weather_day(self) -> date | None:
        return None if self.weather_selection is None else self.weather_selection.first_history_day

    def calculation(self, version: str) -> Calculation:
        """As the issue recorded it; of another version, the correction of the day."""
        recorded = self.recorded
        return recorded if recorded and recorded.version == version else Calculation(version)

    def centre(self, day: date, version: str) -> CentreWeather:
        """What the version reads of the weather centres for the day."""
        return centre_weather({source: self._source(source, day) for source in sources_of(version)})

    def centre_on(self, day: date, version: str, dates: Collection[date]) -> CentreWeather:
        """What the version reads of the weather centres on `dates`, without unpacking history."""
        wanted = frozenset(dates)

        def on_dates(source: Source) -> SourceReading:
            reading = self._source(source, day)
            runs = [run for run in reading.runs if run.day in wanted]
            return type(reading)(runs, reading.site)

        return centre_weather({source: on_dates(source) for source in sources_of(version)})

    def history_centres(self, day: date, last: date, version: str) -> list[tuple[int, str]]:
        return sorted(
            (run.pk, run.row_version)
            for source in sources_of(version)
            for run in self._source(source, day).runs
            if run.day <= last
        )

    def weather_arrival(self, day: date, version: str | None) -> str | None:
        latest = self.arrivals.get(day.isoformat())
        if version:
            for source in sources_of(version):
                for run in self._source(source, day).runs:
                    if run.day == day and (latest is None or run.read_at > latest):
                        latest = run.read_at
        return latest.isoformat() if latest else None

    def centre_pins(self, day: date, version: str) -> dict[str, object]:
        """The runs that it reads, known without their values."""
        return pins_of(
            (self._source(source, day) for source in sources_of(version)),
            day,
            with_publication=self.closing is not None,
        )

    def _source(self, source: Source, day: date) -> SourceReading:
        if (day, source) not in self._sources:
            first = self.first_weather_day or day
            known_at = datetime.fromisoformat(cast(str, self.manifest["as_of"]))
            slot = self.slot_at
            today = slot_day(known_at if is_refresh_slot(slot) else slot, self.plant.timezone)
            read = read_source if self._shared is None else self._shared.read_source
            reading = read(
                source,
                self.plant.site,
                first,
                day,
                known_at=known_at,
                recorded=self.centre_runs,
                missing=self.missing_points,
                include_bid=not is_morning(self.slot_at) or day == today,
                include_today=day == today,
                published_before=None if self.closing is None else self.closing.until,
            )
            # The values of the runs that two days share are a hundred megabytes.
            self._sources[day, source] = next(
                (held for held in self._sources.values() if held.runs == reading.runs), reading
            )
        return self._sources[day, source]

    @property
    def inverter_ac(self) -> tuple[InverterAcInService, ...]:
        facts = self.plant.facts_by_date
        first_days = [row.first_day for row in facts]
        entries: list[InverterAcInService] = []
        for period in self.equipment_periods:
            ac_mw = period.capacity.inverter_ac_mw
            if ac_mw is None and period.capacity.stations_out:
                ac_mw = cast(
                    PartInService,
                    period.capacity.part_in_service(
                        facts[in_force_on(first_days, period.capacity.day)].export_limit_mw
                    ),
                ).limit_mw
            entries.append(InverterAcInService(period.starts_at, ac_mw))
        return tuple(entries)

    @cached_property
    def equipment_periods(self) -> tuple[CapacityPeriod, ...]:
        if not any(
            loss.grid_limit_mw is not None
            for period in self.capacity_periods
            for loss in period.capacity.losses
        ):
            return self.capacity_periods
        periods: list[CapacityPeriod] = []
        for period in self.capacity_periods:
            state = period.capacity
            equipment = tuple(loss for loss in state.losses if loss.grid_limit_mw is None)
            if periods:
                previous = periods[-1].capacity
                if previous.row == state.row and previous.losses == equipment:
                    continue
            periods.append(replace(period, capacity=replace(state, losses=equipment)))
        return tuple(periods)

    @property
    def equipment_out(self) -> bool:
        """Whether the record had stations or panels out of service at the forecast's hour."""
        begun = [period for period in self.capacity_periods if period.starts_at <= self.slot_at]
        return bool(begun) and begun[-1].capacity.share_out > 0

    @property
    def panel_dc(self) -> tuple[PanelDcInService, ...]:
        if not any(period.capacity.losses for period in self.equipment_periods):
            return ()
        return tuple(
            PanelDcInService(period.starts_at, period.capacity.dc_mw)
            for period in self.equipment_periods
        )

    @cached_property
    def losses(self) -> LossesOnDays:
        return LossesOnDays(
            self.plant,
            self.target_days,
            CapacityTimeline(self.plant.timezone, self.capacity_periods),
            self.slot_at,
        )

    def _whole_from(self, day: date) -> date | None:
        first = self.losses.first_day
        return day if first is not None and self._is_read_from(first, day) else first

    def plant_for(self, day: date) -> tuple[PlantFacts, tuple[InverterAcInService, ...]]:
        """The plant's past as it was, losses included, and the whole plant on the day."""
        whole_from = self._whole_from(day)
        if whole_from is None:
            return self.plant, self.inverter_ac
        return self.losses.plant_whole_from(whole_from), self._inverter_ac_until(whole_from)

    def panel_dc_for(self, day: date) -> tuple[PanelDcInService, ...]:
        whole_from = self._whole_from(day)
        return self.panel_dc if whole_from is None else self._panel_dc_until(whole_from)

    @cached_property
    def _meter_starts(self) -> tuple[datetime, ...]:
        return tuple(sorted(hour.start for hour in self.meter))

    def meter_digest_before(self, end: datetime) -> str:
        """Reuse the manifest's meter digest when no reading reaches `end`."""
        starts = self._meter_starts
        if not starts or starts[-1] < end:
            return cast(str, self.manifest["meter_sha256"])
        return meter_digest(self.meter[: bisect_left(starts, end)])

    def learnt_until(self, day: date) -> date:
        """The newest day whose readings may teach the forecast of `day`."""
        return self.read_through or day - timedelta(days=METER_LAG_DAYS)

    def _is_read_from(self, first: date, day: date) -> bool:
        """Whether the forecast of `day` learns from a reading of `first` or a later day."""
        zone = self.plant.timezone
        start, _ = local_day_bounds(first, zone)
        _, end = local_day_bounds(self.learnt_until(day), zone)
        starts = self._meter_starts
        index = bisect_left(starts, start)
        return index < len(starts) and starts[index] < end

    def _inverter_ac_until(self, day: date) -> tuple[InverterAcInService, ...]:
        start, _ = local_day_bounds(day, self.plant.timezone)
        before = (entry for entry in self.inverter_ac if entry.starts_at < start)
        return (*before, InverterAcInService(start, None))

    def _panel_dc_until(self, day: date) -> tuple[PanelDcInService, ...]:
        start, _ = local_day_bounds(day, self.plant.timezone)
        before = (entry for entry in self.panel_dc if entry.starts_at < start)
        return (*before, PanelDcInService(start, None))


@dataclass(frozen=True)
class PreparedEvidence(_Prepared):
    """Target runs and weather history evidence without unpacked weather history arrays."""

    plant: PlantFacts
    slot_at: datetime
    target_days: tuple[date, ...]
    runs: tuple[MemberRun, ...]
    meter: tuple[MeterHour, ...]
    weather_selection: WeatherSelection
    history_start: date
    manifest: dict[str, object]
    target_runs: dict[str, dict[str, dict[str, object]]]
    elevations: dict[str, dict[str, float]]
    dropped_meter: int


@dataclass(frozen=True)
class Prepared(_Prepared):
    inputs: MethodInput
    manifest: dict[str, object]
    target_runs: dict[str, dict[str, dict[str, object]]]
    elevations: dict[str, dict[str, float]]
    dropped_meter: int
    _records: dict[date | None, BaseRecord] = field(default_factory=dict, compare=False, repr=False)
    weather_selection: WeatherSelection | None = field(default=None, compare=False, repr=False)
    history_start: date | None = field(default=None, compare=False, repr=False)

    @property
    def plant(self) -> PlantFacts:
        return self.inputs.plant

    @property
    def slot_at(self) -> datetime:
        return self.inputs.slot_at

    @property
    def target_days(self) -> tuple[date, ...]:
        return self.inputs.target_days

    @property
    def runs(self) -> tuple[MemberRun, ...]:
        return self.inputs.runs

    @property
    def meter(self) -> tuple[MeterHour, ...]:
        return self.inputs.meter

    @cached_property
    def first_weather_day(self) -> date | None:
        if self.weather_selection is not None:
            return self.weather_selection.first_history_day
        return min((run.day for run in self.inputs.history), default=None)

    def record_for(self, day: date) -> BaseRecord:
        whole_from = self._whole_from(day)
        if whole_from not in self._records:
            plant, inverter_ac = self.plant_for(day)
            self._records[whole_from] = BaseRecord(
                replace(self.inputs, plant=plant),
                inverter_ac,
                panel_dc=self.panel_dc_for(day),
                shared=None if self._shared is None else self._shared.base,
            )
        return self._records[whole_from]


type PreparedCall = Prepared | PreparedEvidence


def site_changes(region_id: int | OuterRef) -> QuerySet[RegionLocationChangeRequest]:
    return RegionLocationChangeRequest.objects.filter(
        region_id=region_id, status=LocationChangeStatus.APPROVED
    ).order_by("-pk")


def current_site_location_change_id(region_id: int) -> int | None:
    return site_changes(region_id).values_list("pk", flat=True).first()


def site_epoch_facts_queryset() -> QuerySet[PlantMethodFacts]:
    changes = site_changes(OuterRef("plant__region_id"))
    return PlantMethodFacts.objects.alias(
        recorded_change=Coalesce("site_location_change_id", Value(0)),
        current_change=Coalesce(Subquery(changes.values("pk")[:1]), Value(0)),
    ).filter(
        recorded_change=F("current_change"),
        latitude=F("plant__region__latitude"),
        longitude=F("plant__region__longitude"),
    )


def valid_site_facts_queryset(
    as_of: datetime | None = None, *, withdrawal_as_of: datetime | None = None
) -> QuerySet[PlantMethodFacts]:
    rows = site_epoch_facts_queryset()
    cutoff = withdrawal_as_of or as_of
    if as_of is not None:
        enrolled = rows.filter(plant_id=OuterRef("plant_id"), recorded_at__lte=as_of)
        rows = rows.filter(
            Q(recorded_at__lte=as_of, effective_from__isnull=True)
            | Q(Exists(enrolled), effective_from__lte=cutoff, recorded_at__lte=cutoff)
        )
    valid = Q(source_run__withdrawal__isnull=True)
    confirmed = PlantFactsValidity.objects.filter(facts_id=OuterRef("pk"))
    if cutoff is not None:
        valid |= Q(source_run__withdrawal__withdrawn_at__gt=cutoff)
        confirmed = confirmed.filter(confirmed_at__lte=cutoff)
    return rows.filter(valid | Exists(confirmed.filter(valid)))


def automatic_retrospective_facts_queryset(
    as_of: datetime, *, retained_id: int | OuterRef | None = None
) -> QuerySet[PlantMethodFacts]:
    adopted = RetrospectiveRequest.objects.filter(
        plant_id=OuterRef("plant_id"),
        facts_id=OuterRef("pk"),
        withdrawal__isnull=False,
        created_at__lte=as_of,
    )
    return site_epoch_facts_queryset().filter(
        Q(effective_from__isnull=True) | Exists(adopted) | Q(pk=retained_id),
        recorded_at__lte=as_of,
    )


def facts_that_begin_too_late(learning_from: date) -> QuerySet[PlantMethodFacts]:
    """Facts whose history begins at a production start or first capacity day that a person has
    since corrected to an earlier one, or that no record explains and that is after the day from
    which past days learn. Neither an added earlier capacity nor a history start that a person set
    is such a correction."""
    newest = valid_site_facts_queryset().filter(plant_id=OuterRef("plant_id")).order_by("-revision")
    set_by_person = PlantMethodFacts.objects.filter(
        plant_id=OuterRef("plant_id"),
        history_from=OuterRef("history_from"),
        origin=MethodFactsOrigin.PERSON,
    )
    typed_start = PlantConfiguration.objects.filter(
        plant_id=OuterRef("plant_id"), production_start=OuterRef("history_from")
    )
    capacity = PlantCapacity.objects.filter(plant_id=OuterRef("plant_id")).order_by("-revision")
    typed_day = PlantCapacityRow.objects.filter(
        capacity__plant_id=OuterRef("capacity__plant_id"),
        entry=OuterRef("entry"),
        first_day=OuterRef(OuterRef("history_from")),
    )
    recorded_day = PlantCapacityRow.objects.filter(
        capacity__plant_id=OuterRef("plant_id"), first_day=OuterRef("history_from")
    )
    earlier_rows = PlantCapacityRow.objects.filter(
        capacity_id=OuterRef("capacity_id"), first_day__lt=OuterRef("history_from")
    )
    return PlantMethodFacts.objects.alias(
        newest_id=Subquery(newest.values("pk")[:1]),
        capacity_id=Subquery(capacity.values("pk")[:1]),
    ).filter(
        Exists(earlier_rows),
        Exists(typed_start)
        | Exists(earlier_rows.filter(Exists(typed_day)))
        | Q(~Exists(recorded_day), history_from__gt=learning_from),
        ~Exists(set_by_person),
        pk=F("newest_id"),
        origin=MethodFactsOrigin.SYSTEM,
        plant__current_configuration__production_start__lt=F("history_from"),
    )


def facts_before_a_correction() -> QuerySet[PlantMethodFacts]:
    """Those of them that a person's correction left behind, whatever the setting says."""
    return facts_that_begin_too_late(date.max)


def latest_site_facts(
    plant_id: int,
    region: Region,
    *,
    as_of: datetime | None = None,
    withdrawal_as_of: datetime | None = None,
    max_revision: int | None = None,
) -> PlantMethodFacts | None:
    rows = valid_site_facts_queryset(as_of, withdrawal_as_of=withdrawal_as_of).filter(
        plant_id=plant_id, plant__region=region
    )
    if max_revision is not None:
        rows = rows.filter(revision__lte=max_revision)
    return rows.order_by("-revision").first()


class RecordedSite(TypedDict):
    latitude: float
    longitude: float
    timezone: str


def undated_plant_facts(
    latitude: float, longitude: float, timezone: str, facts: PlantMethodFacts
) -> PlantFacts:
    """Without dated facts or layouts: `prepare` derives them from the capacity and outages."""
    return PlantFacts(Site(latitude, longitude, facts.altitude_m), timezone, (), ())


def read_weather(row: HostedRun) -> StoredWeather:
    return StoredWeather(
        row.pk,
        Member(row.model),
        cast(Literal["single_run", "fixed_24h"], row.kind),
        row.run_time,
        tuple(
            WeatherHour(row.first_hour + index * HOUR, ghi, dni, dhi, temperature, wind)
            for index, (ghi, dni, dhi, temperature, wind) in enumerate(
                zip(row.ghi, row.dni, row.dhi, row.temperature_2m, row.wind_speed_10m, strict=True)
            )
        ),
        row.fetched_at,
        row.availability.available_at,
        row.sha256,
        row.elevation_m,
        row.version,
    )


def closing_at(until: datetime) -> Closing:
    """With what is recorded now of every run before it that can have come after it."""
    known = recorded_publications(until - GAP_AFTER, until).items()
    return Closing(until, {(_HOSTED_MEMBERS[source], run): at for (source, run), at in known})


def oldest_visible_run(site: WeatherSite) -> datetime:
    first = history_start(site.facts.history_from, site.capacity)
    start, _ = local_day_bounds(first, site.plant.timezone)
    days = horizons(site.slot, site.plant.timezone)
    return min(
        cycle_at(start.date(), 0),
        *(
            run
            for member in Member
            for run in history_candidates(member, site.slot, first, days[0])
        ),
    )


def visible_weather_snapshot(
    site: WeatherSite,
    *,
    as_of: datetime,
    weather_ids: list[int] | None = None,
    withdrawal_as_of: datetime | None = None,
) -> tuple[RunSummary, ...]:
    rows = at_point(
        admissible_runs(site.mode, as_of, earliest=withdrawal_as_of), site.point
    ).filter(
        kind__in=("single_run", "fixed_24h"),
        first_hour__gte=oldest_visible_run(site),
        first_hour__lte=site.slot,
    )

    if weather_ids is not None:
        rows = rows.filter(pk__in=weather_ids)
    return tuple(map(summary, summaries(rows.order_by("pk"))))


@dataclass(frozen=True)
class MeterWindow:
    start: datetime
    end: datetime
    cutoff: datetime


type _Key = tuple[object, ...]
type MeterRead = tuple[tuple[Measurement, ...], int, MeterEvidence]


@dataclass(frozen=True)
class MeterAsked:
    """What decides the readings of a window beside its bounds."""

    configurations: tuple[int, ...]
    measurement_basis: str | None
    evidence_id_cutoff: int | None
    snapshot_ids: tuple[int, ...] | None
    withdrawal_ids: tuple[int, ...] | None
    incident_revision_ids: tuple[int, ...] | None
    meter_policy: MeterHourPolicy
    capacity: int | None
    policy: str
    linked: linked_hours.Scope | LinkedPin | None


def _linked_scope(
    configurations: Sequence[PlantConfiguration],
    basis: str | None,
    cutoff: datetime,
) -> linked_hours.Scope | None:
    if not configurations or not getattr(configurations[-1], "linked_use", None):
        return None
    latest = configurations[-1]
    return linked_hours.current_use(latest.plant_id, latest.pk, basis, cutoff)


def _effective_meter_capacity(
    plant_id: int,
    cutoff: datetime,
    incidents: Sequence[IncidentEvidence],
    capacity: PlantCapacity | None,
    policy: str,
) -> PlantCapacity | None:
    if policy == LEGACY_MEASUREMENT_POLICY or not any(
        row.planned and excludes_meter_hours(row) for row in incidents
    ):
        return None
    return latest_capacity(plant_id, as_of=cutoff) if capacity is None else capacity


def _paired_period(configurations: Sequence[PlantConfiguration]) -> PairedReadings | None:
    if not configurations:
        return None
    latest = configurations[-1]
    eligible = set()
    for row in reversed(configurations):
        if (
            row.measurement_basis != MeasurementBasis.NET_EXPORT
            or row.plant_id != latest.plant_id
            or row.region_id != latest.region_id
            or row.timezone != latest.timezone
            or row.latitude != latest.latitude
            or row.longitude != latest.longitude
        ):
            break
        eligible.add(row.pk)
    return PairedReadings(frozenset(eligible)) if eligible else None


def _weather_snapshot_key(
    site: WeatherSite, as_of: datetime, weather_ids: list[int] | None
) -> _Key:
    return (
        site,
        site.slot.astimezone(UTC),
        as_of.astimezone(UTC),
        None if weather_ids is None else tuple(sorted(set(weather_ids))),
    )


class SharedWork:
    """Readings, weather and base calculations shared across the target days of one job. What a
    person can still change while it runs (stop decisions, configurations) is read each time."""

    # The day asked for and those before it.
    price_limits_read = 1

    def __init__(self) -> None:
        self.base = SharedBase()
        self.sun: Sun = {}
        self._meter_state: Mapping[str, int] | None = None
        self._meters: dict[tuple[MeterWindow, MeterAsked], MeterRead] = {}
        self._weather_snapshots: dict[_Key, tuple[RunSummary, ...]] = {}
        self._shared_weather: dict[_Key, SharedWeather] = {}
        self._weather: dict[int, StoredWeather] = {}
        self._price_limits: dict[tuple[int, datetime, date], bool] = {}

    def follow_meter(self, state: Mapping[str, int]) -> None:
        """Reads the meter again once its state is another. A withdrawal or a reading may be stored
        after the first read and still count before the cutoff; a forecast that records the new
        state on the old readings would never be found out of date."""
        if state != self._meter_state:
            self._meters.clear()
            self._price_limits.clear()
            self._meter_state = dict(state)

    def select_meter(
        self,
        configurations: Sequence[PlantConfiguration],
        window: MeterWindow,
        *,
        measurement_basis: str | None = None,
        evidence_id_cutoff: int | None = None,
        snapshot_ids: list[int] | None = None,
        incident_revision_ids: list[int] | None = None,
        meter_policy: MeterHourPolicy = MeterHourPolicy.COMPLETE_HOURS,
        meter_withdrawal_ids: list[int] | None = None,
        capacity: PlantCapacity | None = None,
        policy: str = MEASUREMENT_POLICY,
        linked: linked_hours.Scope | LinkedPin | None = None,
    ) -> MeterRead:
        asked = MeterAsked(
            tuple(row.pk for row in configurations),
            measurement_basis,
            evidence_id_cutoff,
            None if snapshot_ids is None else tuple(sorted(snapshot_ids)),
            None if meter_withdrawal_ids is None else tuple(sorted(meter_withdrawal_ids)),
            None if incident_revision_ids is None else tuple(sorted(incident_revision_ids)),
            meter_policy,
            None if capacity is None else capacity.pk,
            policy,
            linked,
        )

        def read() -> MeterRead:
            evidence = MeterEvidence(
                paired=_paired_period(configurations)
                if snapshot_ids is None
                and measurement_basis == MeasurementBasis.NET_EXPORT
                and prefers_complete_meter_snapshots(policy)
                else None
            )
            extra: list[Measurement] = []
            if linked:
                if not configurations:
                    raise ValueError("Missing linked configuration")
                extra, evidence.linked = linked_hours.read_hours(
                    linked,
                    configurations[-1].plant_id,
                    measurement_basis,
                    window.start,
                    window.end,
                    window.cutoff,
                )
            rows, dropped = select_configuration_meter(
                configurations,
                window.start,
                window.end,
                window.cutoff,
                measurement_basis=measurement_basis,
                snapshot_ids=snapshot_ids,
                evidence_id_cutoff=evidence_id_cutoff,
                meter_withdrawal_ids=meter_withdrawal_ids,
                evidence=evidence,
                incident_revision_ids=incident_revision_ids,
                capacity=capacity,
                meter_policy=meter_policy,
                policy=policy,
                linked=extra,
            )
            return tuple(rows), dropped, evidence

        return self._meter_in(window, asked, read)

    def has_price_limit(self, plant: Plant, day: date, known_at: datetime) -> bool:
        """Whether the plant would be called on the day at a low price."""
        key = plant.pk, known_at, day
        if key not in self._price_limits:
            days = [day - n * timedelta(days=1) for n in range(self.price_limits_read)]
            found = days_with_limit(plant, days, as_of=known_at)
            self._price_limits |= {(plant.pk, known_at, each): each in found for each in days}
        return self._price_limits[key]

    def _meter_in(
        self, window: MeterWindow, asked: MeterAsked, read: Callable[[], MeterRead]
    ) -> MeterRead:
        key = (window, asked)
        if key not in self._meters:
            self._meters[key] = read()
        return self._meters[key]

    def visible_weather_snapshot(
        self,
        site: WeatherSite,
        *,
        as_of: datetime,
        weather_ids: list[int] | None = None,
    ) -> tuple[RunSummary, ...]:
        key = _weather_snapshot_key(site, as_of, weather_ids)
        if key not in self._weather_snapshots:
            self._weather_snapshots[key] = visible_weather_snapshot(
                site, as_of=as_of, weather_ids=weather_ids
            )
        return self._weather_snapshots[key]

    def shared_weather(
        self,
        site: WeatherSite,
        *,
        as_of: datetime,
        weather_ids: list[int] | None = None,
    ) -> tuple[tuple[RunSummary, ...], SharedWeather]:
        snapshot = self.visible_weather_snapshot(site, as_of=as_of, weather_ids=weather_ids)
        key = _weather_snapshot_key(site, as_of, weather_ids)
        cached = self._shared_weather.get(key)
        if cached is None or not cached.matches(
            site.plant.site,
            site.plant.timezone,
            site.slot,
            snapshot,
            as_of,
            assemble.daylight_starts,
        ):
            cached = SharedWeather(
                site.plant.site,
                site.plant.timezone,
                site.slot,
                snapshot,
                as_of=as_of,
                calculate=assemble.daylight_starts,
            )
            self._shared_weather[key] = cached
        return snapshot, cached

    def read_weather_rows(self, chosen_ids: Iterable[int]) -> list[StoredWeather]:
        wanted = sorted(chosen_ids)
        if missing := [pk for pk in wanted if pk not in self._weather]:
            for row in (
                HostedRun.objects.filter(pk__in=missing)
                .select_related("availability")
                .defer("request")
                .iterator(chunk_size=100)
            ):
                self._weather[row.pk] = read_weather(row)
        return [self._weather[pk] for pk in wanted if pk in self._weather]

    def member_runs(
        self, selection: WeatherSelection, zone: str
    ) -> tuple[tuple[tuple[MemberRun, StoredWeather], ...], tuple[MemberRun, ...]]:
        """The runs of the targets, each with its row, and those of the history, in one query."""
        rows = self.read_weather_rows(selection.target_ids | selection.history_ids)
        weather = {row.id: row for row in rows}
        return (
            materialize_targets(selection.targets, weather, zone),
            materialize_history(selection.history, weather, zone),
        )

    def history_digest(self, history: tuple[MemberRun, ...]) -> str:
        return history_digest(history)

    def meter_digest(self, meter: tuple[MeterHour, ...]) -> str:
        return meter_digest(meter)

    def read_source(
        self,
        source: Source,
        site: Site,
        first: date,
        day: date,
        **options: Unpack[SourceOptions],
    ) -> SourceReading:
        return read_source(source, site, first, day, **options)


def meter_window_end(slot: datetime, zone: str, *, has_meter_cutoff: bool) -> datetime:
    start, end = local_day_bounds(slot_day(morning_reference(slot), zone), zone)
    return start if has_meter_cutoff else end


def ended_since_the_morning(slot: datetime, zone: str, day: date) -> date | None:
    """Of the days that teach a forecast of `day`, the last one, where it ended after the morning
    of the round and the ordinary window therefore leaves it out."""
    last = last_meter_day(slot, zone, day)
    return last if last >= slot_day(morning_reference(slot), zone) else None


def meter_window(
    site: WeatherSite,
    meter_known_by: datetime | None,
    *,
    rows: Sequence[Row] | None = None,
    read_through: date | None = None,
) -> MeterWindow:
    zone = site.plant.timezone
    start, _ = local_day_bounds(
        history_start(site.facts.history_from, site.capacity, rows=rows), zone
    )
    end = meter_window_end(site.slot, zone, has_meter_cutoff=meter_known_by is not None)
    if read_through is not None:
        # Before the morning the window ends a day earlier.
        end = max(end, local_day_bounds(read_through, zone)[1])
    return MeterWindow(start, end, meter_known_by or site.slot)


def _outages_read(
    site: WeatherSite, window: MeterWindow, target_days: tuple[date, ...]
) -> tuple[IncidentEvidence, ...]:
    """The knowledge time is the meter's cutoff, so records and the hours they describe agree."""
    _, target_end = local_day_bounds(max(target_days), site.plant.timezone)
    return select_incidents(
        site.facts.plant_id,
        window.start,
        max(window.end, target_end),
        window.cutoff,
        learning=True,
    )


def _kept_from_the_meter(
    site: WeatherSite,
    work: SharedWork,
    window: MeterWindow,
    outages: tuple[IncidentEvidence, ...],
    target_days: tuple[date, ...],
    learns: bool | None = None,
) -> tuple[tuple[IncidentEvidence, ...], bool]:
    """The records without the stops for the price that a forecast of these days learns from, and
    whether it learns from all of them: hiding stops only raises a forecast in which the rule,
    without a limit for the first of the days, sets no hour to zero."""
    first = min(target_days)
    start, _ = local_day_bounds(first, site.plant.timezone)
    kept = tuple(row for row in outages if row.learnt_from is None or start < row.learnt_from)
    if learns is None:
        learns = any(
            row.called and not row.read_by_learning and row.starts_at < window.end for row in kept
        ) and not work.has_price_limit(site.facts.plant, first, window.cutoff)
    return (tuple(row for row in kept if not row.called) if learns else kept), learns


def _left_out(
    site: WeatherSite,
    window: MeterWindow,
    meter: Sequence[Measurement],
    known_at: datetime,
    through: date,
) -> LeftOut:
    if window.start >= window.end:
        return LeftOut()
    plant_id, zone = site.facts.plant_id, site.plant.timezone
    rows, period = capacity_rows(site.capacity), (window.start, window.end, known_at)

    @cache
    def line() -> ProducingLine:
        return producing_line(rows, select_incidents(plant_id, *period), zone)

    answered = false_zeros(plant_id, *period)
    energy = {hour.starts_at: hour.energy_mwh for hour in meter} if answered else {}
    left = LeftOut(
        stood_hours(plant_id, rows, line, zone, meter, *period),
        tuple(explained_zeros(zeros, line(), energy) for zeros in answered),
    )
    if zone == "Europe/Istanbul":
        history = interruptions(rows, meter, left.spans)
        if extra := history.before(through + timedelta(days=1)):
            return replace(left, stood=(*left.stood, *extra))
    return left


@dataclass(frozen=True)
class _PlantInService:
    plant: PlantFacts
    periods: tuple[CapacityPeriod, ...]
    rows: tuple[Row, ...]
    capacity_until: date | None


def _plant_in_service(
    site: WeatherSite, outages: Iterable[IncidentEvidence], capacity_until: date = date.max
) -> _PlantInService:
    if site.measurement_basis is None:
        raise ValueError("Forecast method requires a measurement basis.")
    rows = capacity_rows(site.capacity)
    installed = begun_by(rows, capacity_until)
    losses = partial_outages(for_meter(outages, site.measurement_basis))
    timeline = capacity_timeline(installed, losses, site.plant.timezone)
    plant = replace(
        site.plant,
        facts_by_date=facts_on_timeline(timeline, site.measurement_basis),
        layouts_by_date=dated_layouts(installed),
    )
    return _PlantInService(
        plant, timeline.periods, rows, capacity_until if installed != rows else None
    )


def history_refusal(
    site: WeatherSite,
    target_days: tuple[date, ...],
    thresholds: HistoryThresholds,
    *,
    as_of: datetime,
    weather_ids: list[int] | None = None,
    shared: SharedWork | None = None,
) -> dict[date, HistoryCoverageRefusal] | None:
    if not target_days:
        return None
    work = shared or SharedWork()
    first = history_start(site.facts.history_from, site.capacity)
    window = meter_window(site, None)
    outages, _ = _kept_from_the_meter(
        site, work, window, _outages_read(site, window, target_days), target_days
    )
    revision_ids = sorted(row.revision_id for row in outages)
    configurations, watermark = meter_configuration_snapshot(
        site.facts.plant, window.cutoff, linked_use=linked_hours.latest_use(site.facts.plant_id)
    )
    linked = _linked_scope(configurations, site.measurement_basis, window.cutoff)
    plain = meter_configurations_at(site.facts.plant, window.cutoff)
    same_configs = [row.pk for row in plain] == [row.pk for row in configurations]
    rows, _, _ = work.select_meter(
        configurations if same_configs else plain,
        window,
        measurement_basis=site.measurement_basis,
        evidence_id_cutoff=watermark if same_configs else None,
        incident_revision_ids=revision_ids,
        capacity=_effective_meter_capacity(
            site.facts.plant_id, window.cutoff, outages, None, MEASUREMENT_POLICY
        ),
        meter_policy=MeterHourPolicy.COMPLETE_HOURS,
        policy=LINKED_POLICY if linked else MEASUREMENT_POLICY,
        linked=linked,
    )
    # Early refusal must hold even with all the ordinary readings available for fallback.
    through = last_meter_day(site.slot, site.plant.timezone, min(target_days))
    ordinary, _ = _left_out(site, window, rows, window.cutoff, through).split(rows)
    meter_starts = tuple(row.starts_at for row in ordinary)
    weather: tuple[RunSummary, ...] = ()
    shared_weather: SharedWeather | None = None
    if meter_starts:
        weather, shared_weather = work.shared_weather(site, as_of=as_of, weather_ids=weather_ids)
    return assemble_history_refusal(
        site.plant,
        site.slot,
        first,
        weather,
        meter_starts,
        target_days,
        thresholds,
        as_of=as_of,
        shared_weather=shared_weather,
    )


@dataclass(frozen=True)
class _MeterHistory:
    learnt: tuple[Measurement, ...]
    unlearnt: frozenset[datetime]
    dropped: int
    pins: dict[str, object]
    ordinary: tuple[Measurement, ...] = ()
    clock_by_day: Mapping[date, ClockMask | None] = field(default_factory=dict)
    filed: Mapping[datetime, float] | None = None


def last_meter_day(
    slot: datetime, zone: str, day: date, *, read_through: date | None = None
) -> date:
    if read_through is not None:
        return read_through
    yesterday = slot_day(slot, zone) - timedelta(days=1)
    return min(day - timedelta(days=METER_LAG_DAYS), yesterday)


@dataclass(frozen=True)
class _Learning:
    left_out: LeftOut
    learnt: tuple[Measurement, ...]
    unlearnt: frozenset[datetime]
    ordinary: tuple[Measurement, ...]
    clock_by_day: Mapping[date, ClockMask | None]


def _learning(
    site: WeatherSite,
    work: SharedWork,
    window: MeterWindow,
    rows: Sequence[Measurement],
    evidence: MeterEvidence,
    stops_learnt: frozenset[datetime],
    days: tuple[date, ...],
    recorded: LeftOut | None,
    pinned_clock: ClockMask | None,
    stops_known_at: datetime | None,
    read_through: date | None,
    live_readings: LiveReadings,
) -> _Learning:
    left = recorded or _left_out(
        site,
        window,
        rows,
        stops_known_at or window.cutoff,
        last_meter_day(site.slot, site.plant.timezone, min(days), read_through=read_through),
    )
    ordinary, stood = left.split(rows)
    unlearnt = frozenset(evidence.outage_hours | {row.starts_at for row in stood})
    masks: dict[date, ClockMask | None] = {}
    mask = pinned_clock or left.clock
    if evidence.paired and site.plant.timezone == "Europe/Istanbul":
        meter = MeterAtPlant(
            site.facts.plant_id,
            evidence.paired,
            capacity_rows(site.capacity),
            site.plant.site,
            hours_touched(left.spans),
            stops_learnt | evidence.outage_hours,
            work.sun,
        )
        by_end: dict[date, ClockMask | None] = {}
        for day in days:
            through = last_meter_day(site.slot, site.plant.timezone, day, read_through=read_through)
            if through not in by_end:
                found = learning_mask(meter, through, window.cutoff, live_readings)
                by_end[through] = found and found.beside_stops(stood)
            masks[day] = by_end[through]
        if len(by_end) == 1 or not any(masks.values()):
            mask = next(iter(by_end.values()), None)
            masks.clear()
    left = replace(left, clock=mask)
    learnt = left.learning(rows) if mask else ordinary
    return _Learning(left, learnt, unlearnt, ordinary if learnt != ordinary else (), masks)


def _age_digest(unlearnt: frozenset[datetime]) -> str:
    return sha256(canonical_json(sorted(unlearnt)).encode()).hexdigest()


def _meter_history(
    site: WeatherSite,
    work: SharedWork,
    window: MeterWindow,
    outages: tuple[IncidentEvidence, ...],
    *,
    stops_learnt: frozenset[datetime],
    snapshot_ids: list[int] | None,
    meter_evidence_id_cutoff: int | None,
    meter_withdrawal_ids: list[int] | None,
    meter_policy: MeterHourPolicy,
    measurement_selection_policy: str | None,
    linked_pin: LinkedPin | None,
    recorded_left_out: LeftOut | None,
    pinned_clock: ClockMask | None,
    days: tuple[date, ...],
    stops_known_at: datetime | None,
    read_through: date | None,
    live_readings: LiveReadings,
) -> _MeterHistory:
    linked: linked_hours.Scope | LinkedPin | None = linked_pin
    if snapshot_ids is None and meter_evidence_id_cutoff is None:
        configurations, meter_evidence_id_cutoff = meter_configuration_snapshot(
            site.facts.plant, window.cutoff, linked_use=linked_hours.latest_use(site.facts.plant_id)
        )
        if measurement_selection_policy is None:
            linked = _linked_scope(configurations, site.measurement_basis, window.cutoff)
    else:
        configurations = meter_configurations_at(
            site.facts.plant, window.cutoff, evidence_id_cutoff=meter_evidence_id_cutoff
        )
    if measurement_selection_policy is None:
        measurement_selection_policy = LINKED_POLICY if linked else MEASUREMENT_POLICY
    if (measurement_selection_policy == LINKED_POLICY) != (linked is not None):
        raise ValueError("Inconsistent linked measurement policy")
    if window.end <= window.start and linked is None:
        rows: Sequence[Measurement] = ()
        dropped = 0
        evidence = MeterEvidence()
    else:
        rows, dropped, evidence = work.select_meter(
            configurations,
            window,
            measurement_basis=site.measurement_basis,
            snapshot_ids=snapshot_ids,
            evidence_id_cutoff=meter_evidence_id_cutoff,
            meter_withdrawal_ids=meter_withdrawal_ids,
            incident_revision_ids=sorted(row.revision_id for row in outages),
            capacity=_effective_meter_capacity(
                site.facts.plant_id,
                window.cutoff,
                outages,
                site.capacity,
                measurement_selection_policy,
            ),
            meter_policy=meter_policy,
            policy=measurement_selection_policy,
            linked=linked,
        )
    selection = _learning(
        site,
        work,
        window,
        rows,
        evidence,
        stops_learnt,
        days,
        recorded_left_out,
        pinned_clock,
        stops_known_at,
        read_through,
        live_readings,
    )
    left_out = selection.left_out
    snapshot_pins = evidence.snapshot_ids or {
        row.snapshot.pk for row in rows if row.snapshot is not None
    }
    pins: dict[str, object] = {
        "meter_snapshot_ids": sorted(snapshot_pins),
        "stood_hours": _encoded(left_out.stood),
        "measurement_selection_policy": measurement_selection_policy,
    }
    if evidence.linked:
        pins["linked_hours"] = evidence.linked.record()
    if left_out.false_zeros:
        pins["false_zeros"] = [
            {"asked": _encoded((zeros.asked,))[0], "left_out": _encoded(zeros.left_out)}
            for zeros in left_out.false_zeros
        ]
    if meter_evidence_id_cutoff is not None:
        pins["meter_evidence_id_cutoff"] = meter_evidence_id_cutoff
    if extra := evidence.unpublished_ids - snapshot_pins:
        pins["pre_exclusion_snapshot_ids"] = sorted(extra)
    write_withdrawals = (
        bool(evidence.snapshot_ids) if snapshot_ids is None else meter_withdrawal_ids is not None
    )
    if write_withdrawals:
        pins["meter_withdrawal_ids"] = sorted(evidence.withdrawal_ids)
    if meter_policy != MeterHourPolicy.WHOLE_HOURS:
        pins["meter_policy"] = meter_policy.value
    if left_out.clock:
        pins["provisional_clock"] = left_out.clock.applied(selection.ordinary or selection.learnt)
    if left_out.clock or (
        selection.unlearnt
        and site.measurement_basis == MeasurementBasis.NET_EXPORT
        and prefers_complete_meter_snapshots(measurement_selection_policy)
    ):
        pins["age_hours_sha256"] = _age_digest(selection.unlearnt)
    return _MeterHistory(
        selection.learnt,
        selection.unlearnt,
        dropped,
        pins,
        selection.ordinary if snapshot_ids is None else (),
        selection.clock_by_day,
        filed_hours(
            left_out.clock.filed(evidence.filed) if left_out.clock else evidence.filed,
            *local_day_bounds(read_through, site.plant.timezone),
            meter_policy,
        )
        if read_through is not None
        and snapshot_ids is None
        and days == (read_through + timedelta(days=1),)
        else None,
    )


@dataclass(frozen=True)
class _TargetRuns:
    runs: dict[str, dict[str, dict[str, object]]]
    elevations: dict[str, dict[str, float]]
    arrivals: dict[str, datetime]


def _target_runs(
    days: tuple[date, ...], chosen: Iterable[tuple[MemberRun, StoredWeather]]
) -> _TargetRuns:
    runs: dict[str, dict[str, dict[str, object]]] = {day.isoformat(): {} for day in days}
    elevations: dict[str, dict[str, float]] = {day.isoformat(): {} for day in days}
    arrivals: dict[str, datetime] = {}
    for run, row in chosen:
        name, day = run.member.value, run.day.isoformat()
        arrivals[day] = max(arrivals.get(day, row.available_at), row.available_at)
        runs[day][name] = {
            "id": row.id,
            "sha256": row.sha256,
            "kind": row.kind,
            "initialised_at": row.hours[0].start.isoformat(),
        }
        elevations[day][name] = row.elevation_m
    return _TargetRuns(runs, elevations, arrivals)


class _PrepareOptions(TypedDict, total=False):
    snapshot_ids: list[int] | None
    meter_evidence_id_cutoff: int | None
    meter_withdrawal_ids: list[int] | None
    weather_ids: list[int] | None
    target_days: tuple[date, ...] | None
    meter_known_by: datetime | None
    meter_policy: MeterHourPolicy
    incident_revision_ids: list[int] | None
    meter_incident_revision_ids: list[int] | None
    # None lets the rule decide.
    learns_price_stops: bool | None
    measurement_selection_policy: str
    linked_pin: LinkedPin | None
    max_meter_end: datetime | None
    read_through: date | None
    live_readings: LiveReadings
    recorded_left_out: LeftOut | None
    pinned_clock: ClockMask | None
    stops_known_at: datetime | None
    capacity_until: date | None
    centre_runs: RecordedRuns | None
    closing: Closing | None
    recorded: Calculation | None
    shared: SharedWork | None


_HISTORY_SHA = "history_sha256"


def _manifest(
    service: _PlantInService,
    readings: _MeterHistory,
    meter_sha256: str,
    snapshot: Sequence[RunSummary],
    revision_ids: list[int],
    as_of: datetime,
    errors: dict[str, str],
) -> dict[str, object]:
    plant = service.plant
    location: Site = plant.site
    manifest: dict[str, object] = {
        "as_of": as_of.isoformat(),
        "site": {
            "latitude": location.latitude,
            "longitude": location.longitude,
            "timezone": plant.timezone,
        },
        "weather_ids": [row.id for row in snapshot],
        "meter_sha256": meter_sha256,
        **readings.pins,
        "incident_revision_ids": revision_ids,
        "facts_sha256": facts_digest(plant.facts_by_date),
        "layout_sha256": layout_digest(canonical_layout_rows(service.rows)),
        "provider_outcomes": errors,
    }
    if service.capacity_until is not None:
        manifest["capacity_until"] = service.capacity_until.isoformat()
    return manifest


@dataclass(frozen=True)
class _PreparedBase:
    work: SharedWork
    plant: PlantFacts
    slot: datetime
    first: date
    service: _PlantInService
    readings: _MeterHistory
    meter: tuple[MeterHour, ...]
    selection: WeatherSelection
    manifest: dict[str, object]


def _prepare_base(
    site: WeatherSite,
    as_of: datetime,
    errors: dict[str, str],
    options: _PrepareOptions,
) -> _PreparedBase:
    policy = options.get("measurement_selection_policy")
    if policy is not None and policy not in MEASUREMENT_POLICIES:
        raise ValueError("Unknown measurement selection policy")
    work = options.get("shared") or SharedWork()
    slot = site.slot
    first = history_start(site.facts.history_from, site.capacity)
    meter_known_by = options.get("meter_known_by")
    read_through = options.get("read_through")
    window = meter_window(site, meter_known_by, read_through=read_through)
    if (max_meter_end := options.get("max_meter_end")) is not None:
        window = replace(window, end=min(window.end, max_meter_end))
    target_days = options.get("target_days")
    days = horizons(slot, site.plant.timezone) if target_days is None else target_days
    if read_through is not None and (
        len(days) != 1 or not 1 <= (days[0] - read_through).days <= METER_LAG_DAYS
    ):
        raise ValueError("The newest day that is read is chosen for one target day alone.")
    incident_revision_ids = options.get("incident_revision_ids")
    outages = (
        _outages_read(site, window, days)
        if incident_revision_ids is None
        else pinned_incidents(site.facts.plant_id, incident_revision_ids)
    )
    revision_ids = sorted(row.revision_id for row in outages)
    meter_incident_revision_ids = options.get("meter_incident_revision_ids")
    meter_outages_rows = (
        outages
        if meter_incident_revision_ids is None
        else pinned_incidents(site.facts.plant_id, meter_incident_revision_ids)
    )
    capacity_until = options.get("capacity_until")
    service = _plant_in_service(
        site, outages, max(days) if capacity_until is None else capacity_until
    )
    plant = service.plant
    hidden, learns_price_stops = _kept_from_the_meter(
        site, work, window, meter_outages_rows, days, options.get("learns_price_stops")
    )
    readings = _meter_history(
        site,
        work,
        window,
        hidden,
        stops_learnt=hours_touched(
            (row.starts_at, row.ends_at or window.end) for row in {*meter_outages_rows} - {*hidden}
        ),
        snapshot_ids=options.get("snapshot_ids"),
        meter_evidence_id_cutoff=options.get("meter_evidence_id_cutoff"),
        meter_withdrawal_ids=options.get("meter_withdrawal_ids"),
        meter_policy=options.get("meter_policy", MeterHourPolicy.COMPLETE_HOURS),
        measurement_selection_policy=policy,
        linked_pin=options.get("linked_pin"),
        recorded_left_out=options.get("recorded_left_out"),
        pinned_clock=options.get("pinned_clock"),
        days=days,
        stops_known_at=options.get("stops_known_at"),
        read_through=read_through,
        live_readings=options.get("live_readings", LiveReadings.BY_RULE),
    )
    meter = tuple(
        sorted(
            (MeterHour(row.starts_at, row.energy_mwh) for row in readings.learnt),
            key=lambda hour: hour.start,
        )
    )
    snapshot, shared_weather = work.shared_weather(
        site, as_of=as_of, weather_ids=options.get("weather_ids")
    )
    closing = options.get("closing")
    selection = select_weather(
        plant,
        slot,
        first,
        snapshot,
        as_of=as_of,
        target_days=target_days,
        shared_weather=shared_weather,
        closing=closing,
    )
    meter_sha256 = work.meter_digest(meter)
    manifest = _manifest(service, readings, meter_sha256, snapshot, revision_ids, as_of, errors)
    if target_days is not None:
        manifest["target_days"] = [day.isoformat() for day in target_days]
    if meter_known_by is not None:
        manifest["meter_known_by"] = meter_known_by.isoformat()
    if learns_price_stops:
        manifest["learns_price_stops"] = True
    if closing is not None:
        manifest |= closing.record()
    return _PreparedBase(work, plant, slot, first, service, readings, meter, selection, manifest)


def _shared_fields(
    base: _PreparedBase, target: _TargetRuns, options: _PrepareOptions
) -> dict[str, Any]:
    return {
        "meter_sources": base.readings.learnt,
        "ordinary": base.readings.ordinary,
        "clock_by_day": base.readings.clock_by_day,
        "capacity_periods": base.service.periods,
        "centre_runs": options.get("centre_runs"),
        "closing": options.get("closing"),
        "recorded": options.get("recorded"),
        "unlearnt_hours": base.readings.unlearnt,
        "read_through": options.get("read_through"),
        "filed": base.readings.filed,
        "arrivals": target.arrivals,
        "_shared": options.get("shared"),
        "stops_known_at": options.get("stops_known_at"),
    }


def prepare_evidence(
    site: WeatherSite,
    as_of: datetime,
    errors: dict[str, str],
    **options: Unpack[_PrepareOptions],
) -> PreparedEvidence:
    """Choose target and history runs by one path, loading only the target runs' weather arrays."""
    base = _prepare_base(site, as_of, errors, options)
    target_weather = {row.id: row for row in base.work.read_weather_rows(base.selection.target_ids)}
    chosen = materialize_targets(base.selection.targets, target_weather, base.plant.timezone)
    target = _target_runs(base.selection.days, chosen)
    return PreparedEvidence(
        base.plant,
        base.slot,
        base.selection.days,
        tuple(run for run, _ in chosen),
        base.meter,
        base.selection,
        base.first,
        base.manifest,
        target.runs,
        target.elevations,
        base.readings.dropped,
        **_shared_fields(base, target, options),
    )


def load_weather_history(evidence: PreparedEvidence) -> Prepared:
    """Load the history weather arrays selected in `evidence` and assemble full `MethodInput`."""
    work = evidence._shared or SharedWork()
    history_weather = {
        row.id: row for row in work.read_weather_rows(evidence.weather_selection.history_ids)
    }
    history = materialize_history(
        evidence.weather_selection.history, history_weather, evidence.plant.timezone
    )
    inputs = MethodInput(
        evidence.plant,
        evidence.slot_at,
        evidence.target_days,
        evidence.runs,
        history,
        evidence.meter,
    )
    manifest = {**evidence.manifest, _HISTORY_SHA: history_digest(history)}
    return Prepared(
        inputs,
        manifest,
        evidence.target_runs,
        evidence.elevations,
        evidence.dropped_meter,
        meter_sources=evidence.meter_sources,
        ordinary=evidence.ordinary,
        clock_by_day=evidence.clock_by_day,
        capacity_periods=evidence.capacity_periods,
        centre_runs=evidence.centre_runs,
        closing=evidence.closing,
        recorded=evidence.recorded,
        unlearnt_hours=evidence.unlearnt_hours,
        read_through=evidence.read_through,
        filed=evidence.filed,
        arrivals=evidence.arrivals,
        missing_points=evidence.missing_points,
        _sources=evidence._sources,
        _shared=evidence._shared,
        days=evidence.days,
        weather_selection=evidence.weather_selection,
        history_start=evidence.history_start,
        stops_known_at=evidence.stops_known_at,
    )


def prepare(
    site: WeatherSite,
    as_of: datetime,
    errors: dict[str, str],
    **options: Unpack[_PrepareOptions],
) -> Prepared:
    """Capacity rows that begin after `capacity_until`, by default the last target day, are not
    read: they cannot change a figure and one of them may not be computable."""
    base = _prepare_base(site, as_of, errors, options)
    chosen, history = base.work.member_runs(base.selection, base.plant.timezone)
    target = _target_runs(base.selection.days, chosen)
    inputs = MethodInput(
        base.plant,
        base.slot,
        base.selection.days,
        tuple(run for run, _ in chosen),
        history,
        base.meter,
    )
    manifest = {**base.manifest, _HISTORY_SHA: base.work.history_digest(history)}
    return Prepared(
        inputs,
        manifest,
        target.runs,
        target.elevations,
        base.readings.dropped,
        weather_selection=base.selection,
        history_start=base.first,
        **_shared_fields(base, target, options),
    )


def _with_meter[T: PreparedCall](
    prepared: T,
    rows: tuple[Measurement, ...],
    pin: dict[str, object],
    ordinary: tuple[Measurement, ...],
) -> T:
    meter = tuple(MeterHour(row.starts_at, row.energy_mwh) for row in rows)
    manifest = {
        **prepared.manifest,
        "provisional_clock": pin,
        "meter_sha256": meter_digest(meter),
        "age_hours_sha256": _age_digest(prepared.unlearnt_hours),
    }
    if isinstance(prepared, Prepared):
        return replace(
            prepared,
            inputs=replace(prepared.inputs, meter=meter),
            _records={},
            meter_sources=rows,
            manifest=manifest,
            ordinary=ordinary,
            clock_by_day={},
        )
    return replace(
        prepared,
        meter=meter,
        meter_sources=rows,
        manifest=manifest,
        ordinary=ordinary,
        clock_by_day={},
    )


def for_target[T: PreparedCall](prepared: T, day: date) -> T:
    if not prepared.clock_by_day:
        return prepared
    mask = prepared.clock_by_day[day]
    if mask is None:
        return replace(prepared, clock_by_day={})
    rows = prepared.meter_sources
    learnt = mask.learning(rows)
    return _with_meter(prepared, learnt, mask.applied(rows), rows if learnt != rows else ())


def ordinary_history(prepared: PreparedCall) -> Prepared:
    full = load_weather_history(prepared) if isinstance(prepared, PreparedEvidence) else prepared
    pin = cast(dict[str, object], full.manifest["provisional_clock"])
    return _with_meter(
        replace(full, days=None),
        full.ordinary,
        {**pin, "fallback": True, "applied": [], "since": None},
        (),
    )


class _RecordedPrepareOptions(TypedDict, total=False):
    incident_revision_ids: list[int] | None
    meter_incident_revision_ids: list[int] | None
    max_meter_end: datetime | None
    stops_known_at: datetime | None
    shared: SharedWork | None


@dataclass(frozen=True)
class RecordedCall:
    site: WeatherSite
    as_of: datetime
    snapshot_ids: list[int]
    weather_ids: list[int]
    target_days: tuple[date, ...] | None
    meter_known_by: datetime | None
    meter_policy: MeterHourPolicy
    incident_revision_ids: list[int] | None
    measurement_selection_policy: str = LEGACY_MEASUREMENT_POLICY
    meter_evidence_id_cutoff: int | None = None
    meter_withdrawal_ids: list[int] | None = None
    # An issue made before stops were left out holds none and is replayed with every hour.
    left_out: LeftOut = field(default_factory=LeftOut)
    capacity_until: date | None = None
    centre_runs: RecordedRuns | None = None
    calculation: Calculation | None = None
    learns_price_stops: bool = False
    closing: Closing | None = None
    linked_pin: LinkedPin | None = None

    @property
    def read_through(self) -> date | None:
        return None if self.calculation is None else self.calculation.read_through

    @property
    def window(self) -> MeterWindow:
        return self.window_from(None)

    def window_from(self, rows: Sequence[Row] | None) -> MeterWindow:
        """For capacity rows already read."""
        return meter_window(
            self.site, self.meter_known_by, rows=rows, read_through=self.read_through
        )

    def _effective_max_end(
        self, incident_revision_ids: list[int] | None, max_meter_end: datetime | None
    ) -> datetime | None:
        if max_meter_end is not None or incident_revision_ids is None:
            return max_meter_end
        days = (
            horizons(self.site.slot, self.site.plant.timezone)
            if self.target_days is None
            else self.target_days
        )
        return local_day_bounds(min(days), self.site.plant.timezone)[0]

    def _prepare_options(self, options: _RecordedPrepareOptions) -> _PrepareOptions:
        incident_revision_ids = options.get("incident_revision_ids")
        stops_known_at = options.get("stops_known_at")
        return {
            "snapshot_ids": self.snapshot_ids,
            "meter_evidence_id_cutoff": self.meter_evidence_id_cutoff,
            "meter_withdrawal_ids": self.meter_withdrawal_ids,
            "weather_ids": self.weather_ids,
            "target_days": self.target_days,
            "meter_known_by": self.meter_known_by,
            "meter_policy": self.meter_policy,
            "incident_revision_ids": (
                self.incident_revision_ids
                if incident_revision_ids is None
                else incident_revision_ids
            ),
            "meter_incident_revision_ids": options.get("meter_incident_revision_ids"),
            "learns_price_stops": (
                self.learns_price_stops if incident_revision_ids is None else None
            ),
            "measurement_selection_policy": self.measurement_selection_policy,
            "linked_pin": self.linked_pin,
            "max_meter_end": self._effective_max_end(
                incident_revision_ids, options.get("max_meter_end")
            ),
            "read_through": self.read_through,
            "recorded_left_out": self.left_out if stops_known_at is None else None,
            "pinned_clock": self.left_out.clock,
            "stops_known_at": stops_known_at,
            "capacity_until": self.capacity_until,
            "centre_runs": self.centre_runs,
            "closing": self.closing,
            "recorded": self.calculation,
            "shared": options.get("shared"),
        }

    def prepare_evidence(self, **options: Unpack[_RecordedPrepareOptions]) -> PreparedEvidence:
        """Evidence-only preparation for counterfactual updates; callers needing full history
        call `prepare`."""
        return prepare_evidence(self.site, self.as_of, {}, **self._prepare_options(options))

    def prepare(self, **options: Unpack[_RecordedPrepareOptions]) -> Prepared:
        """Other revision ids or a later knowledge of the stops replay a counterfactual; by
        default the issue's own are read."""
        return prepare(self.site, self.as_of, {}, **self._prepare_options(options))


def pinned_ids(value: object) -> list[int]:
    # A missing pin would widen the read to everything held now, so it is damage, not "no pin".
    if not isinstance(value, list) or any(
        isinstance(item, bool) or not isinstance(item, int) for item in value
    ):
        raise TypeError("A recorded pin is not a list of identifiers.")
    return value


def _recorded_days(value: object) -> tuple[date, ...]:
    if not isinstance(value, list) or not value:
        raise ValueError("Recorded target days must be a nonempty list.")
    return tuple(date.fromisoformat(day) for day in value)


def _encoded(spans: Iterable[Span]) -> list[list[str]]:
    return [[start.isoformat(), end.isoformat()] for start, end in spans]


def _recorded_spans(value: Iterable[tuple[str, str]]) -> tuple[Span, ...]:
    return tuple(
        (datetime.fromisoformat(start), datetime.fromisoformat(end)) for start, end in value
    )


def recorded_left_out(inputs: Mapping[str, Any]) -> LeftOut:
    return LeftOut(
        _recorded_spans(inputs.get("stood_hours", [])),
        tuple(
            ExplainedZeros(_recorded_spans([zeros["asked"]])[0], _recorded_spans(zeros["left_out"]))
            for zeros in inputs.get("false_zeros", [])
        ),
        ClockMask.recorded(inputs["provisional_clock"]) if "provisional_clock" in inputs else None,
    )


def pins_reads(stored: Mapping[str, object]) -> bool:
    return any(key in stored for key in _READ_PINS)


def recorded_capacity_until(inputs: Mapping[str, Any]) -> date:
    """An issue that names no day read every capacity row it held."""
    recorded = inputs.get("capacity_until")
    return date.max if recorded is None else date.fromisoformat(recorded)


def _recorded_runs(version: str, pins: Mapping[str, Any] | None) -> RecordedRuns | None:
    """None also for a version that only a later release knows: how it pins runs is unknown."""
    sources = sources_of(version)
    if pins is None or not sources:
        return None
    return RecordedRuns(pinned_ids(pins["ids"]), sources)


def recorded_call(
    row: MethodIssue,
    *,
    capacity: PlantCapacity | None = None,
    stored: Mapping[str, Any] | None = None,
) -> RecordedCall:
    """A given capacity replaces the issue's own, with the dated facts and history it implies."""
    source = row.inputs if stored is None else stored
    held = row.capacity if capacity is None else capacity
    site: RecordedSite = source["site"]
    plant = undated_plant_facts(site["latitude"], site["longitude"], site["timezone"], row.facts)
    policy = source.get("measurement_selection_policy", LEGACY_MEASUREMENT_POLICY)
    if not isinstance(policy, str) or policy not in MEASUREMENT_POLICIES:
        raise ValueError("Unknown measurement selection policy.")
    return RecordedCall(
        WeatherSite(
            plant,
            row.facts,
            held,
            row.reference_at,
            Mode(row.mode),
            row.configuration.measurement_basis if row.configuration is not None else None,
        ),
        datetime.fromisoformat(source["as_of"]),
        pinned_ids(source["meter_snapshot_ids"])
        + pinned_ids(source.get("pre_exclusion_snapshot_ids", [])),
        pinned_ids(source["weather_ids"]),
        _recorded_days(source["target_days"]) if "target_days" in source else None,
        datetime.fromisoformat(source["meter_known_by"]) if "meter_known_by" in source else None,
        MeterHourPolicy(source.get("meter_policy", MeterHourPolicy.WHOLE_HOURS)),
        pinned_ids(source["incident_revision_ids"]) if pins_reads(source) else None,
        policy,
        source.get("meter_evidence_id_cutoff"),
        pinned_ids(source["meter_withdrawal_ids"]) if "meter_withdrawal_ids" in source else None,
        recorded_left_out(source),
        recorded_capacity_until(source) if capacity is None or stored is not None else None,
        _recorded_runs(row.version, source.get("centre_runs")),
        recorded_calculation(row.version, source),
        source.get("learns_price_stops", False),
        Closing.recorded(source),
        LinkedPin.recorded(source.get("linked_hours")) if policy == LINKED_POLICY else None,
    )


def prepared_together(rows: Iterable[MethodIssue]) -> list[list[MethodIssue]]:
    """The issues of one call whose first can stand for all when their inputs are read again. Days
    whose weather came at different checks were prepared apart, and each day has its own runs of
    the weather centres and its own calculation."""
    groups: dict[str, list[MethodIssue]] = {}
    for row in rows:
        shared = [
            row.inputs.get(name)
            for name in (
                "target_days",
                "weather_until",
                "centre_runs",
                "calculation",
                "provisional_clock",
                "meter_sha256",
                "measurement_selection_policy",
                "linked_hours",
                "age_hours_sha256",
            )
        ]
        groups.setdefault(json.dumps(shared, sort_keys=True), []).append(row)
    return list(groups.values())


def has_complete_pre_exclusion_meter_pin(row: MethodIssue) -> bool:
    if row.configuration is None or not pins_reads(row.inputs):
        return False
    policy = row.inputs.get("measurement_selection_policy")
    if policy not in (MEASUREMENT_POLICY, LINKED_POLICY):
        return False
    ac = row.configuration.measurement_basis == MeasurementBasis.AC_GENERATION
    if ac and policy == MEASUREMENT_POLICY:
        return True
    call = recorded_call(row)
    window = call.window
    if call.linked_pin:
        linked_hours.read_hours(
            call.linked_pin,
            row.plant_id,
            call.site.measurement_basis,
            window.start,
            window.end,
            window.cutoff,
        )
    if ac or window.end <= window.start or window.cutoff <= window.start:
        return True
    configurations = meter_configurations_at(
        row.plant, window.cutoff, evidence_id_cutoff=call.meter_evidence_id_cutoff
    )
    expected = pre_exclusion_meter_evidence(
        configurations,
        window.start,
        window.end,
        window.cutoff,
        evidence_id_cutoff=call.meter_evidence_id_cutoff,
        meter_withdrawal_ids=call.meter_withdrawal_ids,
        policy=call.measurement_selection_policy,
    )
    if not (expected.snapshot_ids | expected.unpublished_ids).issubset(call.snapshot_ids):
        return False
    return (
        not expected.withdrawal_ids
        or set(call.meter_withdrawal_ids or ()) == expected.withdrawal_ids
    )


def original_stop_revision_ids(row: MethodIssue, call: RecordedCall) -> list[int]:
    records = (
        outage_records_known_at(
            call.site,
            call.window.cutoff,
            target_days=call.target_days,
            meter_known_by=call.meter_known_by,
        )
        if call.incident_revision_ids is None
        else pinned_incidents(row.plant_id, call.incident_revision_ids)
    )
    return [
        record.revision_id
        for record in for_meter(records, call.site.measurement_basis)
        if excludes_meter_hours(record)
    ]


class _CounterfactualOptions(TypedDict, total=False):
    capacity: Required[PlantCapacity]
    incident_revision_ids: Required[list[int]]
    max_meter_end: datetime | None
    stops_known_at: datetime | None
    shared: SharedWork | None


def _counterfactual_options(
    row: MethodIssue, options: _CounterfactualOptions
) -> tuple[RecordedCall, _RecordedPrepareOptions]:
    incident_revision_ids = options["incident_revision_ids"]
    stops_known_at = options.get("stops_known_at")
    changed = recorded_call(row, capacity=options["capacity"])
    meter_revision_ids: list[int] | None = None
    if not has_complete_pre_exclusion_meter_pin(row):
        original_stops = original_stop_revision_ids(row, recorded_call(row))
        meter_revision_ids = sorted({*incident_revision_ids, *original_stops})
    effective_stops = (
        stops_known_at
        if stops_known_at is not None and _answered_since(row, changed, stops_known_at)
        else None
    )
    return changed, {
        "incident_revision_ids": incident_revision_ids,
        "meter_incident_revision_ids": meter_revision_ids,
        "max_meter_end": options.get("max_meter_end"),
        "stops_known_at": effective_stops,
        "shared": options.get("shared"),
    }


def prepare_counterfactual_evidence(
    row: MethodIssue, **options: Unpack[_CounterfactualOptions]
) -> tuple[RecordedCall, PreparedEvidence]:
    """Prepare counterfactual weather evidence using current records, falling back to the union
    of original and current meter exclusions whenever the issue lacks a complete pre-exclusion
    pin. The stops are read again only where a person has since answered about other zeros."""
    changed, prepare_options = _counterfactual_options(row, options)
    return changed, changed.prepare_evidence(**prepare_options)


def prepare_counterfactual_call(
    row: MethodIssue, **options: Unpack[_CounterfactualOptions]
) -> tuple[RecordedCall, Prepared]:
    """Prepare a full counterfactual replay using current records."""
    changed, prepare_options = _counterfactual_options(row, options)
    return changed, changed.prepare(**prepare_options)


def _answered_since(row: MethodIssue, call: RecordedCall, known_at: datetime) -> bool:
    window = call.window
    known = false_zeros(row.plant_id, window.start, window.end, known_at)
    return tuple(zeros.asked for zeros in known) != call.left_out.asked


def outage_records_known_at(
    site: WeatherSite,
    known_at: datetime,
    *,
    target_days: tuple[date, ...] | None = None,
    meter_known_by: datetime | None = None,
) -> tuple[IncidentEvidence, ...]:
    """Every record a preparation reads, as known at `known_at` instead of the meter's cutoff."""
    window = replace(meter_window(site, meter_known_by), cutoff=known_at)
    days = horizons(site.slot, site.plant.timezone) if target_days is None else target_days
    return _outages_read(site, window, days)


def recorded_weather_inputs_match(row: MethodIssue, replay: PreparedCall) -> bool:
    return (
        replay.manifest["weather_ids"] == sorted(pinned_ids(row.inputs["weather_ids"]))
        and all(
            run["id"] in row.inputs["weather_ids"] for run in row.inputs["target_runs"].values()
        )
        and replay.manifest["history_sha256"] == row.inputs["history_sha256"]
        and replay.target_runs[row.target_date.isoformat()] == row.inputs["target_runs"]
    )


def recorded_centre_runs_match(row: MethodIssue, replay: PreparedCall) -> bool:
    recorded = row.inputs.get("centre_runs")
    return recorded is None or replay.centre_pins(row.target_date, row.version) == recorded


def recorded_inputs_match(row: MethodIssue, replay: PreparedCall) -> bool:
    digests: list[str] = ["meter_sha256"]
    if "provisional_clock" in row.inputs:
        if replay.manifest.get("provisional_clock") != row.inputs["provisional_clock"]:
            return False
        digests.append("age_hours_sha256")
    if pins_reads(row.inputs):
        digests.append("facts_sha256")
    if "layout_sha256" in row.inputs:
        digests.append("layout_sha256")
    return (
        recorded_weather_inputs_match(row, replay)
        and recorded_centre_runs_match(row, replay)
        and replay.manifest.get("linked_hours") == row.inputs.get("linked_hours")
        and replay.manifest["measurement_selection_policy"]
        == row.inputs.get("measurement_selection_policy", LEGACY_MEASUREMENT_POLICY)
        and replay.manifest.get("meter_withdrawal_ids") == row.inputs.get("meter_withdrawal_ids")
        and all(replay.manifest[key] == row.inputs[key] for key in digests)
    )
