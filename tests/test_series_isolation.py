import json

import pytest

from tests.support.domain import NOW, with_provider_site
from tests.support.performance_history import activated_calibration, with_provider_archive
from tests.support.series_reads import HOUR, MEMBERS, SeriesReads, days_by_date, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)


def test_only_an_offered_issue_id_is_accepted_on_a_method_day(
    series_reads: SeriesReads,
) -> None:
    provider = with_provider_archive(series_reads)
    snapshot = provider.snapshot(1)
    issuance = series_reads.plant.forecastissuance_set.get(snapshot=snapshot)
    unoffered = {snapshot.pk, issuance.pk}
    issue = series_reads.issue(1, pk=min({1, 2, 3} - unoffered))
    assert issue.pk not in unoffered
    for identifier in unoffered:
        response = series_reads.client.get(
            series_reads.path("forecast"),
            {"date": local_day(1).isoformat(), "forecast_id": str(identifier)},
        )
        assert response.status_code == 400
        assert "forecast_id" in response.json()["fields"]
    shown = series_reads.forecast(1, forecast_id=issue.pk)
    assert shown["selection"]["mode"] == "manual"
    assert shown["selection"]["forecast_id"] == issue.pk


def test_active_calibration_does_not_change_the_issued_figures(
    series_reads: SeriesReads,
) -> None:
    provider = with_provider_archive(series_reads)
    provider.seed_readings()
    series_reads.issue(-1)
    forecast = series_reads.forecast(-1)
    assert forecast.get("issue") is not None
    comparison = series_reads.compare(-1, -1)
    days = days_by_date(series_reads)

    configuration = series_reads.plant.current_configuration
    assert configuration is not None
    activated_calibration(provider.system, configuration, 0.5, local_day(-20), NOW - HOUR)
    assert series_reads.forecast(-1) == forecast
    assert series_reads.compare(-1, -1) == comparison
    assert days_by_date(series_reads)[local_day(-1).isoformat()] == days[local_day(-1).isoformat()]


def test_active_calibration_leaves_a_live_issue_and_its_outage_scenario_unchanged(
    series_reads: SeriesReads,
) -> None:
    series_reads.issue(1)
    series_reads.outage()
    forecast = series_reads.forecast(1)
    assert forecast["issue"] is not None
    assert forecast["outage_scenario"]["status"] == "estimated"

    configuration = series_reads.plant.current_configuration
    assert configuration is not None
    activated_calibration(
        with_provider_site(series_reads.system), configuration, 0.5, local_day(-20), NOW - HOUR
    )
    updated = series_reads.forecast(1)
    assert updated["result"] == forecast["result"]
    assert updated["outage_scenario"] == forecast["outage_scenario"]


def test_customer_answers_never_name_the_weather_models(series_reads: SeriesReads) -> None:
    series_reads.issue(-1, frozen=True)
    series_reads.issue(0)
    series_reads.issue(1)
    series_reads.outage()
    series_reads.meter(-1)

    forecasts = [
        series_reads.forecast(offset, resolution)
        for offset in (-1, 0, 1)
        for resolution in (15, 60)
    ]
    days = series_reads.read("days")
    comparison = series_reads.compare(-1, -1)

    assert all(answer["issue"] is not None for answer in forecasts)
    assert all(answer["outage_scenario"] is not None for answer in forecasts)
    issued_days = {day["date"] for day in days["forecast"] if day["issue"] is not None}
    assert {local_day(offset).isoformat() for offset in (-1, 0, 1)} <= issued_days
    assert [day["forecast_slot_at"] is not None for day in comparison] == [True]
    body = json.dumps([forecasts, days, comparison])
    assert [name for name in MEMBERS if name in body] == []


def test_a_free_issue_supplies_no_customer_forecast(series_reads: SeriesReads) -> None:
    with_provider_archive(series_reads).snapshot(1)
    series_reads.issue(1, mode="free")

    forecast = series_reads.forecast(1)
    assert forecast["result"] is None
    assert forecast["issue"] is None
    day = days_by_date(series_reads)[local_day(1).isoformat()]
    assert day["rows"] == []
    assert day["issue"] is None
