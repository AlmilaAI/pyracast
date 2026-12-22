from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal

from pyracast.plants.compared_hours import known_energy_difference, rounded_sum

from .as_issued_scores import (
    VARIANTS,
    DayScore,
    VariantScore,
    VariantSummary,
    summarise_variant,
)

type Group = Literal["recorded", "stand_in"]
type StandInReason = Literal["before_first_morning", "missed"]
type OutageRecords = Literal["pinned", "receipt_time"]

GROUPS: tuple[Group, ...] = ("recorded", "stand_in")


@dataclass(frozen=True, slots=True)
class DayInputs:
    kind: Group
    reason: StandInReason | None
    issue_id: int | None
    slot_at: datetime
    as_of: datetime | None
    meter_known_by: datetime | None
    outages: OutageRecords
    target_runs: Mapping[str, Mapping[str, object]]


@dataclass(frozen=True, slots=True)
class ArmDay:
    status: str
    error: str | None
    uncorrected_hours: int | None
    capacity_revision: int | None
    capacity_known_at: datetime | None
    outages_known_at: datetime | None
    score: DayScore | None


@dataclass(frozen=True, slots=True)
class PairedScore:
    """B minus A in MWh; a negative change in absolute error means B came closer."""

    absolute_error_change_mwh: float
    error_change_mwh: float


@dataclass(frozen=True, slots=True)
class DayReplay:
    day: date
    inputs: DayInputs
    a: ArmDay
    b: ArmDay
    pairs: Mapping[str, PairedScore | None]


@dataclass(frozen=True, slots=True)
class Mismatch:
    issue_id: int
    day: date
    inputs_equal: bool | None
    output_equal: bool | None
    error: str | None


@dataclass(frozen=True, slots=True)
class ReplayCheck:
    recorded: int
    equal: int
    mismatches: tuple[Mismatch, ...]


@dataclass(frozen=True, slots=True)
class GroupComparison:
    paired_days: int
    unpaired_days: int
    a: VariantSummary
    b: VariantSummary
    absolute_error_change_sum_mwh: float | None
    b_closer: int
    a_closer: int
    equal: int


@dataclass(frozen=True, slots=True)
class ReplayArm:
    version: str
    records_known_at: datetime | None


@dataclass(frozen=True, slots=True)
class ReplayReport:
    plant_id: int
    first_day: date
    last_day: date
    read_at: datetime
    decision_rule: str
    arms: Mapping[str, ReplayArm]
    days: tuple[DayReplay, ...]
    replay_check: ReplayCheck
    summary: Mapping[str, Mapping[str, GroupComparison]]


def unpaired() -> dict[str, PairedScore | None]:
    return dict.fromkeys((variant.key for variant in VARIANTS), None)


def pair_day(a: DayScore, b: DayScore) -> dict[str, PairedScore | None]:
    pairs = unpaired()
    for variant in VARIANTS:
        error_a = a.variants[variant.key].forecast_error_mwh
        error_b = b.variants[variant.key].forecast_error_mwh
        if error_a is not None and error_b is not None:
            pairs[variant.key] = PairedScore(
                known_energy_difference(abs(error_b), abs(error_a)),
                known_energy_difference(error_b, error_a),
            )
    return pairs


def _paired(
    days: Sequence[DayReplay], key: str
) -> list[tuple[VariantScore, VariantScore, PairedScore]]:
    return [
        (day.a.score.variants[key], day.b.score.variants[key], pair)
        for day in days
        if (pair := day.pairs[key]) is not None
        and day.a.score is not None
        and day.b.score is not None
    ]


def _compare_variant(days: Sequence[DayReplay], key: str) -> GroupComparison:
    paired = _paired(days, key)
    changes = [pair.absolute_error_change_mwh for _, _, pair in paired]
    return GroupComparison(
        paired_days=len(paired),
        unpaired_days=len(days) - len(paired),
        a=summarise_variant([a for a, _, _ in paired]),
        b=summarise_variant([b for _, b, _ in paired]),
        absolute_error_change_sum_mwh=rounded_sum(changes),
        b_closer=sum(change < 0 for change in changes),
        a_closer=sum(change > 0 for change in changes),
        equal=sum(change == 0 for change in changes),
    )


def compare_group(days: Sequence[DayReplay]) -> dict[str, GroupComparison]:
    return {variant.key: _compare_variant(days, variant.key) for variant in VARIANTS}


def compare_groups(days: Sequence[DayReplay]) -> dict[str, dict[str, GroupComparison]]:
    return {
        group: compare_group([day for day in days if day.inputs.kind == group]) for group in GROUPS
    }
