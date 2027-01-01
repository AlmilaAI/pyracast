from collections.abc import Iterable
from typing import Protocol

from pyracast.incidents.evidence import IncidentEvidence, producing_line

__all__ = [
    "IncidentEvidence",
    "excludes_meter_hours",
    "for_meter",
    "hides_detection_hours",
    "impact_unknown",
    "producing_line",
]


class _WithGridLimit(Protocol):
    @property
    def grid_limit_mw(self) -> float | None: ...


def for_meter[T: _WithGridLimit](records: Iterable[T], basis: str | None) -> tuple[T, ...]:
    if basis == "net_export":
        return tuple(records)
    return tuple(row for row in records if row.grid_limit_mw is None)


def excludes_meter_hours(row: IncidentEvidence) -> bool:
    # Business rule: hours of a whole stop or a grid limit do not teach, or they would lower the
    # forecast of the days the plant runs. `read_by_learning` lets a stop teach where the system
    # calls no zero for such hours to come.
    # A positive export can still be limited. Equipment losses scale the plant instead.
    return (
        (row.stops_plant or row.grid_limit_mw is not None)
        and row.cancelled_at is None
        and not row.read_by_learning
    )


def hides_detection_hours(row: IncidentEvidence) -> bool:
    return (row.stops_plant or row.effect_unknown) and row.cancelled_at is None


def impact_unknown(row: IncidentEvidence) -> bool:
    return row.effect_unknown
