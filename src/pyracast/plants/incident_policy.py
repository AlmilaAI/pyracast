from collections.abc import Iterable
from typing import Protocol

from pyracast.incidents.evidence import (
    IncidentEvidence as IncidentEvidence,
)


class _WithGridLimit(Protocol):
    @property
    def grid_limit_mw(self) -> float | None: ...


def for_meter[T: _WithGridLimit](records: Iterable[T], basis: str | None) -> tuple[T, ...]:
    if basis == "net_export":
        return tuple(records)
    return tuple(row for row in records if row.grid_limit_mw is None)


def excludes_meter_hours(row: IncidentEvidence) -> bool:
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
