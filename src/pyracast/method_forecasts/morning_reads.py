"""Read D-1 09:00 Europe/Istanbul morning forecasts and classify on-time/late/recalculated days."""

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Literal

from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.method_forecasts.as_issued_reads import (
    DECISIONS,
    _first_shown_at,
    by_hour_start,
)
from pyracast.plants.comparison_figure import issued_hourly_forecast
from pyracast.plants.forecast_selection import is_day_ahead
from pyracast.plants.issued_forecasts import LiveIssue, live_issues_with_versions
from pyracast.plants.method_outlook import provisional_record_days
from pyracast.plants.models import MethodIssue, MethodIssueOrigin

type MorningStatus = Literal["live_on_time", "live_late", "recalculated", "missing"]


@dataclass(frozen=True, slots=True)
class MorningForecastDay:
    day: date
    status: MorningStatus
    available_at: datetime | None
    forecast: Mapping[datetime, float]
    has_recalculated: bool


def morning_forecast_days(
    plant_id: int, first: date, last: date, now: datetime, *, context: str = "sales_pack"
) -> dict[date, MorningForecastDay]:
    """Read D-1 09:00 Europe/Istanbul morning forecasts and distinguish late/recalculated days."""
    known_by = min(now, datetime.combine(last, time(0, 0), MARKET_ZONE) - datetime.resolution)
    issues = live_issues_with_versions(plant_id, first, last, known_by=known_by)
    by_day: defaultdict[date, list[LiveIssue]] = defaultdict(list)
    for row in issues:
        by_day[row.issue.target_date].append(row)
    shown_at = _first_shown_at(plant_id, [row.issue for row in issues])
    recalculated = frozenset(
        MethodIssue.objects.filter(
            plant_id=plant_id,
            origin=MethodIssueOrigin.RETROSPECTIVE,
            target_date__range=(first, last),
            issued_at__lte=now,
        ).values_list("target_date", flat=True)
    )
    morning_clock = DECISIONS[0]
    days: dict[date, MorningForecastDay] = {}
    for offset in range((last - first).days + 1):
        day = first + timedelta(days=offset)
        has_recalc = day in recalculated
        cutoff = min(now, datetime.combine(day - timedelta(days=1), morning_clock, MARKET_ZONE))
        prior_end = min(now, datetime.combine(day, time(0, 0), MARKET_ZONE) - datetime.resolution)
        candidates = [
            row
            for row in by_day.get(day, ())
            if row.is_morning and is_day_ahead(row.issue.slot_at, day, MARKET_ZONE)
        ]
        on_time = next((row for row in candidates if shown_at[row.issue.pk] <= cutoff), None)
        if on_time is not None:
            version = next((row for row in on_time.versions if row.committed_at <= cutoff), None)
            if provisional_record_days(on_time.issue, version) is None:
                figure = issued_hourly_forecast(on_time.issue, context=context, version=version)
                if figure:
                    available = (
                        shown_at[on_time.issue.pk] if version is None else version.committed_at
                    )
                    days[day] = MorningForecastDay(
                        day=day,
                        status="live_on_time",
                        available_at=available,
                        forecast=by_hour_start(figure),
                        has_recalculated=has_recalc,
                    )
                    continue
        late = next(
            (
                row
                for row in candidates
                if cutoff < shown_at[row.issue.pk] <= prior_end
                and provisional_record_days(
                    row.issue,
                    next((ver for ver in row.versions if ver.committed_at <= prior_end), None),
                )
                is None
            ),
            None,
        )
        if late is not None:
            days[day] = MorningForecastDay(
                day=day,
                status="live_late",
                available_at=shown_at[late.issue.pk],
                forecast={},
                has_recalculated=has_recalc,
            )
            continue
        days[day] = MorningForecastDay(
            day=day,
            status="recalculated" if has_recalc else "missing",
            available_at=None,
            forecast={},
            has_recalculated=has_recalc,
        )
    return days
