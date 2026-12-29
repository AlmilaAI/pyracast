from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from django.db.models import Max, Value

from pyracast.epias import TIMEZONE, kgup_day_bounds
from pyracast.metering.market_calendar import calendar_month
from pyracast.metering.market_price_models import MarketPrice, PriceSeries, SystemDirection

FIRST_MONTH = date(2025, 1, 1)
_DIRECTION = "direction"


@dataclass(frozen=True, slots=True)
class MarketCoverage:
    month: str
    expected_hours: int
    ptf_hours: int
    smf_hours: int
    direction_hours: int
    complete_hours: int
    missing_days: list[str]
    last_observed_at: datetime | None
    corrected_hours: int


@dataclass(slots=True)
class _Month:
    hours: dict[str, set[datetime]] = field(default_factory=lambda: defaultdict(set))
    corrected: set[datetime] = field(default_factory=set)
    observed: datetime | None = None

    def report(self, first: date, today: date) -> MarketCoverage:
        ptf = self.hours[PriceSeries.DAY_AHEAD]
        smf = self.hours[PriceSeries.SYSTEM_MARGINAL]
        direction = self.hours[_DIRECTION]
        complete = ptf & smf & direction
        counts = Counter(hour.date() for hour in complete)
        days = calendar_month(first)[1].day
        finished = (first + timedelta(days=i) for i in range(min(days, (today - first).days)))
        return MarketCoverage(
            month=first.strftime("%Y-%m"),
            expected_hours=days * 24,
            ptf_hours=len(ptf),
            smf_hours=len(smf),
            direction_hours=len(direction),
            complete_hours=len(complete),
            missing_days=[day.isoformat() for day in finished if counts[day] < 24],
            last_observed_at=self.observed,
            corrected_hours=len(self.corrected),
        )


def market_coverage(first: date, last: date, *, today: date) -> list[MarketCoverage]:
    if first.day != 1 or last.day != 1 or not FIRST_MONTH <= first <= last <= today:
        raise ValueError("Expected ordered months from 2025-01 through the current Istanbul month.")

    start = kgup_day_bounds(first)[0]
    stop = kgup_day_bounds(calendar_month(last)[1])[1]
    # Corrections are sparse. Only the publication number and observation time are needed.
    prices = (
        MarketPrice.objects.filter(starts_at__gte=start, starts_at__lt=stop)
        .values("starts_at", "series")
        .annotate(latest=Max("publication"), observed=Max("first_seen_at"))
    )
    directions = (
        SystemDirection.objects.filter(starts_at__gte=start, starts_at__lt=stop)
        .values("starts_at", series=Value(_DIRECTION))
        .annotate(latest=Max("publication"), observed=Max("first_seen_at"))
    )
    months: dict[date, _Month] = defaultdict(_Month)
    for row in prices.union(directions, all=True).iterator():
        hour = row["starts_at"].astimezone(TIMEZONE)
        month = months[hour.date().replace(day=1)]
        month.hours[row["series"]].add(hour)
        if row["latest"] > 1:
            month.corrected.add(hour)
        if month.observed is None or row["observed"] > month.observed:
            month.observed = row["observed"]

    result = []
    while first <= last:
        result.append(months[first].report(first, today))
        first = calendar_month(first)[1] + timedelta(days=1)
    return result
