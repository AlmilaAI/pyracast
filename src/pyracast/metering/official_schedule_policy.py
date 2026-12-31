from datetime import date, timedelta

from pyracast.plants.past_start import back_to_past_days

DAY = timedelta(days=1)
DAILY_RETRY = timedelta(days=1, hours=9)
PUBLICATION_DEADLINE = DAILY_RETRY + 2 * DAY
RETURN_PAUSES = (timedelta(hours=1), timedelta(hours=6), DAY)
HISTORY_DAYS = 366


def first_plan_day(today: date) -> date:
    """Plans are collected for a year with today, and for every past day that is calculated."""
    return back_to_past_days(today - (HISTORY_DAYS - 1) * DAY)
