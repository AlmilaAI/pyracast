import json

import pytest

from tests.support.series_reads import MEMBERS, SeriesReads, days_by_date, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)


def test_only_an_offered_issue_id_is_accepted_on_a_method_day(
    series_reads: SeriesReads,
) -> None:
    unoffered = series_reads.issue(0)
    issue = series_reads.issue(1)
    response = series_reads.client.get(
        series_reads.path("forecast"),
        {"date": local_day(1).isoformat(), "forecast_id": str(unoffered.pk)},
    )
    assert response.status_code == 400
    assert "forecast_id" in response.json()["fields"]
    shown = series_reads.forecast(1, forecast_id=issue.pk)
    assert shown["selection"]["mode"] == "manual"
    assert shown["selection"]["forecast_id"] == issue.pk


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
    series_reads.issue(1, mode="free")

    forecast = series_reads.forecast(1)
    assert forecast["result"] is None
    assert forecast["issue"] is None
    day = days_by_date(series_reads)[local_day(1).isoformat()]
    assert day["rows"] == []
    assert day["issue"] is None
# Run once beside this change.
