from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier

import httpx
import pytest
from django.db import connection, connections, transaction
from django.test.utils import CaptureQueriesContext

from pyracast.hosted_weather import store
from pyracast.hosted_weather.contracts import evidence_values
from pyracast.hosted_weather.fetching import fetch_history_item
from pyracast.hosted_weather.models import HostedRun, HostedRunAvailability, HostedRunEvidence
from pyracast.hosted_weather.plan import HistoryItem
from pyracast.hosted_weather.selection import evaluate_held_weather
from pyracast.hosted_weather.store import (
    WHOLE_SEARCH_INTERVAL,
    publish_availability,
    reconcile_pending_availability,
    store_series,
)
from pyracast.method_forecasts.weather_history_reconcile import reconcile_weather_availability
from pyracast.openmeteo.access import Mode, access_for
from pyracast.openmeteo.series import HourWindow, Model, ModelSeries
from tests.support.hosted_weather import POINT, RUN
from tests.support.weather_acquisitions import AT, LATER, START, grid_run
from tests.support.weather_loads import weather_answer

pytestmark = pytest.mark.django_db(transaction=True)
HOUR = timedelta(hours=1)


@pytest.fixture
def exchange() -> tuple[HistoryItem, ModelSeries]:
    item = HistoryItem(Model.ICON_GLOBAL, "single_run", RUN, HourWindow(RUN, RUN + 72 * HOUR))
    times = iter([RUN + 6 * HOUR, RUN + 7 * HOUR])
    series = fetch_history_item(
        item,
        access_for("", production=False),
        POINT,
        now=lambda: next(times),
        transport=httpx.MockTransport(weather_answer),
    )
    return item, series


def test_rollback_leaves_no_weather_or_publication(
    exchange: tuple[HistoryItem, ModelSeries],
) -> None:
    with transaction.atomic():
        assert store_series(*exchange, POINT) == "stored"
        assert HostedRunEvidence.objects.count() == 1
        assert not publish_availability(HostedRun.objects.get().pk)
        transaction.set_rollback(True)
    assert not HostedRun.objects.exists()
    assert not HostedRunEvidence.objects.exists()
    assert not HostedRunAvailability.objects.exists()


def test_publication_recovers_only_after_reading_committed_evidence(
    exchange: tuple[HistoryItem, ModelSeries], caplog: pytest.LogCaptureFixture
) -> None:
    item, _ = exchange

    def fail() -> datetime:
        raise RuntimeError("publication interrupted")

    def ready(at: datetime) -> bool:
        held = evaluate_held_weather(
            POINT, Mode.FREE, {item: (RUN.date(),)}, zone="Europe/Istanbul", cutoff=at
        )[item]
        assert not held.buyable(at)
        return held.ready

    assert store_series(*exchange, POINT, clock=fail) == "stored"
    assert "publication interrupted" in caplog.text
    row = HostedRun.objects.get()
    assert row.fetched_at == RUN + 6 * HOUR
    assert row.evidence.received_at == RUN + 7 * HOUR
    assert not ready(RUN + 9 * HOUR)
    with CaptureQueriesContext(connection) as queries:

        def sampled() -> datetime:
            assert "hosted_weather_hostedrunevidence" in queries[-1]["sql"]
            return RUN + 9 * HOUR

        assert reconcile_weather_availability(clock=sampled) == 1
    assert not ready(RUN + 8 * HOUR)
    assert ready(RUN + 9 * HOUR)
    assert not publish_availability(row.pk, clock=fail)
    assert reconcile_weather_availability(clock=fail) == 0


def test_receipt_is_a_lower_bound_even_when_the_clock_moves_back(
    exchange: tuple[HistoryItem, ModelSeries],
) -> None:
    assert store_series(*exchange, POINT, clock=lambda: RUN) == "stored"
    assert HostedRunAvailability.objects.get().available_at == RUN + 7 * HOUR


class Uptime:
    def __init__(self) -> None:
        self.seconds = 0.0

    def __call__(self) -> float:
        return self.seconds


@pytest.fixture
def uptime(monkeypatch: pytest.MonkeyPatch) -> Uptime:
    """A dispatcher that has just started and looks at the two newest runs in a cycle."""
    clock = Uptime()
    monkeypatch.setattr(store, "monotonic", clock)
    monkeypatch.setattr(store, "_whole_search", store._WholeSearch())
    monkeypatch.setattr(store, "NEWEST_RUNS", 2)
    return clock


def _left_behind(day: int, monkeypatch: pytest.MonkeyPatch) -> int:
    """A run whose process ended between saving it and publishing it."""
    with monkeypatch.context() as patched:
        patched.setattr(store, "publish_availability", lambda *_args, **_kwargs: False)
        return grid_run(START + day * 24 * HOUR, fetched_at=AT).pk


def _published() -> set[int]:
    return set(HostedRunAvailability.objects.values_list("run_id", flat=True))


def test_a_cycle_publishes_a_new_run_and_the_hourly_search_an_old_one(
    uptime: Uptime, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert reconcile_pending_availability() == 0
    old = _left_behind(0, monkeypatch)
    grid_run(START + 24 * HOUR, fetched_at=AT)
    new = _left_behind(2, monkeypatch)

    uptime.seconds = WHOLE_SEARCH_INTERVAL.total_seconds() - 1
    assert reconcile_pending_availability(clock=lambda: LATER) == 1
    assert new in _published()
    assert old not in _published()

    uptime.seconds += 1
    assert reconcile_pending_availability(clock=lambda: LATER) == 1
    assert old in _published()


def test_a_new_process_searches_everything_until_nothing_is_left(
    uptime: Uptime, monkeypatch: pytest.MonkeyPatch
) -> None:
    waiting = [_left_behind(day, monkeypatch) for day in range(5)]
    with transaction.atomic():
        assert reconcile_pending_availability() == 0
    for done in (2, 4, 5):
        reconcile_pending_availability(limit=2)
        assert _published() == set(waiting[:done])


def test_an_ordinary_cycle_does_not_read_the_runs(uptime: Uptime) -> None:
    grid_run(START, fetched_at=AT)
    reconcile_pending_availability()
    with CaptureQueriesContext(connection) as queries:
        assert reconcile_pending_availability() == 0
    assert len(queries) == 1
    assert '"hosted_weather_hostedrunevidence"' in queries[0]["sql"]
    assert '"hosted_weather_hostedrun"' not in queries[0]["sql"]


def test_a_run_without_a_receipt_is_available_from_its_fetch_at_the_earliest() -> None:
    run = grid_run(START, fetched_at=AT)
    legacy = HostedRun.objects.get(pk=run.pk)
    legacy.pk = None
    legacy.version = 2
    legacy.save(force_insert=True)
    HostedRunEvidence.objects.create(run=legacy, **evidence_values(legacy, received_at=None))
    assert reconcile_pending_availability(clock=lambda: AT - HOUR) == 1
    assert HostedRunAvailability.objects.get(run=legacy).available_at == AT


def test_two_processes_publish_a_run_once(uptime: Uptime, monkeypatch: pytest.MonkeyPatch) -> None:
    run = _left_behind(0, monkeypatch)
    both_found_it = Barrier(2, timeout=10)

    def sampled() -> datetime:
        both_found_it.wait()
        return LATER

    def process() -> int:
        try:
            return reconcile_pending_availability(clock=sampled)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        counts = [pool.submit(process) for _ in range(2)]
        assert [count.result() for count in counts] == [1, 1]
    assert HostedRunAvailability.objects.get().run_id == run
# Run once beside this change.
