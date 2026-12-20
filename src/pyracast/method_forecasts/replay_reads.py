from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any, cast

from pyracast.forecast_method.candidates import replay_forecast
from pyracast.forecast_method.contract import DayForecast
from pyracast.forecast_method.method import choose_version
from pyracast.forecasts.faults import DamagedStoredDataError, decoding
from pyracast.incidents.evidence import IncidentEvidence, pinned_incidents
from pyracast.openmeteo.access import Mode
from pyracast.plants.capacity import Row, capacity_rows, covering, history_start, latest_capacity
from pyracast.plants.comparison_figure import (
    RESOLUTION_MINUTES,
    issued_hourly_forecast,
    usable_hourly_figure,
)
from pyracast.plants.incident_policy import excludes_meter_hours
from pyracast.plants.issued_forecasts import day_ahead_issues
from pyracast.plants.layout import plant_version
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueStatus,
    Plant,
    PlantCapacity,
    PlantMethodFacts,
)
from pyracast.plants.plan_source import DAY_AHEAD_DECISION_RULE, day_ahead_decision_cutoff

from .as_issued_reads import SpanTruth, by_hour_start, counted_issue, day_evidence, span_truth
from .as_issued_scores import CountedIssue, score_day
from .inputs import (
    MeterWindow,
    Prepared,
    RecordedCall,
    WeatherSite,
    has_complete_pre_exclusion_meter_pin,
    outage_records_known_at,
    prepare,
    recorded_call,
    recorded_inputs_match,
)
from .issue import checked_output
from .payloads import hourly_power, power_payload, recorded_steps
from .replay_scores import (
    ArmDay,
    DayInputs,
    DayReplay,
    Mismatch,
    PairedScore,
    ReplayArm,
    ReplayCheck,
    ReplayReport,
    StandInReason,
    compare_groups,
    pair_day,
    unpaired,
)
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


def _day_output(day: DayForecast, site: WeatherSite, rows: Sequence[Row]) -> DayOutput:
    if day.status != _ISSUED:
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
    return DayOutput(day.status, recorded_steps(steps, day), usable_hourly_figure(intervals))


def run_arm(version: str, prepared: Prepared, site: WeatherSite) -> ArmOutput:
    """The morning's output contract: version, ordered target days and every issued day whole."""
    try:
        output = checked_output(
            replay_forecast(version, prepared.inputs), version, prepared.inputs.target_days
        )
        rows = capacity_rows(site.capacity)
        return ArmOutput(None, {day.day: _day_output(day, site, rows) for day in output.days})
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
    return _Arm(produced.status, None, capacity, capacity_known_at, outages_known_at, figure)


def _revision(capacity: PlantCapacity | None) -> int | None:
    return None if capacity is None else capacity.revision


def _arm_day(span: _Span, day: date, issue: CountedIssue | None, arm: _Arm) -> ArmDay:
    score = (
        None
        if arm.figure is None
        else score_day(day_evidence(span.truth, day, issue, by_hour_start(arm.figure)))
    )
    return ArmDay(
        arm.status,
        arm.error,
        _revision(arm.capacity),
        arm.capacity_known_at,
        arm.outages_known_at,
        score,
    )


def _paired(a: ArmDay, b: ArmDay, *, mismatched: bool = False) -> dict[str, PairedScore | None]:
    if mismatched or a.score is None or b.score is None:
        return unpaired()
    return pair_day(a.score, b.score)


def _ids(records: Sequence[IncidentEvidence]) -> list[int]:
    return sorted(row.revision_id for row in records)


def _merged(
    records: Sequence[IncidentEvidence], window: MeterWindow
) -> list[tuple[datetime, datetime]]:
    spans: list[tuple[datetime, datetime]] = []
    for begin, finish in sorted(
        (max(row.starts_at, window.start), min(row.ends_at or window.end, window.end))
        for row in records
        if row.overlaps(window.start, window.end)
    ):
        if spans and begin <= spans[-1][1]:
            spans[-1] = (spans[-1][0], max(spans[-1][1], finish))
        else:
            spans.append((begin, finish))
    return spans


def _covers(
    outer: Sequence[IncidentEvidence], inner: Sequence[IncidentEvidence], window: MeterWindow
) -> bool:
    held = _merged(outer, window)
    return all(
        any(start <= begin and finish <= end for start, end in held)
        for begin, finish in _merged(inner, window)
    )


def _stops(records: Sequence[IncidentEvidence]) -> tuple[IncidentEvidence, ...]:
    return tuple(record for record in records if excludes_meter_hours(record))


def _stops_at_slot(row: MethodIssue, call: RecordedCall) -> tuple[IncidentEvidence, ...]:
    records = (
        outage_records_known_at(call.site, call.window.cutoff, meter_known_by=call.meter_known_by)
        if call.incident_revision_ids is None
        else pinned_incidents(row.plant_id, call.incident_revision_ids)
    )
    return _stops(records)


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
    if not has_complete_pre_exclusion_meter_pin(row) and not _covers(
        _stops(records), _stops_at_slot(row, call), call.window
    ):
        return unavailable
    try:
        prepared = changed.prepare(incident_revision_ids=_ids(records))
    except ValueError as error:
        return _Arm(_METHOD_ERROR, type(error).__name__, capacity, known_at, known_at)
    output = run_arm(_arm_b_version(span, row.version), prepared, changed.site)
    return _from_output(output, day, capacity, known_at, known_at)


def _recorded_b(
    span: _Span, row: MethodIssue, call: RecordedCall, prepared: Prepared, day: date
) -> _Arm:
    known_at = span.arms.records_known_at
    if known_at is not None:
        return _recorded_counterfactual(span, row, call, day, known_at)
    output = run_arm(_arm_b_version(span, row.version), prepared, call.site)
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


def _damaged_day(
    span: _Span, day: date, counted: MethodIssue, row: MethodIssue, fault: str
) -> tuple[DayReplay, Mismatch]:
    issue = counted_issue(counted)
    stored = issued_hourly_forecast(counted, context=_CONTEXT)
    slot = row.reference_at
    failed = _Arm(_METHOD_ERROR, fault, row.capacity, slot, slot, stored)
    a = _arm_day(span, day, issue, failed)
    b = _arm_day(span, day, issue, _b_not_run(span, failed))
    replay = DayReplay(day, _recorded_inputs(row, None, None, day), a, b, unpaired())
    return replay, Mismatch(row.pk, day, None, None, fault)


def _recorded_day(
    span: _Span, day: date, counted: MethodIssue
) -> tuple[DayReplay, Mismatch | None]:
    row = span.recorded[counted.pk]
    row.facts.plant = span.plant
    try:
        with decoding("method_issue", row.pk):
            call = recorded_call(row)
            prepared = call.prepare()
            inputs_equal = recorded_inputs_match(row, prepared)
    except DamagedStoredDataError as damaged:
        return _damaged_day(span, day, counted, row, damaged.fault)
    issue = counted_issue(counted)
    stored = issued_hourly_forecast(counted, context=_CONTEXT)
    output = run_arm(row.version, prepared, call.site)
    produced = output.days.get(day)
    output_equal = produced is not None and output_reproduced(row.steps, stored, produced)
    replayed = _from_output(output, day, row.capacity, row.reference_at, call.window.cutoff)
    a = _arm_day(span, day, issue, replace(replayed, figure=stored))
    b = _arm_day(span, day, issue, _recorded_b(span, row, call, prepared, day))
    equal = inputs_equal and output_equal
    replay = DayReplay(
        day,
        _recorded_inputs(row, call, prepared, day),
        a,
        b,
        _paired(a, b, mismatched=not equal),
    )
    mismatch = None if equal else Mismatch(row.pk, day, inputs_equal, output_equal, output.error)
    return replay, mismatch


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
    output = run_arm(selected, prepared, site)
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


def _stand_in_day(span: _Span, day: date) -> DayReplay:
    slot = day_ahead_slot(day).slot_at
    chosen = _stand_in_configuration(span, slot)
    if isinstance(chosen, MethodIssueStatus):
        refusal = _Arm(chosen, None, span.capacity, span.now, slot)
        a = _arm_day(span, day, None, refusal)
        b = _arm_day(span, day, None, _b_not_run(span, refusal))
        return DayReplay(day, _stand_in_inputs(span, slot, {}), a, b, unpaired())
    facts, capacity = cast(PlantMethodFacts, span.facts), cast(PlantCapacity, span.capacity)
    site = past_weather_site(
        span.plant, facts, capacity, slot, Mode.PAID, chosen.configuration.measurement_basis
    )
    arm, prepared = _stand_in_arm(
        span, site, day, None, capacity_known_at=span.now, outages_known_at=slot
    )
    a = _arm_day(span, day, None, arm)
    b = _arm_day(span, day, None, _stand_in_b(span, site, day, slot, arm, prepared))
    runs = {} if prepared is None else prepared.target_runs[day.isoformat()]
    return DayReplay(day, _stand_in_inputs(span, slot, runs), a, b, _paired(a, b))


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
    plant: Plant, first: date, last: date, now: datetime, arms: ReplayArms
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
    )
    return span, days


def replay_report(
    plant: Plant, first: date, last: date, now: datetime, arms: ReplayArms
) -> ReplayReport:
    """Call inside `read_snapshot()`; truth is read as known at `now`, as the as-issued report
    reads it. Days are replayed one after another and keep only their scores."""
    span, days = _read_span(plant, first, last, now, arms)
    replays: list[DayReplay] = []
    mismatches: list[Mismatch] = []
    for day in days:
        counted = span.counted.get(day)
        if counted is None:
            replays.append(_stand_in_day(span, day))
            continue
        replay, mismatch = _recorded_day(span, day, counted)
        replays.append(replay)
        if mismatch is not None:
            mismatches.append(mismatch)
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
        days=tuple(replays),
        replay_check=ReplayCheck(recorded, recorded - len(mismatches), tuple(mismatches)),
        summary=compare_groups(replays),
    )
