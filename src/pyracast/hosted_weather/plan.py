from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from pyracast.forecast_method.availability import published_at
from pyracast.forecast_method.contract import Member
from pyracast.openmeteo.series import HourWindow, Model, validate_utc_hour

# The archive refused every earlier named run of these four models.
SINGLE_RUNS_FROM = datetime(2026, 4, 2, tzinfo=UTC)
DAY = timedelta(days=1)
NAMED_RUN_LOOKBACK = 2 * DAY
FIXED_THROUGH = SINGLE_RUNS_FROM.date() + 2 * DAY
EVENING_MODELS = (Model.ECMWF_IFS025, Model.ECMWF_AIFS025_SINGLE)
NAMED_PURCHASE_CYCLES = ((0, tuple(Model)), (18, EVENING_MODELS))
type Kind = Literal["single_run", "fixed_24h", "fixed_48h"]
KINDS: tuple[Kind, ...] = ("single_run", "fixed_24h", "fixed_48h")
LEAD_DAYS: dict[Kind, int] = {"fixed_24h": 1, "fixed_48h": 2}
FIXED_PURCHASE_KINDS: tuple[Kind, ...] = ("fixed_24h",)


@dataclass(frozen=True)
class HistoryItem:
    model: Model
    kind: Kind
    run_time: datetime | None
    window: HourWindow


def _first_fixed_day(first_day: date, zone: ZoneInfo) -> date:
    return datetime.combine(first_day, time.min, zone).astimezone(UTC).date()


def _first_run_day(first_day: date) -> date:
    return max(first_day, SINGLE_RUNS_FROM.date() + NAMED_RUN_LOOKBACK) - NAMED_RUN_LOOKBACK


def _fixed_items(day: date) -> tuple[HistoryItem, ...]:
    start = datetime.combine(day, time.min, UTC)
    window = HourWindow(start, start + DAY)
    return tuple(
        HistoryItem(model, kind, None, window) for model in Model for kind in FIXED_PURCHASE_KINDS
    )


def _named_items(day: date) -> tuple[HistoryItem, ...]:
    return tuple(
        HistoryItem(model, "single_run", start, HourWindow(start, start + 3 * DAY))
        for cycle, models in NAMED_PURCHASE_CYCLES
        for start in (datetime.combine(day, time(cycle), UTC),)
        for model in models
    )


def history_plan(first_day: date, zone: ZoneInfo, until: datetime) -> tuple[HistoryItem, ...]:
    validate_utc_hour(until)
    first_fixed = _first_fixed_day(first_day, zone)
    fixed = (
        item
        for offset in range((min(FIXED_THROUGH, until.date()) - first_fixed).days + 1)
        for item in _fixed_items(first_fixed + offset * DAY)
    )
    first_run = _first_run_day(first_day)
    runs = (
        item
        for offset in range((until.date() - first_run).days + 1)
        for item in _named_items(first_run + offset * DAY)
        if item.window.start <= until
    )
    return *fixed, *runs


def feed_entry_plan(
    first_day: date, end_day: date, zone: ZoneInfo, opened_at: datetime
) -> tuple[HistoryItem, ...]:
    if first_day >= end_day or opened_at.utcoffset() is None:
        raise ValueError("A nonempty interval and an aware opening time are required.")
    end = datetime.combine(end_day, time.min, zone).astimezone(UTC)
    return tuple(
        item
        for item in history_plan(first_day, zone, history_horizon(opened_at))
        if (
            item.window.start < end
            if item.run_time is None
            else run_published_at(item.model, item.run_time) <= opened_at
        )
    )


def forward_published_items(
    after_published: datetime, until: datetime
) -> tuple[tuple[datetime, HistoryItem], ...]:
    start = max(SINGLE_RUNS_FROM.date(), after_published.astimezone(UTC).date() - DAY)
    end = until.astimezone(UTC).date()
    items = (
        (published, item)
        for i in range((end - start).days + 1)
        for item in _named_items(start + i * DAY)
        if after_published < (published := run_published_at(item.model, item.window.start)) <= until
    )
    return tuple(sorted(items, key=lambda pair: (pair[0], pair[1].model)))


def run_published_at(model: Model, run_time: datetime) -> datetime:
    return published_at(Member(model), run_time)


def publication_boundary(now: datetime) -> tuple[datetime, datetime]:
    today = now.astimezone(UTC).date()
    instants = sorted(
        run_published_at(model, datetime.combine(today + offset * DAY, time(cycle), UTC))
        for offset in (-2, -1, 0, 1)
        for cycle, models in NAMED_PURCHASE_CYCLES
        for model in models
    )
    return max(at for at in instants if at <= now), next(at for at in instants if at > now)


def history_horizon(now: datetime) -> datetime:
    return now.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
