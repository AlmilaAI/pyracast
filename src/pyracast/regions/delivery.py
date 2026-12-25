"""Whether a plant's forecasts are delivered. They end at a midnight of the plant and come back at
once; the calculation, the readings and everything already past go on meanwhile."""

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from django.db.models import Q

from pyracast.local_time import local_day_bounds
from pyracast.regions.models import Region


def delivery_is_on(region: Region, moment: datetime) -> bool:
    return region.delivery_ends_at is None or moment < region.delivery_ends_at


def delivery_on_at(moment: datetime, path: str = "") -> Q:
    """`delivery_is_on` of the regions reached through `path`."""
    ends_at = f"{path}delivery_ends_at"
    return Q(**{f"{ends_at}__isnull": True}) | Q(**{f"{ends_at}__gt": moment})


def next_midnight(region: Region, moment: datetime) -> datetime:
    today = moment.astimezone(ZoneInfo(region.timezone)).date()
    return local_day_bounds(today, region.timezone)[1]


def forecasts_off_since(region: Region, moment: datetime) -> date | None:
    """The first day without an email; `None` while the forecasts are delivered."""
    if region.delivery_ends_at is None or delivery_is_on(region, moment):
        return None
    return region.delivery_ends_at.astimezone(ZoneInfo(region.timezone)).date()


def last_delivered_day(region: Region) -> date | None:
    """The last day with an email once a stop is pressed."""
    if region.delivery_ends_at is None:
        return None
    ends_at = region.delivery_ends_at.astimezone(ZoneInfo(region.timezone))
    return ends_at.date() - timedelta(days=1)


def last_shown_day(region: Region, moment: datetime) -> date | None:
    """The last day whose forecast the firm may see; `None` for no limit. The first day without an
    email was in the last one, and every later day opens once it is over."""
    off_since = forecasts_off_since(region, moment)
    if off_since is None:
        return None
    today = moment.astimezone(ZoneInfo(region.timezone)).date()
    return max(off_since, today - timedelta(days=1))
