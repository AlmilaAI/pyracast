"""Pure honesty guardrails, DUY 132/A settlement calendar, and unverified zero-run detection."""

from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
from decimal import Decimal
from math import ceil, exp, radians, sin

from pyracast.outreach.departure import FIXED_HOLIDAYS, RELIGIOUS_HOLIDAYS
from pyracast.outreach.pack_copy import format_refusal_message
from pyracast.outreach.pack_types import (
    MeterStatus,
    PackHour,
    PackRefusal,
    PackRefusalCode,
    SettlementCalendar,
)
from pyracast.solar import sun_degrees

MIN_PERIOD_DAYS = 25
MAX_PERIOD_DAYS = 92
MIN_PAIRED_HOURS = 200
MIN_DAY_COVERAGE_SHARE = Decimal("0.80")
MIN_PERIOD_DAYS_SHARE = Decimal("0.80")
MIN_PAIRED_HOURS_SHARE = Decimal("0.90")
MAX_DECLARED_STOP_SHARE = Decimal("0.02")

ZERO_RUN_MIN_HOURS = 3
ZERO_RUN_MIN_SUN_DEGREES = 15.0
ZERO_RUN_MIN_CAPACITY_SHARE = Decimal("0.15")
SATELLITE_DARK_WM2 = 100.0
SATELLITE_BRIGHT_WM2 = 200.0
SATELLITE_DARK_MIN_WITNESSES = 2
_HALF_HOUR = timedelta(minutes=30)
_CLEAR_SKY_PR = Decimal("0.75")

# Official Turkish religious holidays (Ramazan & Kurban Bayrami) for settlement workday shifts.
SETTLEMENT_RELIGIOUS_HOLIDAYS: dict[int, frozenset[tuple[int, int]]] = {
    2026: frozenset({(3, 20), (3, 21), (3, 22), (5, 27), (5, 28), (5, 29), (5, 30)}),
    **RELIGIOUS_HOLIDAYS,
}


def next_month_first(day: date) -> date:
    if day.month == 12:
        return date(day.year + 1, 1, 1)
    return date(day.year, day.month + 1, 1)


def is_settlement_workday(day: date) -> bool | None:
    """Return whether `day` is a Turkish workday, or None if that year's holidays are unknown."""
    if day.year not in SETTLEMENT_RELIGIOUS_HOLIDAYS:
        return None
    holidays = FIXED_HOLIDAYS | SETTLEMENT_RELIGIOUS_HOLIDAYS[day.year]
    return day.weekday() < 5 and (day.month, day.day) not in holidays


def settlement_calendar(last_production_day: date) -> SettlementCalendar | PackRefusal:
    """Compute DUY 132/A preliminary (11th), final (15th/next workday), and review (+1 day)."""
    settlement_month = next_month_first(last_production_day)
    preliminary_due = settlement_month.replace(day=11)
    candidate = settlement_month.replace(day=15)
    while True:
        workday = is_settlement_workday(candidate)
        if workday is None:
            return PackRefusal(
                PackRefusalCode.HOLIDAY_CALENDAR_UNKNOWN,
                format_refusal_message(PackRefusalCode.HOLIDAY_CALENDAR_UNKNOWN),
                {"year": candidate.year},
            )
        if workday:
            final_due = candidate
            break
        candidate += timedelta(days=1)
    return SettlementCalendar(
        production_month=last_production_day.replace(day=1),
        preliminary_due=preliminary_due,
        final_due=final_due,
        review_on=final_due + timedelta(days=1),
    )


def default_settled_month(today: date) -> tuple[date, date] | PackRefusal:
    """Return (first_day, last_day) of the latest full month whose review day is <= today."""
    prev_last = today.replace(day=1) - timedelta(days=1)
    prev_first = prev_last.replace(day=1)
    cal = settlement_calendar(prev_last)
    if isinstance(cal, PackRefusal):
        return cal
    if cal.review_on <= today:
        return prev_first, prev_last
    older_last = prev_first - timedelta(days=1)
    return older_last.replace(day=1), older_last


def validate_period(first_day: date, last_day: date, today: date) -> PackRefusal | None:
    if first_day > last_day or last_day >= today:
        return PackRefusal(
            PackRefusalCode.INVALID_PERIOD,
            format_refusal_message(PackRefusalCode.INVALID_PERIOD),
        )
    span_days = (last_day - first_day).days + 1
    if span_days < MIN_PERIOD_DAYS or span_days > MAX_PERIOD_DAYS:
        return PackRefusal(
            PackRefusalCode.INVALID_PERIOD,
            format_refusal_message(PackRefusalCode.INVALID_PERIOD),
            {"days": span_days},
        )
    return None


def _clear_sky_mwh(elevation_deg: float, ac_mw: Decimal, dc_mw: Decimal) -> Decimal:
    sin_el = sin(radians(elevation_deg))
    ghi_wm2 = 1098.0 * sin_el * exp(-0.059 / sin_el)
    estimated = dc_mw * Decimal(str(round(ghi_wm2 / 1000.0, 6))) * _CLEAR_SKY_PR
    return min(ac_mw, estimated)


def _dark_by_satellites(observations: Sequence[float | None] | None) -> bool:
    if not observations:
        return False
    valid = [value for value in observations if value is not None]
    return len(valid) >= SATELLITE_DARK_MIN_WITNESSES and all(
        value < SATELLITE_DARK_WM2 for value in valid
    )


def _bright_by_satellites(observations: Sequence[float | None] | None) -> bool:
    if not observations:
        return False
    valid = [value for value in observations if value is not None]
    return len(valid) >= SATELLITE_DARK_MIN_WITNESSES and all(
        value >= SATELLITE_BRIGHT_WM2 for value in valid
    )


def detect_unverified_zero_runs(
    hours: Sequence[PackHour],
    *,
    ac_mw_by_day: Mapping[date, Decimal],
    dc_mw_by_day: Mapping[date, Decimal],
    latitude: float,
    longitude: float,
    satellite_light: Mapping[datetime, Sequence[float | None]] | None = None,
) -> tuple[tuple[datetime, ...], ...]:
    """Find >=3 consecutive same-day zero-output hours that weather/outages do not explain."""
    by_day: dict[date, list[PackHour]] = defaultdict(list)
    for hour in hours:
        by_day[hour.day].append(hour)

    runs: list[tuple[datetime, ...]] = []
    for day, day_hours in sorted(by_day.items()):
        ac_mw = ac_mw_by_day.get(day)
        dc_mw = dc_mw_by_day.get(day)
        if ac_mw is None or dc_mw is None or ac_mw <= 0:
            continue
        threshold = ZERO_RUN_MIN_CAPACITY_SHARE * ac_mw
        ordered = sorted(day_hours, key=lambda item: item.start)
        streak: list[datetime] = []
        prev_start: datetime | None = None
        for hour in ordered:
            contiguous = prev_start is not None and hour.start - prev_start == timedelta(hours=1)
            prev_start = hour.start
            if not contiguous and len(streak) >= ZERO_RUN_MIN_HOURS:
                runs.append(tuple(streak))
            if not contiguous:
                streak = []

            if (
                hour.actual_mwh != Decimal(0)
                or hour.declared_stop
                or hour.false_zero
                or hour.curtailed
                or hour.dispatch
            ):
                if len(streak) >= ZERO_RUN_MIN_HOURS:
                    runs.append(tuple(streak))
                streak = []
                continue

            elevation = sun_degrees(latitude, longitude, hour.start + _HALF_HOUR)
            expected_mwh = (
                hour.forecast_mwh
                if hour.forecast_mwh is not None
                else _clear_sky_mwh(elevation, ac_mw, dc_mw)
                if elevation >= ZERO_RUN_MIN_SUN_DEGREES
                else Decimal(0)
            )
            sat_obs = satellite_light.get(hour.start) if satellite_light is not None else None
            sat_dark = _dark_by_satellites(sat_obs)
            sat_bright = _bright_by_satellites(sat_obs)
            if (
                elevation >= ZERO_RUN_MIN_SUN_DEGREES
                and not sat_dark
                and (expected_mwh >= threshold or sat_bright)
            ):
                streak.append(hour.start)
            else:
                if len(streak) >= ZERO_RUN_MIN_HOURS:
                    runs.append(tuple(streak))
                streak = []

        if len(streak) >= ZERO_RUN_MIN_HOURS:
            runs.append(tuple(streak))
    return tuple(runs)


def required_paired_days(period_days: int) -> int:
    return max(MIN_PERIOD_DAYS, ceil(float(MIN_PERIOD_DAYS_SHARE) * period_days))


def required_paired_hours(expected_hours: int) -> int:
    return max(MIN_PAIRED_HOURS, ceil(float(MIN_PAIRED_HOURS_SHARE) * expected_hours))


def count_qualified_paired_days(hours: Sequence[PackHour]) -> int:
    """Count days where at least 80% of expected daylight hours are paired."""
    expected_by_day: dict[date, int] = defaultdict(int)
    paired_by_day: dict[date, int] = defaultdict(int)
    for hour in hours:
        expected_by_day[hour.day] += 1
        if hour.paired_with_plan:
            paired_by_day[hour.day] += 1
    return sum(
        1
        for day, expected in expected_by_day.items()
        if Decimal(paired_by_day[day]) >= MIN_DAY_COVERAGE_SHARE * Decimal(expected)
    )


def evaluate_evidence_guardrails(
    *,
    period_days: int,
    hours: Sequence[PackHour],
    meter_status: MeterStatus,
    allow_provisional: bool,
    has_settlement_readings: bool,
    has_provisional_readings: bool,
    rechecked_after_review: bool,
    review_reached: bool,
    has_any_plan: bool,
    has_any_live_on_time: bool,
    clock_shifted: bool,
    clock_verified: bool,
    undeclared_proven_stops: int,
    unverified_zero_runs: Sequence[tuple[datetime, ...]],
) -> tuple[PackRefusal, ...]:
    """Evaluate every honesty guardrail independently and return all applicable refusals."""
    refusals: list[PackRefusal] = []
    expected_hours = len(hours)
    paired_hours = sum(1 for hour in hours if hour.paired_with_plan)
    paired_days = count_qualified_paired_days(hours)
    declared_stop_hours = sum(1 for hour in hours if hour.declared_stop)

    if not allow_provisional:
        if not has_settlement_readings and has_provisional_readings:
            refusals.append(
                PackRefusal(
                    PackRefusalCode.PROVISIONAL_ONLY,
                    format_refusal_message(PackRefusalCode.PROVISIONAL_ONLY),
                )
            )
        elif has_settlement_readings and (not review_reached or not rechecked_after_review):
            refusals.append(
                PackRefusal(
                    PackRefusalCode.SETTLEMENT_UNVERIFIED,
                    format_refusal_message(PackRefusalCode.SETTLEMENT_UNVERIFIED),
                )
            )

    if not has_any_plan:
        refusals.append(
            PackRefusal(
                PackRefusalCode.NO_FIRST_KGUP,
                format_refusal_message(PackRefusalCode.NO_FIRST_KGUP),
            )
        )

    if not has_any_live_on_time:
        refusals.append(
            PackRefusal(
                PackRefusalCode.NO_LIVE_FORECAST,
                format_refusal_message(PackRefusalCode.NO_LIVE_FORECAST),
            )
        )

    if clock_shifted:
        refusals.append(
            PackRefusal(
                PackRefusalCode.CLOCK_SHIFT,
                format_refusal_message(PackRefusalCode.CLOCK_SHIFT),
            )
        )
    elif not clock_verified:
        refusals.append(
            PackRefusal(
                PackRefusalCode.CLOCK_UNVERIFIED,
                format_refusal_message(PackRefusalCode.CLOCK_UNVERIFIED),
            )
        )

    req_days = required_paired_days(period_days)
    if paired_days < req_days:
        refusals.append(
            PackRefusal(
                PackRefusalCode.INSUFFICIENT_PAIRED_DAYS,
                format_refusal_message(
                    PackRefusalCode.INSUFFICIENT_PAIRED_DAYS,
                    required_days=req_days,
                    days=paired_days,
                ),
                {"days": paired_days, "required_days": req_days},
            )
        )

    req_hours = required_paired_hours(expected_hours)
    if paired_hours < req_hours:
        refusals.append(
            PackRefusal(
                PackRefusalCode.INSUFFICIENT_PAIRED_HOURS,
                format_refusal_message(
                    PackRefusalCode.INSUFFICIENT_PAIRED_HOURS,
                    hours=paired_hours,
                    required_hours=req_hours,
                ),
                {"hours": paired_hours, "required_hours": req_hours},
            )
        )

    if expected_hours > 0 and Decimal(declared_stop_hours) > MAX_DECLARED_STOP_SHARE * Decimal(
        expected_hours
    ):
        refusals.append(
            PackRefusal(
                PackRefusalCode.DECLARED_STOPS,
                format_refusal_message(PackRefusalCode.DECLARED_STOPS),
                {"stop_hours": declared_stop_hours, "expected_hours": expected_hours},
            )
        )

    if undeclared_proven_stops > 0:
        refusals.append(
            PackRefusal(
                PackRefusalCode.UNDECLARED_STOP,
                format_refusal_message(PackRefusalCode.UNDECLARED_STOP),
                {"count": undeclared_proven_stops},
            )
        )

    if unverified_zero_runs:
        refusals.append(
            PackRefusal(
                PackRefusalCode.ZERO_RUN_UNVERIFIED,
                format_refusal_message(PackRefusalCode.ZERO_RUN_UNVERIFIED),
                {"runs": len(unverified_zero_runs)},
            )
        )

    return tuple(refusals)
