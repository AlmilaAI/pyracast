from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest

from pyracast.method_forecasts.price_stop_rule import (
    HIGHEST_LIMIT,
    Auto,
    History,
    Limit,
    Off,
    Pay,
    Reading,
    decide,
    highest_limit,
)

MONDAY = date(2026, 12, 14)
DAY = timedelta(days=1)
BOUNDS = Decimal(0), Decimal(4500)


def read(offset: int, price: int, value: float = 0.2, hour: int = 12) -> Reading:
    return Reading(MONDAY + offset * DAY, hour, Decimal(price), value, 10, 11)


def test_first_positive_lag_ties_and_immediate_veto() -> None:
    history = History(
        [
            read(-2, 1, 1),
            read(-1, 0, 1),
            read(0, 0),
            read(1, 0),
            read(1, 150, hour=13),
            read(2, 150, 0.201),
            read(3, 0, 1),
        ]
    )

    def fit(offset: int) -> Decimal | None:
        return decide(
            history.through(MONDAY + offset * DAY, date.min), Pay.MARKET, Auto(), BOUNDS
        ).limit

    assert fit(0) is None
    assert fit(1) == 150
    assert fit(2) == 0
    assert fit(3) is None


def test_dates_and_independent_windows_include_whole_last_day() -> None:
    rows = [read(-2, 0, 1), *(read(0, 0, hour=h) for h in range(9, 15))]
    early = History(rows).through(MONDAY, date.min)
    assert decide(early, Pay.MARKET, Auto(), BOUNDS).limit is None
    rows.extend(
        [read(1, 0), read(1, 0, 1, 13), read(1, 0, 1, 14), read(1, 0, 1, 15), read(1, 0, 0, 16)]
    )
    # 200 most recent contain only the last stop and 199 more expensive runs.
    rows.extend(read(2 + i // 7, 300, 1, 9 + i % 7) for i in range(199))
    fit = History(rows).through(MONDAY + 40 * DAY, date.min)
    assert fit.winner == 0
    assert (fit.last_count, fit.last_stops) == (5, 2)
    assert fit.cheap_count == 11
    assert decide(fit, Pay.MARKET, Auto(), BOUNDS).limit is None


def test_unknown_gate_and_override() -> None:
    rows = [
        read(-2, 0, 1),
        *(read(i // 5, 50, 1 if i % 10 == 0 else 0, 10 + i % 5) for i in range(30)),
    ]
    history = History(rows)
    early = history.through(MONDAY + DAY, date.min)
    assert decide(early, Pay.UNKNOWN, Limit(Decimal(0)), BOUNDS).limit is None
    full = history.through(MONDAY + 6 * DAY, date.min)
    assert decide(full, Pay.UNKNOWN, Auto(), BOUNDS).limit == 50
    assert decide(full, Pay.UNKNOWN, Limit(Decimal(4500)), BOUNDS).limit == 4500
    assert decide(full, Pay.MARKET, Off(), BOUNDS).limit is None
    assert decide(full, Pay.PROTECTED, Limit(Decimal(0)), BOUNDS).limit is None
    reset = history.through(MONDAY + 7 * DAY, MONDAY + 7 * DAY)
    assert decide(reset, Pay.MARKET, Limit(Decimal(0)), BOUNDS).limit is None


@pytest.mark.parametrize("price", ["-0.01", "4500.01", "1.001", "Infinity", "NaN"])
def test_bad_limit_cannot_fall_through(price: str) -> None:
    fit = History([read(-2, 0, 1), read(0, 0), read(1, 0)]).through(MONDAY + DAY, date.min)
    assert decide(fit, Pay.MARKET, Limit(Decimal(price)), BOUNDS).limit is None


def test_new_runs_can_raise_or_lower_the_fit_and_never_vote_twice() -> None:
    prices = [
        read(-2, 0, 2),
        read(0, 0),
        read(1, 0),
        read(2, 100),
        read(3, 150),
        read(4, 100, 1),
        read(5, 100, 1),
        read(6, 300),
    ]
    history = History(prices)
    assert [history.through(MONDAY + i * DAY, date.min).winner for i in (3, 4, 5, 6)] == [
        150,
        150,
        0,
        300,
    ]
    with pytest.raises(ValueError, match="delivery order"):
        history.through(MONDAY, date.min)
    with pytest.raises(ValueError, match="one reading"):
        History([read(0, 0), read(0, 0)]).through(MONDAY, date.min)


def test_sun_price_output_and_dearer_run_boundaries() -> None:
    from dataclasses import replace

    from pyracast.method_forecasts.price_stop_rule import is_called

    rows = [
        read(-2, 301, 1),
        read(-1, 0),
        read(0, 0),
        read(1, 50),
        replace(read(2, 50), sun=10),
        replace(read(3, 50), ac_mw=0),
        read(4, 301),
        read(5, 300),
        read(6, 300, 1),
        read(7, 300, 1),
    ]
    evidence = History(rows).through(MONDAY + 7 * DAY, date.min)
    assert (evidence.cheap_count, evidence.count, evidence.stops) == (2, 5, 3)
    auto = decide(evidence, Pay.MARKET, Auto(), BOUNDS)
    assert auto.limit == 50
    assert is_called(Decimal(0), 10.1, Auto(), auto)
    assert not is_called(Decimal(0), 10, Auto(), auto)
    mode = Limit(Decimal(800))
    manual = decide(evidence, Pay.MARKET, mode, BOUNDS)
    assert is_called(Decimal(800), 1, mode, manual, daylight=True)
    assert not is_called(Decimal("800.01"), 1, mode, manual, daylight=True)


def test_last_day_veto_with_ninety_percent_and_tied_fit() -> None:
    rows = [read(-2, 1, 1), *(read(i, 0) for i in range(9)), read(9, 0, 1)]
    fit = History(rows).through(MONDAY + 9 * DAY, date.min)
    assert decide(fit, Pay.MARKET, Auto(), BOUNDS).reason == "ran on last cheap date"
    assert decide(fit, Pay.MARKET, Limit(Decimal(0)), BOUNDS).limit == 0
    fit = History([*rows, read(10, 0, 1)]).through(MONDAY + 10 * DAY, date.min)
    assert decide(fit, Pay.MARKET, Auto(), BOUNDS).reason == "below 90% stopped"
    # The two cheap stops still pass the independent gate after 200 dearer runs.
    fit = History([*rows[:3], *(read(2 + i // 8, 200, 1, 9 + i % 8) for i in range(200))]).through(
        MONDAY + 27 * DAY, date.min
    )
    assert decide(fit, Pay.MARKET, Auto(), BOUNDS).reason == "no improvement over running"


def test_reject_unknown_mode() -> None:
    mode: Any = "auto"
    fit = History([read(-2, 1, 1)]).through(MONDAY, date.min)
    with pytest.raises(ValueError, match="Unknown price mode"):
        decide(fit, Pay.MARKET, mode, BOUNDS)


def test_first_positive_and_waiting_period_belong_to_current_pay_spell() -> None:
    rows = [read(-4, 0, 1), read(-2, 0), read(-1, 0), *(read(i, 0) for i in range(4))]
    batch = History(rows)
    assert batch.through(MONDAY - DAY, date.min).cheap_stops == 2
    first = batch.through(MONDAY + DAY, MONDAY)
    assert first == History(rows).through(MONDAY + DAY, MONDAY)
    assert first.first_output == MONDAY
    assert first.cheap_count == 0
    assert batch.through(MONDAY + 3 * DAY, MONDAY).cheap_stops == 2


def test_cannot_restart_inside_consumed_history() -> None:
    history = History([read(0, 0, 1)])
    history.through(MONDAY, date.min)
    with pytest.raises(ValueError, match="delivery order"):
        history.through(MONDAY + DAY, MONDAY)


def started(rows: list[Reading], offset: int = 40, since: date = date.min) -> tuple[Any, str]:
    evidence = History(rows).through(MONDAY + offset * DAY, since)
    decision = decide(evidence, Pay.MARKET, Auto(), BOUNDS, starts=True)
    return decision.limit, decision.reason


STARTING = (100, "starting limit")
RAN = (None, "ran on last cheap date")


@pytest.mark.parametrize(
    ("rows", "decision"),
    [
        ([], STARTING),
        ([read(0, 101, 5)], STARTING),
        # The first day counts, before any habit does.
        ([read(0, 100, 5)], RAN),
        ([read(0, 0, 5), read(0, 0, 0, 13)], STARTING),
        ([read(0, 0, 5), read(0, 0, 5, 13), read(0, 0, 0, 14)], RAN),
        ([read(0, 0, 5), read(1, 0)], STARTING),
        ([read(0, 0), read(1, 0, 5)], RAN),
        # Two stop dates, yet it stood in only four of its last seven cheap hours.
        (
            [
                read(-2, 300, 5),
                *(read(0, 0, 5, h) for h in (10, 11, 12)),
                *(read(d, 0) for d in (1, 2, 3, 4)),
            ],
            STARTING,
        ),
        # Learned up to 150, where it ran on the last day: no word against a stop at 100.
        (
            [
                read(-2, 300, 5),
                read(0, 0),
                read(1, 0),
                read(2, 150),
                read(2, 150, 0, 13),
                read(3, 150, 5),
            ],
            STARTING,
        ),
        ([read(-2, 300, 5), read(0, 0), read(1, 20)], (20, "learned limit")),
    ],
)
def test_the_starting_limit_holds_until_own_hours_decide(
    rows: list[Reading], decision: tuple[Any, str]
) -> None:
    assert started(rows) == decision


def test_the_starting_limit_belongs_to_the_spell_and_to_the_systems_own_mode() -> None:
    ran = [read(0, 0, 5)]
    assert started(ran, since=MONDAY + DAY) == STARTING
    history = History(ran)
    assert history.through(MONDAY, date.min).start_count == 1
    empty = history.through(MONDAY + DAY, MONDAY + DAY)
    assert empty.start_count == 0
    assert decide(empty, Pay.UNKNOWN, Auto(), BOUNDS, starts=True).limit == 100
    assert decide(empty, Pay.MARKET, Auto(), BOUNDS).limit is None
    assert decide(empty, Pay.MARKET, Off(), BOUNDS, starts=True).reason == "off"
    assert decide(empty, Pay.MARKET, Limit(Decimal(0)), BOUNDS, starts=True).limit is None


@pytest.mark.parametrize(
    ("fee", "cap"), [(None, "300"), ("170.39", "300"), ("200", "300"), ("273.62", "410.43")]
)
def test_the_cap_for_learning_is_one_and_a_half_times_the_fee_and_at_least_300(
    fee: str | None, cap: str
) -> None:
    assert highest_limit(None if fee is None else Decimal(fee)) == Decimal(cap)


def test_only_hours_up_to_the_cap_of_their_day_teach() -> None:
    risen = Decimal(400)

    def on(day: date, price: str, value: float = 0.2, hour: int = 12) -> Reading:
        cap = risen if day.year == 2027 else HIGHEST_LIMIT
        return Reading(day, hour, Decimal(price), value, 10, 11, cap)

    rows = [
        on(date(2026, 12, 26), "400.01", 1),
        on(date(2026, 12, 28), "0"),
        on(date(2026, 12, 29), "0"),
        on(date(2026, 12, 30), "300"),
        # Under a cap of 300 dearer hours count for nothing, whether the plant stood or ran.
        on(date(2026, 12, 31), "300.01", hour=11),
        on(date(2026, 12, 31), "350", hour=12),
        on(date(2026, 12, 31), "350", 1, hour=13),
        on(date(2027, 1, 1), "350"),
        on(date(2027, 1, 2), "400"),
        on(date(2027, 1, 3), "400.01"),
    ]
    history = History(rows)

    def fit(day: date) -> tuple[int, Decimal | None]:
        evidence = history.through(day, date.min)
        return evidence.count, decide(evidence, Pay.MARKET, Auto(), BOUNDS, cap=risen).limit

    assert fit(date(2026, 12, 31)) == (3, Decimal(300))
    assert fit(date(2027, 1, 1)) == (4, Decimal(350))
    assert fit(date(2027, 1, 2)) == (5, Decimal(400))
    assert fit(date(2027, 1, 3)) == (5, Decimal(400))
    # A fee that was taken back leaves no limit above the cap of the day.
    last = history.through(date(2027, 1, 3), date.min)
    assert decide(last, Pay.MARKET, Auto(), BOUNDS).limit == HIGHEST_LIMIT
