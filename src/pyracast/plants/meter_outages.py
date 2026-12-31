from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import cast
from zoneinfo import ZoneInfo

from pyracast.plants.capacity import capacity_rows, latest_capacity
from pyracast.plants.incident_policy import IncidentEvidence, producing_line
from pyracast.plants.models import PlantCapacity
from pyracast.plants.standing import ProducingLine

_HOUR = timedelta(hours=1)

type Reading = tuple[datetime, datetime, float]


@dataclass(frozen=True, slots=True)
class MeterOutages:
    """The outages of a plant and what tells whether a planned stop among them took place."""

    incidents: tuple[IncidentEvidence, ...]
    line: ProducingLine
    zone: ZoneInfo

    def answered_by(
        self, readings: Iterable[Reading], *, keep_called: bool = False
    ) -> tuple[IncidentEvidence, ...]:
        """The outages with each planned stop cut to the plant hours that did not produce. An hour
        without a reading wholly inside the plan keeps the plan.

        A stop that the system expected is a forecast: `keep_called` leaves it whole where a
        forecast is shown or scored, so that a wrong one counts as one."""
        if not self._planned:
            return self.incidents
        known = tuple(
            (begin.astimezone(UTC), finish.astimezone(UTC), energy)
            for begin, finish, energy in readings
        )
        return tuple(
            part
            for row in self.incidents
            for part in (
                self._still_parts(row, known)
                if row.planned and not (keep_called and row.called)
                else (row,)
            )
        )

    def judged_span(self, start: datetime, end: datetime) -> tuple[datetime, datetime]:
        """The span whose readings decide which outages hold between two instants."""
        if not self._planned:
            return start, end
        return self._hour_start(start), self._next_hour(end - timedelta.resolution)

    @property
    def _planned(self) -> bool:
        return any(row.planned for row in self.incidents)

    def _still_parts(
        self, plan: IncidentEvidence, readings: Sequence[Reading]
    ) -> Iterator[IncidentEvidence]:
        plan_end = cast(datetime, plan.ends_at)
        near = [row for row in readings if plan.starts_at <= row[0] and row[1] <= plan_end]
        still_from = start = plan.starts_at.astimezone(UTC)
        while start < plan_end:
            end = min(self._next_hour(start), plan_end)
            if self.line.produced(_energy(near, start, end) / ((end - start) / _HOUR), start):
                if still_from < start:
                    yield replace(plan, starts_at=still_from, ends_at=start)
                still_from = end
            start = end
        if still_from < plan_end:
            yield replace(plan, starts_at=still_from)

    def _hour_start(self, moment: datetime) -> datetime:
        local = moment.astimezone(self.zone)
        return moment - timedelta(
            minutes=local.minute, seconds=local.second, microseconds=local.microsecond
        )

    def _next_hour(self, moment: datetime) -> datetime:
        return self._hour_start(moment) + _HOUR


NO_OUTAGES = MeterOutages((), ProducingLine(()), ZoneInfo("UTC"))


def _energy(readings: Sequence[Reading], start: datetime, end: datetime) -> float:
    return sum(
        energy * ((min(end, finish) - max(start, begin)) / (finish - begin))
        for begin, finish, energy in readings
        if begin < end and finish > start
    )


def meter_outages(
    plant_id: int,
    incidents: Sequence[IncidentEvidence],
    known_at: datetime,
    zone: str,
    *,
    losses: Iterable[IncidentEvidence] | None = None,
    capacity: PlantCapacity | None = None,
) -> MeterOutages:
    """`losses` stand for the partial ones among `incidents` where those leave some out. A given
    capacity list, such as the corrected one of a replay, replaces the one known then."""
    line = NO_OUTAGES.line
    if any(row.planned for row in incidents) and (
        capacity := capacity or latest_capacity(plant_id, as_of=known_at)
    ):
        line = producing_line(
            capacity_rows(capacity), incidents if losses is None else losses, zone
        )
    return MeterOutages(tuple(incidents), line, ZoneInfo(zone))
