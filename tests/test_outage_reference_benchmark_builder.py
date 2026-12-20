from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta, timezone
from hashlib import sha256
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.core.exceptions import ValidationError

from pyracast.incidents.detection_state import (
    OutageReferenceSource,
    OutageReferenceUnresolvedReason,
)
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts.assemble import canonical_json
from pyracast.method_forecasts.outage_reference_benchmark import (
    BENCHMARK_POLICY,
    SINGLE_SOURCE_MAX_MEDIAN_DAILY_RATIO,
    SINGLE_SOURCE_MAX_WAPE,
    SINGLE_SOURCE_MIN_MEDIAN_DAILY_RATIO,
    SINGLE_SOURCE_POLICY,
    BenchmarkDecided,
    BenchmarkRefused,
    BenchmarkWaiting,
    HistoryDay,
    PairedHistoryDay,
    QuarterlyScore,
    SingleSourceWeeklyErrors,
    automatic_benchmark_id,
    build_paired_benchmark,
    build_single_source_benchmark,
    coverage_suffices,
    evaluate_paired_history,
    evaluate_single_source_history,
    fit_source_history,
    iso_week_start,
    paired_evidence_digest,
    paired_report_payload,
    paired_weeks,
    scope_digest,
)
from pyracast.plants.outage_signals import (
    DetectionHour,
    ReferencePiece,
    comparable_hour,
    daily_comparison,
    reference_expected_mwh,
)

FIRST = datetime(2026, 10, 4, tzinfo=UTC)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
NOW = FIRST + timedelta(days=30)
MODELS_PAIRED: dict[str, str] = {
    OutageReferenceSource.SOLCAST: "reference-power-transfer-v1",
    OutageReferenceSource.SATELLITE: "dwd_sis_europe_africa_v4/horizontal-irradiance-v1",
}
MODELS_SINGLE: dict[str, str] = {
    OutageReferenceSource.SATELLITE: "dwd_sis_europe_africa_v4/horizontal-irradiance-v1",
}


def _paired_series() -> tuple[
    dict[datetime, float | None],
    dict[datetime, float | None],
    dict[datetime, float | None],
]:
    actuals: dict[datetime, float | None] = {}
    solcast: dict[datetime, float | None] = {}
    satellite: dict[datetime, float | None] = {}
    for week in range(3):
        for hour in range(24):
            start = FIRST + timedelta(weeks=week, hours=hour)
            actuals[start] = 10.0
            solcast[start] = 12.0
            satellite[start.astimezone(timezone(3 * HOUR))] = 7.0
    return actuals, solcast, satellite


def _day_hours(
    day: date,
    *,
    zone: str = "Europe/Istanbul",
    ref_mw: float = 60.0,
    actual_mwh: float | None = 60.0,
    count: int = 5,
    start_hour: int = 8,
    reference: bool = True,
) -> tuple[DetectionHour, ...]:
    day_start, _ = local_day_bounds(day, zone)
    return tuple(
        DetectionHour(
            day_start + (start_hour + idx) * HOUR,
            day_start + (start_hour + idx + 1) * HOUR,
            (ReferencePiece(1.0, ref_mw, None),) if reference else (),
            actual_mwh,
        )
        for idx in range(count)
    )


def _quarter_rows(
    quarter_starts: list[date],
    *,
    actual_per_hour: float = 10.0,
    expected_per_hour: float = 10.0,
    days_per_quarter: int = 21,
    hours_per_day: int = 3,
    per_day_overrides: dict[int, tuple[float, float]] | None = None,
) -> list[tuple[date, datetime, float, float]]:
    rows: list[tuple[date, datetime, float, float]] = []
    for start_day in quarter_starts:
        for offset in range(days_per_quarter):
            day = start_day + offset * DAY
            a_val, e_val = (
                per_day_overrides[offset]
                if per_day_overrides and offset in per_day_overrides
                else (actual_per_hour, expected_per_hour)
            )
            for idx in range(hours_per_day):
                stamp = datetime.combine(day, time(8 + idx), UTC)
                rows.append((day, stamp, a_val, e_val))
    return rows


def test_paired_builder_produces_deterministic_aggregate_and_matches_pre_or1_digest() -> None:
    actuals, solcast, satellite = _paired_series()
    stamps = sorted(actuals)
    actuals[stamps[0]] = None
    solcast.pop(stamps[1])
    satellite[stamps[2].astimezone(timezone(3 * HOUR))] = None
    actuals.pop(stamps[3])
    actuals[stamps[-1]] = 0.0
    solcast[stamps[-1]] = 0.0
    satellite[stamps[-1].astimezone(timezone(3 * HOUR))] = 0.0

    scope = scope_digest(7, 9, None)
    holdout_end = FIRST + timedelta(days=15)
    benchmark = build_paired_benchmark(
        benchmark_id="paired-test",
        scope_sha256=scope,
        fit_through=FIRST,
        holdout_start=FIRST,
        holdout_end=holdout_end,
        actuals=actuals,
        solcast_hours=solcast,
        satellite_hours=satellite,
        reference_models=MODELS_PAIRED,
    )
    winner, proof = benchmark.selection(NOW)
    assert winner == OutageReferenceSource.SOLCAST
    assert proof["paired_hours"] == 68
    assert proof["actual_mwh"] == 670
    assert [(week.starts_on.isoformat(), week.hours) for week in benchmark.weeks] == [
        ("2026-09-28", 20),
        ("2026-10-05", 24),
        ("2026-10-12", 24),
    ]
    assert benchmark.weeks[0].solcast_absolute == benchmark.weeks[0].solcast_signed == 40
    assert benchmark.weeks[0].satellite_absolute == 60
    assert benchmark.weeks[0].satellite_signed == -60

    # Byte-for-byte independent pre-OR1 seven-field paired digest check (never built via helper).
    expected_payload: dict[str, object] = {
        "benchmark_id": "paired-test",
        "scope_sha256": scope,
        "fit_through": FIRST.isoformat(),
        "holdout_start": FIRST.isoformat(),
        "holdout_end": holdout_end.isoformat(),
        "weekly": [
            {
                "starts_on": "2026-09-28",
                "hours": 20,
                "actual_mwh": 200.0,
                "solcast_absolute": 40.0,
                "solcast_signed": 40.0,
                "satellite_absolute": 60.0,
                "satellite_signed": -60.0,
            },
            {
                "starts_on": "2026-10-05",
                "hours": 24,
                "actual_mwh": 240.0,
                "solcast_absolute": 48.0,
                "solcast_signed": 48.0,
                "satellite_absolute": 72.0,
                "satellite_signed": -72.0,
            },
            {
                "starts_on": "2026-10-12",
                "hours": 24,
                "actual_mwh": 230.0,
                "solcast_absolute": 46.0,
                "solcast_signed": 46.0,
                "satellite_absolute": 69.0,
                "satellite_signed": -69.0,
            },
        ],
        "reference_models": {
            "solcast_estimated_actuals": "reference-power-transfer-v1",
            "dwd_mtg_open_meteo": "dwd_sis_europe_africa_v4/horizontal-irradiance-v1",
        },
    }
    expected_digest = sha256(canonical_json(expected_payload).encode("utf-8")).hexdigest()
    assert benchmark.evidence_sha256 == expected_digest
    assert proof["reference_models"] == expected_payload["reference_models"]
    assert (
        paired_evidence_digest(
            benchmark_id="paired-test",
            scope_sha256=scope,
            fit_through=FIRST,
            holdout_start=FIRST,
            holdout_end=holdout_end,
            weeks=benchmark.weeks,
            reference_models=MODELS_PAIRED,
        )
        == expected_digest
    )
    assert (
        paired_report_payload(
            benchmark_id="paired-test",
            scope_sha256=scope,
            fit_through=FIRST,
            holdout_start=FIRST,
            holdout_end=holdout_end,
            weeks=benchmark.weeks,
            reference_models=MODELS_PAIRED,
        )
        == expected_payload
    )

    # Both reference model names participate in the digest.
    for source in (OutageReferenceSource.SOLCAST, OutageReferenceSource.SATELLITE):
        altered_models = {**MODELS_PAIRED, source: f"{MODELS_PAIRED[source]}-alt"}
        altered = build_paired_benchmark(
            benchmark_id="paired-test",
            scope_sha256=scope,
            fit_through=FIRST,
            holdout_start=FIRST,
            holdout_end=holdout_end,
            actuals=actuals,
            solcast_hours=solcast,
            satellite_hours=satellite,
            reference_models=altered_models,
        )
        assert altered.evidence_sha256 != expected_digest

    # Reversing input order leaves weekly aggregates and digest byte-for-byte unchanged.
    reversed_benchmark = build_paired_benchmark(
        benchmark_id="paired-test",
        scope_sha256=scope,
        fit_through=FIRST,
        holdout_start=FIRST,
        holdout_end=holdout_end,
        actuals=dict(reversed(list(actuals.items()))),
        solcast_hours=dict(reversed(list(solcast.items()))),
        satellite_hours=dict(reversed(list(satellite.items()))),
        reference_models=MODELS_PAIRED,
    )
    assert reversed_benchmark.weeks == benchmark.weeks
    assert reversed_benchmark.evidence_sha256 == expected_digest


def test_disjoint_reference_hours_cannot_count_as_paired_coverage() -> None:
    actuals, solcast, satellite = _paired_series()
    shifted_sat = {hour + DAY: value for hour, value in satellite.items()}
    for hour in shifted_sat:
        actuals[hour.astimezone(UTC)] = 10.0

    # Establish each reference source independently has sufficient measured coverage.
    sol_matched = [
        hour.astimezone(UTC)
        for hour, value in solcast.items()
        if value is not None and actuals.get(hour.astimezone(UTC)) is not None
    ]
    sat_matched = [
        hour.astimezone(UTC)
        for hour, value in shifted_sat.items()
        if value is not None and actuals.get(hour.astimezone(UTC)) is not None
    ]
    assert coverage_suffices(
        len(sol_matched),
        len({iso_week_start(h) for h in sol_matched}),
        sum(float(actuals[h] or 0.0) for h in sol_matched),
    )
    assert coverage_suffices(
        len(sat_matched),
        len({iso_week_start(h) for h in sat_matched}),
        sum(float(actuals[h] or 0.0) for h in sat_matched),
    )

    assert paired_weeks(actuals, solcast, shifted_sat) == ()
    benchmark = build_paired_benchmark(
        benchmark_id="paired-disjoint",
        scope_sha256=scope_digest(7, 9, None),
        fit_through=FIRST,
        holdout_start=FIRST,
        holdout_end=FIRST + timedelta(days=16),
        actuals=actuals,
        solcast_hours=solcast,
        satellite_hours=shifted_sat,
        reference_models=MODELS_PAIRED,
    )
    with pytest.raises(ValidationError, match="insufficient measured coverage"):
        benchmark.selection(NOW)


def test_hourly_absolute_errors_do_not_cancel_within_the_week() -> None:
    actuals, solcast, satellite = _paired_series()
    for index, hour in enumerate(sorted(solcast)):
        solcast[hour] = 8.0 if index % 2 == 0 else 12.0
    for hour in satellite:
        satellite[hour] = 11.0
    weeks = paired_weeks(actuals, solcast, satellite)
    assert weeks[0].solcast_absolute == 48
    assert weeks[0].solcast_signed == 0
    assert weeks[0].satellite_absolute == weeks[0].satellite_signed == 24


@pytest.mark.parametrize(
    ("hours", "weeks", "energy_mwh", "suffices"),
    [(48, 3, 0.1, True), (47, 3, 1.0, False), (48, 2, 1.0, False), (48, 3, 0.0, False)],
)
def test_the_coverage_rule_needs_48_hours_in_three_weeks_with_measured_energy(
    hours: int, weeks: int, energy_mwh: float, suffices: bool
) -> None:
    assert coverage_suffices(hours, weeks, energy_mwh) is suffices


def test_an_hour_belongs_to_the_iso_week_of_its_utc_start() -> None:
    sunday_night = datetime(2026, 10, 11, 23, tzinfo=UTC)
    istanbul_monday = sunday_night.astimezone(timezone(timedelta(hours=3)))

    assert iso_week_start(sunday_night) == date(2026, 10, 5)
    assert iso_week_start(istanbul_monday) == date(2026, 10, 5)
    assert iso_week_start(sunday_night + timedelta(hours=1)) == date(2026, 10, 12)


@pytest.mark.parametrize(
    ("expected_mwh", "should_pass"),
    [
        # WAPE = |expected - 10| / 10: exact 0.15 passes, 0.1501 refuses.
        # Note: daily ratio = 10 / 11.5 = 0.8696 (inside [0.85, 1.15]),
        # and 10 / 8.7 = 1.1494 (inside [0.85, 1.15]).
        (11.5, True),
        (11.501, False),
    ],
    ids=["wape_0.15_passes", "wape_0.1501_refuses"],
)
def test_single_source_exact_wape_boundary(expected_mwh: float, should_pass: bool) -> None:
    assert SINGLE_SOURCE_MAX_WAPE == 0.15
    rows = _quarter_rows([date(2026, 4, 6)], actual_per_hour=10.0, expected_per_hour=expected_mwh)
    holdout_start = datetime(2026, 4, 6, tzinfo=UTC)
    holdout_end = datetime(2026, 4, 27, tzinfo=UTC)
    benchmark = build_single_source_benchmark(
        benchmark_id="auto-single-wape",
        scope_sha256=scope_digest(1, 2, None),
        fit_through=holdout_start,
        holdout_start=holdout_start,
        holdout_end=holdout_end,
        fit_freeze_day=date(2026, 4, 5),
        frozen_factor=0.8,
        requires_opposite_quarters=False,
        holdout_rows=rows,
        reference_models=MODELS_SINGLE,
    )
    if should_pass:
        source, proof = benchmark.selection(holdout_end + DAY)
        assert source == OutageReferenceSource.SATELLITE
        assert proof["origin"] == SINGLE_SOURCE_POLICY
        sources: Any = proof["sources"]
        assert sources[OutageReferenceSource.SATELLITE]["wape"] == pytest.approx(0.15)
    else:
        with pytest.raises(ValidationError) as exc_info:
            benchmark.selection(holdout_end + DAY)
        assert exc_info.value.code == OutageReferenceUnresolvedReason.SINGLE_SOURCE_ACCURACY_REFUSED


@pytest.mark.parametrize(
    ("ratio", "should_pass"),
    [
        # Construct days with small WAPE (<= 0.15) and exact median daily ratio at boundary.
        # Actual=8.5, expected=10.0 -> ratio=0.85, WAPE = 1.5/8.5 = 0.176 (too high for WAPE),
        # so keep 11 days at exact boundary ratio and 10 days with ratio near 1.0 (or vice versa):
        # 11 days at `ratio` and 10 days at `1.0` gives median == `ratio` (index 10 of 21)!
        # Total actual across 21 days keeps overall WAPE well below 0.15!
        (0.85, True),
        (1.15, True),
        (0.849, False),
        (1.151, False),
    ],
    ids=["ratio_0.85_passes", "ratio_1.15_passes", "ratio_0.849_refuses", "ratio_1.151_refuses"],
)
def test_single_source_exact_median_daily_ratio_boundaries(ratio: float, should_pass: bool) -> None:
    assert (SINGLE_SOURCE_MIN_MEDIAN_DAILY_RATIO, SINGLE_SOURCE_MAX_MEDIAN_DAILY_RATIO) == (
        0.85,
        1.15,
    )
    overrides = {day: (10.0 * ratio, 10.0) for day in range(11)}
    rows = _quarter_rows(
        [date(2026, 4, 6)],
        actual_per_hour=10.0,
        expected_per_hour=10.0,
        days_per_quarter=21,
        per_day_overrides=overrides,
    )
    holdout_start = datetime(2026, 4, 6, tzinfo=UTC)
    holdout_end = datetime(2026, 4, 27, tzinfo=UTC)
    benchmark = build_single_source_benchmark(
        benchmark_id="auto-single-ratio",
        scope_sha256=scope_digest(1, 2, None),
        fit_through=holdout_start,
        holdout_start=holdout_start,
        holdout_end=holdout_end,
        fit_freeze_day=date(2026, 4, 5),
        frozen_factor=0.8,
        requires_opposite_quarters=False,
        holdout_rows=rows,
        reference_models=MODELS_SINGLE,
    )
    assert benchmark.median_daily_ratio == pytest.approx(ratio)
    if should_pass:
        source, proof = benchmark.selection(holdout_end + DAY)
        assert source == OutageReferenceSource.SATELLITE
        sources: Any = proof["sources"]
        assert sources[OutageReferenceSource.SATELLITE]["median_daily_ratio"] == (
            pytest.approx(ratio)
        )
    else:
        with pytest.raises(ValidationError) as exc_info:
            benchmark.selection(holdout_end + DAY)
        assert exc_info.value.code == OutageReferenceUnresolvedReason.SINGLE_SOURCE_ACCURACY_REFUSED


@pytest.mark.parametrize(
    ("starts", "expected_pair"),
    [
        ([date(2026, 1, 5), date(2026, 7, 6)], ["2026-Q1", "2026-Q3"]),
        ([date(2026, 4, 6), date(2026, 10, 5)], ["2026-Q2", "2026-Q4"]),
        ([date(2026, 7, 6), date(2027, 1, 4)], ["2026-Q3", "2027-Q1"]),
        ([date(2026, 10, 5), date(2027, 4, 5)], ["2026-Q4", "2027-Q2"]),
        # Gap 1, gap 3, gap 4 -> refused.
        ([date(2026, 1, 5), date(2026, 4, 6)], None),
        ([date(2026, 1, 5), date(2026, 10, 5)], None),
        ([date(2026, 1, 5), date(2027, 1, 4)], None),
    ],
    ids=[
        "q1_q3_gap2",
        "q2_q4_gap2",
        "q3_next_q1_gap2",
        "q4_next_q2_gap2",
        "gap1_refused",
        "gap3_refused",
        "gap4_refused",
    ],
)
def test_single_source_horizontal_quarter_gap_rule(
    starts: list[date], expected_pair: list[str] | None
) -> None:
    rows = _quarter_rows(starts)
    holdout_start = datetime.combine(starts[0], time.min, UTC)
    holdout_end = datetime.combine(starts[-1] + 22 * DAY, time.min, UTC)
    benchmark = build_single_source_benchmark(
        benchmark_id="auto-single-quarters",
        scope_sha256=scope_digest(1, 2, None),
        fit_through=holdout_start,
        holdout_start=holdout_start,
        holdout_end=holdout_end,
        fit_freeze_day=starts[0] - DAY,
        frozen_factor=0.8,
        requires_opposite_quarters=True,
        holdout_rows=rows,
        reference_models=MODELS_SINGLE,
    )
    if expected_pair is not None:
        _, proof = benchmark.selection(holdout_end + DAY)
        assert proof["passing_quarter_pair"] == expected_pair
    else:
        with pytest.raises(ValidationError) as exc_info:
            benchmark.selection(holdout_end + DAY)
        assert exc_info.value.code == OutageReferenceUnresolvedReason.SINGLE_SOURCE_SEASONAL_REFUSED


@pytest.mark.parametrize("failure_mode", ["coverage", "wape", "ratio"])
def test_single_source_horizontal_refuses_when_one_opposite_quarter_fails(
    failure_mode: str,
) -> None:
    q2_rows = _quarter_rows([date(2026, 4, 6)], days_per_quarter=21, hours_per_day=3)
    if failure_mode == "coverage":
        # Only 2 weeks in Q4 -> Q4 fails coverage_suffices even though overall passes.
        q4_rows = _quarter_rows([date(2026, 10, 5)], days_per_quarter=10, hours_per_day=3)
    elif failure_mode == "wape":
        # Q4 WAPE = 0.20 while Q2 is exact 0.0 -> overall WAPE = 0.10 <= 0.15, but Q4 fails.
        q4_rows = _quarter_rows(
            [date(2026, 10, 5)],
            actual_per_hour=10.0,
            expected_per_hour=12.0,
            days_per_quarter=21,
            hours_per_day=3,
        )
    else:
        # Q4 median ratio = 0.80 while Q2 has 25 days at 1.0 -> overall median = 1.0, Q4 fails.
        q2_rows = _quarter_rows([date(2026, 4, 6)], days_per_quarter=25, hours_per_day=3)
        q4_rows = _quarter_rows(
            [date(2026, 10, 5)],
            actual_per_hour=10.0,
            expected_per_hour=10.0,
            days_per_quarter=21,
            hours_per_day=3,
            per_day_overrides={offset: (8.0, 10.0) for offset in range(11)},
        )
    holdout_start = datetime(2026, 4, 6, tzinfo=UTC)
    holdout_end = datetime(2026, 10, 27, tzinfo=UTC)
    benchmark = build_single_source_benchmark(
        benchmark_id=f"auto-single-qfail-{failure_mode}",
        scope_sha256=scope_digest(1, 2, None),
        fit_through=holdout_start,
        holdout_start=holdout_start,
        holdout_end=holdout_end,
        fit_freeze_day=date(2026, 4, 5),
        frozen_factor=0.8,
        requires_opposite_quarters=True,
        holdout_rows=[*q2_rows, *q4_rows],
        reference_models=MODELS_SINGLE,
    )
    assert benchmark.quarters[0].passed is True
    assert benchmark.quarters[1].passed is False
    with pytest.raises(ValidationError) as exc_info:
        benchmark.selection(holdout_end + DAY)
    assert exc_info.value.code == OutageReferenceUnresolvedReason.SINGLE_SOURCE_SEASONAL_REFUSED


def test_comparable_hour_predicate_matches_daily_comparison_thresholds_and_partial_outages() -> (
    None
):
    day = date(2026, 6, 10)
    base = datetime(2026, 6, 10, 8, tzinfo=UTC)
    dc_mw = 100.0
    cap_mw = 80.0
    # Hours:
    # 0: expected 19.99 < 0.20 * dc (20.0) -> skipped
    # 1: expected 20.0 == 0.20 * dc -> included
    # 2: expected 78.4 == 0.98 * cap -> skipped (must be < 0.98 * cap)
    # 3: expected 78.3 < 0.98 * cap -> included
    # 4: missing actual (full/unknown outage excluded) -> skipped
    # 5: missing reference -> skipped
    hours = (
        DetectionHour(base, base + HOUR, (ReferencePiece(1.0, 19.99, None),), 19.99),
        DetectionHour(base + HOUR, base + 2 * HOUR, (ReferencePiece(1.0, 20.0, None),), 20.0),
        DetectionHour(base + 2 * HOUR, base + 3 * HOUR, (ReferencePiece(1.0, 78.4, None),), 78.4),
        DetectionHour(base + 3 * HOUR, base + 4 * HOUR, (ReferencePiece(1.0, 78.3, None),), 78.3),
        DetectionHour(base + 4 * HOUR, base + 5 * HOUR, (ReferencePiece(1.0, 50.0, None),), 50.0),
        DetectionHour(base + 5 * HOUR, base + 6 * HOUR, (ReferencePiece(1.0, 20.0, None),), None),
        DetectionHour(base + 6 * HOUR, base + 7 * HOUR, (), 50.0),
    )
    assert reference_expected_mwh(
        hours[1], factor=1.0, dc_mw=dc_mw, cap_mw=cap_mw
    ) == pytest.approx(20.0)
    selected = [comparable_hour(hour, factor=1.0, dc_mw=dc_mw, cap_mw=cap_mw) for hour in hours]
    assert [item is not None for item in selected] == [
        False,
        True,
        False,
        True,
        True,
        False,
        False,
    ]

    # daily_comparison uses the exact same predicate (plus requires >= 3 hours and >= 80% support).
    window = daily_comparison(day, hours[:6], factor=1.0, dc_mw=dc_mw, cap_mw=cap_mw)
    assert window is not None
    assert window["compared_hours"] == 3
    assert window["expected_mwh"] == pytest.approx(20.0 + 78.3 + 50.0)

    # Partial outage lowers in-service dc_mw (e.g. 50 MW): expected 15 MW now >= 0.20 * 50 (10 MW).
    partial_hour = DetectionHour(base, base + HOUR, (ReferencePiece(1.0, 15.0, None),), 15.0)
    assert comparable_hour(partial_hour, factor=1.0, dc_mw=100.0, cap_mw=cap_mw) is None
    assert comparable_hour(partial_hour, factor=1.0, dc_mw=50.0, cap_mw=cap_mw) == (15.0, 15.0)


def test_dst_23h_and_25h_days_preserve_exact_utc_hour_tiling_in_evaluators() -> None:
    zone = "Europe/Berlin"
    # 2026-03-29 is spring forward (23 hours); 2026-10-25 is fall back (25 hours).
    spring_start, spring_end = local_day_bounds(date(2026, 3, 29), zone)
    fall_start, fall_end = local_day_bounds(date(2026, 10, 25), zone)
    assert (spring_end - spring_start) // HOUR == 23
    assert (fall_end - fall_start) // HOUR == 25

    # Build 20 seed days + holdout spanning spring DST in Q1 and fall DST in Q4 (with Q3 between).
    days: list[HistoryDay] = []
    start = date(2026, 3, 1)
    for offset in range(250):
        day = start + offset * DAY
        if not (
            date(2026, 3, 1) <= day <= date(2026, 5, 10)
            or date(2026, 10, 1) <= day <= date(2026, 11, 5)
        ):
            continue
        day_start, day_end = local_day_bounds(day, zone)
        n_hours = (day_end - day_start) // HOUR
        # Pick mid-day UTC hours strictly inside [day_start, day_end).
        hours = tuple(
            DetectionHour(
                day_start + idx * HOUR,
                day_start + (idx + 1) * HOUR,
                (ReferencePiece(1.0, 50.0, None),),
                40.0,
            )
            for idx in range(9, min(14, n_hours))
        )
        days.append(HistoryDay(day, 100.0, 90.0, hours))

    outcome = evaluate_single_source_history(
        days,
        zone=zone,
        scope_sha256=scope_digest(3, 4, None),
        reference_models=MODELS_SINGLE,
        requires_opposite_quarters=True,
        input_fingerprint="a" * 64,
        now=datetime(2026, 11, 10, tzinfo=UTC),
    )
    assert isinstance(outcome, BenchmarkDecided)
    _, proof = outcome.benchmark.selection(datetime(2026, 11, 10, tzinfo=UTC))
    assert proof["passing_quarter_pair"] == ["2026-Q2", "2026-Q4"]
    assert proof["fit_freeze_day"] == date(2026, 3, 14).isoformat()
    assert proof["frozen_factor"] == pytest.approx(0.8)
    # Every holdout hour lies cleanly on UTC boundaries across both 23h and 25h DST days.
    assert datetime.fromisoformat(str(proof["holdout_start"])).tzinfo == UTC
    assert datetime.fromisoformat(str(proof["holdout_end"])).tzinfo == UTC
    # Verify Berlin UTC offset changed across the DST days.
    assert ZoneInfo(zone).utcoffset(datetime(2026, 3, 29, 12)) == timedelta(hours=2)
    assert ZoneInfo(zone).utcoffset(datetime(2026, 10, 25, 12)) == timedelta(hours=1)


def test_automatic_benchmark_id_is_deterministic_bounded_and_sensitive() -> None:
    scope = scope_digest(1, 2, None)
    fit_through = datetime(2026, 4, 1, tzinfo=UTC)
    holdout_start = datetime(2026, 4, 1, tzinfo=UTC)
    holdout_end = datetime(2026, 5, 1, tzinfo=UTC)
    single_a = automatic_benchmark_id(
        SINGLE_SOURCE_POLICY,
        scope_sha256=scope,
        reference_models=MODELS_SINGLE,
        fit_through=fit_through,
        holdout_start=holdout_start,
        holdout_end=holdout_end,
        input_fingerprint="f" * 64,
    )
    single_b = automatic_benchmark_id(
        SINGLE_SOURCE_POLICY,
        scope_sha256=scope,
        reference_models=MODELS_SINGLE,
        fit_through=fit_through,
        holdout_start=holdout_start,
        holdout_end=holdout_end,
        input_fingerprint="f" * 64,
    )
    paired_id = automatic_benchmark_id(
        BENCHMARK_POLICY,
        scope_sha256=scope,
        reference_models=MODELS_SINGLE,
        fit_through=fit_through,
        holdout_start=holdout_start,
        holdout_end=holdout_end,
        input_fingerprint="f" * 64,
    )
    changed = automatic_benchmark_id(
        SINGLE_SOURCE_POLICY,
        scope_sha256=scope,
        reference_models=MODELS_SINGLE,
        fit_through=fit_through,
        holdout_start=holdout_start,
        holdout_end=holdout_end,
        input_fingerprint="e" * 64,
    )
    assert single_a == single_b
    assert single_a.startswith("auto-single-")
    assert paired_id.startswith("auto-paired-")
    assert single_a != paired_id
    assert single_a != changed
    assert len(single_a) <= 64
    assert len(paired_id) <= 64


def test_evaluators_handle_waiting_unfrozen_and_validation_guards() -> None:
    assert isinstance(
        evaluate_paired_history(
            [],
            zone="Europe/Istanbul",
            scope_sha256=scope_digest(1, 2, None),
            reference_models=MODELS_PAIRED,
            input_fingerprint="0" * 64,
            now=NOW,
        ),
        BenchmarkWaiting,
    )
    assert isinstance(
        evaluate_single_source_history(
            [],
            zone="Europe/Istanbul",
            scope_sha256=scope_digest(1, 2, None),
            reference_models=MODELS_SINGLE,
            requires_opposite_quarters=False,
            input_fingerprint="0" * 64,
            now=NOW,
        ),
        BenchmarkWaiting,
    )

    # Fewer than SEED_DAYS (14) compared days -> waiting.
    short_days = [
        HistoryDay(date(2026, 5, 1) + i * DAY, 100.0, 90.0, _day_hours(date(2026, 5, 1) + i * DAY))
        for i in range(5)
    ]
    fit = fit_source_history(short_days)
    assert fit.compared_days == 5
    assert fit.freeze_day is None
    assert isinstance(
        evaluate_single_source_history(
            short_days,
            zone="Europe/Istanbul",
            scope_sha256=scope_digest(1, 2, None),
            reference_models=MODELS_SINGLE,
            requires_opposite_quarters=False,
            input_fingerprint="0" * 64,
            now=datetime(2026, 6, 1, tzinfo=UTC),
        ),
        BenchmarkWaiting,
    )

    # 14 days with extreme alternating ratios so spread > MAX_SEED_SPREAD -> fit_not_established.
    noisy_days = [
        HistoryDay(
            date(2026, 5, 1) + i * DAY,
            100.0,
            90.0,
            _day_hours(
                date(2026, 5, 1) + i * DAY,
                ref_mw=50.0,
                actual_mwh=5.0 if i % 2 == 0 else 70.0,
            ),
        )
        for i in range(15)
    ]
    refused_single = evaluate_single_source_history(
        noisy_days,
        zone="Europe/Istanbul",
        scope_sha256=scope_digest(1, 2, None),
        reference_models=MODELS_SINGLE,
        requires_opposite_quarters=False,
        input_fingerprint="0" * 64,
        now=datetime(2026, 6, 1, tzinfo=UTC),
    )
    assert refused_single == BenchmarkRefused(OutageReferenceUnresolvedReason.FIT_NOT_ESTABLISHED)

    # Paired history with unfrozen satellite -> FIT_NOT_ESTABLISHED; with < SEED_DAYS -> Waiting.
    paired_short = [
        PairedHistoryDay(d.day, d.dc_mw, d.cap_mw, d.hours, d.hours) for d in short_days
    ]
    assert isinstance(
        evaluate_paired_history(
            paired_short,
            zone="Europe/Istanbul",
            scope_sha256=scope_digest(1, 2, None),
            reference_models=MODELS_PAIRED,
            input_fingerprint="0" * 64,
            now=datetime(2026, 6, 1, tzinfo=UTC),
        ),
        BenchmarkWaiting,
    )
    paired_noisy = [
        PairedHistoryDay(d.day, d.dc_mw, d.cap_mw, d.hours, d.hours) for d in noisy_days
    ]
    assert evaluate_paired_history(
        paired_noisy,
        zone="Europe/Istanbul",
        scope_sha256=scope_digest(1, 2, None),
        reference_models=MODELS_PAIRED,
        input_fingerprint="0" * 64,
        now=datetime(2026, 6, 1, tzinfo=UTC),
    ) == BenchmarkRefused(OutageReferenceUnresolvedReason.FIT_NOT_ESTABLISHED)

    # Exactly 14 clean days freezes on last day -> holdout_first_day > evidence_last -> Waiting.
    fourteen_clean = [
        HistoryDay(date(2026, 5, 1) + i * DAY, 100.0, 90.0, _day_hours(date(2026, 5, 1) + i * DAY))
        for i in range(14)
    ]
    assert isinstance(
        evaluate_single_source_history(
            fourteen_clean,
            zone="Europe/Istanbul",
            scope_sha256=scope_digest(1, 2, None),
            reference_models=MODELS_SINGLE,
            requires_opposite_quarters=False,
            input_fingerprint="0" * 64,
            now=datetime(2026, 6, 1, tzinfo=UTC),
        ),
        BenchmarkWaiting,
    )
    assert isinstance(
        evaluate_paired_history(
            [PairedHistoryDay(d.day, d.dc_mw, d.cap_mw, d.hours, d.hours) for d in fourteen_clean],
            zone="Europe/Istanbul",
            scope_sha256=scope_digest(1, 2, None),
            reference_models=MODELS_PAIRED,
            input_fingerprint="0" * 64,
            now=datetime(2026, 6, 1, tzinfo=UTC),
        ),
        BenchmarkWaiting,
    )

    # 16 clean days -> post-freeze coverage < 3 weeks -> Waiting.
    sixteen_clean = [
        HistoryDay(date(2026, 5, 1) + i * DAY, 100.0, 90.0, _day_hours(date(2026, 5, 1) + i * DAY))
        for i in range(16)
    ]
    assert isinstance(
        evaluate_single_source_history(
            sixteen_clean,
            zone="Europe/Istanbul",
            scope_sha256=scope_digest(1, 2, None),
            reference_models=MODELS_SINGLE,
            requires_opposite_quarters=False,
            input_fingerprint="0" * 64,
            now=datetime(2026, 6, 1, tzinfo=UTC),
        ),
        BenchmarkWaiting,
    )
    assert isinstance(
        evaluate_paired_history(
            [PairedHistoryDay(d.day, d.dc_mw, d.cap_mw, d.hours, d.hours) for d in sixteen_clean],
            zone="Europe/Istanbul",
            scope_sha256=scope_digest(1, 2, None),
            reference_models=MODELS_PAIRED,
            input_fingerprint="0" * 64,
            now=datetime(2026, 6, 1, tzinfo=UTC),
        ),
        BenchmarkWaiting,
    )

    # Dataclass & selection validation guards.
    with pytest.raises(ValidationError, match="valid single-source"):
        SingleSourceWeeklyErrors(date(2026, 4, 7), 10, 10.0, 10.0, 0.0, 0.0)
    with pytest.raises(ValidationError, match="quarterly score"):
        QuarterlyScore(2026, 5, 48, 3, 100.0, 100.0, 0.0, 0.0, 1.0, True)
    valid = build_single_source_benchmark(
        benchmark_id="auto-single-valid",
        scope_sha256=scope_digest(1, 2, None),
        fit_through=datetime(2026, 4, 6, tzinfo=UTC),
        holdout_start=datetime(2026, 4, 6, tzinfo=UTC),
        holdout_end=datetime(2026, 4, 27, tzinfo=UTC),
        fit_freeze_day=date(2026, 4, 5),
        frozen_factor=0.8,
        requires_opposite_quarters=False,
        holdout_rows=_quarter_rows([date(2026, 4, 6)]),
        reference_models=MODELS_SINGLE,
    )
    end_now = datetime(2026, 4, 28, tzinfo=UTC)
    for bad, match in (
        (replace(valid, identifier="bad id!"), "SHA-256"),
        (replace(valid, fit_through=datetime(2026, 4, 6)), "completed holdout"),
        (
            replace(valid, holdout_start=datetime(2026, 4, 6, 0, 30, tzinfo=UTC)),
            "complete UTC hours",
        ),
        (replace(valid, reference_models=MODELS_PAIRED), "only the satellite"),
        (replace(valid, frozen_factor=0.0), "positive finite factor"),
        (replace(valid, median_daily_ratio=-1.0), "finite median daily ratio"),
        (replace(valid, weeks=(valid.weeks[0], valid.weeks[0])), "each ISO week once"),
        (replace(valid, weeks=(valid.weeks[0],)), "insufficient measured coverage"),
    ):
        with pytest.raises(ValidationError, match=match):
            bad.selection(end_now)
