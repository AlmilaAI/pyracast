from datetime import UTC, date, datetime, timedelta

import pytest

from pyracast.forecasts.faults import DamagedStoredDataError
from pyracast.forecasts.intraday import completed_actual_intervals, native_actual_snapshots
from pyracast.irradiance import local_day_bounds
from tests.support.invariants import stored_again
from tests.support.performance_history import estimated_actuals
from tests.support.plant_operations import make_provider_plant

pytestmark = pytest.mark.django_db(transaction=True)
DAY = date(2026, 11, 9)


@pytest.mark.parametrize("ineligible", ["collected", "available", "issued", "failed", "endpoint"])
def test_native_actuals_respect_knowledge_and_source_boundaries(
    monkeypatch: pytest.MonkeyPatch, ineligible: str
) -> None:
    system, _ = make_provider_plant(monkeypatch)
    start, end = local_day_bounds(DAY, system.binding.timezone)
    at = start + timedelta(hours=12)
    actual = estimated_actuals(system, DAY, 0.4, at - timedelta(minutes=1))
    if ineligible in {"collected", "available", "issued"}:
        setattr(actual, f"{ineligible}_at", at + timedelta(seconds=1))
        stored_again(actual)
    else:
        if ineligible == "failed":
            actual.job.status = "failed"
        else:
            actual.job.endpoint = "forecasts"
        actual.job.save()
    assert native_actual_snapshots(system.binding, start, end, at) == []


def test_interval_clipping_requires_the_native_actual_to_have_ended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _ = make_provider_plant(monkeypatch)
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    at = start + timedelta(minutes=30)
    actual = estimated_actuals(system, DAY, 0.4, at)
    row = {**actual.normalized_intervals[0], "source_snapshot_id": actual.pk}
    row["original_end"] = (at + timedelta(minutes=30)).isoformat()
    assert completed_actual_intervals([row], at) == ()
    assert completed_actual_intervals([row], datetime.fromisoformat(row["original_end"])) == (row,)


@pytest.mark.parametrize("power", [None, True, -1, float("inf"), 0.0])
def test_completed_actuals_keep_finite_nonnegative_numeric_power(power: object) -> None:
    start = datetime(2026, 11, 9, tzinfo=UTC)
    end = start + timedelta(minutes=30)
    row = {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "source_snapshot_id": 7,
        "power_kw": power,
    }
    assert completed_actual_intervals([row], end) == ((row,) if power == 0.0 else ())


@pytest.mark.parametrize(
    "bounds",
    [
        {"original_start": "2026-11-09T00:00:00"},
        {"original_end": "2026-11-09T00:30:00"},
        {"original_end": "2026-11-09T00:25:00Z"},
    ],
)
def test_completed_actuals_refuse_damaged_native_bounds(bounds: dict[str, str]) -> None:
    row = {
        "start": "2026-11-09T00:00:00Z",
        "end": "2026-11-09T00:30:00Z",
        "power_kw": 0.4,
        "source_snapshot_id": 7,
        **bounds,
    }
    with pytest.raises(DamagedStoredDataError) as failure:
        completed_actual_intervals([row], datetime(2026, 11, 9, 1, tzinfo=UTC))
    assert failure.value.identity == 7
    assert failure.value.fault == "ValueError"
