import json
import math
from datetime import UTC, date, datetime, timedelta
from fractions import Fraction
from typing import Any, cast
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from pyracast.forecast_method.contract import (
    DatedFacts,
    DatedLayout,
    FixedMount,
    PanelArray,
    SingleAxisMount,
    Site,
)

# Synthetic reference day (40.0N, 30.0E, 500 m, Europe/Istanbul, 2026-06-21) with 12.5 MWp DC
# and 10.0 MW cap: quarter energies in MWh computed offline with the reference clear-sky shape
# and limiter rules across night, twilight, ramp, capped and full-cap hours.
SYNTHETIC_SITE = Site(40.0, 30.0, 500.0)
SYNTHETIC_DC_MW = 12.5
SYNTHETIC_CAP_MW = 10.0
SYNTHETIC_DAY = date(2026, 6, 21)
SYNTHETIC_ROOF = DatedLayout(
    SYNTHETIC_DAY,
    (
        PanelArray(0.35, FixedMount(15.0, 120.0), -0.0038, 20.0, 0.0),
        PanelArray(0.40, FixedMount(15.0, 210.0), -0.0038, 20.0, 0.0),
        PanelArray(0.25, FixedMount(10.0, 300.0), -0.0038, 20.0, 0.0),
    ),
)
SYNTHETIC_TRACKER = DatedLayout(
    SYNTHETIC_DAY,
    (PanelArray(1.0, SingleAxisMount(180.0, 0.35, 55.0, True), -0.0038, 29.0, 0.0),),
)
SYNTHETIC_HOURLY_MWH = (
    0.0,
    0.0,
    0.0,
    0.0,
    0.0,
    0.4,
    2.1,
    8.9,
    9.7,
    9.2,
    9.7,
    9.9,
    10.0,
    9.8,
    9.4,
    8.1,
    6.2,
    3.7,
    1.5,
    0.3,
    0.0,
    0.0,
    0.0,
    0.0,
)
ROOF_REFERENCE_MWH: tuple[tuple[float, float, float, float], ...] = (
    (0.0, 0.0, 0.0, 0.0),
    (0.0, 0.0, 0.0, 0.0),
    (0.0, 0.0, 0.0, 0.0),
    (0.0, 0.0, 0.0, 0.0),
    (0.0, 0.0, 0.0, 0.0),
    (0.0, 0.0, 0.02868977159036002, 0.37131022840964),
    (0.2134029776783599, 0.40075404845435114, 0.6171469019919307, 0.8686960718753582),
    (1.691402936421547, 2.2085970635784533, 2.5, 2.5),
    (2.1999999999999993, 2.5, 2.5, 2.5),
    (2.070494826055907, 2.2367481867129166, 2.392756987231176, 2.5),
    (2.2971415754535816, 2.4031849572931527, 2.499673467253265, 2.5),
    (2.4191817692867104, 2.48081823071329, 2.5, 2.5),
    (2.5, 2.5, 2.5, 2.5),
    (2.465828746488199, 2.4604215139455925, 2.4473053766551773, 2.4264443629110315),
    (2.4130418293957154, 2.3763178008346606, 2.331650970992999, 2.2789893987766257),
    (2.1319715779692596, 2.065857523820848, 1.9919447344060057, 1.9102261638038864),
    (1.6924885138723451, 1.6021335177432767, 1.50476069692837, 1.4006172714560086),
    (1.0739287289004227, 0.9771411188468121, 0.8763282201789684, 0.772601932073797),
    (0.48583688475069936, 0.40972163904203973, 0.33629826387426087, 0.2681432123330001),
    (0.12071536749446811, 0.08853233871725773, 0.05846505688967574, 0.0322872368985984),
    (0.0, 0.0, 0.0, 0.0),
    (0.0, 0.0, 0.0, 0.0),
    (0.0, 0.0, 0.0, 0.0),
    (0.0, 0.0, 0.0, 0.0),
)
TRACKER_REFERENCE_MWH: tuple[tuple[float, float, float, float], ...] = (
    (0.0, 0.0, 0.0, 0.0),
    (0.0, 0.0, 0.0, 0.0),
    (0.0, 0.0, 0.0, 0.0),
    (0.0, 0.0, 0.0, 0.0),
    (0.0, 0.0, 0.0, 0.0),
    (0.0, 0.0, 0.013771741981089415, 0.3862282580189106),
    (0.159687593601078, 0.370912523117263, 0.6376273194151807, 0.9317725638664783),
    (1.7719404227023308, 2.1973582447588447, 2.430701332538825, 2.5),
    (2.3216043993561097, 2.4027727440610036, 2.475622856582886, 2.5),
    (2.2638264906642647, 2.2923645209455206, 2.3140389317733034, 2.3297700566169106),
    (2.418695698290857, 2.425229945439996, 2.428083034581964, 2.4279913216871822),
    (2.4818385223295634, 2.4778355268601473, 2.472853529819186, 2.4674724209911036),
    (2.5, 2.5, 2.5, 2.5),
    (2.445121306001878, 2.447686609462655, 2.4513232375972676, 2.4558688469382),
    (2.3426988511793, 2.3478264856532043, 2.35269789967771, 2.3567767634897856),
    (2.0265999844406357, 2.0271780440393314, 2.02544099469195, 2.0207809768280827),
    (1.568564873539291, 1.5588598451389375, 1.545298730628695, 1.5272765506930768),
    (0.9609015739161275, 0.9411995834857579, 0.9151375663627418, 0.8827612762353729),
    (0.4245411784493736, 0.40101422655228236, 0.36959449912998193, 0.3048500958683621),
    (0.12843587105518298, 0.09035744922540642, 0.05512438853839759, 0.02608229118101301),
    (0.0, 0.0, 0.0, 0.0),
    (0.0, 0.0, 0.0, 0.0),
    (0.0, 0.0, 0.0, 0.0),
    (0.0, 0.0, 0.0, 0.0),
)


def _local_day_starts(day: date, zone_name: str) -> np.ndarray:
    zone = ZoneInfo(zone_name)
    start = datetime(day.year, day.month, day.day, tzinfo=zone).astimezone(UTC)
    next_day = day + timedelta(days=1)
    end = datetime(next_day.year, next_day.month, next_day.day, tzinfo=zone).astimezone(UTC)
    hours = int((end - start).total_seconds() // 3600)
    return np.array(
        [
            np.datetime64((start + timedelta(hours=offset)).replace(tzinfo=None), "s")
            for offset in range(hours)
        ],
        dtype="datetime64[s]",
    )


def _assert_conservation(
    quarters: np.ndarray, hourly: np.ndarray, cap: float, lit: np.ndarray | None = None
) -> None:
    cap_q = cap / 4.0
    for index, (row, total) in enumerate(zip(quarters, hourly, strict=True)):
        values = [float(value) for value in row]
        assert all(math.isfinite(v) and 0.0 <= v <= cap_q and 4.0 * v <= cap for v in values)
        assert all((4.0 * v) * 0.25 == v for v in values)
        assert all(math.copysign(1.0, v) > 0 for v in values)
        assert math.fsum(values) == float(total)
        decoded = json.loads(json.dumps(values, allow_nan=False))
        assert decoded == values
        assert math.fsum(decoded) == float(total)
        if lit is not None:
            row_lit = lit[index]
            if row_lit.any() and Fraction(float(total)) <= int(row_lit.sum()) * Fraction(cap_q):
                for q_idx, is_lit in enumerate(row_lit):
                    if not is_lit:
                        assert values[q_idx] == 0.0


@pytest.mark.parametrize(
    ("layout", "expected"),
    [
        (SYNTHETIC_ROOF, ROOF_REFERENCE_MWH),
        (SYNTHETIC_TRACKER, TRACKER_REFERENCE_MWH),
    ],
    ids=["fixed_roof", "single_axis_tracker"],
)
def test_quarter_energies_match_reference_on_synthetic_day(
    layout: DatedLayout, expected: tuple[tuple[float, float, float, float], ...]
) -> None:
    from pyracast.forecast_method import sun
    from pyracast.forecast_method.quarters import quarter_energies

    starts = _local_day_starts(SYNTHETIC_DAY, "Europe/Istanbul")
    hourly = np.array(SYNTHETIC_HOURLY_MWH, dtype=np.float64)
    facts = DatedFacts(SYNTHETIC_DAY, SYNTHETIC_DC_MW, SYNTHETIC_CAP_MW)

    actual = quarter_energies(SYNTHETIC_SITE, facts, layout, starts, hourly)

    edges = starts[:, None] + np.arange(5) * np.timedelta64(900, "s")
    up = sun.solar_positions(SYNTHETIC_SITE, edges, 12.0).apparent_elevation > -0.27
    lit = up[:, :-1] | up[:, 1:]

    assert actual.shape == (24, 4)
    assert actual.dtype == np.float64
    _assert_conservation(actual, hourly, SYNTHETIC_CAP_MW, lit)
    for hour_index, (row, reference) in enumerate(zip(actual, expected, strict=True)):
        # Vectorized trig differs in the last binary digits across CPUs; shape drift is far larger.
        assert tuple(float(value) for value in row) == pytest.approx(
            reference, rel=1e-12, abs=0.0
        ), (hour_index, row, reference)


def _capped_synthetic_day(hourly_cap_mw: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """The quarters of the synthetic day under the plant's limit alone and under the caps."""
    from pyracast.forecast_method.quarters import quarter_energies
    from pyracast.plants.quarter_forecast import capped_quarter_energies

    facts = DatedFacts(SYNTHETIC_DAY, SYNTHETIC_DC_MW, SYNTHETIC_CAP_MW)
    starts = _local_day_starts(SYNTHETIC_DAY, "Europe/Istanbul")
    hourly = np.array(SYNTHETIC_HOURLY_MWH, dtype=np.float64)
    day = (SYNTHETIC_SITE, facts, SYNTHETIC_ROOF, starts, hourly)
    return quarter_energies(*day), capped_quarter_energies(*day, hourly_cap_mw)


@pytest.mark.parametrize("cap_mw", [SYNTHETIC_CAP_MW, 11.0])
def test_a_day_without_a_lower_cap_keeps_its_quarters_to_the_byte(cap_mw: float) -> None:
    plain, capped = _capped_synthetic_day(np.full(24, cap_mw))

    assert capped.tobytes() == plain.tobytes()


def test_no_quarter_of_a_capped_hour_passes_its_cap() -> None:
    caps = np.full(24, SYNTHETIC_CAP_MW)
    caps[6:8] = 2.5, 9.0
    plain, capped = _capped_synthetic_day(caps)

    assert np.all((4.0 * plain[6:8]).max(axis=1) > caps[6:8])
    assert np.all(4.0 * capped[6:8] <= caps[6:8, None])
    np.testing.assert_allclose(np.delete(capped, [6, 7], 0), np.delete(plain, [6, 7], 0), 1e-12)


def test_a_capped_hour_keeps_its_energy_even_a_hair_above_its_cap() -> None:
    caps = np.full(24, SYNTHETIC_CAP_MW)
    caps[6:9] = 2.5, 9.0, math.nextafter(SYNTHETIC_HOURLY_MWH[8], 0.0)
    _, capped = _capped_synthetic_day(caps)

    assert [math.fsum(quarters) for quarters in capped] == list(SYNTHETIC_HOURLY_MWH)


def test_quarter_energies_redistribute_capped_excess_and_apply_fallbacks() -> None:
    from pyracast.forecast_method.quarters import _allocate_hour, _normalize_weights

    # Saturation: C=8, H=7, weights 8/4/2/1 -> MW [8, 8, 8, 4] (MWh [2, 2, 2, 1]).
    saturated = _allocate_hour(
        7.0,
        np.array([8.0 / 15.0, 4.0 / 15.0, 2.0 / 15.0, 1.0 / 15.0], dtype=np.float64),
        np.array([True, True, True, True], dtype=np.bool_),
        8.0,
    )
    assert [4.0 * float(v) for v in saturated] == [8.0, 8.0, 8.0, 4.0]
    assert math.fsum(saturated) == 7.0

    # Three-tier capping fallbacks: C=11.304 with zero free weights -> lit quarters -> all quarters.
    cap = 11.304
    single_weight = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float64)

    lit_spill = _allocate_hour(
        4.0, single_weight, np.array([True, True, True, False], dtype=np.bool_), cap
    )
    np.testing.assert_allclose(4.0 * lit_spill, [cap, 2.348, 2.348, 0.0], rtol=0, atol=1e-14)
    assert float(lit_spill[3]) == 0.0
    assert math.fsum(lit_spill) == 4.0

    dark_spill_k1 = _allocate_hour(
        4.0, single_weight, np.array([True, False, False, False], dtype=np.bool_), cap
    )
    np.testing.assert_allclose(
        4.0 * dark_spill_k1, [cap, 4.696 / 3.0, 4.696 / 3.0, 4.696 / 3.0], rtol=0, atol=1e-14
    )
    assert math.fsum(dark_spill_k1) == 4.0

    dark_spill_k2 = _allocate_hour(
        8.0, single_weight, np.array([True, True, False, False], dtype=np.bool_), cap
    )
    np.testing.assert_allclose(4.0 * dark_spill_k2, [cap, cap, 4.696, 4.696], rtol=0, atol=1e-14)
    assert math.fsum(dark_spill_k2) == 8.0

    # Weight normalization fallbacks: clear power -> clear GHI -> equal lit -> equal all four.
    zero_12 = np.zeros((4, 12), dtype=np.float64)
    ghi_12 = np.zeros((4, 12), dtype=np.float64)
    ghi_12[0, 0:3] = 100.0
    ghi_12[0, 3:6] = 300.0
    ghi_12[1, 0:3] = 200.0
    ghi_12[1, 3:6] = 600.0
    power_12 = zero_12.copy()
    power_12[0, 0:3] = 2.0
    power_12[0, 3:6] = 2.0
    lit_matrix = np.array(
        [
            [True, True, False, False],
            [True, True, False, False],
            [False, True, True, False],
            [False, False, False, False],
        ],
        dtype=np.bool_,
    )
    weights = _normalize_weights(power_12, ghi_12, lit_matrix)
    np.testing.assert_allclose(weights[0], [0.5, 0.5, 0.0, 0.0], rtol=0, atol=0)
    np.testing.assert_allclose(weights[1], [0.25, 0.75, 0.0, 0.0], rtol=0, atol=0)
    np.testing.assert_allclose(weights[2], [0.0, 0.5, 0.5, 0.0], rtol=0, atol=0)
    np.testing.assert_allclose(weights[3], [0.25, 0.25, 0.25, 0.25], rtol=0, atol=0)


def test_quarter_energies_conserve_hourly_total_at_ieee754_boundaries() -> None:
    from pyracast.forecast_method.quarters import _allocate_hour, _exact_ulp_allocate

    three_lit = np.array([True, True, True, False], dtype=np.bool_)
    equal_three = np.array([1.0 / 3.0, 1.0 / 3.0, 1.0 / 3.0, 0.0], dtype=np.float64)

    # C=11.304, H=8.478 (= 3 * 2.826): single-entry repair overflows cap_q; ULP-tick repair keeps
    # all bounds, exact fsum == H, and strict 0.0 on the dark quarter.
    q_11304 = _allocate_hour(8.478, equal_three, three_lit, 11.304)
    _assert_conservation(
        q_11304.reshape(1, 4),
        np.array([8.478], dtype=np.float64),
        11.304,
        three_lit.reshape(1, 4),
    )
    assert float(q_11304[3]) == 0.0

    # C=99.85, H=74.8875: in binary64, 3 * (99.85 / 4) < 74.8875, so exact water-filling places
    # the 7.1e-15 binary64 remainder in the 4th quarter with exact fsum == H and all bounds held.
    q_9985 = _allocate_hour(74.8875, equal_three, three_lit, 99.85)
    _assert_conservation(
        q_9985.reshape(1, 4),
        np.array([74.8875], dtype=np.float64),
        99.85,
        three_lit.reshape(1, 4),
    )

    # Edge magnitudes: H=0, H=C, H=1e-12, H=nextafter(C, 0), and all-dark hour with energy.
    all_lit = np.array([True, True, True, True], dtype=np.bool_)
    all_dark = np.array([False, False, False, False], dtype=np.bool_)
    skew = np.array([0.4, 0.3, 0.2, 0.1], dtype=np.float64)
    for cap, total, weights, lit in (
        (99.85, 0.0, skew, all_dark),
        (99.85, 99.85, skew, all_lit),
        (10.0, 1e-12, skew, all_lit),
        (10.0, math.nextafter(10.0, 0.0), skew, all_lit),
        (10.0, 2.0, np.array([0.25, 0.25, 0.25, 0.25], dtype=np.float64), all_dark),
    ):
        q = _allocate_hour(total, weights, lit, cap)
        _assert_conservation(
            q.reshape(1, 4), np.array([total], dtype=np.float64), cap, lit.reshape(1, 4)
        )

    # Exercise all three water-filling tiers inside the exact ULP-tick fallback directly.
    for cap, total, weights, lit in (
        (8.0, 7.0, np.array([8.0 / 15.0, 4.0 / 15.0, 2.0 / 15.0, 1.0 / 15.0]), all_lit),
        (11.304, 4.0, np.array([1.0, 0.0, 0.0, 0.0]), three_lit),
        (11.304, 4.0, np.array([1.0, 0.0, 0.0, 0.0]), np.array([True, False, False, False])),
    ):
        q_exact = _exact_ulp_allocate(total, weights, lit, cap / 4.0)
        _assert_conservation(
            q_exact.reshape(1, 4), np.array([total], dtype=np.float64), cap, lit.reshape(1, 4)
        )


@pytest.mark.parametrize(
    ("zone", "day", "expected_hours", "site"),
    [
        ("Europe/Berlin", date(2026, 3, 29), 23, Site(52.5, 13.4, 50.0)),
        ("Europe/Berlin", date(2026, 10, 25), 25, Site(52.5, 13.4, 50.0)),
        ("Asia/Kolkata", date(2026, 6, 21), 24, Site(28.6, 77.2, 220.0)),
    ],
    ids=["dst_spring_23h", "dst_fall_25h", "half_hour_utc_offset"],
)
def test_quarter_energies_handle_dst_transitions_and_non_whole_hour_offsets(
    zone: str, day: date, expected_hours: int, site: Site
) -> None:
    from pyracast.forecast_method.quarters import quarter_energies

    starts = _local_day_starts(day, zone)
    assert len(starts) == expected_hours
    hourly = np.array(
        [
            0.0 if index < 5 or index > expected_hours - 5 else 4.5
            for index in range(expected_hours)
        ],
        dtype=np.float64,
    )
    facts = DatedFacts(day, 12.5, 10.0)
    layout = DatedLayout(day, SYNTHETIC_ROOF.arrays)

    quarters = quarter_energies(site, facts, layout, starts, hourly)

    assert quarters.shape == (expected_hours, 4)
    _assert_conservation(quarters, hourly, 10.0)


def test_quarter_energies_handles_empty_input_and_rejects_invalid_inputs() -> None:
    from pyracast.forecast_method.quarters import _verify_hour_quarters, quarter_energies

    facts = DatedFacts(SYNTHETIC_DAY, 12.5, 10.0)
    empty = quarter_energies(
        SYNTHETIC_SITE,
        facts,
        SYNTHETIC_ROOF,
        np.empty(0, dtype="datetime64[s]"),
        np.empty(0, dtype=np.float64),
    )
    assert empty.shape == (0, 4)
    assert empty.dtype == np.float64

    valid_starts = _local_day_starts(SYNTHETIC_DAY, "Europe/Istanbul")[:2]
    valid_hourly = np.array([1.0, 2.0], dtype=np.float64)

    with pytest.raises(ValueError, match="datetime64"):
        quarter_energies(
            SYNTHETIC_SITE,
            facts,
            SYNTHETIC_ROOF,
            valid_starts.astype("datetime64[m]"),
            valid_hourly,
        )
    with pytest.raises(ValueError, match="NaT"):
        quarter_energies(
            SYNTHETIC_SITE,
            facts,
            SYNTHETIC_ROOF,
            np.array([np.datetime64("NaT", "s"), valid_starts[1]], dtype="datetime64[s]"),
            valid_hourly,
        )
    with pytest.raises(ValueError, match="strictly increasing"):
        quarter_energies(
            SYNTHETIC_SITE,
            facts,
            SYNTHETIC_ROOF,
            np.array([valid_starts[1], valid_starts[0]], dtype="datetime64[s]"),
            valid_hourly,
        )
    with pytest.raises(ValueError, match="float64"):
        quarter_energies(
            SYNTHETIC_SITE,
            facts,
            SYNTHETIC_ROOF,
            valid_starts,
            cast(Any, np.array([1, 2], dtype=np.int64)),
        )
    with pytest.raises(ValueError, match="export limit"):
        quarter_energies(
            SYNTHETIC_SITE,
            facts,
            SYNTHETIC_ROOF,
            valid_starts,
            np.array([-0.1, 1.0], dtype=np.float64),
        )
    with pytest.raises(ValueError, match="export limit"):
        quarter_energies(
            SYNTHETIC_SITE,
            facts,
            SYNTHETIC_ROOF,
            valid_starts,
            np.array([1.0, 10.5], dtype=np.float64),
        )
    with pytest.raises(ValueError, match="finite and positive"):
        quarter_energies(
            SYNTHETIC_SITE,
            DatedFacts(SYNTHETIC_DAY, 0.0, 10.0),
            SYNTHETIC_ROOF,
            valid_starts,
            valid_hourly,
        )
    with pytest.raises(ValueError, match="finite and positive"):
        quarter_energies(
            SYNTHETIC_SITE,
            DatedFacts(SYNTHETIC_DAY, 12.5, 0.0),
            SYNTHETIC_ROOF,
            valid_starts,
            valid_hourly,
        )
    with pytest.raises(ValueError, match="at least one array"):
        quarter_energies(
            SYNTHETIC_SITE,
            facts,
            DatedLayout(SYNTHETIC_DAY, ()),
            valid_starts,
            valid_hourly,
        )
    with pytest.raises(ValueError, match="dc_share"):
        quarter_energies(
            SYNTHETIC_SITE,
            facts,
            DatedLayout(
                SYNTHETIC_DAY, (PanelArray(0.0, FixedMount(15.0, 180.0), -0.0038, 20.0, 0.0),)
            ),
            valid_starts,
            valid_hourly,
        )

    lit = np.array([True, True, True, False], dtype=np.bool_)
    with pytest.raises(ValueError, match="bounds"):
        _verify_hour_quarters(np.array([-0.1, 1.0, 1.0, 0.0]), 1.9, lit, 10.0, 2.5)
    with pytest.raises(ValueError, match="sum"):
        _verify_hour_quarters(np.array([1.0, 1.0, 0.5, 0.0]), 3.0, lit, 10.0, 2.5)
    with pytest.raises(ValueError, match="Dark quarter"):
        _verify_hour_quarters(np.array([1.0, 1.0, 0.5, 0.5]), 3.0, lit, 10.0, 2.5)

    # Half-ULP tie on the largest entry advances residual repair to the next positive quarter.
    from pyracast.forecast_method.quarters import _repair_residual

    tie_hour = 1.0 + math.ldexp(1.0, -52)
    tie_values = np.array([1.0, math.ldexp(1.0, -53), 0.0, 0.0], dtype=np.float64)
    repaired = _repair_residual(
        tie_values,
        tie_hour,
        np.zeros(4, dtype=np.bool_),
        np.array([True, True, False, False], dtype=np.bool_),
        8.0,
        2.0,
        strict_dark=True,
    )
    assert math.fsum(repaired) == tie_hour
    assert float(repaired[1]) == math.ldexp(1.0, -52)


def test_quarter_payload_handles_polar_night_incomplete_flags_and_rejects_bad_hourly() -> None:
    from pyracast.local_time import local_day_bounds
    from pyracast.plants.numerics import PowerInterval, forecast
    from pyracast.plants.quarter_forecast import quarter_payload
    from pyracast.solar import Daylight

    day = date(2026, 12, 21)
    start, end = local_day_bounds(day, "UTC")
    polar_night = Daylight((), None, None, "polar_night")
    facts = DatedFacts(day, 12.5, 10.0)
    site = Site(75.0, 15.0, 0.0)
    layout = DatedLayout(day, SYNTHETIC_ROOF.arrays)
    zero_hours = tuple(
        PowerInterval(start + timedelta(hours=h), start + timedelta(hours=h + 1), 0.0)
        for h in range(24)
    )
    hourly_polar = forecast(
        zero_hours,
        start=start,
        end=end,
        resolution_minutes=60,
        limit_mw=10.0,
        daylight=polar_night,
    )
    hourly_polar["configuration"] = {"id": 1}
    hourly_polar["provenance"] = {"series": "open-blend-v7"}
    hourly_polar["quality_flags"] = []
    q_polar = quarter_payload(
        hourly_polar,
        site=site,
        facts=facts,
        layout=layout,
        start=start,
        end=end,
        daylight=polar_night,
        energy_windows=(),
        limit_mw=10.0,
        factor=1.0,
    )
    assert q_polar["complete"] is True
    assert q_polar["energy_mwh"] == 0.0
    polar_daylight = cast(dict[str, Any], q_polar["daylight"])
    assert polar_daylight["complete"] is False
    assert polar_daylight["energy_mwh"] is None

    # Incomplete hourly payload missing "incomplete" in quality_flags still gains "incomplete".
    polar_intervals = cast(list[dict[str, Any]], hourly_polar["intervals"])
    incomplete_hourly = {
        **hourly_polar,
        "complete": False,
        "energy_mwh": None,
        "intervals": [
            {**row, "complete": False, "energy_mwh": None, "mean_power_mw": None}
            if idx == 23
            else row
            for idx, row in enumerate(polar_intervals)
        ],
    }
    q_incomplete = quarter_payload(
        incomplete_hourly,
        site=site,
        facts=facts,
        layout=layout,
        start=start,
        end=end,
        daylight=polar_night,
        energy_windows=(),
        limit_mw=10.0,
        factor=1.0,
    )
    assert q_incomplete["complete"] is False
    assert "incomplete" in cast(list[str], q_incomplete["quality_flags"])

    # Rejects empty intervals, non-contiguous hours, truncated days and uniform_mean_proration.
    with pytest.raises(ValueError, match="nonempty"):
        quarter_payload(
            {**hourly_polar, "intervals": []},
            site=site,
            facts=facts,
            layout=layout,
            start=start,
            end=end,
            daylight=polar_night,
            energy_windows=(),
            limit_mw=10.0,
            factor=1.0,
        )
    with pytest.raises(ValueError, match="contiguous"):
        quarter_payload(
            {**hourly_polar, "intervals": polar_intervals[1:]},
            site=site,
            facts=facts,
            layout=layout,
            start=start,
            end=end,
            daylight=polar_night,
            energy_windows=(),
            limit_mw=10.0,
            factor=1.0,
        )
    with pytest.raises(ValueError, match="full local day"):
        quarter_payload(
            {**hourly_polar, "intervals": polar_intervals[:-1]},
            site=site,
            facts=facts,
            layout=layout,
            start=start,
            end=end,
            daylight=polar_night,
            energy_windows=(),
            limit_mw=10.0,
            factor=1.0,
        )
    with pytest.raises(ValueError, match="uniform_mean_proration"):
        quarter_payload(
            {**hourly_polar, "quality_flags": ["uniform_mean_proration"]},
            site=site,
            facts=facts,
            layout=layout,
            start=start,
            end=end,
            daylight=polar_night,
            energy_windows=(),
            limit_mw=10.0,
            factor=1.0,
        )


def test_capped_quarter_allocation_edge_cases_and_exact_ulp_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from math import fsum

    from pyracast.plants import quarter_forecast as qf

    # copy_hourly_day_totals with incomplete hourly/daylight keeps None totals untouched.
    incomplete_h = {
        "complete": False,
        "energy_mwh": None,
        "partial_energy_mwh": 1.0,
        "daylight": {"complete": False, "energy_mwh": None, "partial_energy_mwh": 1.0},
        "intervals": [{"complete": False, "coverage_fraction": 0.0, "energy_mwh": None}],
    }
    incomplete_q = {
        "complete": False,
        "energy_mwh": None,
        "partial_energy_mwh": 0.5,
        "daylight": {"complete": False, "energy_mwh": None, "partial_energy_mwh": 0.5},
        "intervals": [
            {"complete": False, "coverage_fraction": 0.0, "energy_mwh": None} for _ in range(4)
        ],
    }
    qf.copy_hourly_day_totals(incomplete_q, incomplete_h)
    assert incomplete_q["energy_mwh"] is None
    assert incomplete_q["partial_energy_mwh"] == 1.0

    # Empty hour_starts returns shape (0, 4).
    site = SYNTHETIC_SITE
    facts = DatedFacts(SYNTHETIC_DAY, SYNTHETIC_DC_MW, SYNTHETIC_CAP_MW)
    layout = SYNTHETIC_ROOF
    empty = qf.capped_quarter_energies(
        site,
        facts,
        layout,
        np.array([], dtype="datetime64[s]"),
        np.array([], dtype=np.float64),
        np.array([], dtype=np.float64),
    )
    assert empty.shape == (0, 4)

    # Sunrise split hour where lit quarters carry zero weight hits `combined.sum() <= 0.0` fallback.
    sunrise = np.array([np.datetime64("2026-06-21T02:00:00", "s")])
    sunrise_out = qf.capped_quarter_energies(
        site,
        facts,
        layout,
        sunrise,
        np.array([0.4], dtype=np.float64),
        np.array([10.0], dtype=np.float64),
        quarter_caps_mw=np.array([[10.0, 10.0, 10.0, 10.0]], dtype=np.float64),
        quarter_weights=np.array([[1.0, 1.0, 0.0, 0.0]], dtype=np.float64),
    )
    assert fsum(sunrise_out[0]) == pytest.approx(0.4)

    # _normalize_capped_weights falls back to lit, then cap_q.
    lit = np.array([True, True, False, False])
    dark = np.array([False, False, False, False])
    caps = np.array([2.0, 2.0, 2.0, 2.0])
    np.testing.assert_allclose(
        qf._normalize_capped_weights(np.zeros(4), caps, lit), [0.5, 0.5, 0.0, 0.0]
    )
    np.testing.assert_allclose(
        qf._normalize_capped_weights(np.zeros(4), caps, dark), [0.25, 0.25, 0.25, 0.25]
    )

    # _allocate_capped_quarters: zero energy, cap_sum < hour_energy, clipping to 2 free & 1 free & 0 free.
    assert qf._allocate_capped_quarters(0.0, np.ones(4), caps, lit).tolist() == [0.0, 0.0, 0.0, 0.0]
    scaled = qf._allocate_capped_quarters(
        10.0, np.ones(4), np.array([2.0, 2.0, 2.0, 2.0]), np.ones(4, dtype=bool)
    )
    assert fsum(scaled) == pytest.approx(10.0)
    # Clip 1 quarter leaving 3 free, then clip 2 more leaving 1 free.
    clipped_multi = qf._allocate_capped_quarters(
        6.0,
        np.array([10.0, 1.0, 1.0, 1.0]),
        np.array([1.0, 2.5, 2.5, 2.5]),
        np.ones(4, dtype=bool),
    )
    assert clipped_multi[0] == 1.0 and fsum(clipped_multi) == 6.0
    clipped_one = qf._allocate_capped_quarters(
        5.0,
        np.array([10.0, 10.0, 10.0, 1.0]),
        np.array([1.0, 1.0, 1.0, 3.0]),
        np.ones(4, dtype=bool),
    )
    assert clipped_one.tolist() == [1.0, 1.0, 1.0, 2.0]
    # Clip all free quarters via floating overflow triggers `not any(free)` break.
    tiny = np.array([1.0, 1.0, 1.0, 1.0])
    assert (
        qf._allocate_capped_quarters(4.0, tiny, tiny, np.ones(4, dtype=bool)).tolist() == [1.0] * 4
    )

    # _repair_capped_residual: skips fixed/zero/dark, candidate out-of-cap, and unrepairable fallback.
    bad = np.array([0.5, 1.0, 0.0, 0.2])
    repaired = qf._repair_capped_residual(
        bad,
        2.0,
        np.array([True, False, False, False]),
        np.array([True, True, False, False]),
        np.array([1.0, 1.2, 0.0, 1.0]),
    )
    assert np.array_equal(repaired, bad)
    # Residual repair when fsum(trial) != hour_energy still returns safely.
    monkeypatch.setattr(qf, "fsum", lambda vals: 0.0 if len(vals) == 4 else 1.0)
    assert np.array_equal(
        qf._repair_capped_residual(
            np.array([1.0, 1.0, 1.0, 1.0]),
            1.0,
            np.zeros(4, dtype=bool),
            np.ones(4, dtype=bool),
            np.array([2.0, 2.0, 2.0, 2.0]),
        ),
        np.array([1.0, 1.0, 1.0, 1.0]),
    )
    monkeypatch.undo()

    # _exact_ulp_allocate_capped: zero weights, clipping loop, free_weights fallback to lit and 1, not-free break.
    exact_zero_w = qf._exact_ulp_allocate_capped(
        3.0, np.zeros(4), np.ones(4, dtype=bool), np.array([1.0, 1.0, 1.0, 1.0])
    )
    assert fsum(exact_zero_w) == 3.0
    exact_clip_lit = qf._exact_ulp_allocate_capped(
        3.0,
        np.array([10.0, 0.0, 0.0, 0.0]),
        np.array([True, True, False, False]),
        np.array([1.0, 3.0, 3.0, 3.0]),
    )
    assert exact_clip_lit[0] == 1.0 and exact_clip_lit[1] == 2.0 and exact_clip_lit[2] == 0.0
    exact_clip_dark = qf._exact_ulp_allocate_capped(
        3.0,
        np.array([10.0, 0.0, 0.0, 0.0]),
        np.array([True, False, False, False]),
        np.array([1.0, 2.0, 2.0, 2.0]),
    )
    assert exact_clip_dark[0] == 1.0 and fsum(exact_clip_dark) == 3.0
    exact_all_capped = qf._exact_ulp_allocate_capped(
        4.0,
        np.array([10.0, 10.0, 10.0, 10.0]),
        np.ones(4, dtype=bool),
        np.array([0.5, 0.5, 0.5, 0.5]),
    )
    assert exact_all_capped.tolist() == [0.5, 0.5, 0.5, 0.5]
    exact_clip_weighted = qf._exact_ulp_allocate_capped(
        3.0,
        np.array([10.0, 1.0, 1.0, 0.0]),
        np.array([True, True, True, False]),
        np.array([1.0, 2.0, 2.0, 0.0]),
    )
    assert exact_clip_weighted.tolist() == [1.0, 1.0, 1.0, 0.0]
    # Trigger _allocate_capped_quarters fallback to _exact_ulp_allocate_capped (line 175).
    monkeypatch.setattr(qf, "_repair_capped_residual", lambda q, *_a: q)
    # 3.7 with weights [1, 2, 3, 4] leaves a 1-ULP fsum residual in IEEE 754.
    ulp_res = qf._allocate_capped_quarters(
        3.7,
        np.array([1.0, 2.0, 3.0, 4.0]),
        np.array([2.0, 2.0, 2.0, 2.0]),
        np.ones(4, dtype=bool),
    )
    assert fsum(ulp_res) == 3.7
