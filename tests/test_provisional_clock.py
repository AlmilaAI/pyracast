from datetime import UTC, date, datetime, timedelta

import pytest

from pyracast.method_forecasts.provisional_clock import assess, decision, month_shift

DAY = timedelta(days=1)
START = date(2026, 3, 1)
APRIL = date(2026, 4, 1)
PROFILE = (0.0,) * 8 + (2.87, 6.36, 7.16, 9.0, 10.0, 10.0, 9.0, 7.16, 6.36, 2.87) + (0.0,) * 6


def early(k: int) -> tuple[float, ...]:
    return PROFILE[k:] + PROFILE[:k]


@pytest.mark.parametrize("offset", [-3, -2, -1, 0, 1, 2, 3])
def test_sign_and_scale(offset: int) -> None:
    pair = assess(early(offset), tuple(2 * x for x in PROFILE), (7, 19))
    assert pair.vote == offset
    assert pair.lead == pytest.approx(offset)


def test_weak_month_and_bad_settlement_veto() -> None:
    good = assess(early(1), PROFILE, (7, 19))
    blank = assess(early(1), (), (7, 19))
    unclear = assess(early(1), (0.0,) * 9 + (2.0,) * 4 + (0.0,) * 11, (7, 19))
    assert unclear.vote is None
    assert month_shift([good] * 8 + [unclear] * 2) == 1
    assert month_shift([good] * 8 + [unclear] * 3) is None
    assert month_shift([good] * 6) is None
    dark = assess((), (1.0,) + (0.0,) * 23, (7, 19))
    assert month_shift([good] * 30 + [dark]) is None
    assert month_shift([assess(early(1), PROFILE, (6, 18))] * 30) is None
    days = {START - n * DAY: good for n in range(1, 15)}
    days[START] = assess((), PROFILE[:1], (7, 19))
    days[APRIL] = blank
    assert not decision(days, APRIL, frozenset({1})).suspect


def test_an_unidentified_meter_excludes_no_hours_at_any_cutoff() -> None:
    from pyracast.method_forecasts.clock_evidence import clock_groups, clock_mask
    from pyracast.plants.measurements import PairedReadings

    paired = PairedReadings(frozenset())
    cutoff = datetime(2026, 4, 2, tzinfo=UTC)
    assert clock_mask(paired, (), 38, 32, APRIL, cutoff, {}) is None
    assert list(clock_groups(paired, (), 38, 32, {APRIL, START})) == [([START, APRIL], frozenset())]


def test_recovery_is_dated_only_with_visible_evidence() -> None:
    days = {START + n * DAY: assess(early(1), PROFILE, (7, 19)) for n in range(31)}
    for n in range(10):
        days[APRIL + n * DAY] = assess(early(0 if 2 <= n <= 4 else 1), (), (7, 19))
    enabled = frozenset({1})
    before = decision(days, APRIL + 2 * DAY, enabled)
    assert set(before.suspect) == {APRIL, APRIL + DAY, APRIL + 2 * DAY}
    assert before.since == APRIL
    after = decision(days, APRIL + 9 * DAY, enabled)
    assert set(after.suspect) == {APRIL, APRIL + DAY}
    assert after.since is None
    assert not decision(days, APRIL, frozenset()).suspect


def test_short_reversal_missing_days_and_wrong_sign() -> None:
    days = {START + n * DAY: assess(PROFILE, PROFILE, (7, 19)) for n in range(24)}
    days.update({START + n * DAY: assess(early(1), PROFILE, (7, 19)) for n in range(24, 31)})
    assert month_shift(list(days.values())) is None
    for vector in (PROFILE[:23], (*PROFILE, 0.0), (-1.0, *PROFILE[1:])):
        assert assess(vector, PROFILE, (7, 19)).lead is None
    assert month_shift([assess(early(-1), PROFILE, (7, 19))] * 7) == -1


def test_recovery_never_shortens_the_month_used_to_find_a_shift() -> None:
    days = {START + n * DAY: assess(early(int(n >= 24)), PROFILE, (7, 19)) for n in range(31)}
    days[APRIL] = assess(early(1), (), (7, 19))
    assert not decision(days, APRIL, frozenset({1})).suspect


def test_a_repaired_clock_needs_seven_new_pairs_to_reopen() -> None:
    days = {START + n * DAY: assess(early(1), PROFILE, (7, 19)) for n in range(31)}
    for n in range(7):
        days[APRIL + n * DAY] = assess(early(1), PROFILE, (7, 19))
    for n in range(7, 10):
        days[APRIL + n * DAY] = assess(PROFILE, (), (7, 19))
    may = date(2026, 5, 1)
    days[may] = assess(early(1), (), (7, 19))
    for n in range(10, 16):
        days[APRIL + n * DAY] = assess(early(1), PROFILE, (7, 19))
    assert not decision(days, may, frozenset({1})).suspect
    days[APRIL + 16 * DAY] = assess(early(1), PROFILE, (7, 19))
    assert decision(days, may, frozenset({1})).since == may


def test_a_pinned_interval_must_be_aware_and_cover_one_to_24_whole_hours() -> None:
    from pyracast.method_forecasts.clock_evidence import ClockMask

    for end in ("2026-10-26T01:00:00Z", "2026-10-25T00:15:00Z", "2026-10-25T01:00:00"):
        with pytest.raises(ValueError, match="Invalid provisional interval"):
            ClockMask.recorded({"suspect": [["2026-10-25T00:00:00Z", end, 4]]})


def test_no_wrapping_midnight_even_with_an_accurate_energy_midpoint() -> None:
    a = (0.0, *early(1)[1:-1], 0.01)
    b = (0.01, *a[:-1])
    assert assess(a, b, (7, 19)).vote is None


def test_contradictory_pair_suspends_and_missing_day_casts_no_vote() -> None:
    days = {START + n * DAY: assess(early(1), PROFILE, (7, 19)) for n in range(31)}
    days[APRIL] = assess(early(1)[:14], (), (7, 19))
    days[APRIL + DAY] = assess(PROFILE, PROFILE, (7, 19))
    days[APRIL + 2 * DAY] = assess(early(1), (), (7, 19))
    days[APRIL + 3 * DAY] = assess(early(1), PROFILE, (7, 19))
    days[APRIL + 4 * DAY] = assess(early(1), (), (7, 19))
    result = decision(days, APRIL + 4 * DAY, frozenset({1}))
    assert set(result.suspect) == {APRIL, APRIL + 4 * DAY}
    assert result.since == APRIL + 4 * DAY


def test_a_short_cloudy_spell_and_asymmetric_day_do_not_prove_a_clock() -> None:
    cloud = (0.0,) * 12 + (2.0, 4.0, 7.0, 5.0, 1.0) + (0.0,) * 7
    assert month_shift([assess(cloud, cloud, (7, 19))] * 10) is None
    assert month_shift([assess(early(1), PROFILE, (7, 19))] * 3) is None
    assert month_shift([assess(early(1), (), (7, 19))] * 30) is None


def test_a_meter_renewal_must_compare_age_even_when_the_learnt_hours_match() -> None:
    from datetime import UTC, datetime

    from pyracast.method_forecasts.refresh import Shown, newer_for_day

    shown = Shown(
        datetime(2026, 3, 31, tzinfo=UTC),
        {
            "meter_sha256": "same",
            "age_hours_sha256": "old",
            "meter_state": {"day": 1},
        },
    )

    def changed(age: str) -> bool:
        return newer_for_day(
            APRIL,
            APRIL,
            shown,
            {},
            {"day": 2},
            calculated={"meter_sha256": "same", "age_hours_sha256": age},
        ).meter_changed

    assert changed("new")
    assert not changed("old")


def test_recovery_releases_intervening_partial_days_only_after_confirmation() -> None:
    days = {START + n * DAY: assess(early(1), PROFILE, (7, 19)) for n in range(31)}
    days[APRIL] = assess(early(1), (), (7, 19))
    for n in (1, 3, 4):
        days[APRIL + n * DAY] = assess(PROFILE, (), (7, 19))
    days[APRIL + 2 * DAY] = assess(PROFILE[:12], (), (7, 19))
    assert APRIL + 2 * DAY in decision(days, APRIL + 3 * DAY, frozenset({1})).suspect
    assert decision(days, APRIL + 4 * DAY, frozenset({1})).suspect == {APRIL: 1}


def test_shifted_pairs_near_solar_noon_cannot_confirm_repair() -> None:
    days = {START + n * DAY: assess(early(1), PROFILE, (7, 19)) for n in range(28)}
    for n in range(28, 31):
        days[START + n * DAY] = assess(PROFILE, early(-1), (7, 19))
    for n in range(2):
        days[APRIL + n * DAY] = assess(early(1), (), (7, 19))
    assert decision(days, APRIL + DAY, frozenset({1})).since == APRIL + DAY


def test_rechecking_old_clock_evidence_preserves_newer_weather_and_ignores_edition_ids() -> None:
    from datetime import UTC, datetime

    from pyracast.method_forecasts.refresh import CLOCK_KEY, Run, Shown, newer_for_day

    at = datetime(2026, 3, 31, tzinfo=UTC)
    span = [at.isoformat(), (at + timedelta(hours=1)).isoformat()]
    shown = Shown(
        at,
        {
            "target_runs": {"gfs_global": {"initialised_at": at.isoformat(), "id": 4}},
            "meter_state": {CLOCK_KEY: 1},
            "meter_sha256": "old",
            "provisional_clock": {"applied": [[*span, 7]]},
        },
    )
    weather = {"gfs_global": Run(at, 4)}
    meter = {CLOCK_KEY: 2}
    check = newer_for_day(APRIL, APRIL, shown, weather, meter)
    assert check.check_clock
    assert not check.meter_changed
    same = {"meter_sha256": "new", "provisional_clock": {"applied": [[*span, 8]]}}
    assert newer_for_day(APRIL, APRIL, shown, weather, meter, calculated=same).reason == "not_newer"
    recovered = {"meter_sha256": "new"}
    assert newer_for_day(APRIL, APRIL, shown, weather, meter, calculated=recovered).meter_changed
    older = {"gfs_global": Run(at - DAY, 3)}
    assert (
        newer_for_day(APRIL, APRIL, shown, older, meter, calculated=recovered).reason
        == "older_weather"
    )
    assert (
        newer_for_day(APRIL, APRIL, shown, {}, meter, calculated=recovered).reason == "knows_less"
    )
