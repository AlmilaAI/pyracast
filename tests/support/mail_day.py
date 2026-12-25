from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from pyracast.notifications.jobs import pending_notification_ids, process_notification
from pyracast.notifications.scheduler import enqueue_due, regions_missing_regular_mail
from pyracast.update_clock import morning_of
from tests.support.method_email import TODAY, TOMORROW, finished_morning, issue
from tests.support.notifications import SLOT
from tests.support.updated_forecast_mail import MINUTE, Morning

ISTANBUL = ZoneInfo("Europe/Istanbul")
DAY = timedelta(days=1)
type Step = Callable[[], object]


def at(clock: str, day: date = TODAY) -> datetime:
    return datetime.combine(day, time.fromisoformat(clock), ISTANBUL)


def choose(
    m: Morning, clock: str, send_time: str | None = None, updates: str | None = None
) -> None:
    m.configure(
        at(clock),
        send_time=time.fromisoformat(send_time) if send_time else None,
        updates=updates,
    )


def earlier_forecast(m: Morning) -> None:
    """Without any, the plant's emails have not begun."""
    issue(m.facts, TODAY, SLOT - DAY, 50, reference=morning_of(SLOT - DAY))


def look(m: Morning, moment: datetime) -> list[str]:
    """One look of the dispatcher and the mail worker; the clock of each email that left."""
    m.at(moment)
    due = dict.fromkeys((*enqueue_due(moment), *pending_notification_ids(moment)))
    return [
        f"{moment.astimezone(ISTANBUL):%H:%M}" for pk in due if process_notification(pk, moment)
    ]


def day_of(
    m: Morning,
    first: str = "08:55",
    last: str = "20:10",
    *,
    steps: dict[str, Step] | None = None,
    day: date = TODAY,
) -> list[str]:
    """Every hour, at the half hours that tests choose, and around each step, which happens just
    before its look."""
    begun = {at(clock, day): step for clock, step in (steps or {}).items()}
    looks = {at("09:00", day) + n * 60 * MINUTE for n in range(12)}
    looks |= {at("12:30", day), at("15:30", day)}
    for moment in begun:
        looks |= {moment + n * MINUTE for n in (0, 1, 5, 6, 10, 15, 16, 20, 21, 30)}
    looks |= {at(first, day), at(last, day)}
    left = []
    if day == TOMORROW:
        finished_morning(m.facts.plant, at("09:00", day))
    for moment in sorted(looks):
        if not at(first, day) <= moment <= at(last, day):
            continue
        if step := begun.get(moment):
            m.at(moment)
            step()
        left += look(m, moment)
        assert regions_missing_regular_mail(moment - 15 * MINUTE) == []
    return left
