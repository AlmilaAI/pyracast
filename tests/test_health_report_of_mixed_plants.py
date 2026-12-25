import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from pyracast.orchestration.delivery_health import CHECKS, delivery_health
from tests.support.domain import NOW
from tests.support.mixed_plants import RANKS, TROUBLES, mixed_plants

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])

ALARMS = {
    "forecast_version_broken": 3,
    "forecast_version_failed": 2,
    "market_response_changed": 2,
    "open_market_incidents": 3,
    "overdue_market_acquisitions": 360,
    "overdue_method_jobs": 3,
    "steps_waiting_for_platform_admin": 2,
    "weather_history_stopped": 3,
}
SILENT = {
    "forecast_version_failed": 1,
    "market_response_changed": 1,
    "open_market_incidents": 1,
    "steps_waiting_for_platform_admin": 1,
    "weather_history_stopped": 1,
}
INTERNAL = {
    "forecast_version_failed": 1,
    "market_response_changed": 1,
    "overdue_method_jobs": 1,
    "plants_not_forecast_yet": 5,
    "steps_waiting_for_platform_admin": 1,
}


def test_the_whole_report_over_plants_of_every_rank_and_trouble(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mixed_plants(monkeypatch, len(RANKS) * len(TROUBLES))

    with CaptureQueriesContext(connection) as queries:
        report = delivery_health(NOW)

    found = {**ALARMS, "plants_not_forecast_yet": 15}
    assert report.counts == {check.key: found.get(check.key, 0) for check in CHECKS}
    assert report.alarms == ALARMS
    assert report.silent_counts == {key: SILENT.get(key, 0) for key in report.silent_counts}
    assert report.internal_counts == {key: INTERNAL.get(key, 0) for key in report.internal_counts}
    assert SILENT.keys() <= report.silent_counts.keys()
    assert INTERNAL.keys() <= report.internal_counts.keys()

    # Who sees a plant is joined out of eight tables; planned again in every check, that made the
    # largest statement of the report slower to plan than to run.
    counting = max((query["sql"] for query in queries), key=len)
    assert "notifications_reminderrecipienttie" not in counting
# Run once beside this change.
