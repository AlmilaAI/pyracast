from datetime import datetime, timedelta

import httpx
import pytest
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext

from pyracast.hosted_weather.fetching import fetch_history_item
from pyracast.hosted_weather.models import HostedRun, HostedRunAvailability, HostedRunEvidence
from pyracast.hosted_weather.plan import HistoryItem
from pyracast.hosted_weather.selection import evaluate_held_weather
from pyracast.hosted_weather.store import publish_availability, store_series
from pyracast.method_forecasts.weather_history_reconcile import reconcile_weather_availability
from pyracast.openmeteo.access import Mode, access_for
from pyracast.openmeteo.series import HourWindow, Model, ModelSeries
from tests.support.hosted_weather import POINT, RUN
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

        assert reconcile_weather_availability(RUN, clock=sampled) == 1
    assert not ready(RUN + 8 * HOUR)
    assert ready(RUN + 9 * HOUR)
    assert not publish_availability(row.pk, clock=fail)
    assert reconcile_weather_availability(clock=fail) == 0


def test_receipt_is_a_lower_bound_even_when_the_clock_moves_back(
    exchange: tuple[HistoryItem, ModelSeries],
) -> None:
    assert store_series(*exchange, POINT, clock=lambda: RUN) == "stored"
    assert HostedRunAvailability.objects.get().available_at == RUN + 7 * HOUR
