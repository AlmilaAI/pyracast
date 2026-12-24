from collections.abc import Callable
from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

import httpx

from pyracast.notifications.jobs import pending_notification_ids, process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.scheduler import enqueue_due
from pyracast.orchestration.delivery_health import Window, check, listed
from tests.support.morning import (
    ICON,
    MINUTE,
    REFERENCE,
    TODAY,
    Morning,
    is_gate,
    morning_version,
    weather,
)
from tests.support.weather_loads import verified_absence

ISTANBUL = ZoneInfo("Europe/Istanbul")
NEVER = "23:59"
QUIET_CHECKS = (
    "overdue_notifications",
    "regular_mail_not_planned",
    "overdue_method_jobs",
    "overdue_forecast_updates",
)


def at(clock: str, day: date = TODAY) -> datetime:
    return datetime.combine(day, time.fromisoformat(clock), ISTANBUL).astimezone(UTC)


def clocks(first: str, last: str, day: date = TODAY, *, around: str = "09:00") -> list[datetime]:
    """Every minute around the email, every fifth one before and after."""
    start, end, email = at(first, day), at(last, day), at(around, day)
    minutes = [start + n * MINUTE for n in range((end - start) // MINUTE + 1)]
    return [
        moment
        for moment in minutes
        if moment == start
        or moment.minute % 5 == 0
        or email - 10 * MINUTE <= moment <= email + 12 * MINUTE
    ]


def held_before(morning: Morning) -> None:
    enqueue_due(REFERENCE - MINUTE)
    morning.hold_previous()
    morning_version(morning)


def icon_arrives(morning: Morning, clock: str) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        late = is_gate(request, ICON) and morning.now < at(clock)
        return verified_absence(request) if late else weather(request)

    morning.transport(answer)


def mails(moment: datetime) -> list[str]:
    ids = dict.fromkeys((*enqueue_due(moment), *pending_notification_ids(moment)))
    return [
        f"{moment.astimezone(ISTANBUL):%H:%M}" for pk in ids if process_notification(pk, moment)
    ]


def dispatch(
    morning: Morning,
    first: str,
    last: str,
    *,
    each: Callable[[datetime], None] = lambda _: None,
    day: date = TODAY,
    around: str = "09:00",
) -> list[str]:
    """The dispatcher and the workers at each clock; the clock of each email that left."""
    left = []
    for moment in clocks(first, last, day, around=around):
        each(moment)
        morning.cycle(moment)
        left += mails(morning.now)
    return left


def quiet(moment: datetime) -> None:
    window = Window(moment, 5 * MINUTE)
    for key in QUIET_CHECKS:
        assert not listed(check(key), window).exists(), (key, moment)


def todays_email() -> NotificationDelivery:
    return NotificationDelivery.objects.get(gate="", scheduled_for__date=TODAY)
