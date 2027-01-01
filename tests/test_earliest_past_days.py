"""PostgreSQL tests: the past days before the weather services have named runs of all models."""

from datetime import UTC, date, datetime

import pytest
from django.conf import LazySettings

from pyracast.hosted_weather.models import (
    HostedRun,
    WeatherArchiveFloor,
    WeatherExtensionSpan,
    WeatherFeed,
    WeatherPointSpend,
    WeatherService,
)
from pyracast.method_forecasts.renewal_inputs import earliest_weather_is_in
from pyracast.method_forecasts.weather_extension_discovery import admit_extension_spans
from pyracast.method_forecasts.weather_extension_estimate import estimate_point_weather
from pyracast.method_forecasts.weather_feeds import point_fields
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.public_store.child import NOT_READY, HeldSteps
from pyracast.openmeteo.series import Model
from pyracast.plants.models import PlantMethodFacts
from pyracast.weather_centres.runs import Run, Source
from tests.support.country_weather import keep_country_run
from tests.support.weather_loads import (
    AS_OF,
    DAY,
    EVENING_MODELS,
    HOUR,
    MIDNIGHT_MODELS,
    WeatherKey,
    WeatherScenario,
    midnight,
    read_by_one_reader,
    request_key,
    seed_facts,
    seed_held,
    weather_feed,
)
from tests.support.weather_loads import weather as weather

pytestmark = pytest.mark.django_db(transaction=True)
# A plant that produces since then reads few of the days.
FIRST = date(2026, 3, 30)
NAMED = datetime(2026, 4, 2, tzinfo=UTC)
LEAD_DAYS = [FIRST + offset * DAY for offset in range(4)]
COPIED = [
    Run(source, midnight(FIRST - 2 * DAY) + offset * DAY + hour * HOUR)
    for offset in range(5)
    for hour in (0, 18)
    for source in (Source.IFS, Source.AIFS)
]


@pytest.fixture
def past() -> str:
    return "all"


@pytest.fixture
def feed(weather: WeatherScenario, settings: LazySettings, past: str) -> WeatherFeed:
    """A point whose entry is complete, with all that it learnt from until now."""
    settings.PYRACAST_WEATHERNEXT_PAST = past
    WeatherService.objects.filter(mode="paid").update(in_use=False)
    # As the migration writes them; the tests before this one emptied the table.
    for model in (Model.ICON_GLOBAL, Model.GFS_GLOBAL):
        WeatherArchiveFloor.objects.get_or_create(
            mode="paid",
            model=model,
            kind="fixed_48h",
            defaults={
                "status": "verified",
                "floor_utc": date(2026, 1, 1),
                "verified_at": AS_OF,
                "evidence_kind": "archive_audit",
                "evidence_reference": "verified-archive",
            },
        )
    plant = weather.plant(first=FIRST, production_start=FIRST)
    feed = weather_feed(
        plant,
        recent_entry_complete_at=AS_OF,
        entry_complete_at=AS_OF,
        next_work_at=AS_OF + 30 * DAY,
    )
    seed_facts(weather, plant, FIRST)
    seed_held(
        plant,
        [
            WeatherKey(model, midnight(FIRST + offset * DAY), "fixed_24h")
            for offset in range(-1, 6)
            for model in MIDNIGHT_MODELS
        ],
    )
    return feed


def _copied_runs() -> set[tuple[str, datetime]]:
    rows = HostedRun.objects.filter(kind="single_run", first_hour__lt=NAMED)
    return set(rows.values_list("model", "first_hour"))


def test_two_days_lead_is_asked_for_and_ecmwf_comes_from_our_copy_once_it_is_whole(
    weather: WeatherScenario, feed: WeatherFeed
) -> None:
    *most, last = COPIED
    for run in most:
        keep_country_run(run)
    steps: dict[tuple[Model, datetime], HeldSteps] = {}
    readers = read_by_one_reader(weather.monkeypatch, held=steps)
    weather.reconcile()
    span = WeatherExtensionSpan.objects.get()
    assert (span.first_day, span.until_day) == (FIRST, date(2026, 4, 4))
    assert estimate_point_weather(point_fields(feed), AS_OF).marginal_calls == 2

    weather.slice(feed.pk)
    asked = [request_key(request) for _, request in weather.requests]
    assert {(key.model, key.kind) for key in asked} == {
        (Model.ICON_GLOBAL, "fixed_48h"),
        (Model.GFS_GLOBAL, "fixed_48h"),
    }
    # Each asks for its four days in one call.
    assert len(asked) == 2
    lead = HostedRun.objects.filter(kind="fixed_48h")
    assert set(lead.values_list("model", "first_hour")) == {
        (key.model, midnight(day)) for key in asked for day in LEAD_DAYS
    }
    assert not readers
    spend = WeatherPointSpend.objects.get()
    assert (spend.extension_complete_at, spend.extension_failures) == (None, 0)
    assert spend.extension_next_work_at == weather.clock.now + HOUR

    keep_country_run(last)
    weather.clock.advance(HOUR)
    # What is read from our own files is no call.
    assert estimate_point_weather(point_fields(feed), weather.clock.now).marginal_calls == 0
    weather.slice(feed.pk)
    assert len(weather.requests) == 2
    assert _copied_runs() == {
        (model, run.starts_at)
        for run in COPIED
        for model in EVENING_MODELS
        if (model == Model.ECMWF_IFS025) == (run.source == Source.IFS)
    }
    assert set(steps) == _copied_runs()
    spend.refresh_from_db()
    assert spend.extension_complete_at


def test_a_point_that_an_earlier_release_called_complete_asks_for_the_runs_of_our_copy(
    weather: WeatherScenario, feed: WeatherFeed
) -> None:
    read_by_one_reader(weather.monkeypatch)
    facts = PlantMethodFacts.objects.get()
    spends = WeatherPointSpend.objects.all()
    weather.reconcile()
    weather.slice(feed.pk)
    assert spends.get().extension_complete_at is None
    # Installed again for a while, it knows nothing of them.
    spends.update(extension_complete_at=weather.clock.now, extension_next_work_at=None)
    assert not earliest_weather_is_in(facts, FIRST)

    weather.reconcile()
    spend = spends.get()
    assert spend.extension_complete_at is None
    assert spend.extension_next_work_at
    for run in COPIED:
        keep_country_run(run)
    weather.clock.advance(HOUR)
    weather.slice(feed.pk)
    assert earliest_weather_is_in(facts, FIRST)
    complete = spends.get()
    weather.reconcile()
    assert spends.get() == complete
    assert spends.get().extension_revision == complete.extension_revision


def test_a_complete_point_that_reads_no_run_of_our_copy_is_left_alone(
    weather: WeatherScenario, feed: WeatherFeed
) -> None:
    point, spans = point_fields(feed), [(date(2025, 11, 1), date(2025, 12, 1))]
    WeatherExtensionSpan.objects.all().delete()
    assert admit_extension_spans(point, spans, AS_OF)
    WeatherPointSpend.objects.update(extension_complete_at=AS_OF)
    assert not admit_extension_spans(point, spans, AS_OF + DAY)
    assert WeatherPointSpend.objects.get().extension_complete_at == AS_OF


def test_a_run_that_cannot_be_read_from_our_copy_is_never_asked_of_a_service(
    weather: WeatherScenario, feed: WeatherFeed
) -> None:
    for run in COPIED:
        keep_country_run(run)

    def lost(*_: object) -> dict[str, object]:
        raise OpenMeteoError(NOT_READY, retryable=True)

    readers = read_by_one_reader(weather.monkeypatch, lost)
    weather.reconcile()
    weather.slice(feed.pk)
    assert readers
    assert {request_key(request).kind for _, request in weather.requests} == {"fixed_48h"}
    assert not _copied_runs()
    spend = WeatherPointSpend.objects.get()
    assert (spend.extension_status, spend.extension_complete_at) == ("active", None)
    assert spend.extension_next_work_at


@pytest.mark.parametrize("past", ["", "read"])
def test_before_the_whole_archive_a_point_asks_for_nothing_of_it(
    weather: WeatherScenario, feed: WeatherFeed
) -> None:
    weather.reconcile()
    assert not WeatherExtensionSpan.objects.exists()
    assert not weather.publish_weather()


@pytest.mark.parametrize("road", ["free", "paid"])
def test_without_the_store_the_runs_of_our_copy_still_ask_no_service(
    weather: WeatherScenario, feed: WeatherFeed, road: str
) -> None:
    for run in COPIED:
        keep_country_run(run)
    WeatherService.objects.update(in_use=False)
    WeatherService.objects.filter(mode=road).update(in_use=True)
    weather.reconcile()
    weather.slice(feed.pk)
    assert {request_key(request).kind for _, request in weather.requests} == {"fixed_48h"}
    assert WeatherPointSpend.objects.get().extension_complete_at is None
