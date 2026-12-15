import re
from datetime import time, timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from pyracast.hosted_weather.contracts import contract_sha256
from pyracast.hosted_weather.models import HostedRun, HostedRunRecheck
from pyracast.method_forecasts.plan_replay import verified_plan_replays
from pyracast.method_forecasts.weather_history_planning import quote_weather_history
from pyracast.method_forecasts.weather_history_progress import weather_history_progress
from tests.support.hosted_weather import seed_hosted_runs
from tests.support.series_reads import SeriesReads, retrospective_plan_issue
from tests.support.series_reads import series_reads_fixture as series_reads_fixture
from tests.support.weather_loads import (
    ANNUAL_FLOOR,
    AS_OF,
    HOUR,
    WeatherScenario,
    complete_horizon,
    seed_held,
)
from tests.support.weather_loads import weather as weather

pytestmark = pytest.mark.django_db(transaction=True)


def _no_arrays(queries: CaptureQueriesContext) -> None:
    weather_reads = [q["sql"] for q in queries if 'FROM "hosted_weather_hostedrun"' in q["sql"]]
    assert len(weather_reads) == 1
    assert not re.search(r'"(ghi|dni|dhi|temperature_2m|wind_speed_10m)"', weather_reads[0])


def test_planning_a_year_of_young_versions_reads_one_summary_query(
    weather: WeatherScenario,
) -> None:
    plant = weather.plant(first=ANNUAL_FLOOR)
    weather.connect(plant)
    keys = complete_horizon(ANNUAL_FLOOR)
    seed_held(plant, keys)
    runs = list(HostedRun.objects.filter(kind="single_run"))
    for row in runs:
        row.pk = None
        row.version = 2
        row.fetched_at = min(row.first_hour + 6 * HOUR, AS_OF)
        row.dni[10] = None
    seed_hosted_runs(runs)
    with CaptureQueriesContext(connection) as queries:
        quote = quote_weather_history(plant, AS_OF)
    _no_arrays(queries)
    assert quote.total == quote.ready == len(keys)
    with CaptureQueriesContext(connection) as queries:
        progress = weather_history_progress(plant, AS_OF)
    _no_arrays(queries)
    assert progress.ready == quote.ready


def test_plan_comparison_checks_only_summaries(series_reads: SeriesReads) -> None:
    issues = {retrospective_plan_issue(series_reads, -i, time(8, 40)).pk for i in range(1, 5)}
    with CaptureQueriesContext(connection) as queries:
        verified = verified_plan_replays(series_reads.plant.pk, issues)
    assert verified.keys() == issues
    assert len(queries) == 2
    _no_arrays(queries)


def test_rechecks_never_cross_contracts(weather: WeatherScenario) -> None:
    plant = weather.plant(first=AS_OF.date() - timedelta(days=12))
    weather.connect(plant)
    before = quote_weather_history(plant, AS_OF)
    item = next(key for key in before.keys if key.kind == "single_run")
    receipt = HostedRunRecheck.objects.create(
        latitude=39,
        longitude=35,
        mode="paid",
        model=item.model,
        kind=item.kind,
        first_hour=item.window.start,
        contract_sha256="a" * 64,
        recorded_at=AS_OF,
        cause="mature_confirmed_absence",
        due_at=AS_OF + timedelta(days=30),
    )
    assert quote_weather_history(plant, AS_OF) == before
    receipt.contract_sha256 = contract_sha256("paid", item.model, item.kind)
    receipt.save()
    after = quote_weather_history(plant, AS_OF)
    assert after.keys == tuple(key for key in before.keys if key != item)
    assert after.awaiting_recheck == 1
    assert after.deferred_until == receipt.due_at


def test_settled_gaps_keep_the_ready_count_and_label_honest(weather: WeatherScenario) -> None:
    from django.utils.translation import override

    from pyracast.platform_admin.weather_history import preparation_label

    first = AS_OF.date() - timedelta(days=7)
    plant = weather.plant(first=first)
    weather.connect(plant)
    keys = complete_horizon(first)
    missing = next(
        key for key in keys if key.first_hour.date() == first and key.first_hour.hour == 0
    )
    seed_held(plant, keys - {missing})
    seed_held(plant, [missing], missing_hour=34)
    progress = weather_history_progress(plant, AS_OF)
    assert progress.ready + 1 == progress.total
    with override("en"):
        assert preparation_label(progress) == "Partial data"
    with override("tr"):
        assert preparation_label(progress) == "K\u0131smi veri"
    weather.reconcile()
    assert not weather.loads(plant).exists()
    assert not weather.requests
