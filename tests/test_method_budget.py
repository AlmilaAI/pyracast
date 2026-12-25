import tracemalloc
from collections.abc import Callable
from datetime import UTC, datetime, time, timedelta
from time import perf_counter
from typing import TYPE_CHECKING, Any

import pytest
from django.conf import LazySettings
from django.utils import timezone

from pyracast.hosted_weather.models import HostedRun
from pyracast.local_time import local_day_bounds
from tests.support.hosted_weather import seed_hosted_runs
from tests.support.method_issues import (
    HISTORY_FROM,
    enroll,
    neutral_plant,
    pending_slot,
    recorded_access,
    weather_transport,
)
from tests.support.method_issues import (
    LIVE_SLOT as SLOT,
)

if TYPE_CHECKING:
    from pyracast.forecast_method.contract import DayForecast, MethodInput
    from pyracast.shared_correction.base_record import BaseRecord

pytestmark = pytest.mark.django_db(transaction=True)


def test_a_full_weather_history_fits_the_slot_compute_budget(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    record_property: Callable[[str, object], None],
) -> None:
    from pyracast.forecast_method.contract import Member, MeterHour
    from pyracast.method_forecasts import issue
    from pyracast.method_forecasts.runtime import deliver_method_issue
    from pyracast.plants.models import MethodIssue, ProductionObservation
    from pyracast.shared_correction.centre_version import centre_forecast
    from tests.support.centre_weather import keep_history
    from tests.support.clouded_morning import SITE

    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    recorded_access(monkeypatch, settings)
    weather_transport(monkeypatch)
    captured: list[MethodInput] = []

    def capture(version: str, record: BaseRecord, *asked: Any, **options: Any) -> DayForecast:
        captured.append(record.inputs)
        return centre_forecast(version, record, *asked, **options)

    monkeypatch.setattr(issue, "centre_forecast", capture)
    history_days = 395
    slot_day = HISTORY_FROM + timedelta(days=history_days)
    slot = datetime.combine(slot_day, SLOT.timetz())
    known_at = slot - timedelta(hours=1)
    start, _ = local_day_bounds(HISTORY_FROM, system.region.timezone)
    meter = tuple(
        MeterHour(start + timedelta(hours=index), 30.0 if 9 <= index % 24 < 15 else 0.0)
        for index in range(history_days * 24)
    )
    configuration_id = plant.current_configuration_id
    assert configuration_id is not None
    monkeypatch.setattr(timezone, "now", lambda: known_at)
    ProductionObservation.objects.bulk_create(
        [
            ProductionObservation(
                plant=plant,
                configuration_id=configuration_id,
                measurement_basis="net_export",
                starts_at=hour.start,
                ends_at=hour.start + timedelta(hours=1),
                energy_mwh=hour.energy_mwh,
                source="plant meter",
                recorded_by=system.member,
            )
            for hour in meter
        ],
        batch_size=500,
    )
    for member in Member:
        runs: list[HostedRun] = []
        for offset in range(history_days):
            day = HISTORY_FROM + timedelta(days=offset)
            midnight = datetime.combine(day, time.min, UTC)
            cycles = (0, 18) if member in (Member.AIFS025, Member.IFS025) else (0,)
            for cycle in cycles:
                start = midnight + timedelta(hours=cycle)
                runs.append(
                    HostedRun(
                        model=member.value,
                        kind="single_run",
                        first_hour=start,
                        run_time=start,
                        hour_count=72,
                        latitude=39,
                        longitude=35,
                        mode="paid",
                        cell_latitude=39,
                        cell_longitude=35,
                        elevation_m=1000,
                        ghi=[400.0] * 72,
                        dni=[500.0] * 72,
                        dhi=[100.0] * 72,
                        temperature_2m=[15.0] * 72,
                        wind_speed_10m=[2.0] * 72,
                        request={},
                        fetched_at=known_at,
                        sha256="0" * 64,
                    )
                )
        seed_hosted_runs(runs, batch_size=150)

    keep_history(SITE, HISTORY_FROM, slot_day)
    monkeypatch.setattr(timezone, "now", lambda: slot)
    job = pending_slot(plant, slot)
    tracemalloc.start()
    started = perf_counter()
    try:
        deliver_method_issue(job.pk)
        seconds = perf_counter() - started
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    record_property("compute_seconds", seconds)
    record_property("tracemalloc_peak_bytes", peak)
    assert seconds < 90
    assert peak < 350_000_000
    saved = list(MethodIssue.objects.filter(plant=plant).order_by("target_date"))
    assert [row.target_date for row in saved] == [
        slot_day + timedelta(days=offset) for offset in range(3)
    ]
    for row in saved:
        assert (row.status, row.version) == ("issued", issue.SERVED[0].version)
        assert row.payloads
    assert {inputs.target_days for inputs in captured} == {
        (slot_day + timedelta(days=1), slot_day + timedelta(days=2)),
        (slot_day,),
    }
    assert all(inputs.meter == meter for inputs in captured)
