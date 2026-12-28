import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from tests.support.invariants import stored_again
from tests.support.series_reads import SeriesReads, days_by_date, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)


def test_saved_day_uses_the_hourly_issue_and_its_issue_time(series_reads: SeriesReads) -> None:
    series_reads.issue(1)

    day = days_by_date(series_reads)[local_day(1).isoformat()]
    shown = series_reads.forecast(1)
    assert day.get("issue") is not None
    assert day["issue"] == shown["issue"]
    assert day["issue"]["issued_at"] == shown["issue"]["issued_at"]
    assert not {"source_kind", "collected_at"} & day.keys()
    assert all("sources" not in row for row in day["rows"])
    assert day["total_mwh"] == shown["result"]["daylight"]["energy_mwh"]
    assert [row["mwh"] for row in day["rows"]] == [
        row["energy_mwh"] for row in shown["result"]["intervals"]
    ]
    assert day["rule"] == "latest"


def test_saved_forecasts_fetch_issued_options_and_picks_once_per_range(
    series_reads: SeriesReads,
) -> None:
    for offset in range(-7, 3):
        series_reads.issue(offset)

    with CaptureQueriesContext(connection) as queries:
        days = series_reads.read("days")["forecast"]

    assert len(days) == 10
    assert all(day["issue"] is not None for day in days)
    statements = [query["sql"] for query in queries]
    assert sum('FROM "plants_methodissue"' in sql for sql in statements) == 2
    assert len(statements) <= 39


@pytest.mark.parametrize(
    "damaged_input", ["payload", "steps", "empty", "non_object", "missing_end", "reversed"]
)
def test_damaged_issue_refuses_only_its_day_and_logs_the_record(
    series_reads: SeriesReads, caplog: pytest.LogCaptureFixture, damaged_input: str
) -> None:
    issue = series_reads.issue(1, damage=damaged_input == "payload")
    series_reads.issue(2)
    if damaged_input == "steps":
        assert issue.steps is not None
        issue.steps[0]["power_mw"] = -1
        stored_again(issue)
        series_reads.outage()
    elif damaged_input != "payload":
        revision = series_reads.outage().revisions.get()
        assert issue.steps
        assert issue.inputs
        if damaged_input == "empty":
            issue.steps = []
        elif damaged_input == "non_object":
            issue.steps[0] = None
        elif damaged_input == "missing_end":
            del issue.steps[-1]["end"]
        else:
            issue.steps[-1]["end"] = issue.steps[0]["start"]
        stored_again(issue, inputs={**issue.inputs, "incident_revision_ids": [revision.pk]})

    series_reads.client.raise_request_exception = False
    response = series_reads.client.get(series_reads.path("days"))
    assert response.status_code == 200
    days = {day["date"]: day for day in response.json()["forecast"]}
    damaged, healthy = (days[local_day(offset).isoformat()] for offset in (1, 2))
    assert damaged["unavailable_reason"] == "calculation_out_of_range"
    assert damaged["rows"] == []
    assert damaged["issue"] is None
    assert healthy["issue"] is not None
    assert healthy["rows"]
    assert faults(caplog) == 1
    assert f"record=method_issue:{issue.pk}" in caplog.text
    caplog.clear()

    response = series_reads.client.get(
        series_reads.path("forecast"),
        {"date": local_day(1).isoformat(), "resolution_minutes": "60"},
    )
    assert response.status_code == 400
    assert response.json()["code"] == "calculation_out_of_range"
    assert faults(caplog) == 1
    assert f"record=method_issue:{issue.pk}" in caplog.text


def faults(caplog: pytest.LogCaptureFixture) -> int:
    return sum("forecast_read_fault" in record.getMessage() for record in caplog.records)
