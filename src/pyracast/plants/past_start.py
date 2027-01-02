"""From which day on past days are calculated: one dated setting of the console for all plants."""

from datetime import date, timedelta

from django.conf import settings
from django.contrib.auth.models import User
from django.db import connection, transaction
from django.utils import timezone

from pyracast.accounts.authorization import require_platform_admin
from pyracast.plants.models import PastDaysStart

DAY = timedelta(days=1)
# Until a platform administrator records another one.
INITIAL_FIRST_DAY = date(2026, 1, 1)
# The first day that named runs of all weather models can forecast. Earlier ones rest on ECMWF's
# runs of our own copy and two days' lead of the others.
FIRST_DAY_WITH_WEATHER = date(2026, 4, 4)
# The days with production that a calculated day needs before it.
PRODUCTION_DAYS_NEEDED = 60
SHOWN_DAYS = 366


def oldest_first_day() -> date:
    return min(INITIAL_FIRST_DAY, FIRST_DAY_WITH_WEATHER)


def first_day_with_weather() -> date:
    """The first that can be calculated, whatever the setting says. The earliest days open with
    WeatherNext's whole archive, so that each is calculated once."""
    whole = settings.PYRACAST_WEATHERNEXT_PAST == "all"
    return oldest_first_day() if whole else FIRST_DAY_WITH_WEATHER


def latest_start() -> PastDaysStart | None:
    return PastDaysStart.objects.order_by("-pk").first()


def recorded_first_day() -> date:
    latest = latest_start()
    return INITIAL_FIRST_DAY if latest is None else latest.first_day


def first_past_day(setting: date | None = None) -> date:
    """The first past day that is calculated: that of the setting, once there is weather for it."""
    return max(recorded_first_day() if setting is None else setting, first_day_with_weather())


def first_shown_day(today: date) -> date:
    """The first day whose forecasts are read: a year back, and every day that any setting allows,
    so that a later first past day hides nothing."""
    return min(today - SHOWN_DAYS * DAY, oldest_first_day())


def learning_start(setting: date | None = None) -> date:
    """From when production and weather are read, so that the first past day has enough before it:
    whole months, as the market settles production."""
    # An earlier start renews every past day, as WeatherNext's whole archive does: one switch
    # opens both, so that each day is renewed once.
    return (first_past_day(setting) - PRODUCTION_DAYS_NEEDED * DAY).replace(day=1)


def earliest_learning_start() -> date:
    """That of any setting."""
    return learning_start(oldest_first_day())


def back_to_past_days(day: date) -> date:
    """`day`, or the first past day where that is earlier: the setting is read only then."""
    return min(day, first_past_day()) if day > first_day_with_weather() else day


def back_to_learning(day: date) -> date:
    return min(day, learning_start()) if day > earliest_learning_start() else day


@transaction.atomic
def record_first_day(actor: User, first_day: date, *, expected: int) -> bool:
    """False when another start than the `expected` one is the latest by now, 0 for none."""
    require_platform_admin(actor)
    with connection.cursor() as cursor:
        # Also the first two rows must not pass each other.
        cursor.execute("LOCK TABLE plants_pastdaysstart IN SHARE ROW EXCLUSIVE MODE")
    latest = latest_start()
    if (0 if latest is None else latest.pk) != expected:
        return False
    PastDaysStart.objects.create(first_day=first_day, recorded_by=actor, recorded_at=timezone.now())
    return True
