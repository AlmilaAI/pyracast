import json
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, Never, cast

import httpx
import numpy as np
from django.contrib.postgres.fields import ArrayField

from pyracast.forecast_method.contract import FloatArray, Site
from pyracast.hosted_weather.contracts import evidence_values
from pyracast.hosted_weather.models import HostedRun, HostedRunAvailability, HostedRunEvidence
from pyracast.openmeteo.series import Point
from pyracast.shared_correction.centre_light import HourSky

FIXTURES = Path(__file__).parents[1] / "fixtures" / "hosted_weather"
RUN = datetime(2026, 11, 29, tzinfo=UTC)
FIXED_DAY = datetime(2026, 4, 3, tzinfo=UTC)
POINT = Point(39, 35)


def refuse_socket(*_args: object, **_kwargs: object) -> Never:
    raise AssertionError("Use a recorded response through MockTransport.")


def read_answer(name: str) -> dict[str, Any]:
    return cast("dict[str, Any]", json.loads((FIXTURES / f"{name}.json").read_bytes()))


@lru_cache(maxsize=2048)
def horizontal_light(day: date, latitude: float, longitude: float) -> FloatArray:
    return HourSky.over(Site(latitude, longitude, 0.0), np.array([day], "datetime64[s]")).above_air


def recorded_history(request: httpx.Request) -> httpx.Response:
    params = request.url.params
    lead = ""
    if "run" in params:
        run = datetime.fromisoformat(params["run"])
        model = params["models"]
        stamp = (
            "2026-11-28T1800" if run.hour == 18 and model == "ecmwf_ifs025" else ("2026-11-29T0000")
        )
        answer = read_answer(f"run-{model}-{stamp}")
        first = run
    else:
        lead = params["hourly"].split(",")[0][-1]
        answer = read_answer(f"lead-{lead}-icon_global")
        first = datetime.fromisoformat(params["start_hour"])
    hourly = answer["hourly"]
    captured = datetime.fromisoformat(hourly["time"][0])
    offset = (first.hour - captured.hour) % 24
    if offset and "run" in params:
        for name in (
            "shortwave_radiation",
            "direct_normal_irradiance",
            "diffuse_radiation",
            "direct_radiation",
        ):
            hours = hourly[name]
            last_day = (len(hours) - 24) // 24
            shifted = []
            for i, value in enumerate(hours):
                solar_hour = (i + offset) % 24
                sample = hours[min(i // 24, last_day) * 24 + solar_hour]
                if value is not None and sample is None:
                    sample = next(
                        (hour for hour in hours[solar_hour::24] if hour is not None), None
                    )
                shifted.append(None if value is None else sample)
            hourly[name] = shifted
    if first != captured:
        suffix = f"_previous_day{lead}" if lead else ""
        ghi = f"shortwave_radiation{suffix}"
        for index, value in enumerate(hourly[ghi]):
            if value is None or (index == 0 and "run" in params):
                continue
            start = first + timedelta(hours=index - 1)
            available = horizontal_light(start.date(), answer["latitude"], answer["longitude"])
            top = float(available[start.hour])
            if value == 0 and top > 250:
                hourly[ghi][index] = round(top / 3, 2)
            elif suffix and value > top:
                for name in (
                    "shortwave_radiation",
                    "direct_normal_irradiance",
                    "diffuse_radiation",
                ):
                    column = hourly[f"{name}{suffix}"]
                    if column[index] is not None:
                        column[index] = round(column[index] * top / value, 2)
    hourly["time"] = [
        (first + timedelta(hours=index)).isoformat(timespec="minutes")
        for index in range(len(hourly["time"]))
    ]
    return httpx.Response(200, json=answer)


@lru_cache(maxsize=4096)
def array_literal(values: tuple[float | None, ...]) -> str:
    return "{" + ",".join("NULL" if value is None else str(value) for value in values) + "}"


@contextmanager
def arrays_as_literals(runs: list[HostedRun]) -> Iterator[None]:
    """Write the arrays as text made once per series; psycopg converts every number of each row."""
    names = [
        field.attname for field in HostedRun._meta.concrete_fields if isinstance(field, ArrayField)
    ]
    arrays = [(run, name, getattr(run, name)) for run in runs for name in names]
    try:
        for run, name, values in arrays:
            if values is not None:
                setattr(run, name, array_literal(tuple(values)))
        yield
    finally:
        for run, name, values in arrays:
            setattr(run, name, values)


def seed_hosted_runs(
    rows: Iterable[HostedRun],
    *,
    batch_size: int = 150,
    ignore_conflicts: bool = False,
    legacy: bool = False,
) -> None:
    runs = list(rows)
    with arrays_as_literals(runs):
        HostedRun.objects.bulk_create(
            runs, batch_size=batch_size, ignore_conflicts=ignore_conflicts
        )
    if ignore_conflicts:
        runs = list(
            HostedRun.objects.filter(
                evidence__isnull=True, first_hour__in={row.first_hour for row in runs}
            )
        )
    HostedRunEvidence.objects.bulk_create(
        [
            HostedRunEvidence(
                run=row, **evidence_values(row, received_at=None if legacy else row.fetched_at)
            )
            for row in runs
        ],
        batch_size=batch_size,
    )
    HostedRunAvailability.objects.bulk_create(
        [HostedRunAvailability(run=row, available_at=row.fetched_at) for row in runs],
        batch_size=batch_size,
    )


def seed_hosted_run(*, legacy: bool = False, **fields: Any) -> HostedRun:
    run = HostedRun(**fields)
    seed_hosted_runs([run], legacy=legacy)
    return run
