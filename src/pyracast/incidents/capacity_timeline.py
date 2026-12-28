from bisect import bisect_right
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from math import fsum, isclose, isfinite
from statistics import fmean

from pyracast.local_time import local_day_bounds
from pyracast.plants.capacity import AC_MATCH_TOLERANCE, Row, covering, local_day
from pyracast.shared_correction.part_out import PartInService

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
    grid_limit_mw: float | None = None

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


def _recorded_station_ac(row: Row) -> dict[int, float]:
    return {
        station.number: station.ac_capacity_mw
        for station in row.stations
        if station.ac_capacity_mw is not None
    }


def _station_weights(row: Row) -> dict[int, float]:
    """What each station counts for among the plant's stations: its inverter power. A station
    without one takes its part of what the others leave of the plant's total, else their average."""
    count = row.inverter_station_count or 0
    recorded = _recorded_station_ac(row)
    equal = dict.fromkeys(range(1, count + 1), 1.0)
    if not recorded:
        return equal
    unrecorded_mw = (row.inverter_capacity_mw or 0) - fsum(recorded.values())
    each_mw = (
        unrecorded_mw / (count - len(recorded))
        if len(recorded) < count and unrecorded_mw > AC_MATCH_TOLERANCE
        else fmean(recorded.values())
    )
    weights = dict.fromkeys(equal, each_mw) | recorded
    # Equal powers count as whole stations, so rounding never tells them from an unrecorded plant.
    return equal if isclose(min(weights.values()), max(weights.values())) else weights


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
        """Distinct stations out take their own part of the row's panels; a stated panel total is
        an absolute ceiling in MWp and the lowest one in force wins."""
        in_service = self.row.dc_capacity_mw
        if self.stations_out:
            in_service = self._left_by_stations(in_service)
        ceilings = [loss.panels_mw for loss in self.losses if loss.panels_mw is not None]
        dc_mw = min([in_service, *ceilings])
        if not isfinite(dc_mw) or dc_mw <= 0:
            raise CapacityInServiceError(self.day)
        return dc_mw

    @property
    def share_out(self) -> float:
        """The part of the row's panels that is out of service."""
        return 1 if self.every_station_out else 1 - self.dc_mw / self.row.dc_capacity_mw

    @property
    def inverter_ac_mw(self) -> float | None:
        """Inverter AC left while stations are out; None where none is out or no AC is on record.
        A share of the export limit is no substitute: a plant can reach it with a station out."""
        if not (out := self.stations_out):
            return None
        weights = self._checked_weights()
        by_station = _recorded_station_ac(self.row)
        if len(by_station) == len(weights):
            return fsum(ac for number, ac in by_station.items() if number not in out)
        whole = self.row.inverter_capacity_mw
        return None if whole is None else self._left_by_stations(whole)

    def part_in_service(self, cap_mw: float) -> PartInService | None:
        """None while no loss is in force. `cap_mw` is the whole plant's; stations take their part
        of it along where no inverter power is on record, panels leave it."""
        if not self.losses:
            return None
        limit_mw = cap_mw
        if self.stations_out:
            ac_mw = self.inverter_ac_mw
            limit_mw = self._left_by_stations(cap_mw) if ac_mw is None else min(cap_mw, ac_mw)
        grid = min(
            (loss.grid_limit_mw for loss in self.losses if loss.grid_limit_mw is not None),
            default=None,
        )
        return PartInService(self.dc_mw / self.row.dc_capacity_mw, limit_mw, grid)

    def _checked_weights(self) -> dict[int, float]:
        weights = _station_weights(self.row)
        if not self.stations_out <= weights.keys():
            raise ValueError(f"Stations out on {self.day} are not in the row's station count.")
        return weights

    def _left_by_stations(self, whole_mw: float) -> float:
        weights = self._checked_weights()
        left = fsum(weight for number, weight in weights.items() if number not in self.stations_out)
        return whole_mw * left / fsum(weights.values())


@dataclass(frozen=True)
class CapacityPeriod:
    """In force from its start until the next period; the last one has no end."""

    starts_at: datetime
    capacity: CapacityInService


@dataclass(frozen=True)
class CapacityTimeline:
    zone: str
    periods: tuple[CapacityPeriod, ...]

    def at(self, moment: datetime) -> CapacityPeriod:
        index = bisect_right(self.periods, moment, key=lambda period: period.starts_at)
        if index == 0:
            raise ValueError(f"The capacity list starts after {moment.isoformat()}.")
        return self.periods[index - 1]

    def slices(
        self, start: datetime, end: datetime
    ) -> tuple[tuple[datetime, datetime, CapacityInService], ...]:
        """Sub-intervals of `[start, end)` with constant capacity in service."""
        start_utc, end_utc = start.astimezone(UTC), end.astimezone(UTC)
        if end_utc <= start_utc:
            raise ValueError("Slice end must follow start.")
        index = bisect_right(self.periods, start_utc, key=lambda period: period.starts_at) - 1
        if index < 0:
            raise ValueError(f"The capacity list starts after {start.isoformat()}.")
        spans: list[tuple[datetime, datetime, CapacityInService]] = []
        while index < len(self.periods) and self.periods[index].starts_at < end_utc:
            piece_start = max(start_utc, self.periods[index].starts_at.astimezone(UTC))
            piece_end = (
                min(end_utc, self.periods[index + 1].starts_at.astimezone(UTC))
                if index + 1 < len(self.periods)
                else end_utc
            )
            spans.append((piece_start, piece_end, self.periods[index].capacity))
            index += 1
        return tuple(spans)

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
) -> CapacityTimeline:
    """The panels in service from the first capacity row on, with one period per change."""
    losses = tuple(losses)
    row_starts = [local_day_bounds(row.first_day, zone)[0] for row in rows]
    # In UTC the two passes of a repeated clock hour stay two edges.
    edges = {
        edge.astimezone(UTC)
        for loss in losses
        for edge in (loss.starts_at, loss.back_at)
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
            )
            for moment in sorted(edges | set(row_starts))
        ),
    )
