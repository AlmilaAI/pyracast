from datetime import date, time, timedelta

import pytest

from pyracast.metering.market_calendar import newest_settled_month
from pyracast.outreach import pack_guardrails
from pyracast.outreach.pack_types import PackRefusal, PackRefusalCode
from pyracast.settlement_calendar import (
    SettlementCalendar,
    is_settlement_workday,
    public_holiday_start,
    settlement_calendar,
)


@pytest.mark.parametrize(
    ("production_end", "final_due", "review_on"),
    [
        (date(2026, 7, 31), date(2026, 8, 17), date(2026, 8, 18)),
        (date(2026, 10, 31), date(2026, 11, 16), date(2026, 11, 17)),
        (date(2027, 1, 31), date(2027, 2, 15), date(2027, 2, 16)),
        (date(2027, 4, 30), date(2027, 5, 20), date(2027, 5, 21)),
        (date(2026, 6, 30), date(2026, 7, 16), date(2026, 7, 17)),
        (date(2026, 12, 31), date(2027, 1, 15), date(2027, 1, 16)),
    ],
)
def test_price_rereads_and_packs_wait_until_the_day_after_final_notification(
    production_end: date, final_due: date, review_on: date
) -> None:
    first = production_end.replace(day=1)
    older = (first - timedelta(days=1)).replace(day=1)
    for day in range(15, review_on.day + 1):
        today = review_on.replace(day=day)
        expected = first if today == review_on else older
        assert newest_settled_month(today) == expected
        period = pack_guardrails.default_settled_month(today)
        assert not isinstance(period, PackRefusal)
        assert period[0] == expected

    calendar = settlement_calendar(production_end)
    assert calendar == SettlementCalendar(first, final_due.replace(day=11), final_due, review_on)
    assert pack_guardrails.settlement_calendar(production_end) == calendar
    assert pack_guardrails.is_settlement_workday(final_due) is True


@pytest.mark.parametrize(
    ("ramazan_eve", "kurban_eve"),
    [
        (date(2025, 3, 29), date(2025, 6, 5)),
        (date(2026, 3, 19), date(2026, 5, 26)),
        (date(2027, 3, 8), date(2027, 5, 15)),
        (date(2028, 2, 25), date(2028, 5, 4)),
    ],
)
def test_official_holidays_distinguish_half_days_from_full_days(
    ramazan_eve: date, kurban_eve: date
) -> None:
    year = ramazan_eve.year
    for eve, length in ((ramazan_eve, 3), (kurban_eve, 4), (date(year, 10, 28), 1)):
        assert public_holiday_start(eve) == time(13)
        assert is_settlement_workday(eve) == (eve.weekday() < 5)
        for offset in range(1, length + 1):
            holiday = eve + timedelta(days=offset)
            assert public_holiday_start(holiday) == time()
            assert not is_settlement_workday(holiday)
        assert public_holiday_start(eve + timedelta(days=length + 1)) is None
    for month, day in ((1, 1), (4, 23), (5, 1), (5, 19), (7, 15), (8, 30)):
        assert not is_settlement_workday(date(year, month, day))


@pytest.mark.parametrize(("year", "review_day"), [(2025, 18), (2028, 16)])
def test_extended_market_years_preserve_pack_refusals(year: int, review_day: int) -> None:
    assert newest_settled_month(date(year, 2, review_day - 1)) == date(year - 1, 12, 1)
    assert newest_settled_month(date(year, 2, review_day)) == date(year, 1, 1)
    assert pack_guardrails.is_settlement_workday(date(year, 2, 15)) is None
    refusal = pack_guardrails.settlement_calendar(date(year, 1, 31))
    assert isinstance(refusal, PackRefusal)
    assert refusal.code == PackRefusalCode.HOLIDAY_CALENDAR_UNKNOWN


@pytest.mark.parametrize("year", [2024, 2029])
def test_unverified_notification_year_cannot_select_a_month(year: int) -> None:
    with pytest.raises(ValueError, match=str(year)):
        newest_settled_month(date(year, 1, 1))
