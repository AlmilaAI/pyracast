"""PostgreSQL tests: the past days before the weather services have named runs of all models."""

from datetime import UTC, date, datetime
from typing import Literal, cast

import pytest
from django.conf import LazySettings

from pyracast.background.deadlines import LAST_REQUEST_START
from pyracast.hosted_weather.models import (
    HISTORY_NO_DATA_THRESHOLD,
    HostedRun,
    WeatherArchiveFloor,
    WeatherExtensionSpan,
    WeatherFeed,
    WeatherHistorySettings,
    WeatherPointSpend,
    WeatherService,
)
from pyracast.hosted_weather.rechecks import MAX_FAILURES
from pyracast.method_forecasts.renewal_inputs import (
    earliest_weather_is_in,
    waiting_for_earlier_weather,
)
from pyracast.method_forecasts.weather_extension_discovery import admit_extension_spans
from pyracast.method_forecasts.weather_extension_estimate import estimate_point_weather
from pyracast.method_forecasts.weather_feeds import point_fields
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.public_store.child import (
    HELD_UNUSABLE,
    NOT_READY,
    RUNS_SIDE_BY_SIDE,
    HeldSteps,
)
from pyracast.openmeteo.series import Model, Point
from pyracast.plants.models import Plant, PlantMethodFacts
from pyracast.weather_centres.country_runs import COUNTS_AS_MISSING_AFTER
from pyracast.weather_centres.models import CountryRun
from pyracast.weather_centres.runs import Run, Source
from tests.support.country_weather import keep_country_run, read_again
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
    stored_payload,
    weather_feed,
)
from tests.support.weather_loads import weather as weather

pytestmark = pytest.mark.django_db(transaction=True)
# A plant that produces since then reads few of the days.
FIRST = date(2026, 3, 30)
NAMED = datetime(2026, 4, 2, tzinfo=UTC)
LEAD_DAYS = [FIRST + offset * DAY for offset in range(4)]
LEADS = [
    WeatherKey(model, midnight(day), "fixed_48h")
    for model in (Model.ICON_GLOBAL, Model.GFS_GLOBAL)
    for day in LEAD_DAYS
]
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
def place() -> tuple[float, float]:
    return 39, 35


@pytest.fixture
def feed(
    weather: WeatherScenario, settings: LazySettings, past: str, place: tuple[float, float]
) -> WeatherFeed:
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
    latitude, longitude = place
    plant = weather.plant(
        latitude=latitude, longitude=longitude, first=FIRST, production_start=FIRST
    )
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
    # Installed again while part of them is in, it knows nothing of the rest.
    seed_held(facts.plant, [WeatherKey(Model.ECMWF_IFS025, midnight(FIRST))])
    spends.update(extension_complete_at=weather.clock.now, extension_next_work_at=None)
    assert not earliest_weather_is_in(facts, FIRST)

    weather.reconcile()
    spend = spends.get()
    assert spend.extension_complete_at is None
    assert spend.extension_next_work_at
    weather.slice(feed.pk)
    assert spends.get().extension_complete_at is None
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


def _lacks(run: Run, failures: int) -> None:
    CountryRun.objects.create(
        source=run.source, starts_at=run.starts_at, next_ask_at=AS_OF + 7 * DAY, failures=failures
    )


def test_a_run_that_our_copy_cannot_get_holds_nothing_back(
    weather: WeatherScenario, feed: WeatherFeed
) -> None:
    lacking, *others = COPIED
    for run in others:
        keep_country_run(run)
    _lacks(lacking, COUNTS_AS_MISSING_AFTER - 1)
    read_by_one_reader(weather.monkeypatch)
    facts = PlantMethodFacts.objects.get()
    weather.reconcile()
    weather.slice(feed.pk)
    assert not _copied_runs()
    assert waiting_for_earlier_weather((facts.plant_id,), weather.clock.now)

    CountryRun.objects.filter(content=None).update(failures=COUNTS_AS_MISSING_AFTER)
    weather.clock.advance(HOUR)
    estimate = estimate_point_weather(point_fields(feed), weather.clock.now)
    assert (estimate.marginal_calls, estimate.days_permanent_gap) == (0, 1)
    weather.slice(feed.pk)
    assert len(_copied_runs()) == len(others)
    assert earliest_weather_is_in(facts, FIRST)
    assert not waiting_for_earlier_weather((facts.plant_id,), weather.clock.now)
    complete = WeatherPointSpend.objects.get()
    assert complete.extension_next_work_at is None
    weather.reconcile()
    assert WeatherPointSpend.objects.get().extension_revision == complete.extension_revision

    # When our copy gets it after all, the whole point reads it, after the next day's new runs.
    read_again(lacking)
    weather.clock.advance(DAY)
    weather.reconcile()
    assert not earliest_weather_is_in(facts, FIRST)
    weather.slice(feed.pk)
    weather.slice(feed.pk)
    assert len(_copied_runs()) == len(COPIED)
    assert earliest_weather_is_in(facts, FIRST)


@pytest.mark.parametrize("fault", ["refused", "incomplete"])
def test_a_run_whose_copy_no_point_can_use_is_read_again_and_then_counts_as_missing(
    weather: WeatherScenario, feed: WeatherFeed, fault: Literal["refused", "incomplete"]
) -> None:
    for run in COPIED:
        keep_country_run(run)
    bad = COPIED[0]

    def read(model: Model, point: Point, run: datetime, hours: int) -> dict[str, object]:
        if (model, run) != (Model.ECMWF_IFS025, bad.starts_at):
            return stored_payload(model, point, run, hours)
        if fault == "refused":
            raise OpenMeteoError(HELD_UNUSABLE, retryable=True)
        payload = stored_payload(model, point, run, hours)
        hourly = cast("dict[str, object]", payload["hourly"])
        empty = {name: [None] * hours for name in hourly if name != "time"}
        return payload | {"hourly": hourly | empty}

    read_by_one_reader(weather.monkeypatch, read)
    rows = CountryRun.objects.filter(source=bad.source, starts_at=bad.starts_at)
    spends = WeatherPointSpend.objects.all()
    weather.reconcile()
    for failures in range(1, COUNTS_AS_MISSING_AFTER + 1):
        weather.slice(feed.pk)
        row = rows.get()
        assert (row.content, row.failures) == (None, failures)
        assert len(_copied_runs()) == len(COPIED) - 1
        if failures < COUNTS_AS_MISSING_AFTER:
            assert spends.get().extension_complete_at is None
            read_again(bad)
            weather.clock.advance(HOUR)
    weather.clock.advance(HOUR)
    weather.publish_weather()
    weather.deliver(feed.pk)
    assert spends.get().extension_complete_at
    assert spends.get().extension_failures == 0
    assert {request_key(request).kind for _, request in weather.requests} == {"fixed_48h"}


@pytest.mark.parametrize("trial", [False, True])
@pytest.mark.parametrize("damaged", [1, len(COPIED)])
def test_a_damaged_copy_is_given_to_no_reader_and_left_to_its_own_repair(
    weather: WeatherScenario, feed: WeatherFeed, damaged: int, *, trial: bool
) -> None:
    seed_held(Plant.objects.get(), LEADS)
    for run in COPIED:
        keep_country_run(run)
    bad = {row.pk for row in CountryRun.objects.order_by("-starts_at", "-source")[:damaged]}
    CountryRun.objects.filter(pk__in=bad).update(content=b"no zlib")
    steps: dict[tuple[Model, datetime], HeldSteps] = {}
    readers = read_by_one_reader(weather.monkeypatch, held=steps)
    weather.reconcile()
    if trial:
        WeatherPointSpend.objects.update(
            extension_no_data_count=HISTORY_NO_DATA_THRESHOLD, extension_next_trial_at=AS_OF
        )
    for _ in range(3):
        if weather.publish_weather():
            weather.deliver(feed.pk)
        weather.clock.advance(HOUR)
    asked = {run for runs in readers for run in runs}
    assert asked == set(steps)
    assert len(asked) <= len(COPIED) - damaged
    given_up = CountryRun.objects.filter(content=None)
    assert set(given_up.values_list("pk", flat=True)) <= bad
    assert given_up
    assert not weather.requests
    assert WeatherPointSpend.objects.get().extension_complete_at is None


@pytest.mark.parametrize("trial", [False, True])
@pytest.mark.parametrize("code", [NOT_READY, HELD_UNUSABLE])
def test_a_place_to_which_no_run_comes_has_failed_itself(
    weather: WeatherScenario, feed: WeatherFeed, code: str, *, trial: bool
) -> None:
    for run in COPIED:
        keep_country_run(run)

    def lost(*_: object) -> dict[str, object]:
        raise OpenMeteoError(code, retryable=True)

    readers = read_by_one_reader(weather.monkeypatch, lost)
    weather.reconcile()
    weather.slice(feed.pk)
    assert readers
    spends = WeatherPointSpend.objects.all()
    if trial:
        spends.update(
            extension_no_data_count=HISTORY_NO_DATA_THRESHOLD,
            extension_next_trial_at=AS_OF,
        )
    for _ in range(MAX_FAILURES):
        weather.clock.advance(2 * HOUR)
        if weather.publish_weather():
            weather.deliver(feed.pk)
    assert {request_key(request).kind for _, request in weather.requests} == {"fixed_48h"}
    assert not _copied_runs()
    # That says nothing about the copy, from which others are served.
    assert not CountryRun.objects.filter(content=None).exists()
    spend = spends.get()
    assert (spend.extension_status, spend.extension_stop_reason) == (
        "stopped",
        "provider_unavailable",
    )
    assert spend.extension_complete_at is None


@pytest.mark.parametrize("trial", [False, True])
def test_a_turn_that_brings_no_weather_is_one_failure_also_when_its_time_is_over(
    weather: WeatherScenario, feed: WeatherFeed, *, trial: bool
) -> None:
    seed_held(Plant.objects.get(), LEADS)
    for run in COPIED:
        keep_country_run(run)

    def slow(*_: object) -> dict[str, object]:
        weather.clock.sleep(LAST_REQUEST_START.total_seconds() / RUNS_SIDE_BY_SIDE)
        raise OpenMeteoError(NOT_READY, retryable=True)

    readers = read_by_one_reader(weather.monkeypatch, slow)
    spends = WeatherPointSpend.objects.all()
    weather.reconcile()
    if trial:
        spends.update(
            extension_no_data_count=HISTORY_NO_DATA_THRESHOLD, extension_next_trial_at=AS_OF
        )
    for turn in range(1, MAX_FAILURES + 1):
        assert spends.get().extension_status == "active"
        weather.slice(feed.pk)
        assert spends.get().extension_failures == turn
        weather.clock.advance(2 * HOUR)
    # Each turn was over before it had asked for all.
    assert sum(map(len, readers)) == MAX_FAILURES * RUNS_SIDE_BY_SIDE
    assert spends.get().extension_stop_reason == "provider_unavailable"
    assert not weather.publish_weather()


@pytest.mark.parametrize("trial", [False, True])
def test_what_costs_no_call_is_read_when_the_point_has_none_left(
    weather: WeatherScenario, feed: WeatherFeed, *, trial: bool
) -> None:
    *most, last = COPIED
    for run in most:
        keep_country_run(run)
    read_by_one_reader(weather.monkeypatch)
    spends = WeatherPointSpend.objects.all()
    limit = WeatherHistorySettings.objects.get(pk=1).calls_per_point_entry
    weather.reconcile()
    spends.update(entry_calls=limit - 1)
    weather.slice(feed.pk)
    # The days of the other model still cost a call, and none is left.
    assert len(weather.requests) == 1
    assert spends.get().extension_limit_reached
    # Lowered since, below what the point has asked for.
    WeatherHistorySettings.objects.update(calls_per_point_entry=limit - 1)
    keep_country_run(last)
    if trial:
        spends.update(
            extension_no_data_count=HISTORY_NO_DATA_THRESHOLD, extension_next_trial_at=AS_OF
        )
    weather.clock.advance(HOUR)
    for _ in range(2):
        weather.reconcile()
        if weather.publish_weather():
            weather.deliver(feed.pk)
    assert len(weather.requests) == 1
    assert len(_copied_runs()) == len(COPIED)
    spend = spends.get()
    assert (spend.extension_limit_reached, spend.extension_complete_at) == (True, None)


@pytest.mark.parametrize("place", [(42.02, 35.15)])
def test_a_place_outside_our_copy_waits_for_none_of_it(
    weather: WeatherScenario, feed: WeatherFeed
) -> None:
    plant = Plant.objects.get()
    weather.reconcile()
    weather.slice(feed.pk)
    assert {request_key(request).kind for _, request in weather.requests} == {"fixed_48h"}
    assert WeatherPointSpend.objects.get().extension_complete_at
    assert not waiting_for_earlier_weather((plant.pk,), weather.clock.now)


@pytest.mark.parametrize("past", ["", "read"])
def test_before_the_whole_archive_a_point_asks_for_nothing_of_it(
    weather: WeatherScenario, feed: WeatherFeed
) -> None:
    weather.reconcile()
    assert not WeatherExtensionSpan.objects.exists()
    assert not weather.publish_weather()


@pytest.mark.parametrize("before", ["", "read"])
def test_what_the_earliest_days_read_is_planned_only_while_the_whole_archive_is_asked_for(
    weather: WeatherScenario, feed: WeatherFeed, settings: LazySettings, before: str
) -> None:
    for run in COPIED:
        keep_country_run(run)
    read_by_one_reader(weather.monkeypatch)
    spends = WeatherPointSpend.objects.all()
    weather.reconcile()
    settings.PYRACAST_WEATHERNEXT_PAST = before
    estimate = estimate_point_weather(point_fields(feed), AS_OF)
    assert (estimate.marginal_calls, estimate.days_left) == (0, 0)
    weather.clock.advance(HOUR)
    weather.reconcile()
    assert not weather.publish_weather()
    spend = spends.get()
    assert spend.extension_complete_at
    assert spend.extension_whole_at is None

    settings.PYRACAST_WEATHERNEXT_PAST = "all"
    weather.clock.advance(HOUR)
    weather.reconcile()
    weather.slice(feed.pk)
    assert len(_copied_runs()) == len(COPIED)
    assert {request_key(request).kind for _, request in weather.requests} == {"fixed_48h"}
    assert earliest_weather_is_in(PlantMethodFacts.objects.get(), FIRST)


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
