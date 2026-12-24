from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any
from zoneinfo import ZoneInfo

from django.utils.translation import pgettext

from pyracast.notifications.presentation import ReportDay, figure, interval_value, report_days
from pyracast.plants.display_units import DisplayUnits

type Span = tuple[datetime, datetime]


class UpdateCause(StrEnum):
    COMPLETED = "completed"
    OUTAGE = "outage"
    CAPACITY = "capacity"
    WEATHER = "weather"


@dataclass(frozen=True, slots=True)
class ChangedHours:
    """The daylight hours whose shown figure differs between two emails about the same days."""

    today: tuple[Span, ...]
    tomorrow: tuple[Span, ...]
    tomorrow_same: bool

    @property
    def any(self) -> bool:
        return bool(self.today or self.tomorrow)

    @property
    def only_today(self) -> bool:
        return bool(self.today) and self.tomorrow_same


def _shown_hours(day: ReportDay, units: DisplayUnits) -> dict[Span, float | None]:
    shown = figure(day)
    return {
        (item.start, item.end): units.round_hourly(interval_value(item, shown))
        for item in day.intervals
    }


def _merged(hours: Collection[Span]) -> tuple[Span, ...]:
    spans: list[Span] = []
    for start, end in sorted(hours):
        if spans and spans[-1][1] == start:
            spans[-1] = (spans[-1][0], end)
        else:
            spans.append((start, end))
    return tuple(spans)


def _changed(
    told: ReportDay, day: ReportDay, units: DisplayUnits, since: datetime | None = None
) -> tuple[Span, ...]:
    if "missing" in (figure(told).gap, figure(day).gap):
        return ()
    old, new = _shown_hours(told, units), _shown_hours(day, units)
    return _merged(
        [
            hour
            for hour in old.keys() | new.keys()
            if old.get(hour) != new.get(hour) and (since is None or hour[0] >= since)
        ]
    )


def changed_hours(
    told: Mapping[str, Any], current: Mapping[str, Any], leaves_at: datetime
) -> ChangedHours:
    """Of today only the hours that have not begun when the email leaves."""
    units = DisplayUnits.from_payload(current.get("display_units"))
    (old_today, old_tomorrow), (today, tomorrow) = report_days(told), report_days(current)
    if old_tomorrow.day != tomorrow.day:
        raise ValueError("The emails are about different days.")
    changed = _changed(old_tomorrow, tomorrow, units)
    total = units.round_summary(figure(tomorrow).value)
    return ChangedHours(
        _changed(old_today, today, units, leaves_at),
        changed,
        not changed
        and total is not None
        and total == units.round_summary(figure(old_tomorrow).value),
    )


def cause_line(causes: Collection[UpdateCause]) -> str:
    texts = {
        UpdateCause.COMPLETED: pgettext("forecast mail update cause", "the forecast is complete"),
        UpdateCause.OUTAGE: pgettext("forecast mail update cause", "the outage record changed"),
        UpdateCause.CAPACITY: pgettext("forecast mail update cause", "the capacity record changed"),
        UpdateCause.WEATHER: pgettext(
            "forecast mail update cause", "the weather forecast was renewed"
        ),
    }
    return pgettext("forecast mail update", "Reason: %(causes)s.") % {
        "causes": ", ".join(text for cause, text in texts.items() if cause in causes)
    }


def _hours_text(spans: Collection[Span], timezone: str) -> str:
    zone = ZoneInfo(timezone)
    return ", ".join(
        f"{start.astimezone(zone):%H:%M}\u2013{end.astimezone(zone):%H:%M}" for start, end in spans
    )


def changed_hours_line(changed: ChangedHours, timezone: str) -> str:
    today = pgettext("forecast mail update hours", "today %(hours)s")
    tomorrow = pgettext("forecast mail update hours", "tomorrow %(hours)s")
    return pgettext("forecast mail update", "Changed hours: %(days)s.") % {
        "days": ", ".join(
            text % {"hours": _hours_text(spans, timezone)}
            for text, spans in ((today, changed.today), (tomorrow, changed.tomorrow))
            if spans
        )
    }
