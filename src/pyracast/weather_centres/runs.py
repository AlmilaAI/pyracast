"""Which model runs of the weather centres are read, and when."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from enum import IntEnum, StrEnum
from functools import lru_cache

from pyracast.openmeteo.series import Model
from pyracast.update_clock import MORNING_UTC

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
HISTORY_DAYS = 365
# WeatherNext's runs of 2026 until this moment were written in one go on the two days before, and
# since then each as it is made.
WEATHERNEXT_LIVE_FROM = datetime(2026, 8, 28, tzinfo=UTC)
# From its start until its last hour is written, as the live runs take it.
WEATHERNEXT_TAKES = timedelta(hours=8)
# The first day with a live run.
FIRST_WEATHERNEXT_DAY = date(2026, 8, 29)
# The archived runs are kept from the first past day that has a forecast (`country_runs.py`).
FIRST_ARCHIVED_DAY = date(2026, 4, 4)
# The files of 2026 begin with this run; those of the years before are laid out otherwise.
FIRST_WEATHERNEXT_FILE = datetime(2026, 1, 1, tzinfo=UTC)
# The first day whose run of 00 UTC, the last before the bid, was read live.
FIRST_BID_DAY = date(2026, 12, 27)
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
    IFS = 6
    AIFS = 7
    GFS = 8


CENTRE_SOURCES: tuple[Source, ...] = (
    Source.ENSEMBLE,
    Source.MET_OFFICE,
    Source.CLOUD_LAYERS,
    Source.ICON,
    Source.WEATHERNEXT,
)
HOSTED_MODELS: Mapping[Source, Model] = {
    Source.IFS: Model.ECMWF_IFS025,
    Source.AIFS: Model.ECMWF_AIFS025_SINGLE,
    Source.GFS: Model.GFS_GLOBAL,
}
HOSTED_SOURCES: tuple[Source, ...] = tuple(HOSTED_MODELS)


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
    Source.IFS: (Road.AWS,),
    Source.AIFS: (Road.AWS,),
    Source.GFS: (Road.AWS,),
}


def last_look(day: date) -> datetime:
    return datetime.combine(day, time(), UTC) - LAST_LOOK_BEFORE_DAY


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


@lru_cache(maxsize=4096)
def _run(source: Source, day: date, hours_before: int) -> Run:
    return Run(source, datetime.combine(day, time(), UTC) - hours_before * HOUR)


def ensemble_run(day: date) -> Run:
    return _run(Source.ENSEMBLE, day, 30)


def evening_run(day: date) -> Run:
    return _run(Source.MET_OFFICE, day, 30)


def morning_run(day: date) -> Run:
    return _run(Source.MET_OFFICE, day, 24)


def younger_runs(day: date) -> tuple[Run, Run, Run]:
    """Met Office's runs after the one of the day's own morning, 00, 18 and 06 UTC, newest first:
    the first two also bring the day after, the last reaches no further than the day."""
    return morning_run(day + DAY), evening_run(day + DAY), _run(Source.MET_OFFICE, day, 18)


def cloud_run(day: date) -> Run:
    return _run(Source.CLOUD_LAYERS, day, 36)


def icon_run(day: date) -> Run:
    return _run(Source.ICON, day, 24)


def weathernext_runs(day: date) -> tuple[Run, Run]:
    """The run that comes at dawn, and the one of the evening before."""
    return _run(Source.WEATHERNEXT, day, 30), _run(Source.WEATHERNEXT, day, 36)


def weathernext_arrival(run: Run, written: datetime) -> datetime:
    """When a run could be read. An archived one, which saw nothing newer than its start, counts
    from the time a live run takes, not from the day on which the archive was written."""
    if written >= WEATHERNEXT_LIVE_FROM:
        return written
    return min(written, run.starts_at + WEATHERNEXT_TAKES)


def later_runs(day: date) -> tuple[Run, Run]:
    """WeatherNext 12 and 06 UTC for the next day, newest first."""
    return _run(Source.WEATHERNEXT, day, 12), _run(Source.WEATHERNEXT, day, 18)


def bid_run(day: date) -> Run:
    """WeatherNext's run that comes after the morning's forecast and before the day-ahead bid."""
    return _run(Source.WEATHERNEXT, day, BID_RUN_HOURS_BEFORE_DAY)


def ifs_runs(day: date) -> tuple[Run, Run]:
    """IFS 18 UTC of the evening before and 00 UTC of the morning."""
    return _run(Source.IFS, day, 30), _run(Source.IFS, day, 24)


def aifs_runs(day: date) -> tuple[Run, Run]:
    """AIFS 18 UTC of the evening before and 00 UTC of the morning."""
    return _run(Source.AIFS, day, 30), _run(Source.AIFS, day, 24)


def gfs_evening_run(day: date) -> Run:
    """GFS 18 UTC of the evening before; GFS 00 UTC stays with the morning look."""
    return _run(Source.GFS, day, 30)


def last_use(run: Run) -> datetime:
    """Until when a run is asked for that its source does not keep."""
    if run == bid_run(run.day) or (run.source in HOSTED_SOURCES and run.starts_at.hour == 0):
        return datetime.combine(run.day - DAY, LAST_USE_FOR_THE_BID_UTC, UTC)
    if run.source in HOSTED_SOURCES:
        return datetime.combine(run.day - DAY, MORNING_UTC)
    return last_look(run.day)
