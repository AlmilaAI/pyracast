from collections.abc import Sequence
from datetime import date
from textwrap import wrap

from .as_issued_scores import VARIANTS, DailyErrors, DayScore, Variant
from .replay_hours import GROUPS, HourlyComparison, HourlyFigures, HourlyReport
from .replay_scores import (
    DayInputs,
    DayReplay,
    GroupComparison,
    Mismatch,
    ReplayArm,
    ReplayCheck,
    ReplayReport,
)

_LEGEND = (
    ("REC", "recorded issue"),
    ("PRE", "stand-in before the first morning"),
    ("MIS", "stand-in for a missed slot"),
)
_GROUP_TITLES = {"recorded": "Recorded", "stand_in": "Stand-in"}


def _code(inputs: DayInputs) -> str:
    if inputs.kind == "recorded":
        return "REC"
    return "PRE" if inputs.reason == "before_first_morning" else "MIS"


def _mwh(value: float | None) -> str:
    return "-" if value is None else f"{value:.2f}"


def _signed(value: float | None) -> str:
    return "-" if value is None else f"{value:+.2f}"


def _verdict(value: bool | None, *, differs: str) -> str:
    if value is None:
        return "unchecked"
    return "equal" if value else differs


def _mismatch_line(mismatch: Mismatch) -> str:
    inputs = _verdict(mismatch.inputs_equal, differs="differ")
    output = _verdict(mismatch.output_equal, differs="differs")
    error = f", error {mismatch.error}" if mismatch.error else ""
    return (
        f" issue {mismatch.issue_id} {mismatch.day.isoformat()}: "
        f"inputs {inputs}, output {output}{error}"
    )


def _mismatch_lines(check: ReplayCheck) -> list[str]:
    if not check.mismatches:
        return []
    return [
        f"MISMATCH: {len(check.mismatches)} of {check.recorded} recorded issues differ",
        *(_mismatch_line(mismatch) for mismatch in check.mismatches),
    ]


def _arm_lines(name: str, arm: ReplayArm) -> list[str]:
    if arm.records_known_at is not None:
        return [f"{name}: {arm.version}", f" records known at {arm.records_known_at.isoformat()}"]
    return [
        f"{name}: {arm.version}",
        " records at the slot",
        " stand-ins: capacity as read now, outages at the slot",
    ]


def _check_line(check: ReplayCheck) -> str:
    if check.recorded and check.equal == check.recorded:
        return f"Replay check: {check.recorded} recorded, all equal"
    if not check.recorded:
        return "Replay check: 0 recorded"
    return f"Replay check: {check.recorded} recorded, {check.equal} equal"


def _header(report: ReplayReport) -> list[str]:
    codes = [_code(day.inputs) for day in report.days]
    return [
        f"Method replay · plant {report.plant_id}",
        *_mismatch_lines(report.replay_check),
        f"{report.first_day.isoformat()} to {report.last_day.isoformat()}",
        f"Read at {report.read_at.isoformat()}",
        "Decision time:",
        f" {report.decision_rule}",
        *_arm_lines("A", report.arms["a"]),
        *_arm_lines("B", report.arms["b"]),
        *(f"{code} {meaning}" for code, meaning in _LEGEND),
        "Days: " + " · ".join(f"{code} {codes.count(code)}" for code, _ in _LEGEND),
        _check_line(report.replay_check),
    ]


def _absolute_error(score: DayScore | None, key: str) -> float | None:
    return None if score is None else score.variants[key].forecast_absolute_error_mwh


def _day_row(day: DayReplay, key: str, mismatched: set[date]) -> str:
    pair = day.pairs[key]
    row = " ".join(
        (
            day.day.isoformat(),
            _code(day.inputs),
            f"{_mwh(_absolute_error(day.a.score, key)):>7}",
            f"{_mwh(_absolute_error(day.b.score, key)):>7}",
            f"{_signed(None if pair is None else pair.absolute_error_change_mwh):>7}",
        )
    )
    if day.day in mismatched:
        return f"{row}  replay mismatch"
    missing = [
        f"{name} {arm.status}" for name, arm in (("A", day.a), ("B", day.b)) if not arm.score
    ]
    return f"{row}  {' · '.join(missing)}" if missing else row


def _figure(value: float | None, percent: float | None, *, signed: bool) -> str:
    if signed:
        share = "(-)" if percent is None else f"({percent:+.1f} %)"
        return f"{_signed(value)} MWh {share}"
    share = "(-)" if percent is None else f"({percent:.1f} %)"
    return f"{_mwh(value)} MWh {share}"


def _mae(errors: DailyErrors) -> str:
    return _figure(errors.daily_mae_mwh, errors.daily_mae_percent, signed=False)


def _bias(errors: DailyErrors) -> str:
    return _figure(errors.daily_bias_mwh, errors.daily_bias_percent, signed=True)


def _days(count: int) -> str:
    return f"{count} paired day" if count == 1 else f"{count} paired days"


def _plan_lines(comparison: GroupComparison) -> list[str]:
    a, b = comparison.a.paired, comparison.b.paired
    if not a.days or a.plan is None:
        return [" With a plan: none of these days"]
    return [
        f" With a plan, {a.days} of these days:",
        f"  A daily MAE {_mae(a.forecast)}",
        f"  B daily MAE {_mae(b.forecast)}",
        f"  Plan daily MAE {_mae(a.plan)}",
    ]


def _group_lines(title: str, comparison: GroupComparison) -> list[str]:
    a, b = comparison.a.scored.forecast, comparison.b.scored.forecast
    lines = (
        [
            f"{title}: {_days(comparison.paired_days)}",
            f" A daily MAE {_mae(a)}",
            f" A daily bias {_bias(a)}",
            f" B daily MAE {_mae(b)}",
            f" B daily bias {_bias(b)}",
            f" Change in |error|: {_signed(comparison.absolute_error_change_sum_mwh)} MWh in sum",
            f" B closer {comparison.b_closer} · A closer {comparison.a_closer} · "
            f"equal {comparison.equal}",
            *_plan_lines(comparison),
        ]
        if comparison.paired_days
        else [f"{title}: no paired day"]
    )
    if comparison.unpaired_days:
        lines.append(f" Unpaired days: {comparison.unpaired_days}")
    return lines


def _hourly_row(label: str, a: float, b: float, change: float, *, signed: bool) -> str:
    sign = "+" if signed else ""
    return f" {label:<18} {a:>{sign}10.3f} {b:>{sign}10.3f} {change:>+10.3f}"


def _hourly_figure_lines(a: HourlyFigures, b: HourlyFigures, change: HourlyFigures) -> list[str]:
    return [
        _hourly_row(
            "mean |error| MW",
            a.mean_absolute_error_mw,
            b.mean_absolute_error_mw,
            change.mean_absolute_error_mw,
            signed=False,
        ),
        _hourly_row(
            "mean error MW",
            a.mean_error_mw,
            b.mean_error_mw,
            change.mean_error_mw,
            signed=True,
        ),
        _hourly_row(
            "beyond limit MWh",
            a.beyond_tolerance_mwh,
            b.beyond_tolerance_mwh,
            change.beyond_tolerance_mwh,
            signed=False,
        ),
    ]


def _hourly_group_lines(
    title: str, comparison: HourlyComparison, unpaired_days: Sequence[date]
) -> list[str]:
    lines = [f"{title}: {comparison.paired_hours} paired hours, {comparison.missing_hours} missing"]
    if comparison.a and comparison.b and comparison.b_less_a:
        lines += _hourly_figure_lines(comparison.a, comparison.b, comparison.b_less_a)
    if unpaired_days:
        names = " ".join(day.isoformat() for day in unpaired_days)
        lines += wrap(
            f"Unpaired days: {names}",
            78,
            initial_indent=" ",
            subsequent_indent="  ",
            break_on_hyphens=False,
        )
    return lines


def _hourly_lines(hourly: HourlyReport, key: str) -> list[str]:
    return [
        f"Hour by hour, limit {hourly.tolerance_percent:g} % of each version's own forecast",
        f" {'':<18} {'A':>10} {'B':>10} {'B less A':>10}",
        *(
            line
            for group in GROUPS
            for line in _hourly_group_lines(
                _GROUP_TITLES[group],
                hourly.summary[group].variants[key],
                hourly.summary[group].unpaired_days,
            )
        ),
    ]


def _section(report: ReplayReport, variant: Variant, mismatched: set[date]) -> list[str]:
    header = f"{'day':<10} {'in':<3} {'A|err|':>7} {'B|err|':>7} {'change':>7}"
    return [
        "",
        variant.title,
        header,
        *(_day_row(day, variant.key, mismatched) for day in report.days),
        *(
            line
            for group in GROUPS
            for line in _group_lines(_GROUP_TITLES[group], report.summary[group][variant.key])
        ),
        *_hourly_lines(report.hourly, variant.key),
    ]


def report_text(report: ReplayReport) -> str:
    mismatched = {mismatch.day for mismatch in report.replay_check.mismatches}
    sections = (line for variant in VARIANTS for line in _section(report, variant, mismatched))
    return "\n".join([*_header(report), *sections])
