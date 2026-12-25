from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

MORNING_UTC = time(5, 40, tzinfo=UTC)
# The last look issues with the weather there is, ten minutes ahead of the daily email: one plant's
# calculation has taken up to 94 seconds on the production host.
WINDOW_CHECKS_UTC = tuple(time(5, minute, tzinfo=UTC) for minute in (40, 45, 50))
CATCH_UP_CHECKS_UTC = tuple(
    time(hour, minute, tzinfo=UTC) for hour in (6, 7, 8) for minute in (25, 55)
)
QUIET_BEFORE = timedelta(minutes=10)
QUIET_AFTER = timedelta(minutes=30)
# Past days are calculated until 08:30 and from 10:00 local time, never beside the daily email.
PAST_DAYS_AFTER = timedelta(minutes=80)
QUALIFIED_ZONES = frozenset({"Europe/Istanbul"})
# Before it a morning had several references, some at other times of day.
ONE_REFERENCE_FROM = datetime(2026, 12, 4, tzinfo=UTC)


def morning_of(moment: datetime) -> datetime:
    utc = moment.astimezone(UTC)
    reference = datetime.combine(utc.date(), MORNING_UTC)
    return reference if reference <= utc else reference - timedelta(days=1)


def is_morning(moment: datetime) -> bool:
    return moment == morning_of(moment)


def morning_reference(reference: datetime) -> datetime:
    """That of the same day's morning, also for a later round: the corrections learn what the
    mornings read."""
    if reference < ONE_REFERENCE_FROM:
        return reference
    return datetime.combine(reference.astimezone(UTC).date(), MORNING_UTC)


def window_checks(reference: datetime) -> tuple[datetime, ...]:
    day = reference.astimezone(UTC).date()
    return tuple(datetime.combine(day, clock) for clock in WINDOW_CHECKS_UTC)


def catch_up_checks(reference: datetime) -> tuple[datetime, ...]:
    day = reference.astimezone(UTC).date()
    return tuple(datetime.combine(day, clock) for clock in CATCH_UP_CHECKS_UTC)


def check_deadline(reference: datetime, check: datetime) -> datetime:
    catch_up = catch_up_checks(reference)
    end = catch_up[-1] + (catch_up[-1] - catch_up[-2])
    return next(at for at in (*window_checks(reference), *catch_up, end) if at > check)


def grid_passed(reference: datetime, moment: datetime) -> bool:
    return moment >= check_deadline(reference, catch_up_checks(reference)[-1])


def morning_clock(day: date, zone: str) -> str:
    return datetime.combine(day, MORNING_UTC).astimezone(ZoneInfo(zone)).strftime("%H:%M")


def qualified_zone(name: str) -> bool:
    return name in QUALIFIED_ZONES


def update_times(now: datetime, *, through: datetime | None = None) -> tuple[datetime, ...]:
    today = now.astimezone(UTC).date()
    last = (through or now).astimezone(UTC).date()
    return tuple(
        datetime.combine(today + timedelta(days=offset), MORNING_UTC)
        for offset in range(-1, (last - today).days + 2)
    )


def in_pre_morning_quiet(now: datetime) -> bool:
    return any(slot - QUIET_BEFORE <= now < slot for slot in update_times(now))


def in_update_window(now: datetime) -> bool:
    return any(slot - QUIET_BEFORE <= now <= slot + QUIET_AFTER for slot in update_times(now))


def past_days_rest(now: datetime) -> bool:
    return any(slot - QUIET_BEFORE <= now < slot + PAST_DAYS_AFTER for slot in update_times(now))


def update_windows(
    now: datetime, horizon: timedelta, *, after: timedelta = QUIET_AFTER
) -> tuple[tuple[datetime, datetime], ...]:
    end = now + horizon
    windows: list[tuple[datetime, datetime]] = []
    for slot in update_times(now, through=end):
        first, last = max(now, slot - QUIET_BEFORE), min(end, slot + after)
        if first <= last:
            windows.append((first, last))
    return tuple(windows)
