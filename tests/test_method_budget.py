import tracemalloc
from collections.abc import Callable
from datetime import UTC, datetime, time
from time import perf_counter
from typing import TYPE_CHECKING, Any

import pytest
from django.conf import LazySettings

from pyracast.hosted_weather.models import HostedRun
from tests.support.hosted_weather import seed_hosted_runs

if TYPE_CHECKING:
    from pyracast.forecast_method.contract import DayForecast, MethodInput
    from pyracast.shared_correction.base_record import BaseRecord

pytestmark = pytest.mark.django_db(transaction=True)

HISTORY_DAYS = 395
RUN_HOURS = 72


def _seed_single_runs() -> None:
    from pyracast.forecast_method.contract import Member
    from tests.support.centre_weather import weather_hour
    from tests.support.clouded_morning import SITE
    from tests.support.morning_history import DAY, HOUR, MODEL_FACTORS, REFERENCE, TODAY

    for member in Member:
        runs: list[HostedRun] = []
        cycles = (0, 18) if member in (Member.AIFS025, Member.IFS025) else (0,)
        for back in range(HISTORY_DAYS, 0, -1):
            midnight = datetime.combine(TODAY - back * DAY, time.min, UTC)
            for cycle in cycles:
                start = midnight + cycle * HOUR
                ghi, dni, dhi, temperature, wind = zip(
                    *(
                        weather_hour(SITE, start + ahead * HOUR, MODEL_FACTORS[member.value])
                        for ahead in range(RUN_HOURS)
                    ),
                    strict=True,
                )
                runs.append(
                    HostedRun(
                        model=member.value,
                        kind="single_run",
                        first_hour=start,
                        run_time=start,
                        hour_count=RUN_HOURS,
                        latitude=39,
                        longitude=35,
                        mode="paid",
                        cell_latitude=39,
                        cell_longitude=35,
                        elevation_m=1000,
                        ghi=list(ghi),
                        dni=list(dni),
                        dhi=list(dhi),
                        temperature_2m=list(temperature),
                        wind_speed_10m=list(wind),
                        request={},
                        fetched_at=REFERENCE - 2 * HOUR,
                        sha256="0" * 64,
                    )
                )
        seed_hosted_runs(runs, batch_size=150)


def _keep_centre_runs() -> None:
    from pyracast.weather_centres.runs import (
        cloud_run,
        ensemble_run,
        evening_run,
        weathernext_runs,
    )
    from tests.support.centre_weather import keep, keep_history
    from tests.support.clouded_morning import CENTRE_DAYS, SITE
    from tests.support.morning_history import DAY, TODAY, TOMORROW

    keep_history(SITE, TODAY - HISTORY_DAYS * DAY, TODAY - (CENTRE_DAYS + 1) * DAY)
    keep(SITE, *(run(TOMORROW) for run in (ensemble_run, evening_run, cloud_run)))
    days = [TOMORROW - back * DAY for back in range(HISTORY_DAYS + 2)]
    keep(SITE, *(weathernext_runs(day)[0] for day in days))


def test_a_full_weather_history_fits_the_slot_compute_budget(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    record_property: Callable[[str, object], None],
) -> None:
    from pyracast.method_forecasts import issue
    from pyracast.plants.models import MethodIssue
    from pyracast.shared_correction.centre_version import centre_forecast
    from tests.support.clouded_morning import clouded_plant
    from tests.support.morning_history import AFTER, TODAY, TOMORROW, run_morning_schedule

    _, plant = clouded_plant(monkeypatch, settings, HISTORY_DAYS)
    _seed_single_runs()
    _keep_centre_runs()
    captured: list[MethodInput] = []

    def capture(version: str, record: BaseRecord, *asked: Any, **options: Any) -> DayForecast:
        captured.append(record.inputs)
        return centre_forecast(version, record, *asked, **options)

    monkeypatch.setattr(issue, "centre_forecast", capture)
    tracemalloc.start()
    started = perf_counter()
    try:
        run_morning_schedule(plant, monkeypatch)
        seconds = perf_counter() - started
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    record_property("compute_seconds", seconds)
    record_property("tracemalloc_peak_bytes", peak)
    assert seconds < 90
    assert peak < 350_000_000
    saved = list(MethodIssue.objects.filter(plant=plant).order_by("target_date"))
    assert [row.target_date for row in saved] == [TODAY, TOMORROW, AFTER]
    for row in saved:
        assert (row.status, row.version) == ("issued", issue.SERVED[0].version)
        assert row.payloads
        assert row.inputs["calculation"]["corrected"]
        weather = HostedRun.objects.filter(pk__in=row.inputs["weather_ids"])
        assert weather.filter(kind="single_run").count() > 6 * HISTORY_DAYS - 10
    assert sorted(inputs.target_days for inputs in captured) == [
        (TODAY,),
        (TOMORROW, AFTER),
        (TOMORROW, AFTER),
    ]
    assert all(len(inputs.meter) == HISTORY_DAYS * 24 for inputs in captured)
