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
# Extra forecast rounds never start or overlap 08:30-09:20 Istanbul (05:30-06:20 UTC).
ROUND_PROTECT_BEFORE = QUIET_BEFORE
ROUND_PROTECT_AFTER = timedelta(minutes=40)
# Pre-bid round: pauses 12:10-12:25 Istanbul (before the 12:25 sale mail cutoff), accepts late runs
# through 14:40 Istanbul, and expires at 15:10 Istanbul.
BID_SALE_QUIET_START_UTC = time(9, 10, tzinfo=UTC)
BID_SALE_QUIET_END_UTC = time(9, 25, tzinfo=UTC)
BID_RECOVERY_END_UTC = time(11, 40, tzinfo=UTC)
BID_SCHEDULE_END_UTC = time(11, 45, tzinfo=UTC)
BID_FINISH_END_UTC = time(12, 10, tzinfo=UTC)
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


def in_morning_protection(now: datetime, horizon: timedelta = timedelta()) -> bool:
    """Whether `[now, now + horizon]` overlaps the 08:30-09:20 Istanbul morning protection."""
    end = now + horizon
    return any(
        max(now, slot - ROUND_PROTECT_BEFORE) <= min(end, slot + ROUND_PROTECT_AFTER)
        for slot in update_times(now, through=end)
    )


def bid_recovery_end(morning: datetime) -> datetime:
    return datetime.combine(morning.astimezone(UTC).date(), BID_RECOVERY_END_UTC)


def bid_schedule_end(morning: datetime) -> datetime:
    return datetime.combine(morning.astimezone(UTC).date(), BID_SCHEDULE_END_UTC)


def bid_finish_end(morning: datetime) -> datetime:
    return datetime.combine(morning.astimezone(UTC).date(), BID_FINISH_END_UTC)


def bid_sale_quiet_end(morning: datetime) -> datetime:
    return datetime.combine(morning.astimezone(UTC).date(), BID_SALE_QUIET_END_UTC)


def in_bid_closing_quiet(now: datetime, horizon: timedelta = timedelta()) -> bool:
    """Whether `[now, now + horizon]` overlaps the 15 minutes before the 12:25 Istanbul bid gate."""
    end = now + horizon
    today = now.astimezone(UTC).date()
    last = end.astimezone(UTC).date()
    for offset in range(-1, (last - today).days + 2):
        day = today + timedelta(days=offset)
        start = datetime.combine(day, BID_SALE_QUIET_START_UTC)
        stop = datetime.combine(day, BID_SALE_QUIET_END_UTC)
        if now < stop and end >= start:
            return True
    return False


def bid_slot_at(morning: datetime, kept_at: datetime) -> datetime:
    """Deterministic slot timestamp for a day's pre-bid round, clamped into the bid slot range."""
    earliest = morning + ROUND_PROTECT_AFTER
    latest = bid_recovery_end(morning)
    candidate = kept_at.astimezone(UTC).replace(microsecond=0)
    return min(max(candidate, earliest), latest)


def is_bid_slot(slot: datetime) -> bool:
    """Whether `slot` identifies a pre-bid forecast round rather than a morning or legacy slot."""
    if slot < ONE_REFERENCE_FROM or is_morning(slot):
        return False
    morning = morning_reference(slot)
    return morning + ROUND_PROTECT_AFTER <= slot <= bid_recovery_end(morning)
