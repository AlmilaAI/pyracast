import re
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

CLOCK_PATTERN = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")


def local_slot(day: date, clock: str, zone: ZoneInfo) -> datetime | None:
    local = datetime.combine(day, time.fromisoformat(clock), tzinfo=zone)
    slot = local.astimezone(UTC)
    # Nonexistent wall times are skipped; repeated times use their first occurrence.
    return (
        slot if slot.astimezone(zone).replace(tzinfo=None) == local.replace(tzinfo=None) else None
    )


def local_day_bounds(local_date: date, timezone: str) -> tuple[datetime, datetime]:
    zone = ZoneInfo(timezone)
    start = datetime.combine(local_date, time.min, zone)
    end = datetime.combine(local_date + timedelta(days=1), time.min, zone)
    if end.astimezone(UTC) <= start.astimezone(UTC):
        raise ValueError("The local date has no positive duration")
    return start.astimezone(UTC), end.astimezone(UTC)
