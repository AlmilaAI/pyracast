"""Which model runs of the weather centres are read, and when."""

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from enum import IntEnum, StrEnum

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
HISTORY_DAYS = 365
# Earlier WeatherNext forecast days were backfilled after their target day began.
FIRST_WEATHERNEXT_DAY = date(2026, 8, 29)
# A run is in time for a day when it lay at the source at the last look of the morning before.
LAST_LOOK_UTC = time(5, 50)
LAST_LOOK_BEFORE_DAY = DAY - timedelta(hours=LAST_LOOK_UTC.hour, minutes=LAST_LOOK_UTC.minute)
# Later a run no longer helps the plan of the day ahead, which is handed in until 15:30 in Istanbul.
LAST_USE_FOR_THE_BID_UTC = time(11, 40)
# One constant for which WeatherNext run the pre-bid round reads (24 -> 00 UTC of the day before).
BID_RUN_HOURS_BEFORE_DAY = 24


class Source(IntEnum):
    ENSEMBLE = 1
    MET_OFFICE = 2
    CLOUD_LAYERS = 3
    ICON = 4
    WEATHERNEXT = 5


class Road(StrEnum):
    GOOGLE = "google"
    AWS = "aws"
    AZURE = "azure"
    # The Open-Meteo hosted weather service (paid or free road); WeatherReceipt records which one.
    PAID = "paid"
    DWD = "dwd"


# The files are the same on every road of a source.
ROADS = {
    Source.ENSEMBLE: (Road.AZURE, Road.GOOGLE, Road.AWS),
    Source.MET_OFFICE: (Road.AWS, Road.AZURE),
    Source.CLOUD_LAYERS: (Road.AWS,),
    Source.ICON: (Road.DWD,),
    Source.WEATHERNEXT: (Road.GOOGLE, Road.PAID),
}


def last_look(day: date) -> datetime:
    return datetime.combine(day, time(), UTC) - LAST_LOOK_BEFORE_DAY


def last_day_looked_for(now: datetime) -> date:
    """The newest day whose last look is over."""
    tomorrow = now.astimezone(UTC).date() + DAY
    return tomorrow if last_look(tomorrow) <= now else tomorrow - DAY


@dataclass(frozen=True, order=True)
class Run:
    """One model run, read for the forecast of one UTC day."""

    source: Source
    starts_at: datetime

    @property
    def day(self) -> date:
        """The day after the first last look that follows the run."""
        return (self.starts_at + timedelta(hours=42)).date()

    @property
    def job(self) -> int:
        """The number under which a message names the run."""
        return int(self.starts_at.timestamp()) // 3600 * 10 + self.source

    @classmethod
    def of_job(cls, number: int) -> Run:
        hours, source = divmod(number, 10)
        return cls(Source(source), datetime.fromtimestamp(hours * 3600, UTC))

    def hours_to(self, hour: int, *, day: date | None = None) -> int:
        """From the run to an hour of a UTC day."""
        midnight = datetime.combine(self.day if day is None else day, time(), UTC)
        return (midnight - self.starts_at) // HOUR + hour


def _run(source: Source, day: date, hours_before: int) -> Run:
    return Run(source, datetime.combine(day, time(), UTC) - hours_before * HOUR)


def ensemble_run(day: date) -> Run:
    return _run(Source.ENSEMBLE, day, 30)


def evening_run(day: date) -> Run:
    return _run(Source.MET_OFFICE, day, 30)


def morning_run(day: date) -> Run:
    return _run(Source.MET_OFFICE, day, 24)


def cloud_run(day: date) -> Run:
    return _run(Source.CLOUD_LAYERS, day, 36)


def icon_run(day: date) -> Run:
    return _run(Source.ICON, day, 24)


def weathernext_runs(day: date) -> tuple[Run, Run]:
    """The run that comes at dawn, and the one of the evening before."""
    return _run(Source.WEATHERNEXT, day, 30), _run(Source.WEATHERNEXT, day, 36)


def later_runs(day: date) -> tuple[Run, Run]:
    """WeatherNext 12 and 06 UTC for the next day, newest first."""
    return _run(Source.WEATHERNEXT, day, 12), _run(Source.WEATHERNEXT, day, 18)


def bid_run(day: date) -> Run:
    """WeatherNext's run that comes after the morning's forecast and before the day-ahead bid."""
    return _run(Source.WEATHERNEXT, day, BID_RUN_HOURS_BEFORE_DAY)


def last_use(run: Run) -> datetime:
    """Until when a run is asked for that its source does not keep."""
    if run == bid_run(run.day):
        return datetime.combine(run.day - DAY, LAST_USE_FOR_THE_BID_UTC, UTC)
    return last_look(run.day)
