from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest

from pyracast.calculation import calculate
from pyracast.connections.contracts import ProviderData
from pyracast.connections.models import ProviderAccount, SiteBinding
from pyracast.forecasts.models import CollectionJob, ForecastResult, ForecastSnapshot
from pyracast.forecasts.projections import prepare_daily_payloads
from pyracast.intervals import NormalizedInterval
from tests.support.domain import NOW, FakeAdapter, make_system, with_provider_site
from tests.support.jobs import collect


def source_data() -> ProviderData:
    return ProviderData(
        {},
        NormalizedInterval.from_rows(
            [
                {
                    "start": (NOW + timedelta(hours=hour)).isoformat(),
                    "end": (NOW + timedelta(hours=hour + 1)).isoformat(),
                    "power_kw": 0.5,
                }
                for hour in range(72)
            ]
        ),
        collected_at=NOW,
    )


def saved_snapshot() -> ForecastSnapshot:
    binding = SiteBinding(
        pk=1,
        region_id=1,
        provider_account=ProviderAccount(provider="fixture"),
        region_revision=1,
        capacity_kw=1,
        capacity_semantics_verified=True,
        latitude=37.80375,
        longitude=34.460913,
        timezone="Europe/Istanbul",
    )
    snapshot = ForecastSnapshot(binding=binding, collected_at=NOW, source_kind="forecast")
    target = date(2026, 11, 10)
    data = source_data()
    payload = calculate(binding, target, data)
    ForecastResult(
        snapshot=snapshot,
        payload=payload,
        daily_payloads=prepare_daily_payloads(binding, target, data, calculate, payload),
        published_at=NOW,
    )
    return snapshot


def test_supplemental_failure_preserves_other_days_and_bounds_the_horizon() -> None:
    snapshot = saved_snapshot()
    data = source_data()
    data = replace(
        data,
        intervals=(
            *data.intervals,
            NormalizedInterval(NOW, NOW, None),
            NormalizedInterval(NOW + timedelta(days=30), NOW + timedelta(days=31), None),
        ),
    )

    def project(binding: SiteBinding, day: date, data: ProviderData) -> dict[str, object]:
        if day == date(2026, 11, 11):
            raise ValueError("One day cannot be calculated.")
        return {"local_date": day.isoformat()}

    results = prepare_daily_payloads(
        snapshot.binding,
        date(2026, 11, 10),
        data,
        project,
        snapshot.forecastresult.payload,
    )
    assert set(results) == {"2026-11-09", "2026-11-10"}
    assert results["2026-11-10"]["energy_kwh_m2"] == 12
    assert prepare_daily_payloads(
        snapshot.binding, date(2026, 11, 10), ProviderData({}, ()), project, {}
    ) == {"2026-11-10": {}}


def test_spring_clock_change_still_prepares_only_three_local_dates() -> None:
    snapshot = saved_snapshot()
    snapshot.binding.timezone = "Europe/London"
    start = datetime(2026, 3, 27, 23, 30, tzinfo=UTC)
    data = ProviderData(
        {},
        NormalizedInterval.from_rows(
            [{"start": start.isoformat(), "end": (start + timedelta(hours=72)).isoformat()}]
        ),
        collected_at=start,
    )

    def project(binding: SiteBinding, day: date, data: ProviderData) -> dict[str, object]:
        return {"local_date": day.isoformat()}

    results = prepare_daily_payloads(snapshot.binding, date(2026, 3, 28), data, project, {})
    assert set(results) == {"2026-03-27", "2026-03-28", "2026-03-29"}


@pytest.mark.django_db(transaction=True)
def test_collection_publishes_supplemental_days_atomically() -> None:
    with_provider_site(make_system(approved=True))
    job = CollectionJob.objects.get()

    class Adapter(FakeAdapter):
        def fetch(self, binding: SiteBinding, target_date: object) -> ProviderData:
            return source_data()

    assert collect(job.pk, Adapter(), calculate, NOW)
    snapshot = ForecastSnapshot.objects.get()
    result = snapshot.forecastresult.daily_payloads.get(
        (job.target_date + timedelta(days=1)).isoformat()
    )
    assert result is not None
    assert result["energy_kwh_m2"] == 12
    assert ForecastResult.objects.get().payload["local_date"] == job.target_date.isoformat()
    assert not collect(job.pk, Adapter(), calculate, NOW)
    assert ForecastResult.objects.count() == 1


@pytest.mark.django_db(transaction=True)
def test_supplemental_solver_crash_does_not_discard_the_valid_target_day() -> None:
    with_provider_site(make_system(approved=True))
    job = CollectionJob.objects.get()

    class Adapter(FakeAdapter):
        def fetch(self, binding: SiteBinding, target_date: object) -> ProviderData:
            return source_data()

    def project(binding: SiteBinding, target: date, data: ProviderData) -> dict[str, object]:
        if target == job.target_date + timedelta(days=1):
            raise RuntimeError("An unexpected numerical model failure.")
        return calculate(binding, target, data)

    assert collect(job.pk, Adapter(), project, NOW)
    snapshot = ForecastSnapshot.objects.get()
    result = snapshot.forecastresult.daily_payloads[job.target_date.isoformat()]
    assert result is not None
    assert result["energy_kwh_m2"] == 12
    assert (
        snapshot.forecastresult.daily_payloads.get(
            (job.target_date + timedelta(days=1)).isoformat()
        )
        is None
    )
