from datetime import UTC, date, datetime, timedelta

import pytest


@pytest.mark.parametrize(
    ("hour", "minute", "runs", "leads"),
    [
        (0, 10, (-24, -24, -24, -30), (2, 2, 2, 3)),
        (5, 50, (0, 0, -6, -6), (1, 1, 2, 2)),
        (6, 50, (0, 0, 0, -6), (1, 1, 1, 2)),
        (19, 40, (0, 0, 0, -6), (1, 1, 1, 2)),
    ],
)
def test_gate_runs_follow_the_plant_update_time(
    hour: int, minute: int, runs: tuple[int, ...], leads: tuple[int, ...]
) -> None:
    from pyracast.forecast_method.contract import Member
    from pyracast.method_forecasts.gate import gate_run, run_relation

    midnight = datetime(2026, 11, 28, tzinfo=UTC)
    slot = midnight.replace(hour=hour, minute=minute)
    members = (Member.ICON_GLOBAL, Member.GFS, Member.AIFS025, Member.IFS025)
    for member, offset, lead in zip(members, runs, leads, strict=True):
        run = gate_run(member, slot)
        assert run == midnight + timedelta(hours=offset)
        assert run_relation(run, date(2026, 11, 29)) == (run.hour, lead)
        assert run_relation(run, date(2026, 11, 30)) == (run.hour, lead + 1)


@pytest.mark.parametrize(
    ("model", "cycle", "lag_minutes"),
    [
        ("icon_global", 0, 300),
        ("gfs_global", 0, 330),
        ("ecmwf_aifs025_single", 0, 390),
        ("ecmwf_aifs025_single", 18, 390),
        ("ecmwf_ifs025", 18, 480),
    ],
)
def test_gate_includes_a_cycle_at_its_publication_boundary(
    model: str, cycle: int, lag_minutes: int
) -> None:
    from pyracast.forecast_method.contract import Member
    from pyracast.method_forecasts.gate import gate_run

    run = datetime(2026, 11, 28, cycle, tzinfo=UTC)
    boundary = run + timedelta(minutes=lag_minutes)
    assert gate_run(Member(model), boundary) == run
    assert gate_run(Member(model), boundary - timedelta(seconds=1)) < run


def test_fallback_cycles_stop_at_the_target_days_two_day_floor() -> None:
    from pyracast.forecast_method.contract import Member
    from pyracast.method_forecasts.gate import target_candidates

    slot = datetime(2026, 11, 28, 6, 50, tzinfo=UTC)
    candidates = target_candidates(Member.AIFS025, slot, date(2026, 11, 29))
    assert candidates.gate == datetime(2026, 11, 28, tzinfo=UTC)
    assert candidates.fallbacks == (
        datetime(2026, 11, 27, 18, tzinfo=UTC),
        datetime(2026, 11, 27, tzinfo=UTC),
    )
    assert target_candidates(Member.AIFS025, slot, date(2026, 11, 30)).ordered == (
        datetime(2026, 11, 28, tzinfo=UTC),
    )


@pytest.mark.parametrize(
    ("hour", "minute", "target_day", "models", "run_day"),
    [
        (6, 50, 30, ("ecmwf_ifs025",), 27),
        (5, 50, 30, ("ecmwf_ifs025", "ecmwf_aifs025_single"), 27),
        (0, 10, 29, ("ecmwf_ifs025",), 26),
    ],
)
def test_the_gate_run_is_kept_even_when_it_precedes_the_fallback_floor(
    hour: int, minute: int, target_day: int, models: tuple[str, ...], run_day: int
) -> None:
    from pyracast.forecast_method.contract import Member
    from pyracast.method_forecasts.gate import target_candidates

    slot = datetime(2026, 11, 28, hour, minute, tzinfo=UTC)
    target = date(2026, 11, target_day)
    candidates = (datetime(2026, 11, run_day, 18, tzinfo=UTC),)
    assert tuple(target_candidates(Member(model), slot, target).ordered for model in models) == (
        candidates,
    ) * len(models)


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("icon_global", (((3, 0), (2, 0), (1, 0)), ((3, 0), (2, 0)), ((3, 0), (2, 18)))),
        ("gfs_global", (((3, 0), (2, 0), (1, 0)), ((3, 0), (2, 0)), ((3, 0),))),
        ("ecmwf_ifs025", (((2, 18), (1, 18), (1, 0)), ((2, 18), (2, 0)), ((2, 18),))),
        (
            "ecmwf_aifs025_single",
            (((2, 18), (2, 0), (1, 18), (1, 0)), ((2, 18), (2, 0)), ((2, 18),)),
        ),
    ],
)
def test_only_icon_can_use_a_previous_evening_cycle_and_only_for_the_day_after(
    model: str, expected: tuple[tuple[tuple[int, int], ...], ...]
) -> None:
    from pyracast.forecast_method.contract import Member
    from pyracast.method_forecasts.gate import target_candidates

    reference = datetime(2026, 12, 3, 5, 40, tzinfo=UTC)
    member = Member(model)
    assert tuple(
        target_candidates(member, reference, date(2026, 12, day)).ordered for day in (3, 4, 5)
    ) == tuple(
        tuple(datetime(2026, 12, day, hour, tzinfo=UTC) for day, hour in candidates)
        for candidates in expected
    )
    if member == Member.ICON_GLOBAL:
        assert target_candidates(member, reference, date(2026, 12, 6)).ordered == (
            datetime(2026, 12, 3, tzinfo=UTC),
        )
        assert target_candidates(member, reference.replace(hour=4), date(2026, 12, 4)).ordered == (
            datetime(2026, 12, 2, tzinfo=UTC),
        )


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("icon_global", (((3, 0), (2, 18), (2, 0), (1, 0)), ((3, 0), (2, 18), (2, 0)))),
        ("gfs_global", (((3, 0), (2, 18), (2, 0), (1, 0)), ((3, 0), (2, 18), (2, 0)))),
        ("ecmwf_ifs025", (((2, 18), (1, 18), (1, 0)), ((2, 18), (2, 0)))),
        ("ecmwf_aifs025_single", (((2, 18), (2, 0), (1, 18), (1, 0)), ((2, 18), (2, 0)))),
    ],
)
def test_run_of_the_evening_before_comes_ahead_of_older_ones_from_its_day_on(
    model: str, expected: tuple[tuple[tuple[int, int], ...], ...]
) -> None:
    from pyracast.forecast_method.contract import Member
    from pyracast.method_forecasts.gate import (
        DAY,
        EVENING_STANDS_IN_FROM,
        previous_run,
        target_candidates,
    )

    first = EVENING_STANDS_IN_FROM
    member = Member(model)
    after = (((3, 0), (2, 18)) if model in ("icon_global", "gfs_global") else ((2, 18),),)

    def at(day: int, hour: int) -> datetime:
        return datetime(first.year, first.month, first.day, hour, tzinfo=UTC) + (day - 3) * DAY

    slot = at(3, 5).replace(minute=40)
    assert tuple(
        target_candidates(member, slot, first + days * DAY).ordered for days in range(3)
    ) == tuple(tuple(at(*run) for run in candidates) for candidates in (*expected, *after))
    # The day before is still replayed by the rule that it was issued under.
    assert at(1, 18) not in target_candidates(Member.GFS, slot - DAY, first).ordered
    assert previous_run(Member.GFS, slot - DAY) is None


def test_icon_evening_cycle_does_not_change_the_history_candidates() -> None:
    from pyracast.forecast_method.contract import Member
    from pyracast.method_forecasts.gate import history_candidates, previous_run

    reference = datetime(2026, 12, 3, 5, 40, tzinfo=UTC)
    assert [previous_run(member, reference) for member in Member] == [
        datetime(2026, 12, 2, 18, tzinfo=UTC) if member == Member.ICON_GLOBAL else None
        for member in Member
    ]
    assert history_candidates(
        Member.ICON_GLOBAL, reference, date(2026, 12, 1), date(2026, 12, 4)
    ) == (datetime(2026, 11, 30, tzinfo=UTC), datetime(2026, 11, 29, tzinfo=UTC))


def test_old_evening_reference_cannot_use_icon_evening_run_for_local_tomorrow() -> None:
    from pyracast.forecast_method.contract import Member
    from pyracast.method_forecasts.assemble import horizons
    from pyracast.method_forecasts.gate import target_candidates

    legacy_reference = datetime(2026, 12, 3, 22, tzinfo=UTC)
    local_tomorrow, _ = horizons(legacy_reference, "Europe/Istanbul")
    assert local_tomorrow == date(2026, 12, 5)
    assert target_candidates(Member.ICON_GLOBAL, legacy_reference, local_tomorrow).ordered == (
        datetime(2026, 12, 3, tzinfo=UTC),
    )
# Run once beside this change.
