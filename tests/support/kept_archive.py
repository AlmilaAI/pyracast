"""The kept WeatherNext runs of 2026, made as short as a test needs them."""

from datetime import UTC, date, datetime, time

import pytest
from django.conf import LazySettings

from pyracast.forecast_method.contract import Site
from pyracast.plants.models import Plant
from pyracast.weather_centres import archive, point_history
from pyracast.weather_centres.models import WeatherNextBox
from pyracast.weather_centres.runs import FIRST_WEATHERNEXT_DAY, Run
from tests.support.centre_weather import stored_run
from tests.support.morning import DAY


def five_days_kept(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, last: date, now: datetime
) -> list[Run]:
    """Switches on an archive of the 00 UTC runs of the five days until `last`."""
    for module in (archive, point_history):
        monkeypatch.setattr(module, "FIRST_BID_DAY", last + DAY)
    first = datetime.combine(last - 4 * DAY, time(), UTC)
    monkeypatch.setattr(archive, "FIRST_WEATHERNEXT_FILE", first)
    monkeypatch.setattr(archive, "FIRST_ARCHIVED_DAY", FIRST_WEATHERNEXT_DAY)
    settings.PYRACAST_WEATHERNEXT_PAST = "all"
    return archive.rest_of_the_archive(now)


def boxes_arrive(now: datetime, *runs: Run) -> None:
    WeatherNextBox.objects.bulk_create(
        WeatherNextBox(
            starts_at=run.starts_at,
            published_at=now,
            first_seen_at=now,
            downloaded_bytes=1,
            content=b"kept",
        )
        for run in runs
    )


def cut_for(plant: Plant, now: datetime, *runs: Run) -> None:
    for run in runs:
        row = stored_run(Site(plant.region.latitude, plant.region.longitude, 0), run, 0.5)
        row.read_at = now
        row.save()
