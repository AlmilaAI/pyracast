from datetime import date, datetime, timedelta
from typing import Any

import pytest

from pyracast.forecasts.history import select_actual_snapshot
from pyracast.forecasts.models import ForecastSnapshot
from pyracast.local_time import local_day_bounds
from pyracast.regions.models import Region
from tests.support.domain import NOW, ProviderSystem
from tests.support.invariants import stored_again
from tests.support.plant_operations import (
    make_provider_plant,
    snapshot_for,
)

pytestmark = pytest.mark.django_db(transaction=True)
DAY = date(2026, 11, 8)


def actuals(
    system: ProviderSystem, *, acquired: datetime = NOW - timedelta(hours=1)
) -> ForecastSnapshot:
    snapshot = snapshot_for(system, DAY, collected_at=acquired, source_kind="estimated_actuals")
    start, end = local_day_bounds(DAY, system.binding.timezone)
    snapshot.available_at = acquired
    snapshot.coverage_start, snapshot.coverage_end = start, end
    snapshot.save()
    snapshot.job.status = "succeeded"
    snapshot.job.save(update_fields=["status"])
    return snapshot


@pytest.mark.parametrize(
    "changes",
    [
        {"collected_at": NOW + timedelta(seconds=1)},
        {"available_at": NOW + timedelta(seconds=1)},
        {"issued_at": NOW + timedelta(seconds=1)},
        {"collected_at": datetime(2026, 11, 7, tzinfo=NOW.tzinfo)},
        {"coverage_start": NOW, "coverage_end": NOW + timedelta(minutes=30)},
        {
            "coverage_start": datetime(2026, 11, 6, tzinfo=NOW.tzinfo),
            "coverage_end": datetime(2026, 11, 7, tzinfo=NOW.tzinfo),
        },
        {"source_kind": "forecast"},
        {"available_at": None},
    ],
)
def test_history_selection_excludes_unavailable_or_unmatched_revisions(
    monkeypatch: pytest.MonkeyPatch, changes: dict[str, Any]
) -> None:
    system, _ = make_provider_plant(monkeypatch)
    original = actuals(system, acquired=NOW - timedelta(hours=2))
    changed = actuals(system)
    stored_again(ForecastSnapshot.objects.get(pk=changed.pk), **changes)
    selected = select_actual_snapshot(system.binding, DAY, NOW)
    assert selected is not None
    assert selected.pk == original.pk


def test_history_selection_keeps_acquisition_and_publication_cutoffs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _ = make_provider_plant(monkeypatch)
    first = actuals(system, acquired=NOW - timedelta(hours=2))
    second = actuals(system)
    second.available_at = NOW
    second.issued_at = NOW - timedelta(hours=1)
    stored_again(second)
    assert select_actual_snapshot(system.binding, DAY, NOW) == second
    assert select_actual_snapshot(system.binding, DAY, NOW - timedelta(minutes=1)) == first
    second.job.status = "stale"
    second.job.save()
    assert select_actual_snapshot(system.binding, DAY, NOW) == first
    Region.objects.filter(pk=system.region.pk).update(status="suspended")
    assert select_actual_snapshot(system.binding, DAY, NOW) == first


def test_history_selection_preserves_complete_day_when_newer_rolling_window_is_partial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _ = make_provider_plant(monkeypatch)
    complete = actuals(system, acquired=NOW - timedelta(hours=2))
    partial = actuals(system)
    partial.normalized_intervals = partial.normalized_intervals[6:]
    stored_again(partial)
    assert select_actual_snapshot(system.binding, DAY, NOW) == complete
    complete.normalized_intervals = complete.normalized_intervals[:-6]
    stored_again(complete)
    assert select_actual_snapshot(system.binding, DAY, NOW) == partial
