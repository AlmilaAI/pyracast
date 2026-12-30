from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from pyracast.platform_admin.trial_adoption_scores import (
    AdoptionDayInput,
    AdoptionHour,
    MeterSource,
    score_adoption_windows,
    score_window,
)

LAST_DAY = date(2026, 12, 28)


def _hours(
    day: date,
    pairs: list[tuple[str, str]],
    *,
    meter_source: MeterSource = "provisional",
) -> tuple[AdoptionHour, ...]:
    base = datetime(day.year, day.month, day.day, 6, tzinfo=UTC)
    return tuple(
        AdoptionHour(
            start=base + timedelta(hours=idx),
            plan_mwh=Decimal(plan),
            forecast_mwh=Decimal(forecast),
            meter_source=meter_source,
        )
        for idx, (plan, forecast) in enumerate(pairs)
    )


def _day(
    offset: int,
    *,
    capacity: str = "10",
    error: str = "0.20",
    forecast: str = "5.00",
    count: int = 8,
    total_daylight: int = 10,
    exact_kgup_forecast: bool = False,
    exact_other: bool = False,
    meter_source: MeterSource = "provisional",
    fallback: bool = False,
) -> AdoptionDayInput:
    day = LAST_DAY - timedelta(days=offset)
    f = Decimal(forecast)
    p = f + Decimal(error)
    return AdoptionDayInput(
        day=day,
        capacity_mwh=Decimal(capacity),
        capacity_is_dc_fallback=fallback,
        total_daylight_hours=total_daylight,
        hours=_hours(day, [(str(p), str(f))] * count, meter_source=meter_source),
        exact_kgup_forecast_match=exact_kgup_forecast,
        exact_other_prefiling_match=exact_other,
    )


def test_scale_invariance_across_1mw_10mw_and_100mw_plants() -> None:
    results = []
    for scale in (Decimal("1"), Decimal("10"), Decimal("100")):
        days = [
            _day(
                offset,
                capacity=str(scale),
                forecast=str(Decimal("0.5") * scale),
                error=str(Decimal("0.02") * scale),
            )
            for offset in range(5)
        ]
        results.append(score_window(days, last_day=LAST_DAY, window_days=7, prior_days_count=4))

    assert [r.normalized_mae for r in results] == [0.02, 0.02, 0.02]
    assert [r.tight_band_percent for r in results] == [0.0, 0.0, 0.0]
    assert [r.mae_mwh for r in results] == [0.02, 0.2, 2.0]
    assert [r.classification for r in results] == ["independent", "independent", "independent"]


def test_tight_band_floor_and_zero_daylight_never_flags_copy() -> None:
    # 0.1 MW plant: 0.5% * 0.1 = 0.0005 < floor 0.001, so error 0.0009 is within tight band.
    tiny_days = [
        _day(offset, capacity="0.1", forecast="0.05", error="0.0009", count=6, total_daylight=8)
        for offset in range(4)
    ]
    window = score_window(tiny_days, last_day=LAST_DAY, window_days=7, prior_days_count=4)
    assert window.tight_band_percent == 100.0
    assert window.informative_tight_band_percent == 100.0
    # day_nmae = 0.0009 / 0.1 = 0.009 > 0.003, so NOT near_copy despite 100% tight band.
    assert window.near_copy_days == 0
    assert window.classification == "inconclusive"

    # All-zero daylight day is excluded as low_generation and never triggers copy.
    zero_day = AdoptionDayInput(
        day=LAST_DAY,
        capacity_mwh=Decimal("10"),
        capacity_is_dc_fallback=False,
        total_daylight_hours=8,
        hours=_hours(LAST_DAY, [("0", "0")] * 8),
    )
    zero_win = score_window([zero_day], last_day=LAST_DAY, window_days=7, prior_days_count=4)
    assert zero_win.eligible_days == 0
    assert zero_win.excluded_days["low_generation"] == 1
    assert zero_win.classification == "insufficient_data"


def test_day_exclusions_missing_capacity_low_coverage_and_passthrough() -> None:
    inputs = [
        AdoptionDayInput(
            day=LAST_DAY,
            capacity_mwh=Decimal("10"),
            capacity_is_dc_fallback=False,
            total_daylight_hours=10,
            hours=(),
            excluded_reason="missing_plan",
        ),
        AdoptionDayInput(
            day=LAST_DAY - timedelta(days=1),
            capacity_mwh=None,
            capacity_is_dc_fallback=False,
            total_daylight_hours=10,
            hours=_hours(LAST_DAY - timedelta(days=1), [("5", "5")] * 8),
        ),
        AdoptionDayInput(
            day=LAST_DAY - timedelta(days=2),
            capacity_mwh=Decimal("10"),
            capacity_is_dc_fallback=False,
            total_daylight_hours=10,
            hours=_hours(LAST_DAY - timedelta(days=2), [("5", "5")] * 5),
        ),
        AdoptionDayInput(
            day=LAST_DAY - timedelta(days=3),
            capacity_mwh=Decimal("10"),
            capacity_is_dc_fallback=False,
            total_daylight_hours=10,
            hours=_hours(LAST_DAY - timedelta(days=3), [("5", "5")] * 6),
        ),
    ]
    win = score_window(inputs, last_day=LAST_DAY, window_days=7, prior_days_count=4)
    assert win.eligible_days == 0
    assert win.mae_mwh is None
    assert win.normalized_mae is None
    assert win.tight_band_percent is None
    assert win.informative_tight_band_percent is None
    assert win.excluded_days == {
        "low_hour_coverage": 2,
        "missing_capacity": 1,
        "missing_day": 3,
        "missing_plan": 1,
    }
    assert win.classification == "insufficient_data"


def test_contamination_guards_exact_matches_and_near_copy() -> None:
    # Single exact morning match: possible_contamination=True, never independent.
    single_exact = [_day(0, exact_kgup_forecast=True), _day(1), _day(2), _day(3)]
    w1 = score_window(single_exact, last_day=LAST_DAY, window_days=7, prior_days_count=4)
    assert w1.exact_kgup_forecast_match_days == 1
    assert w1.possible_contamination is True
    assert w1.independent_baseline_usable is False
    assert w1.classification == "inconclusive"

    # One exact morning + one exact other prefiling = 2 exact match days -> contaminated.
    mixed_exact = [
        _day(0, exact_kgup_forecast=True, exact_other=True),
        _day(1, exact_other=True),
        _day(2),
    ]
    w2 = score_window(mixed_exact, last_day=LAST_DAY, window_days=7, prior_days_count=4)
    assert w2.exact_kgup_forecast_match_days == 1
    assert w2.exact_other_prefiling_match_days == 1
    assert w2.classification == "contaminated"
    assert w2.independent_baseline_usable is False

    # 3 near_copy days out of 5 eligible days (>= 50%) -> contaminated.
    near_copy_days = [
        _day(0, error="0.02"),
        _day(1, error="0.02"),
        _day(2, error="0.02"),
        _day(3, error="0.50"),
        _day(4, error="0.50"),
    ]
    w3 = score_window(near_copy_days, last_day=LAST_DAY, window_days=7, prior_days_count=4)
    assert w3.near_copy_days == 3
    assert w3.classification == "contaminated"
    assert w3.possible_contamination is True


def test_converging_trend_zero_prior_mae_and_all_windows() -> None:
    # Prior half (offsets 3,4,5): error 0.40 on 10 MW -> nMAE 0.04, 0% tight.
    # Recent half (offsets 0,1,2): error 0.04 on 10 MW -> nMAE 0.004 (> 0.003 so not near_copy),
    # 100% tight (0.04 <= 0.05). Improvement = 90%, drop = 0.036, gain = +100 pp -> converging!
    converging_days = [
        _day(5, error="0.40", meter_source="settlement", fallback=True),
        _day(4, error="0.40", meter_source="provisional"),
        _day(3, error="0.40", meter_source="unmetered"),
        _day(2, error="0.04", meter_source="provisional"),
        _day(1, error="0.04", meter_source="provisional"),
        _day(0, error="0.04", meter_source="unmetered"),
    ]
    windows = score_adoption_windows(converging_days, last_day=LAST_DAY)
    assert set(windows) == {"7", "14", "30"}
    w7 = windows["7"]
    assert w7.classification == "converging"
    assert w7.trend is not None
    assert w7.trend.prior_mae_mwh == 0.4
    assert w7.trend.recent_mae_mwh == 0.04
    assert w7.trend.delta_mae_mwh == -0.36
    assert w7.trend.normalized_improvement_percent == 90.0
    assert w7.meter_hours.settlement == 8
    assert w7.meter_hours.provisional == 24
    assert w7.meter_hours.unmetered == 16
    assert w7.capacity_fallback_days == 1
    payload = w7.as_dict()
    assert payload["classification"] == "converging"
    assert payload["trend"]["delta_mae_mwh"] == -0.36

    # Zero prior MAE -> normalized_improvement_percent is None (no division by zero).
    zero_prior_days = [
        _day(5, error="0.00"),
        _day(4, error="0.00"),
        _day(1, error="0.20"),
        _day(0, error="0.20"),
    ]
    w_zero = score_window(zero_prior_days, last_day=LAST_DAY, window_days=7, prior_days_count=4)
    assert w_zero.trend is not None
    assert w_zero.trend.prior_mae_mwh == 0.0
    assert w_zero.trend.normalized_improvement_percent is None


def test_order_invariance_at_exact_nmae_boundaries_on_3mw_plant() -> None:
    # Regression for C1: exact rational nMAE must not flip classification when hours are reordered.
    def _build(errors: list[str]) -> list[AdoptionDayInput]:
        days: list[AdoptionDayInput] = []
        for offset in range(3):
            day = LAST_DAY - timedelta(days=offset)
            pairs = [(str(Decimal("1.500") + Decimal(err)), "1.500") for err in errors]
            days.append(
                AdoptionDayInput(
                    day=day,
                    capacity_mwh=Decimal("3"),
                    capacity_is_dc_fallback=False,
                    total_daylight_hours=10,
                    hours=_hours(day, pairs),
                )
            )
        return days

    near_copy_fwd = ["0.010"] * 5 + ["0.008"] * 5
    near_copy_rev = list(reversed(near_copy_fwd))
    w_fwd = score_window(
        _build(near_copy_fwd), last_day=LAST_DAY, window_days=7, prior_days_count=4
    )
    w_rev = score_window(
        _build(near_copy_rev), last_day=LAST_DAY, window_days=7, prior_days_count=4
    )
    assert w_fwd.near_copy_days == 3
    assert w_rev.near_copy_days == 3
    assert w_fwd.classification == "contaminated"
    assert w_rev.classification == "contaminated"

    indep_fwd = ["0.046"] * 5 + ["0.044"] * 5
    indep_rev = list(reversed(indep_fwd))
    i_fwd = score_window(_build(indep_fwd), last_day=LAST_DAY, window_days=7, prior_days_count=4)
    i_rev = score_window(_build(indep_rev), last_day=LAST_DAY, window_days=7, prior_days_count=4)
    assert i_fwd.classification == "independent"
    assert i_rev.classification == "independent"
    assert i_fwd.normalized_mae == 0.015
    assert i_rev.normalized_mae == 0.015
