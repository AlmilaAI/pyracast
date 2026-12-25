import json

import pytest

from tests.support.openapi import components, validate
from tests.support.series_reads import SeriesReads, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture


@pytest.mark.django_db(transaction=True)
def test_comparison_issued_and_unavailable_days_match_the_schema(series_reads: SeriesReads) -> None:
    series_reads.issue(-1)
    series_reads.meter(-2)
    series_reads.meter(-1)
    response = series_reads.read(
        "performance", start_date=local_day(-2).isoformat(), end_date=local_day(-1).isoformat()
    )
    assert response["compared_days"] == 1
    assert validate("PerformanceOutput", response) == []


def test_the_comparison_schema_types_reasons_without_exposing_selection_rules() -> None:
    schemas = components()
    day = schemas["PerformanceDay"]["properties"]
    reasons = schemas[day["reason"]["oneOf"][0]["$ref"].rsplit("/", 1)[1]]["enum"]
    assert set(reasons) == {
        "forecast_not_available",
        "no_forecast_at_time",
        "no_forecast_before_1530",
        "invalid_forecast_data",
        "incomplete_or_invalid_day",
        "production_not_in_yet",
        "outage_impact_unknown",
        "full_outage",
        "curtailed",
    }
    assert "rule" not in day


def test_forecast_schema_declares_freshness_and_typed_payloads() -> None:
    schemas = components()
    properties = schemas["PlantForecastOutput"]["properties"]
    freshness = schemas[properties["freshness"]["$ref"].rsplit("/", 1)[1]]["enum"]
    assert set(freshness) == {"fresh", "stale", "missing", "archived"}
    stale = properties["stale_reason"]["oneOf"][0]["$ref"].rsplit("/", 1)[1]
    assert schemas[stale]["enum"] == ["collection_overdue"]
    for field, typed in (("result", "PlantForecastResult"), ("outage_scenario", "OutageScenario")):
        assert f"#/components/schemas/{typed}" in json.dumps(properties[field]), field
# Run once beside this change.
