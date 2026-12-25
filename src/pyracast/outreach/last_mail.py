"""What a plant's firm reads about its last forecast email. The forecast mail reads this too, so
nothing here writes or needs more than the one table."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import StrEnum

from pyracast.outreach.models import LastMailDay, LastMailDayEnd
from pyracast.plants.capacity import local_day
from pyracast.regions.delivery import last_delivered_day
from pyracast.regions.models import Region

# So long after a told day fell away it is news that the emails go on.
NEWS = timedelta(days=3)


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
    # When the told day fell away, and whether that is still news.
    since: datetime | None = None
    is_news: bool = False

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


def _goes_on(newest_first: list[LastMailDay], region: Region, today: date) -> LastMailLine | None:
    """Only the day told last counts. It counts while that is news even if it is over: its email
    said that it was the last. After a restore nobody knows what the firm read since."""
    told = next((row for row in newest_first if row.told_on is not None), None)
    if told is None or told.closed_at is None or told.closed_as == LastMailDayEnd.RESTORED:
        return None
    is_news = today <= local_day(told.closed_at, region.timezone) + NEWS
    if not is_news and told.day < today:
        return None
    return LastMailLine(LastMailState.GOES_ON, told.day, told.closed_at, is_news)


def last_mail_line(region_id: int, today: date) -> LastMailLine | None:
    """What the email and the Forecast page of `today`, a day of the plant, say; in one query."""
    rows = list(
        LastMailDay.objects.filter(plant__region_id=region_id)
        .select_related("plant__region")
        .order_by("-pk")
    )
    if not rows:
        return None
    region = rows[0].plant.region
    ahead = [row for row in rows if row.day >= today]
    last = last_delivered_day(region)
    if last is not None:
        as_told = any(
            row.told_on is not None and row.day == last and row.closed_as != LastMailDayEnd.RESTORED
            for row in ahead
        )
        return LastMailLine(LastMailState.ENDS, last) if as_told else None
    standing = next((row for row in ahead if row.closed_as == ""), None)
    if standing and standing.told_on is not None:
        return LastMailLine(LastMailState.ENDS, standing.day)
    if goes_on := _goes_on(rows, region, today):
        return goes_on
    if standing and standing.trial:
        return LastMailLine(LastMailState.TRIAL, standing.day)
    return None
