from bisect import bisect_right
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from math import fsum, isfinite

from pyracast.irradiance import local_day_bounds
from pyracast.plants.capacity import Row, covering, local_day

DAY = timedelta(days=1)

type Span = tuple[datetime, datetime | None]


class CapacityInServiceError(ValueError):
    def __init__(self, day: date) -> None:
        super().__init__(f"No finite positive panel capacity stays in service on {day}.")
        self.day = day


@dataclass(frozen=True)
class PartialOutage:
    starts_at: datetime
    ends_at: datetime | None
    stations: frozenset[int]
    panels_mw: float | None
    recorded_by_system: bool = False
    # Read from the production data; a person's open record stays open until a person ends it.
    inferred_return_at: datetime | None = None

    def __post_init__(self) -> None:
        if self.inferred_return_at is None:
            return
        if not self.recorded_by_system:
            raise ValueError("Only the system's own record may carry an inferred return.")
        if self.inferred_return_at.astimezone(UTC) <= self.starts_at.astimezone(UTC):
            raise ValueError("An inferred return comes after the start of the outage.")

    @property
    def back_at(self) -> datetime | None:
        return self.inferred_return_at if self.ends_at is None else self.ends_at

    def lasts_until(self, moment: datetime) -> bool:
        return self.back_at is None or moment <= self.back_at


def in_force(span: Span, moment: datetime) -> bool:
    start, end = span
    return start <= moment and (end is None or moment < end)


@dataclass(frozen=True)
class CapacityInService:
    day: date
    row: Row
    losses: tuple[PartialOutage, ...]

    @property
    def stations_out(self) -> frozenset[int]:
        """A station named by two records counts once."""
        return frozenset().union(*(loss.stations for loss in self.losses))

    @property
    def every_station_out(self) -> bool:
        count = self.row.inverter_station_count
        return count is not None and len(self.stations_out) >= count

    @property
    def dc_mw(self) -> float:
        """Distinct stations out reduce the row's panels by equal shares; a stated panel total is
        an absolute ceiling in MWp and the lowest one in force wins."""
        in_service = self.row.dc_capacity_mw
        if out := self.stations_out:
            count = self._checked_station_count()
            in_service = in_service * (count - len(out)) / count
        ceilings = [loss.panels_mw for loss in self.losses if loss.panels_mw is not None]
        dc_mw = min([in_service, *ceilings])
        if not isfinite(dc_mw) or dc_mw <= 0:
            raise CapacityInServiceError(self.day)
        return dc_mw

    @property
    def inverter_ac_mw(self) -> float | None:
        """Inverter AC left while stations are out; None where none is out or no AC is on record.
        A share of the export limit is no substitute: a plant can reach it with a station out."""
        if not (out := self.stations_out):
            return None
        count = self._checked_station_count()
        by_station = {
            station.number: station.ac_capacity_mw
            for station in self.row.stations
            if station.ac_capacity_mw is not None
        }
        if len(by_station) == count:
            return fsum(ac for number, ac in by_station.items() if number not in out)
        whole = self.row.inverter_capacity_mw
        return None if whole is None else whole * (count - len(out)) / count

    def _checked_station_count(self) -> int:
        count = self.row.inverter_station_count
        if count is None or max(self.stations_out) > count:
            raise ValueError(f"Stations out on {self.day} are not in the row's station count.")
        return count


@dataclass(frozen=True)
class CapacityPeriod:
    """In force from its start until the next period; the last one has no end."""

    starts_at: datetime
    capacity: CapacityInService
    # A full, planned or unknown-effect outage: the panels above say nothing about the output.
    whole_plant_out: bool


@dataclass(frozen=True)
class CapacityTimeline:
    zone: str
    periods: tuple[CapacityPeriod, ...]

    def at(self, moment: datetime) -> CapacityPeriod:
        index = bisect_right(self.periods, moment, key=lambda period: period.starts_at)
        if index == 0:
            raise ValueError(f"The capacity list starts after {moment.isoformat()}.")
        return self.periods[index - 1]

    def on(self, day: date) -> CapacityInService:
        """What the plant keeps for a reader of whole days: a loss counts on the days it covers
        whole."""
        start, end = local_day_bounds(day, self.zone)
        at_midnight = self.at(start).capacity
        lasting = tuple(loss for loss in at_midnight.losses if loss.lasts_until(end))
        return CapacityInService(day, at_midnight.row, lasting)

    def change_days(self) -> list[date]:
        """A change after midnight reaches the readers of whole days on the next day."""
        days = {period.capacity.day for period in self.periods}
        after_midnight = {
            period.capacity.day
            for period in self.periods
            if period.starts_at > local_day_bounds(period.capacity.day, self.zone)[0]
        }
        return sorted(days | {day + DAY for day in after_midnight})


def capacity_timeline(
    rows: Sequence[Row],
    losses: Iterable[PartialOutage],
    zone: str,
    whole_plant_outages: Iterable[Span] = (),
) -> CapacityTimeline:
    """The panels in service from the first capacity row on, with one period per change."""
    losses, outages = tuple(losses), tuple(whole_plant_outages)
    row_starts = [local_day_bounds(row.first_day, zone)[0] for row in rows]
    spans = [*((loss.starts_at, loss.back_at) for loss in losses), *outages]
    # In UTC the two passes of a repeated clock hour stay two edges.
    edges = {
        edge.astimezone(UTC)
        for span in spans
        for edge in span
        if edge is not None and edge > row_starts[0]
    }
    return CapacityTimeline(
        zone,
        tuple(
            CapacityPeriod(
                moment,
                CapacityInService(
                    day := local_day(moment, zone),
                    covering(rows, day),
                    tuple(
                        loss for loss in losses if in_force((loss.starts_at, loss.back_at), moment)
                    ),
                ),
                any(in_force(outage, moment) for outage in outages),
            )
            for moment in sorted(edges | set(row_starts))
        ),
    )
