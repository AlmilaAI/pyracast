from datetime import UTC, date, datetime, time, timedelta
from importlib import import_module
from zoneinfo import ZoneInfo

from pyracast.forecast_method.availability import PUBLICATION_LAG
from pyracast.forecast_method.contract import Member
from pyracast.method_forecasts.gate import gate_run, history_candidates
from pyracast.update_clock import catch_up_checks, morning_reference, window_checks


def test_morning_checks_use_the_utc_date_in_every_zone() -> None:
    utc = datetime(2026, 12, 3, 5, 40, tzinfo=UTC)
    local = utc.astimezone(ZoneInfo("Pacific/Honolulu"))
    assert local.date() != utc.date()
    assert window_checks(local) == window_checks(utc)
    assert catch_up_checks(local) == catch_up_checks(utc)


def test_morning_clock_keeps_the_gate_and_history_set() -> None:
    clock = import_module("pyracast.update_clock")
    assert time(5, 40, tzinfo=UTC) == clock.MORNING_UTC
    assert tuple(time(5, m, tzinfo=UTC) for m in (40, 45, 50)) == clock.WINDOW_CHECKS_UTC
    assert (
        tuple(time(h, m, tzinfo=UTC) for h in (6, 7, 8) for m in (25, 55))
        == clock.CATCH_UP_CHECKS_UTC
    )
    assert {"Europe/Istanbul"} == clock.QUALIFIED_ZONES
    assert clock.qualified_zone("Europe/Istanbul")
    for zone in ("Europe/Berlin", "Asia/Dubai", "Asia/Kolkata", "UTC"):
        assert not clock.qualified_zone(zone)

    day = timedelta(days=1)
    for offset in range(365):
        target = date(2026, 12, 1) + offset * day
        slot = datetime.combine(target, time(5, 40), UTC)
        previous_slot = slot.replace(minute=50)
        midnight = slot.replace(hour=0, minute=0)
        previous_evening = midnight - timedelta(hours=6)
        expected = {
            Member.ICON_GLOBAL: midnight,
            Member.GFS: midnight,
            Member.IFS025: previous_evening,
            Member.AIFS025: previous_evening,
        }
        assert clock.is_morning(slot)
        assert not clock.is_morning(previous_slot)
        assert clock.morning_of(slot - timedelta(seconds=1)) == slot - day
        assert clock.morning_of(previous_slot) == slot
        assert clock.window_checks(slot)[0] >= slot
        assert clock.window_checks(slot)[-1] < clock.catch_up_checks(slot)[0]
        assert clock.morning_clock(target, "Europe/Istanbul") == "08:40"
        for member, run in expected.items():
            assert gate_run(member, slot) == gate_run(member, previous_slot) == run
            assert history_candidates(member, slot, target - day, target + day) == (
                history_candidates(member, previous_slot, target - day, target + day)
            )
        assert slot - midnight - PUBLICATION_LAG[Member.ICON_GLOBAL] == timedelta(minutes=40)
        assert slot - midnight - PUBLICATION_LAG[Member.GFS] == timedelta(minutes=10)
        assert midnight + PUBLICATION_LAG[Member.AIFS025] - slot == timedelta(minutes=50)


def test_the_corrections_of_a_later_round_learn_what_the_mornings_read() -> None:
    morning = datetime(2026, 12, 4, 5, 40, tzinfo=UTC)
    later = morning.replace(hour=7, minute=45)
    today = morning.date()
    day = timedelta(days=1)

    assert gate_run(Member.AIFS025, later) > gate_run(Member.AIFS025, morning)
    for member in Member:
        assert history_candidates(member, later, today - day, today + day) == (
            history_candidates(member, morning, today - day, today + day)
        )
    assert morning_reference(later) == morning_reference(morning) == morning
    # Until then a morning had references at several times.
    assert morning_reference(later - day) == later - day


def test_every_minute_belongs_to_the_last_morning_across_month_and_year() -> None:
    from pyracast.method_forecasts.refresh import refresh_paused
    from pyracast.update_clock import (
        NIGHT_GATHER_MAX,
        NIGHT_GATHER_QUIET,
        gathering,
        is_refresh_slot,
    )

    for today in (date(2027, 1, 1), date(2028, 3, 1)):
        midnight = datetime.combine(today, time.min, ZoneInfo("Europe/Istanbul"))
        morning = datetime.combine(today, time(5, 40), UTC)
        for minute in range(-1, 1441):
            at = midnight + timedelta(minutes=minute)
            expected = morning if minute >= 520 else morning - timedelta(days=1)
            assert morning_reference(at) == expected
            assert is_refresh_slot(at) == (minute != 520)
            assert refresh_paused(at) == (505 <= minute <= 520 or 725 <= minute < 745)
            # 02:00 to 03:30, when the runs of the evening arrive.
            assert (gathering(at) == (NIGHT_GATHER_QUIET, NIGHT_GATHER_MAX)) == (
                120 <= minute < 210
            )
