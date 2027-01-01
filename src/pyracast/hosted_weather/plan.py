from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from pyracast.forecast_method.availability import published_at
from pyracast.forecast_method.contract import Member
from pyracast.openmeteo.series import HOUR, HourWindow, Model, validate_utc_hour
from pyracast.update_clock import MORNING_UTC, catch_up_checks, check_deadline

# The archive refused every earlier named run of these four models.
SINGLE_RUNS_FROM = datetime(2026, 4, 2, tzinfo=UTC)
# The earliest past day is 1 January 2026. ECMWF's own files hold the runs that it may read.
TWO_DAYS_LEAD_FROM = date(2026, 1, 1)
COPIED_RUNS_FROM = datetime(2025, 12, 30, tzinfo=UTC)
DAY = timedelta(days=1)
NAMED_RUN_LOOKBACK = 2 * DAY
FIXED_THROUGH = SINGLE_RUNS_FROM.date() + 2 * DAY
EVENING_MODELS = (Model.ECMWF_IFS025, Model.ECMWF_AIFS025_SINGLE)
TWO_DAYS_LEAD_MODELS = (Model.ICON_GLOBAL, Model.GFS_GLOBAL)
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


def candidate_days(item: HistoryItem, zone: ZoneInfo) -> tuple[date, ...]:
    start = item.window.start
    candidates: tuple[date, ...]
    if item.run_time is None:
        candidates = tuple(
            dict.fromkeys(at.astimezone(zone).date() for at in (start, item.window.end - HOUR))
        )
    else:
        # The morning gate for evening models precedes their midnight run's publication.
        first_offset = 1 if start.hour == 18 or item.model in EVENING_MODELS else 0
        candidates = tuple(
            start.date() + i * DAY for i in range(first_offset, NAMED_RUN_LOOKBACK.days + 1)
        )
    return candidates


def serves_a_day_before(day: date, item: HistoryItem, zone: ZoneInfo) -> bool:
    return min(candidate_days(item, zone)) < day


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


def only_in_our_copy(item: HistoryItem) -> bool:
    """Whether no service gives the run: it is read from the country's copy or not at all."""
    return item.run_time is not None and item.run_time < SINGLE_RUNS_FROM


def _before_named_runs(first_day: date) -> tuple[HistoryItem, ...]:
    """What past days read until all models have named runs: ICON and GFS at two days' lead, which
    is out before the sale closes, and ECMWF's runs of our copy. No entry waits for them."""
    first_lead = max(first_day, TWO_DAYS_LEAD_FROM)
    first_run = max(first_day - NAMED_RUN_LOOKBACK, COPIED_RUNS_FROM.date())
    last = SINGLE_RUNS_FROM.date()
    leads = (
        HistoryItem(model, "fixed_48h", None, HourWindow(start, start + DAY))
        for offset in range((last - first_lead).days + 1)
        for start in (datetime.combine(first_lead + offset * DAY, time.min, UTC),)
        for model in TWO_DAYS_LEAD_MODELS
    )
    runs = (
        item
        for offset in range((last - first_run).days)
        for item in _named_items(first_run + offset * DAY)
        if item.model in EVENING_MODELS
    )
    return *leads, *runs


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


def ordinary_start(first_day: date, zone: ZoneInfo, kind: str) -> datetime:
    if kind == "fixed_48h":
        return SINGLE_RUNS_FROM + DAY
    first = _first_run_day(first_day) if kind == "single_run" else _first_fixed_day(first_day, zone)
    return datetime.combine(first, time.min, UTC)


def interval_plan(
    first_day: date, end_day: date, zone: ZoneInfo, as_of: datetime
) -> tuple[HistoryItem, ...]:
    if first_day >= end_day or as_of.utcoffset() is None:
        raise ValueError("A nonempty interval and an aware cutoff are required.")
    end = datetime.combine(end_day, time.min, zone).astimezone(UTC)
    horizon = min(history_horizon(as_of), datetime.combine(end_day, time.min, UTC))
    return tuple(
        item
        for item in (
            *history_plan(first_day, zone, horizon),
            *_before_named_runs(first_day),
        )
        if (
            item.window.start < end
            if item.run_time is None
            else run_published_at(item.model, item.run_time) <= as_of
            and any(first_day <= day < end_day for day in candidate_days(item, zone))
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


def morning_deadline(day: date) -> datetime:
    reference = datetime.combine(day, MORNING_UTC)
    return check_deadline(reference, catch_up_checks(reference)[-1])


def forward_boundary(now: datetime) -> tuple[datetime, datetime]:
    # All six named runs publish before their day's last morning deadline.
    today = now.astimezone(UTC).date()
    released = today if now >= morning_deadline(today) else today - DAY
    last = max(
        run_published_at(model, datetime.combine(released, time(cycle), UTC))
        for cycle, models in NAMED_PURCHASE_CYCLES
        for model in models
        if cycle == 0
    )
    return last, morning_deadline(released + DAY)


def history_horizon(now: datetime) -> datetime:
    return now.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
