from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

from pyracast.forecast_method.method import choose_version
from pyracast.incidents.evidence import IncidentEvidence
from pyracast.openmeteo.access import Mode
from pyracast.plants.capacity import Row, capacity_rows, covering, history_start, latest_capacity
from pyracast.plants.comparison_figure import (
    RESOLUTION_MINUTES,
    issued_hourly_forecast,
    usable_hourly_figure,
)
from pyracast.plants.issued_forecasts import day_ahead_issues
from pyracast.plants.layout import plant_version
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueStatus,
    Plant,
    PlantCapacity,
    PlantMethodFacts,
)
from pyracast.stored_data import DamagedStoredDataError, decoding

from .as_issued_reads import (
    DAY_AHEAD_DECISION_RULE,
    SpanTruth,
    by_hour_start,
    counted_issue,
    day_ahead_decision_cutoff,
    day_evidence,
    span_truth,
)
from .as_issued_scores import CountedIssue, DayEvidence, score_day
from .computed_day import ComputedDay
from .inputs import (
    Prepared,
    RecordedCall,
    WeatherSite,
    outage_records_known_at,
    prepare,
    prepare_counterfactual_call,
    recorded_call,
    recorded_inputs_match,
)
from .issue import UnknownVersionError
from .payloads import hourly_power, power_payload, recorded_steps
from .replay_hours import ReplayedHours, hourly_report, pair_hours
from .replay_scores import (
    ArmDay,
    DayInputs,
    DayReplay,
    Mismatch,
    ReplayArm,
    ReplayCheck,
    ReplayReport,
    StandInReason,
    compare_groups,
    pair_day,
    unpaired,
)
from .replay_versions import replay_forecast, replayable_versions, uncorrected_hours
from .retrospective import day_ahead_slot, first_morning_at, latest_facts
from .retrospective_runtime import PastConfiguration, past_configuration, past_weather_site

RECORDS_UNAVAILABLE = "records_unavailable"
_CONTEXT = "replay_forecast_method"
_ISSUED = MethodIssueStatus.ISSUED
_METHOD_ERROR = MethodIssueStatus.METHOD_ERROR

type HourlyFigure = Mapping[tuple[datetime, datetime], float]


@dataclass(frozen=True)
class ReplayArms:
    candidate: str | None
    records_known_at: datetime | None


@dataclass(frozen=True)
class DayOutput:
    status: str
    steps: list[dict[str, object]]
    figure: HourlyFigure
    uncorrected_hours: int | None = None


@dataclass(frozen=True)
class ArmOutput:
    error: str | None
    days: Mapping[date, DayOutput]


@dataclass(frozen=True)
class _Arm:
    status: str
    error: str | None
    capacity: PlantCapacity | None
    capacity_known_at: datetime | None
    outages_known_at: datetime | None
    figure: HourlyFigure | None = None
    uncorrected_hours: int | None = None


@dataclass(frozen=True)
class _Span:
    plant: Plant
    now: datetime
    arms: ReplayArms
    truth: SpanTruth
    counted: Mapping[date, MethodIssue]
    recorded: Mapping[int, MethodIssue]
    first_morning: datetime | None
    facts: PlantMethodFacts | None
    capacity: PlantCapacity | None
    records_capacity: PlantCapacity | None
    tolerance_percent: Decimal


@dataclass(frozen=True)
class _ReplayedDay:
    scores: DayReplay
    hours: ReplayedHours
    mismatch: Mismatch | None = None


def _day_output(day: ComputedDay, site: WeatherSite, rows: Sequence[Row]) -> DayOutput:
    if day.status != "issued":
        return DayOutput(day.status, [], {})
    if site.measurement_basis is None:
        raise ValueError("Forecast replay requires a plant measurement basis.")
    steps = hourly_power(day)
    payload = power_payload(
        steps,
        day.day,
        site.plant,
        covering(rows, day.day),
        RESOLUTION_MINUTES,
        site.measurement_basis,
    )
    intervals = cast(list[dict[str, Any]], payload["intervals"])
    return DayOutput(
        day.status,
        recorded_steps(steps, day),
        usable_hourly_figure(intervals),
        uncorrected_hours(day),
    )


def run_arm(version: str, prepared: Prepared, site: WeatherSite, day: date) -> ArmOutput:
    """The morning's output contract: version, ordered target days and every issued day whole."""
    try:
        computed = replay_forecast(version, prepared, day)
        rows = capacity_rows(site.capacity)
        return ArmOutput(None, {day.day: _day_output(day, site, rows) for day in computed})
    except Exception as error:  # The morning turns any failure of a version into method_error.
        return ArmOutput(type(error).__name__, {})


def output_reproduced(steps: object, issued_figure: HourlyFigure, output: DayOutput) -> bool:
    return output.status == _ISSUED and output.steps == steps and output.figure == issued_figure


def _from_output(
    output: ArmOutput,
    day: date,
    capacity: PlantCapacity | None,
    capacity_known_at: datetime,
    outages_known_at: datetime,
) -> _Arm:
    produced = output.days.get(day)
    if produced is None:
        return _Arm(_METHOD_ERROR, output.error, capacity, capacity_known_at, outages_known_at)
    figure = produced.figure if produced.status == _ISSUED else None
    return _Arm(
        produced.status,
        None,
        capacity,
        capacity_known_at,
        outages_known_at,
        figure,
        produced.uncorrected_hours,
    )


def _revision(capacity: PlantCapacity | None) -> int | None:
    return None if capacity is None else capacity.revision


def _evidence(span: _Span, day: date, issue: CountedIssue | None, arm: _Arm) -> DayEvidence | None:
    if arm.figure is None:
        return None
    return day_evidence(span.truth, day, issue, by_hour_start(arm.figure))


def _arm_day(arm: _Arm, evidence: DayEvidence | None) -> ArmDay:
    return ArmDay(
        arm.status,
        arm.error,
        arm.uncorrected_hours,
        _revision(arm.capacity),
        arm.capacity_known_at,
        arm.outages_known_at,
        None if evidence is None else score_day(evidence),
    )


def _replayed_day(
    span: _Span,
    day: date,
    issue: CountedIssue | None,
    inputs: DayInputs,
    a: _Arm,
    b: _Arm,
    *,
    mismatch: Mismatch | None = None,
) -> _ReplayedDay:
    evidence_a, evidence_b = _evidence(span, day, issue, a), _evidence(span, day, issue, b)
    day_a, day_b = _arm_day(a, evidence_a), _arm_day(b, evidence_b)
    pairs, hours = unpaired(), None
    if mismatch is None:
        if day_a.score is not None and day_b.score is not None:
            pairs = pair_day(day_a.score, day_b.score)
        if evidence_a is not None and evidence_b is not None:
            hours = pair_hours(evidence_a, evidence_b, span.tolerance_percent)
    return _ReplayedDay(
        DayReplay(day, inputs, day_a, day_b, pairs),
        ReplayedHours(day, inputs.kind, hours),
        mismatch,
    )


def _ids(records: Sequence[IncidentEvidence]) -> list[int]:
    return sorted(row.revision_id for row in records)


def _arm_b_version(span: _Span, default: str) -> str:
    return default if span.arms.candidate is None else span.arms.candidate


def _recorded_counterfactual(
    span: _Span, row: MethodIssue, call: RecordedCall, day: date, known_at: datetime
) -> _Arm:
    capacity = span.records_capacity
    unavailable = _Arm(RECORDS_UNAVAILABLE, None, capacity, known_at, known_at)
    history_from = row.facts.history_from
    if capacity is None or history_start(history_from, capacity) != history_start(
        history_from, row.capacity
    ):
        return unavailable
    changed = recorded_call(row, capacity=capacity)
    records = outage_records_known_at(
        changed.site, known_at, target_days=call.target_days, meter_known_by=call.meter_known_by
    )
    try:
        changed, prepared = prepare_counterfactual_call(
            row, capacity=capacity, incident_revision_ids=_ids(records)
        )
    except ValueError as error:
        return _Arm(_METHOD_ERROR, type(error).__name__, capacity, known_at, known_at)
    output = run_arm(_arm_b_version(span, row.version), prepared, changed.site, day)
    return _from_output(output, day, capacity, known_at, known_at)


def _recorded_b(
    span: _Span, row: MethodIssue, call: RecordedCall, prepared: Prepared, day: date
) -> _Arm:
    known_at = span.arms.records_known_at
    if known_at is not None:
        return _recorded_counterfactual(span, row, call, day, known_at)
    output = run_arm(_arm_b_version(span, row.version), prepared, call.site, day)
    return _from_output(output, day, row.capacity, row.reference_at, call.window.cutoff)


def _recorded_inputs(
    row: MethodIssue, call: RecordedCall | None, prepared: Prepared | None, day: date
) -> DayInputs:
    return DayInputs(
        kind="recorded",
        reason=None,
        issue_id=row.pk,
        slot_at=row.reference_at,
        as_of=None if call is None else call.as_of,
        meter_known_by=None if call is None else call.meter_known_by,
        outages="pinned" if "incident_revision_ids" in row.inputs else "receipt_time",
        target_runs={} if prepared is None else prepared.target_runs[day.isoformat()],
    )


def _b_not_run(span: _Span, a: _Arm) -> _Arm:
    """Arm B on a day whose shared step stopped arm A, at the records time when one is given."""
    known_at = span.arms.records_known_at
    if known_at is None:
        return replace(a, figure=None)
    return replace(
        a,
        figure=None,
        capacity=span.records_capacity,
        capacity_known_at=known_at,
        outages_known_at=known_at,
    )


def _unreadable_day(
    span: _Span, day: date, counted: MethodIssue, row: MethodIssue, fault: str
) -> _ReplayedDay:
    stored = issued_hourly_forecast(counted, context=_CONTEXT)
    slot = row.reference_at
    failed = _Arm(_METHOD_ERROR, fault, row.capacity, slot, slot, stored)
    return _replayed_day(
        span,
        day,
        counted_issue(counted),
        _recorded_inputs(row, None, None, day),
        failed,
        _b_not_run(span, failed),
        mismatch=Mismatch(row.pk, day, None, None, fault),
    )


def _recorded_day(span: _Span, day: date, counted: MethodIssue) -> _ReplayedDay:
    row = span.recorded[counted.pk]
    if row.version not in replayable_versions():
        return _unreadable_day(span, day, counted, row, UnknownVersionError.__name__)
    row.facts.plant = span.plant
    try:
        with decoding("method_issue", row.pk):
            call = recorded_call(row)
            prepared = call.prepare()
            inputs_equal = recorded_inputs_match(row, prepared)
    except DamagedStoredDataError as damaged:
        return _unreadable_day(span, day, counted, row, damaged.fault)
    stored = issued_hourly_forecast(counted, context=_CONTEXT)
    output = run_arm(row.version, prepared, call.site, day)
    produced = output.days.get(day)
    output_equal = produced is not None and output_reproduced(row.steps, stored, produced)
    replayed = _from_output(output, day, row.capacity, row.reference_at, call.window.cutoff)
    equal = inputs_equal and output_equal
    return _replayed_day(
        span,
        day,
        counted_issue(counted),
        _recorded_inputs(row, call, prepared, day),
        replace(replayed, figure=stored),
        _recorded_b(span, row, call, prepared, day),
        mismatch=(
            None if equal else Mismatch(row.pk, day, inputs_equal, output_equal, output.error)
        ),
    )


def _stand_in_arm(
    span: _Span,
    site: WeatherSite,
    day: date,
    version: str | None,
    *,
    capacity_known_at: datetime,
    outages_known_at: datetime,
    prepared: Prepared | None = None,
) -> tuple[_Arm, Prepared | None]:
    records = outage_records_known_at(
        site, outages_known_at, target_days=(day,), meter_known_by=span.now
    )
    revisions = _ids(records)
    if prepared is None or prepared.manifest["incident_revision_ids"] != revisions:
        try:
            prepared = prepare(
                site,
                span.now,
                {},
                target_days=(day,),
                meter_known_by=span.now,
                incident_revision_ids=revisions,
            )
        except ValueError as error:
            failed = _Arm(
                _METHOD_ERROR,
                type(error).__name__,
                site.capacity,
                capacity_known_at,
                outages_known_at,
            )
            return failed, None
    selected = choose_version(prepared.inputs.plant.layouts_by_date) if version is None else version
    output = run_arm(selected, prepared, site, day)
    arm = _from_output(output, day, site.capacity, capacity_known_at, outages_known_at)
    return arm, prepared


def _stand_in_b(
    span: _Span, site: WeatherSite, day: date, slot: datetime, a: _Arm, prepared: Prepared | None
) -> _Arm:
    known_at = span.arms.records_known_at
    if known_at is None:
        if prepared is None:
            return _b_not_run(span, a)
        output = run_arm(
            _arm_b_version(span, choose_version(prepared.inputs.plant.layouts_by_date)),
            prepared,
            site,
            day,
        )
        return _from_output(output, day, site.capacity, span.now, slot)
    capacity = span.records_capacity
    if capacity is None:
        return _Arm(RECORDS_UNAVAILABLE, None, None, known_at, known_at)
    facts = cast(PlantMethodFacts, span.facts)
    changed = past_weather_site(
        span.plant, facts, capacity, slot, Mode.PAID, site.measurement_basis
    )
    arm, _ = _stand_in_arm(
        span,
        changed,
        day,
        span.arms.candidate,
        capacity_known_at=known_at,
        outages_known_at=known_at,
        prepared=prepared if capacity.pk == site.capacity.pk else None,
    )
    return arm


def _stand_in_configuration(span: _Span, slot: datetime) -> PastConfiguration | MethodIssueStatus:
    if span.facts is None or span.capacity is None:
        return MethodIssueStatus.FACTS_INCOMPLETE
    return past_configuration(span.plant, span.facts, span.capacity, slot, span.now)


def _reason(span: _Span, slot: datetime) -> StandInReason:
    if span.first_morning is None or slot < span.first_morning:
        return "before_first_morning"
    return "missed"


def _stand_in_day(span: _Span, day: date) -> _ReplayedDay:
    slot = day_ahead_slot(day).slot_at
    chosen = _stand_in_configuration(span, slot)
    if isinstance(chosen, MethodIssueStatus):
        refusal = _Arm(chosen, None, span.capacity, span.now, slot)
        inputs = _stand_in_inputs(span, slot, {})
        return _replayed_day(span, day, None, inputs, refusal, _b_not_run(span, refusal))
    facts, capacity = cast(PlantMethodFacts, span.facts), cast(PlantCapacity, span.capacity)
    site = past_weather_site(
        span.plant, facts, capacity, slot, Mode.PAID, chosen.configuration.measurement_basis
    )
    a, prepared = _stand_in_arm(
        span, site, day, None, capacity_known_at=span.now, outages_known_at=slot
    )
    b = _stand_in_b(span, site, day, slot, a, prepared)
    runs = {} if prepared is None else prepared.target_runs[day.isoformat()]
    return _replayed_day(span, day, None, _stand_in_inputs(span, slot, runs), a, b)


def _stand_in_inputs(
    span: _Span, slot: datetime, target_runs: Mapping[str, Mapping[str, object]]
) -> DayInputs:
    return DayInputs(
        kind="stand_in",
        reason=_reason(span, slot),
        issue_id=None,
        slot_at=slot,
        as_of=span.now,
        meter_known_by=span.now,
        outages="receipt_time",
        target_runs=target_runs,
    )


def _span_days(first: date, last: date) -> list[date]:
    return [first + timedelta(days=offset) for offset in range((last - first).days + 1)]


def _arm_a_version_set(
    recorded_count: int,
    total_days: int,
    recorded_versions: set[str],
    capacity: PlantCapacity | None,
) -> set[str]:
    versions = set(recorded_versions)
    if recorded_count < total_days:
        versions.add(
            plant_version(capacity_rows(capacity)) if capacity is not None else choose_version(())
        )
    return versions


def arm_a_versions(plant: Plant, first: date, last: date, now: datetime) -> set[str]:
    days = _span_days(first, last)
    counted = day_ahead_issues(
        plant.pk, {day: day_ahead_decision_cutoff(day) for day in days}, current_basis_only=False
    )
    recorded_versions = {row.version for row in counted.values()}
    capacity = None if len(counted) == len(days) else latest_capacity(plant.pk, as_of=now)
    return _arm_a_version_set(len(counted), len(days), recorded_versions, capacity)


def _read_span(
    plant: Plant,
    first: date,
    last: date,
    now: datetime,
    arms: ReplayArms,
    tolerance_percent: Decimal,
) -> tuple[_Span, list[date]]:
    days = _span_days(first, last)
    counted = day_ahead_issues(
        plant.pk, {day: day_ahead_decision_cutoff(day) for day in days}, current_basis_only=False
    )
    recorded = (
        MethodIssue.objects.filter(pk__in=[issue.pk for issue in counted.values()])
        .select_related("configuration", "facts", "capacity")
        .prefetch_related("capacity__rows__arrays", "capacity__rows__stations")
        .defer("payloads", "outage_scenarios", "stages")
        .in_bulk()
    )
    known_at = arms.records_known_at
    span = _Span(
        plant=plant,
        now=now,
        arms=arms,
        truth=span_truth(plant, first, last, now),
        counted=counted,
        recorded=recorded,
        first_morning=first_morning_at(plant),
        facts=latest_facts(plant, now),
        capacity=latest_capacity(plant.pk, as_of=now),
        records_capacity=None if known_at is None else latest_capacity(plant.pk, as_of=known_at),
        tolerance_percent=tolerance_percent,
    )
    return span, days


def replay_report(
    plant: Plant,
    first: date,
    last: date,
    now: datetime,
    arms: ReplayArms,
    *,
    tolerance_percent: Decimal,
) -> ReplayReport:
    """Call inside `read_snapshot()`; truth is read as known at `now`, as the as-issued report
    reads it. Days are replayed one after another and keep only their scores."""
    span, days = _read_span(plant, first, last, now, arms, tolerance_percent)
    replayed = [
        _stand_in_day(span, day) if counted is None else _recorded_day(span, day, counted)
        for day in days
        for counted in (span.counted.get(day),)
    ]
    scores = tuple(day.scores for day in replayed)
    mismatches = tuple(day.mismatch for day in replayed if day.mismatch is not None)
    recorded = len(span.counted)
    recorded_versions = {row.version for row in span.recorded.values()}
    arm_a_version = "/".join(
        sorted(_arm_a_version_set(recorded, len(days), recorded_versions, span.capacity))
    )
    arm_b_version = arms.candidate if arms.candidate is not None else arm_a_version
    return ReplayReport(
        plant_id=plant.pk,
        first_day=first,
        last_day=last,
        read_at=now,
        decision_rule=DAY_AHEAD_DECISION_RULE,
        arms={
            "a": ReplayArm(arm_a_version, None),
            "b": ReplayArm(arm_b_version, arms.records_known_at),
        },
        days=scores,
        replay_check=ReplayCheck(recorded, recorded - len(mismatches), mismatches),
        summary=compare_groups(scores),
        hourly=hourly_report([day.hours for day in replayed], tolerance_percent),
    )
