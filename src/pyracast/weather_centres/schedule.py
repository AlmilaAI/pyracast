"""Learnt asking cadence, failure backoff and silence thresholds for weather-centre runs."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from pyracast.update_clock import BID_SALE_QUIET_START_UTC, MORNING_UTC

from .runs import (
    DAY,
    Run,
    Source,
    aifs_runs,
    bid_run,
    cloud_run,
    ensemble_run,
    evening_run,
    icon_run,
    ifs_runs,
    last_look,
    last_use,
    morning_run,
    weathernext_runs,
)

# First evening on the shared watch. Never charge an unseen source for earlier cycles.
WATCH_FROM = datetime(2026, 12, 28, 18, tzinfo=UTC)

# Used only before 14 arrivals exist for a (source, cycle) pair; no other source hours live in code.
FIRST_DELAY: Mapping[Source, timedelta] = {
    Source.ENSEMBLE: timedelta(hours=6, minutes=45),
    Source.MET_OFFICE: timedelta(hours=5, minutes=45),
    Source.CLOUD_LAYERS: timedelta(hours=5, minutes=30),
    Source.ICON: timedelta(hours=3, minutes=5),
    Source.WEATHERNEXT: timedelta(hours=6, minutes=40),
    Source.IFS: timedelta(hours=7, minutes=15),
    Source.AIFS: timedelta(hours=5, minutes=40),
    Source.GFS: timedelta(hours=5, minutes=30),
}

ASK_FROM = timedelta(hours=2)
PRE_WINDOW_STEP = timedelta(minutes=15)
FAST_LEAD = timedelta(minutes=15)
FAST_WINDOW = timedelta(hours=3)
FAST_STEP = timedelta(minutes=1)
LATE_STEP = timedelta(minutes=5)
OLD_AFTER = timedelta(days=1)
OLD_STEP = timedelta(hours=1)
# Sources publish late by hours, never by days.
GAP_AFTER = timedelta(days=2)
HABIT_RUNS = 14
SILENCE_MARGIN = timedelta(hours=1)
BROKEN_WAITS: tuple[timedelta, ...] = (
    timedelta(minutes=1),
    timedelta(minutes=2),
    timedelta(minutes=4),
    timedelta(minutes=8),
    timedelta(minutes=15),
)


@dataclass(frozen=True, slots=True)
class Habit:
    earliest: timedelta
    second_latest: timedelta | None
    count: int


def habit_of(source: Source, delays: Sequence[timedelta]) -> Habit:
    """Learns earliest and second-latest arrival delays from up to the last 14 arrivals."""
    sample = sorted(delays[:HABIT_RUNS])
    count = len(sample)
    if count >= HABIT_RUNS:
        return Habit(sample[0], sample[-2], count)
    if count:
        return Habit(
            min(FIRST_DELAY[source], sample[0]),
            sample[-2] if count >= 2 else sample[0],
            count,
        )
    return Habit(FIRST_DELAY[source], None, 0)


def first_ask_at(run: Run) -> datetime:
    return run.starts_at + ASK_FROM


def next_ask_at(run: Run, now: datetime, habit: Habit) -> datetime:
    """Next asking time after a clean not-there answer (FEED1 rule 3)."""
    first = first_ask_at(run)
    if now < first:
        return first
    fast_start = max(first, run.starts_at + habit.earliest - FAST_LEAD)
    fast_end = run.starts_at + habit.earliest + FAST_WINDOW
    old_start = run.starts_at + OLD_AFTER
    if now < fast_start:
        return min(now + PRE_WINDOW_STEP, fast_start)
    if now < fast_end:
        return now + FAST_STEP
    if now < old_start:
        return now + LATE_STEP
    return now + OLD_STEP


def broken_wait(count: int) -> timedelta:
    """Backoff after broken answers: 1, 2, 4, 8, then 15 minutes (FEED1 rule 5)."""
    index = min(max(count, 1), len(BROKEN_WAITS)) - 1
    return BROKEN_WAITS[index]


def reserve_from(run: Run, habit: Habit) -> datetime:
    """When the paid reserve opens for a WeatherNext run whose public files are late."""
    if habit.count >= HABIT_RUNS and habit.second_latest is not None:
        delay = habit.second_latest + SILENCE_MARGIN
    else:
        delay = FIRST_DELAY[run.source] + 2 * SILENCE_MARGIN
    return min(run.starts_at + delay, last_use(run) - SILENCE_MARGIN)


def decision_deadline(run: Run) -> datetime | None:
    """Deadline by which a run must arrive for the 08:40 round or 12:30 day-ahead offer."""
    if run == morning_run(run.day):
        return last_look(run.day)
    if run in (
        ensemble_run(run.day),
        evening_run(run.day),
        cloud_run(run.day),
        icon_run(run.day),
        weathernext_runs(run.day)[0],
        ifs_runs(run.day)[0],
        aifs_runs(run.day)[0],
    ):
        return datetime.combine(run.day - DAY, MORNING_UTC)
    if run in (bid_run(run.day), ifs_runs(run.day)[1], aifs_runs(run.day)[1]):
        return datetime.combine(run.day - DAY, BID_SALE_QUIET_START_UTC)
    return None
