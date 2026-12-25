"""What a plant's firm reads about its last forecast email. The forecast mail reads this too, so
nothing here writes or needs more than the one table."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo

from pyracast.outreach.models import LastMailDay, LastMailDayEnd
from pyracast.regions.models import Region


class LastMailState(StrEnum):
    TRIAL = "trial"
    # We told the firm; the email and the Forecast page repeat it.
    ENDS = "ends"
    # The day we told fell away.
    GOES_ON = "goes_on"


@dataclass(frozen=True)
class LastMailLine:
    state: LastMailState
    day: date

    def as_dict(self) -> dict[str, str]:
        return {"state": self.state.value, "day": self.day.isoformat()}


def open_day(region: Region) -> LastMailDay | None:
    return LastMailDay.objects.filter(plant__region=region, closed_as="").first()


def on_trial(plant_id: int) -> bool:
    return LastMailDay.objects.filter(plant_id=plant_id, trial=True, closed_as="").exists()


def close(row: LastMailDay, end: LastMailDayEnd, now: datetime) -> None:
    row.closed_as, row.closed_at = end, now
    row.save(update_fields=["closed_as", "closed_at"])


def close_open_day(region: Region, end: LastMailDayEnd, now: datetime) -> None:
    """Call it under the plant's lock."""
    if row := open_day(region):
        close(row, end, now)


def close_after_restore(now: datetime) -> None:
    """The archive does not know who accepted or paid after its dump, and no email may tell such
    a firm that its forecasts end."""
    LastMailDay.objects.filter(closed_as="").update(
        closed_as=LastMailDayEnd.RESTORED, closed_at=now
    )


def last_mail_line(region_id: int, today: date) -> LastMailLine | None:
    """What the email and the Forecast page of `today`, a day of the plant, say; in one query."""
    rows = list(
        LastMailDay.objects.filter(plant__region_id=region_id, day__gte=today)
        .exclude(closed_as=LastMailDayEnd.RESTORED)
        .select_related("plant__region")
        .order_by("-day", "-pk")
    )
    if not rows:
        return None
    standing = next((row for row in rows if row.closed_as == ""), None)
    told = next((row for row in rows if row.told_on is not None), None)
    ends_at = rows[0].plant.region.delivery_ends_at
    if ends_at is not None:
        zone = ZoneInfo(rows[0].plant.region.timezone)
        last = ends_at.astimezone(zone).date() - timedelta(days=1)
        return LastMailLine(LastMailState.ENDS, last) if told and told.day == last else None
    if standing and standing.told_on is not None:
        return LastMailLine(LastMailState.ENDS, standing.day)
    if told:
        return LastMailLine(LastMailState.GOES_ON, told.day)
    if standing and standing.trial:
        return LastMailLine(LastMailState.TRIAL, standing.day)
    return None
