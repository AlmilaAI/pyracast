from datetime import datetime, timedelta

import numpy as np

from pyracast.weather_centres import country
from pyracast.weather_centres.country_runs import wanted_runs
from pyracast.weather_centres.models import CountryRun
from pyracast.weather_centres.runs import Road, Run
from pyracast.weather_centres.values import digest, packed


def country_numbers(run: Run, light: float = 100) -> bytes:
    """One light over the whole country at every step, and ten of every other unit."""
    shape = (country.STEPS[run.source].count, country.ROWS, country.COLUMNS)
    values = {field: np.full(shape, 10, np.float32) for field in country.FIELDS}
    values[country.LIGHT][:] = light
    return packed(country.stored_numbers(values), 1)


def keep_country_run(
    run: Run, light: float = 100, road: Road = Road.GOOGLE, read_at: datetime | None = None
) -> CountryRun:
    content = country_numbers(run, light)
    published_at = run.starts_at + timedelta(hours=7)
    return CountryRun.objects.create(
        source=run.source,
        starts_at=run.starts_at,
        road=road,
        published_at=published_at,
        read_at=read_at or published_at,
        sha256=digest(content),
        content=content,
    )


def read_again(run: Run) -> None:
    """The copy's next reading of a run that it lacks."""
    content = country_numbers(run)
    published_at = run.starts_at + timedelta(hours=7)
    CountryRun.objects.filter(source=run.source, starts_at=run.starts_at).update(
        next_ask_at=None,
        road=Road.GOOGLE,
        published_at=published_at,
        read_at=published_at,
        sha256=digest(content),
        content=content,
    )


def keep_the_whole_copy(now: datetime) -> None:
    """Rows of every run that is wanted, without weather."""
    CountryRun.objects.bulk_create(
        CountryRun(
            source=run.source,
            starts_at=run.starts_at,
            road=Road.GOOGLE,
            published_at=now,
            read_at=now,
            sha256="0" * 64,
            content=b"",
        )
        for run in wanted_runs(now)
    )
