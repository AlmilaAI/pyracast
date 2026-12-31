from dataclasses import dataclass
from datetime import date, time, timedelta

_DAY = timedelta(days=1)
FIXED_HOLIDAYS = frozenset({(1, 1), (4, 23), (5, 1), (5, 19), (7, 15), (8, 30), (10, 29)})
# Law 2429 arts. 1 and 2. Ramazan and Kurban eves from Diyanet's official holiday lists
# https://vakithesaplama.diyanet.gov.tr/icerik.php?icerik=157 (2025), 158, 159, 193 (2028).
_EVES = {
    2025: (date(2025, 3, 29), date(2025, 6, 5)),
    2026: (date(2026, 3, 19), date(2026, 5, 26)),
    2027: (date(2027, 3, 8), date(2027, 5, 15)),
    2028: (date(2028, 2, 25), date(2028, 5, 4)),
}


@dataclass(frozen=True, slots=True)
class SettlementCalendar:
    production_month: date
    preliminary_due: date
    final_due: date
    review_on: date


def holidays_entered(year: int) -> bool:
    return year in _EVES


def public_holiday_start(day: date) -> time | None:
    if not holidays_entered(day.year):
        raise ValueError(f"Unknown Turkish settlement holiday calendar for {day.year}.")
    ramazan, kurban = _EVES[day.year]
    if day in (ramazan, kurban) or (day.month, day.day) == (10, 28):
        return time(13)
    if (
        (day.month, day.day) in FIXED_HOLIDAYS
        or 1 <= (day - ramazan).days <= 3
        or 1 <= (day - kurban).days <= 4
    ):
        return time()
    return None


def is_settlement_workday(day: date) -> bool:
    # A weekday with a holiday starting at 13:00 still has a working morning.
    return public_holiday_start(day) != time() and day.weekday() < 5


def next_month_first(day: date) -> date:
    return (day.replace(day=28) + timedelta(days=4)).replace(day=1)


def settlement_calendar(last_production_day: date) -> SettlementCalendar:
    """DUY 132/A shifts only the final notification. Review starts the next calendar day."""
    month = next_month_first(last_production_day)
    final = month.replace(day=15)
    while not is_settlement_workday(final):
        final += _DAY
    return SettlementCalendar(
        production_month=last_production_day.replace(day=1),
        preliminary_due=month.replace(day=11),
        final_due=final,
        review_on=final + _DAY,
    )


def default_settled_month(today: date) -> tuple[date, date]:
    last = today.replace(day=1) - _DAY
    calendar = settlement_calendar(last)
    if today < calendar.review_on:
        last = calendar.production_month - _DAY
    return last.replace(day=1), last
