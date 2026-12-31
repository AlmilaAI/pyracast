from datetime import date
from pathlib import Path

import pytest

from pyracast.method_forecasts.price_stop_rule import Pay
from pyracast.method_forecasts.price_support import match_support, public_units


@pytest.mark.parametrize(
    ("output", "cut"),
    [
        (3042, "2026-02-01"),
        (3121, "2026-10-01"),
        (3122, "2026-10-01"),
        (3135, "2026-10-01"),
        (3090, "2026-11-01"),
        (3091, "2026-11-09"),
    ],
)
def test_switches(output: int, cut: str) -> None:
    day = date.fromisoformat(cut)
    unit = next(u for u in public_units() if u.output_id == output)
    spells = match_support(output, unit.eic)
    assert spells
    assert next(s for s in spells if s.until == day).pay in (Pay.MARKET, Pay.UNKNOWN)
    assert next(s for s in spells if s.start == day).pay == Pay.PROTECTED
    assert match_support(output, "40W000000010590R") is None


def test_checked_public_directory() -> None:
    units = public_units()
    assert len(units) == 221
    assert match_support(2579, "40W000000015303V") is None
    assert match_support(3208, "40W000005014943Y")
    for unit in units:
        day = date(2024, 1, 1)
        for spell in unit.spells:
            assert day == spell.start < spell.until
            day = spell.until
            if unit.output_id == 3208:
                assert spell.pay == Pay.PROTECTED
        assert day == date(2028, 1, 1)
        if unit.output_id == 2043:
            # The last listing predates the supposed expiry by four years.
            assert unit.spells[-1].pay == Pay.BLOCKED
        if unit.output_id in (2108, 2131):
            before, after = unit.spells[-2:]
            assert before.pay == Pay.PROTECTED
            assert after.start == date(2027, 1, 1)
            assert after.pay == Pay.MARKET


def test_expiry_is_inclusive_and_rollover_does_not_reset_unchanged_pay() -> None:
    from dataclasses import replace

    from pyracast.method_forecasts.price_stop_inputs import payments
    from pyracast.plants.regime import RegimeRow

    first = date(2025, 1, 1)
    base = RegimeRow(1, first, "licensed", "self", scheme="market")
    terms = payments(
        [base, replace(base, entry=2, first_day=date(2026, 1, 1), connection_power_mw=50)],
        (),
        first,
    )
    assert terms[-1].start == first
    fixed = replace(base, scheme="yeka", scheme_ends_on=date(2026, 12, 31))
    later = replace(base, entry=2, first_day=date(2027, 2, 1))
    assert payments([fixed, later], (), first)[-1].start == date(2027, 1, 1)
    # Before 2027 the history began anew with each scheme, and the past stops rest on that.
    early = replace(fixed, scheme_ends_on=date(2026, 6, 30))
    later = replace(later, first_day=date(2026, 8, 1))
    assert payments([early, later], (), first)[-1].start == date(2026, 8, 1)
    periods = payments([fixed], (), first)
    assert [(p.start, p.pay) for p in periods] == [
        (first, Pay.PROTECTED),
        (date(2027, 1, 1), Pay.MARKET),
    ]
    assert payments([replace(fixed, scheme_ends_on=None)], (), first)[-1].pay == Pay.PROTECTED
    assert payments([replace(base, licence_kind="unlicensed")], (), first)[-1].pay == Pay.PROTECTED
    assert payments([replace(base, scheme=None)], (), first)[-1].pay == Pay.UNKNOWN
    assert payments([], (), first)[-1].pay == Pay.MISSING
    assert payments([base], None, first)[-1].pay == Pay.BLOCKED
    floor = match_support(3208, "40W000005014943Y")
    assert payments([base], floor, first)[0].pay == Pay.PROTECTED
    assert payments([base], floor, first)[-1].pay == Pay.BLOCKED


def test_public_refresh_refuses_damaged_facts(tmp_path: Path) -> None:
    path = tmp_path / "register.csv"
    header = "output_id,eic,2024,2025,2026,2027\n"
    row = "7,40W000005014943Y,unknown,unknown,unknown,unknown\n"
    path.write_text(header + row + row)
    with pytest.raises(ValueError, match="public meter"):
        public_units(path)
    path.write_text(header + row.replace("unknown", "EIC:2027.1.1"))
    with pytest.raises(ValueError, match="final list"):
        public_units(path)


def test_estimated_window_does_not_confirm_workspace_market() -> None:
    from pyracast.method_forecasts.price_stop_inputs import payments
    from pyracast.plants.regime import RegimeRow

    first = date(2026, 1, 1)
    spells = match_support(3121, "40W000005005081Q")
    row = RegimeRow(1, first, "licensed", "self", scheme="market")
    assert payments([row], spells, first)[0].pay == Pay.UNKNOWN
    assert payments([], spells, first)[0].pay == Pay.MISSING
