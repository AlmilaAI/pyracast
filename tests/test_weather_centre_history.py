from collections import Counter
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock

import httpx
import numpy as np
import pytest
from django.conf import LazySettings
from django.db import IntegrityError, connection, connections, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast.accounts.authorization import Member, Platform
from pyracast.forecast_method.contract import Site
from pyracast.hosted_weather.capacity import capacity
from pyracast.hosted_weather.models import (
    Usage,
    WeatherFeed,
    WeatherReceipt,
    WeatherService,
    WeatherUsage,
)
from pyracast.method_forecasts.centre_weather import RecordedRuns, pins_of, read_source, sources_of
from pyracast.method_forecasts.weather_requests import centre_run_meter
from pyracast.openmeteo.access import Mode, configured_access
from pyracast.openmeteo.client import (
    Endpoint,
    ExchangeKind,
    ExchangeMeter,
    ExchangeOutcome,
    ExchangeSpec,
    OpenMeteoError,
    open_client,
)
from pyracast.openmeteo.public_store.child import NOT_READY
from pyracast.openmeteo.series import Point
from pyracast.plants.capacity import Row, capacity_rows, latest_capacity
from pyracast.plants.models import Plant
from pyracast.regions.models import RegionStatus
from pyracast.regions.operations import correct_location
from pyracast.regions.review import set_review_status
from pyracast.trash import trash_region
from pyracast.weather_centres import archive, collection, point_history
from pyracast.weather_centres.damaged_runs import empty_damaged_run
from pyracast.weather_centres.models import CentreRun, CentreRunState, WeatherNextBox
from pyracast.weather_centres.reading import paid_clouds
from pyracast.weather_centres.reading.child import ReadRun
from pyracast.weather_centres.reading.cloud_layers import HOURS
from pyracast.weather_centres.reading.content import RenewalSlice
from pyracast.weather_centres.reading.weathernext_files import BOX_SHAPE, WRITTEN_LATE
from pyracast.weather_centres.reads import (
    held_since,
    newest_arrived_runs,
    runs_by_day,
    watched_source_states,
)
from pyracast.weather_centres.runs import (
    Road,
    Run,
    Source,
    bid_run,
    cloud_run,
    ensemble_run,
    icon_run,
    last_look,
    morning_run,
    weathernext_runs,
)
from pyracast.weather_centres.state import DISPATCH_COOL, claim_dispatch
from pyracast.weather_centres.values import MISSING_LIGHT, packed
from tests.support.centre_weather import keep, keep_point_history_gaps, stored_run
from tests.support.kept_archive import boxes_arrive, five_days_kept
from tests.support.method_issues import open_point_feed
from tests.support.past_start import moved_to
from tests.support.plant_operations import make_plant, replace_capacity_rows
from tests.support.retrospective import retrospective_plant
from tests.support.weather_centres import deliver, live_plant
from tests.support.weather_loads import weather_feed
from tests.support.weathernext import LIGHT

pytestmark = pytest.mark.django_db(transaction=True)

DAY = date(2026, 12, 1)
ONE_DAY, HOUR = timedelta(days=1), timedelta(hours=1)
NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)
A, B = (39.0, 41.0), (41.0, 39.0)
DAWN, EVENING = weathernext_runs(DAY)
CLOUDS = cloud_run(DAY)


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    monkeypatch.setattr(point_history, "HISTORY_DAYS", 1)
    monkeypatch.setattr(collection, "HISTORY_DAYS", 1)


@pytest.fixture(autouse=True)
def silent_weather_centres(monkeypatch: pytest.MonkeyPatch) -> None:
    """Override conftest's no-op dispatcher so this module exercises real dispatch; what Met Office
    says of the day before a run's own is asked in `test_weather_centre_collection.py`."""
    monkeypatch.setattr(collection, "_younger_light", lambda *_: [])


def approve(point: tuple[float, float]) -> None:
    open_point_feed(*point, "Europe/Istanbul", NOW)


def box_of(run: Run) -> ReadRun:
    values = np.full(BOX_SHAPE, 80.0)
    values[:, 32, 154] = 139
    values[:, 32, 75] = 331
    values[:, 52, 134] = 239
    return ReadRun(
        last_look(run.day) - timedelta(hours=2),
        NOW,
        450_000_000,
        {"shape": list(BOX_SHAPE), "per_unit": 1},
        packed(values, 1),
    )


class Store:
    def __init__(self) -> None:
        self.asked: Counter[Run] = Counter()
        self.gaps: dict[Run, str] = {}

    def __call__(
        self,
        run: Run,
        road: Road,
        points: list[tuple[float, float]],
        *,
        seconds: float,
        day: date | None = None,
    ) -> ReadRun:
        self.asked[run] += 1
        if error := self.gaps.get(run):
            raise OpenMeteoError(error, retryable=error in (NOT_READY, "provider_request_failed"))
        if run.source == Source.WEATHERNEXT:
            assert road == Road.GOOGLE
            if day is not None:
                values = np.broadcast_to(np.array(LIGHT, dtype="<f4"), (len(points), 24))
                return ReadRun(
                    last_look(run.day) - timedelta(hours=2),
                    NOW,
                    450_000_000,
                    {
                        "points": [list(point) for point in points],
                        "hours_end_utc": list(range(1, 25)),
                        "shape": list(values.shape),
                        "per_unit": 1,
                    },
                    packed(values, 1),
                    RenewalSlice(
                        ('"v1"',) * 24,
                        np.broadcast_to(values[0, :, None, None], BOX_SHAPE).tobytes(),
                    ),
                )
            assert points == []
            return box_of(run)
        assert road == Road.AWS
        values = np.full((len(points), 3, len(HOURS)), 26.0)
        return ReadRun(
            last_look(run.day) - timedelta(hours=4),
            NOW,
            1,
            {
                "points": points,
                "instants_utc": list(HOURS),
                "shape": list(values.shape),
                "per_unit": 1,
            },
            packed(values, 1),
        )


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Store:
    store = Store()
    monkeypatch.setattr(collection, "read_apart", store)
    return store


def test_new_point_cuts_the_held_box_and_reads_four_sources_without_changing_pins(
    store: Store,
) -> None:
    approve(A)
    site_a, site_b = Site(*A, 0), Site(*B, 0)
    keep(site_a, ensemble_run(DAY), morning_run(DAY))
    deliver(DAWN)
    deliver(CLOUDS)
    sources = sources_of("open-blend-v7")
    before = [read_source(source, site_a, DAY, DAY, known_at=NOW) for source in sources]
    pins = pins_of(before, DAY)
    held = {run.pk: bytes(run.content or b"") for reading in before for run in reading.runs}
    states = watched_source_states(NOW)
    newest = {row.pk for row in newest_arrived_runs(Source)}

    approve(B)
    assert point_history.missing_history_points(NOW, {A, B}) == {B}
    deliver(DAWN)
    deliver(CLOUDS)
    deliver(DAWN)
    deliver(CLOUDS)

    assert point_history.missing_history_points(NOW, {A, B}) == set()
    assert WeatherNextBox.objects.count() == 1
    assert store.asked == {DAWN: 1, CLOUDS: 2}
    readings = {source: read_source(source, site_b, DAY, DAY, known_at=NOW) for source in sources}
    assert {source for source, reading in readings.items() if DAY in reading.by_day} == set(sources)
    assert readings[Source.WEATHERNEXT].by_day[DAY].tolist() == [239] * 24

    recorded = RecordedRuns(list(held), sources)
    replay = [
        read_source(source, site_a, DAY, DAY, known_at=NOW, recorded=recorded) for source in sources
    ]
    assert pins_of(replay, DAY) == pins
    assert replay[-1].by_day[DAY].tobytes() == before[-1].by_day[DAY].tobytes()
    assert {
        row.pk: bytes(row.content or b"") for row in CentreRun.objects.filter(pk__in=held)
    } == held
    for source in (Source.CLOUD_LAYERS, Source.WEATHERNEXT):
        replay_at_new_point = read_source(source, site_b, DAY, DAY, known_at=NOW, recorded=recorded)
        assert replay_at_new_point.runs
        assert replay_at_new_point.by_day == {}
    assert watched_source_states(NOW) == states
    assert {row.pk for row in newest_arrived_runs(Source)} == newest


def test_a_late_run_is_a_gap_and_uses_the_evening_box_while_other_sources_finish(
    store: Store,
) -> None:
    approve(A)
    store.gaps[DAWN] = WRITTEN_LATE
    deliver(DAWN)
    assert not WeatherNextBox.objects.exists()
    assert point_history.missing_history_points(NOW, {A}) == {A}
    deliver(CLOUDS)
    deliver(EVENING)
    deliver(DAWN)
    assert store.asked == {DAWN: 1, EVENING: 1, CLOUDS: 1}
    assert not point_history.missing_history_points(NOW, {A})
    row = read_source(Source.WEATHERNEXT, Site(*A, 0), DAY, DAY, known_at=NOW).runs[0]
    assert row.starts_at == EVENING.starts_at


def test_an_unreadable_run_fills_its_gap_once_it_can_be_read(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(point_history, "HISTORY_DAYS", 5)
    approve(A)
    store.gaps[DAWN] = "invalid_provider_schema"
    deliver(DAWN)
    gap = CentreRun.objects.get()
    assert gap.gap == "unreadable"
    store.gaps.clear()
    twice = DAWN.starts_at + 2 * (NOW - DAWN.starts_at)
    now = twice + HOUR
    assert DAWN not in _due(twice - 2 * HOUR)
    assert DAWN in _due(now)
    # A new plant does not wait for it.
    assert not {DAWN} & {
        run for run, _ in point_history.past_work(now, {A, B}, point_history.point_coverage(now))
    }

    monkeypatch.setattr(timezone, "now", lambda: now)
    deliver(DAWN)

    assert store.asked[DAWN] == 2
    assert not CentreRun.objects.filter(pk=gap.pk).exists()
    row = CentreRun.objects.get(starts_at=DAWN.starts_at)
    assert (row.gap, row.part, row.layout["points"]) == ("", 0, [list(A)])
    assert DAWN not in _due(now + 90 * ONE_DAY)
    approve(B)
    deliver(DAWN)
    reading = read_source(Source.WEATHERNEXT, Site(*B, 0), DAY, DAY, known_at=now)
    assert reading.by_day[DAY].tolist() == [239] * 24


@pytest.mark.parametrize("run", [DAWN, CLOUDS], ids=["weathernext", "clouds"])
def test_a_damaged_run_is_read_again_at_its_points_beside_the_other_parts(
    store: Store, run: Run
) -> None:
    approve(A)
    deliver(run)
    row = CentreRun.objects.get()
    approve(B)
    deliver(run)
    other = CentreRun.objects.get(part=1)
    CentreRun.objects.filter(pk=row.pk).update(content=b"damaged")

    empty_damaged_run(row.pk)

    assert run in _due(NOW)
    assert point_history.point_coverage(NOW)[run].points == {B}
    deliver(run)

    assert run not in _due(NOW)
    filled, untouched = CentreRun.objects.order_by("part")
    assert (filled, filled.part, filled.read_at) == (row, 0, row.read_at)
    assert filled.content == row.content
    assert (untouched, untouched.content) == (other, other.content)


@pytest.mark.parametrize(
    "points",
    [list(A), "A", [[*A, 0.0]], [[[A[0]], A[1]]], [[str(A[0]), A[1]]], [[10**400, A[1]]]],
    ids=["flat", "text", "three", "nested", "text_in_pair", "too_large"],
)
def test_a_layout_that_cannot_be_read_holds_back_only_its_own_points(
    store: Store, pyracast_logs: pytest.LogCaptureFixture, points: object
) -> None:
    approve(A)
    deliver(CLOUDS)
    row = CentreRun.objects.get()
    CentreRun.objects.filter(pk=row.pk).update(layout=row.layout | {"points": points})
    actor = MagicMock()

    assert collection.dispatch_centre_run(actor, now=NOW) == 1

    assert _due(NOW + ONE_DAY / 24) >= {CLOUDS, DAWN}
    deliver(DAWN)
    deliver(CLOUDS)
    assert store.asked == {CLOUDS: 2, DAWN: 1}
    assert not point_history.missing_history_points(NOW, {A})
    assert "centre_run_points_unreadable source=CLOUD_LAYERS" in pyracast_logs.text


def test_points_that_are_no_finite_numbers_count_as_unreadable() -> None:
    assert point_history.stored_points(CLOUDS, 0, "[[NaN, 41]]") == ()


def test_a_run_of_another_plant_with_the_same_numbers_does_not_fill_a_damaged_one(
    store: Store,
) -> None:
    approve(A)
    deliver(CLOUDS)
    row = CentreRun.objects.get()
    CentreRun.objects.filter(pk=row.pk).update(content=b"damaged")
    empty_damaged_run(row.pk)
    WeatherFeed.objects.update(latitude=B[0], longitude=B[1])

    deliver(CLOUDS)

    new = CentreRun.objects.exclude(pk=row.pk).get()
    assert (new.sha256, new.part, new.layout["points"]) == (row.sha256, 0, [list(B)])
    assert CentreRun.objects.get(pk=row.pk).content == b""


def _archive_of_two_days(monkeypatch: pytest.MonkeyPatch) -> tuple[Run, datetime]:
    """The last run before the live ones; the archive is that and the one before."""
    day, now = date(2026, 8, 28), datetime(2026, 8, 28, 12, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    monkeypatch.setattr(archive, "FIRST_ARCHIVED_DAY", day - ONE_DAY)
    for module in (point_history, collection):
        monkeypatch.setattr(module, "HISTORY_DAYS", 2)
    return weathernext_runs(day)[0], now


def _kept_box(run: Run, written: datetime, content: bytes | None = None) -> None:
    box = box_of(run)
    WeatherNextBox.objects.create(
        starts_at=run.starts_at,
        published_at=written,
        first_seen_at=written,
        downloaded_bytes=box.downloaded_bytes,
        content=content or box.content,
    )


def _due(now: datetime) -> set[Run]:
    return {due.run for due in collection._due_runs_with_mode(now)}


@pytest.mark.parametrize(
    ("written", "arrival"),
    [
        (datetime(2026, 8, 27, 20, 16, tzinfo=UTC), datetime(2026, 8, 27, 2, tzinfo=UTC)),
        (datetime(2026, 8, 28, 0, 0, 1, tzinfo=UTC), None),
    ],
    ids=["with_the_archive", "late"],
)
def test_the_past_reads_an_archived_run_as_of_its_usual_arrival_once_switched_on(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    written: datetime,
    arrival: datetime | None,
) -> None:
    approve(A)
    dawn, now = _archive_of_two_days(monkeypatch)
    day, site = dawn.day, Site(*A, 0)
    _kept_box(dawn, written)
    settings.PYRACAST_WEATHERNEXT_PAST = "read"
    # One of the two boxes is missing, and then the switch.
    deliver(dawn)
    assert dawn not in _due(now)
    _kept_box(weathernext_runs(day - ONE_DAY)[0], written)
    settings.PYRACAST_WEATHERNEXT_PAST = ""
    deliver(dawn)
    assert dawn not in _due(now)
    assert not CentreRun.objects.exists()

    settings.PYRACAST_WEATHERNEXT_PAST = "read"
    assert dawn in _due(now)
    deliver(dawn)
    assert not store.asked
    row = CentreRun.objects.get(starts_at=dawn.starts_at)
    # The next day's correction learns from it, as from any run that was in time.
    reading = read_source(Source.WEATHERNEXT, site, day, day + ONE_DAY, known_at=now)
    if arrival is None:
        assert (row.gap, reading.runs) == ("missing", [])
        return
    assert (row.published_at, row.layout["written_at"]) == (arrival, written.isoformat())
    assert WeatherNextBox.objects.get(starts_at=dawn.starts_at).published_at == written
    assert reading.by_day[day].tolist() == [139] * 24
    assert held_since(Source.WEATHERNEXT, day, Point(*A)) == {day: row.read_at}
    assert held_since(Source.WEATHERNEXT, day, Point(*B)) == {}
    assert held_since(Source.WEATHERNEXT, day - ONE_DAY, Point(*A)) == {}


def test_a_cell_that_an_archived_box_lacks_stays_missing_and_nothing_is_downloaded(
    store: Store, monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    approve(A)
    dawn, now = _archive_of_two_days(monkeypatch)
    before = weathernext_runs(dawn.day - ONE_DAY)[0]
    _kept_box(dawn, now - 6 * HOUR)
    values = np.full(BOX_SHAPE, 80.0)
    values[:, 32, 154] = MISSING_LIGHT
    _kept_box(before, now - 6 * HOUR, packed(values, 1))
    settings.PYRACAST_WEATHERNEXT_PAST = "read"
    deliver(dawn)
    deliver(before)
    assert CentreRun.objects.get(starts_at=before.starts_at).gap == "missing"
    evenings = {weathernext_runs(run.day)[1] for run in (dawn, before)}
    assert not _due(now) & {dawn, before, *evenings}
    for evening in evenings:
        deliver(evening)
    assert not {run for run in store.asked if run.source == Source.WEATHERNEXT}
    deliver(cloud_run(dawn.day))
    deliver(cloud_run(before.day))
    assert point_history.missing_history_points(now, {A}) == set()


def test_a_plant_that_comes_later_gets_the_runs_before_the_bid_that_are_kept(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 12, 30, 12, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    for module in (point_history, collection):
        monkeypatch.setattr(module, "HISTORY_DAYS", 2)
    approve(A)
    today, before = now.date(), now.date() - ONE_DAY
    # No run of 00 UTC was read for the day before.
    for run in (weathernext_runs(today)[0], weathernext_runs(before)[0], bid_run(today)):
        _kept_box(run, run.starts_at + 6 * HOUR)
    for run in _due(now) - {bid_run(today)}:
        if run.source in point_history.POINT_SOURCES and run.day <= today:
            deliver(run)
    assert point_history.missing_history_points(now, {A}) == {A}
    assert bid_run(before) not in _due(now)

    deliver(bid_run(today))
    assert not {run for run in store.asked if run.source == Source.WEATHERNEXT}
    assert point_history.missing_history_points(now, {A}) == set()
    closing = datetime(2026, 12, 29, 9, 30, tzinfo=UTC)
    chosen = runs_by_day(
        Source.WEATHERNEXT, today, today, now, published_before=closing, place=Point(*A)
    )
    assert chosen[today].starts_at == bid_run(today).starts_at


def test_the_rest_of_the_archive_is_cut_once_it_is_whole_and_has_its_own_switch(
    store: Store, monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    approve(A)
    dawn, now = _archive_of_two_days(monkeypatch)
    before, earlier = dawn.day - ONE_DAY, dawn.day - 2 * ONE_DAY
    for module in (point_history, collection):
        monkeypatch.setattr(module, "HISTORY_DAYS", 3)
    first = weathernext_runs(earlier)[0]
    monkeypatch.setattr(archive, "FIRST_WEATHERNEXT_FILE", first.starts_at)
    rest = {first, *(bid_run(day) for day in (earlier, before, dawn.day))}
    assert set(archive.rest_of_the_archive(now)) == rest
    written, last = datetime(2026, 8, 27, 20, tzinfo=UTC), bid_run(earlier)
    # A plant that was live on this day found no run of 00 UTC then.
    gone = bid_run(dawn.day)
    CentreRun.objects.create(
        source=gone.source, starts_at=gone.starts_at, day=gone.day, gap="missing", read_at=now
    )
    lacking, values = bid_run(before), np.full(BOX_SHAPE, 80.0)
    values[:, 32, 154] = MISSING_LIGHT
    _kept_box(lacking, written, packed(values, 1))
    for run in {dawn, weathernext_runs(before)[0], *rest} - {last, lacking}:
        _kept_box(run, written)

    settings.PYRACAST_WEATHERNEXT_PAST = "all"
    assert not _due(now) & rest
    _kept_box(last, written)
    settings.PYRACAST_WEATHERNEXT_PAST = "read"
    assert not _due(now) & rest
    settings.PYRACAST_WEATHERNEXT_PAST = "all"
    # Nor do forecasts read it beside a hole in the days that were opened first.
    WeatherNextBox.objects.get(starts_at=dawn.starts_at).delete()
    assert not _due(now) & rest
    _kept_box(dawn, written)
    with CaptureQueriesContext(connection) as queries:
        assert _due(now) & rest == rest
    asked = [query for query in queries if WeatherNextBox._meta.db_table in query["sql"]]
    assert len(asked) == 1
    for run in _due(now):
        if run.source in (Source.WEATHERNEXT, Source.CLOUD_LAYERS) and run.day <= dawn.day:
            deliver(run)
    assert not {run for run in store.asked if run.source == Source.WEATHERNEXT}
    assert CentreRun.objects.get(starts_at=lacking.starts_at).gap == "missing"
    assert not _due(now) & rest
    assert point_history.missing_history_points(now, {A}) == set()

    # A market decision of the day before reads it, and what is learnt the run of the morning.
    closing = datetime(2026, 8, 27, 9, 30, tzinfo=UTC)
    chosen = runs_by_day(
        Source.WEATHERNEXT, earlier, dawn.day, now, published_before=closing, place=Point(*A)
    )
    assert {day: run.starts_at for day, run in chosen.items()} == {
        dawn.day: bid_run(dawn.day).starts_at,
        before: weathernext_runs(before)[0].starts_at,
        earlier: first.starts_at,
    }


def test_a_box_lost_while_its_points_are_counted_leaves_them_without_the_archive(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    now = datetime(2026, 12, 8, 10, tzinfo=UTC)
    kept = five_days_kept(monkeypatch, settings, now.date() - ONE_DAY, now)
    boxes_arrive(now, *kept)
    keep_point_history_gaps(*A, now)
    for run in kept:
        row = stored_run(Site(*A, 0), run, 0.5)
        row.read_at = now
        row.save()
    assert point_history.points_with_the_archive(now, {A}) == {A}
    uncut = kept[0]
    CentreRun.objects.filter(source=uncut.source, starts_at=uncut.starts_at).delete()
    counted = point_history.point_coverage

    def damaged_meanwhile(*asked: Any, **options: Any) -> Any:
        WeatherNextBox.objects.filter(starts_at=uncut.starts_at).delete()
        return counted(*asked, **options)

    monkeypatch.setattr(point_history, "point_coverage", damaged_meanwhile)
    assert point_history.points_with_the_archive(now, {A}) == set()


def test_a_damaged_box_is_downloaded_again_and_buys_nothing(
    store: Store, pyracast_logs: pytest.LogCaptureFixture
) -> None:
    approve(A)
    _kept_box(DAWN, last_look(DAY) - 2 * HOUR, b"damaged")

    deliver(DAWN)

    assert "weathernext_box_damaged" in pyracast_logs.text
    assert not store.asked
    assert not CentreRun.objects.exists()
    assert DAWN in _due(NOW + HOUR)
    deliver(DAWN)
    assert store.asked == {DAWN: 1}
    assert read_source(Source.WEATHERNEXT, Site(*A, 0), DAY, DAY, known_at=NOW).runs
    assert not WeatherReceipt.objects.exists()


def test_a_weather_point_halfway_between_cells_uses_the_float32_grid(store: Store) -> None:
    point = (39.0, 33.05)
    approve(point)
    deliver(DAWN)
    reading = read_source(Source.WEATHERNEXT, Site(*point, 0), DAY, DAY, known_at=NOW)
    assert reading.by_day[DAY].tolist() == [331] * 24


def test_a_damaged_dawn_point_leaves_the_evening_readable() -> None:
    site = Site(*A, 0)
    (evening,) = keep(site, EVENING, share=lambda _: 0.75)
    earlier = read_source(Source.WEATHERNEXT, site, DAY, DAY, known_at=NOW)
    (dawn,) = keep(site, DAWN, share=lambda _: 0.25)
    assert read_source(Source.WEATHERNEXT, site, DAY, DAY, known_at=NOW).runs == [dawn]
    CentreRun.objects.filter(pk=dawn.pk).update(content=b"damaged")

    reading = read_source(Source.WEATHERNEXT, site, DAY, DAY, known_at=NOW)
    assert reading.runs == [evening]
    np.testing.assert_array_equal(reading.by_day[DAY], earlier.by_day[DAY])


def test_a_site_outside_the_ensemble_grid_has_no_target_light() -> None:
    site = Site(*A, 0)
    (run,) = keep(site, ensemble_run(DAY))
    inside = read_source(Source.ENSEMBLE, site, DAY, DAY, known_at=NOW)
    assert inside.runs == [run]
    outside = read_source(Source.ENSEMBLE, Site(60, A[1], 0), DAY, DAY, known_at=NOW)
    assert outside.by_day == {}


def test_a_pinned_point_keeps_its_evening_values_after_a_dawn_part_arrives(store: Store) -> None:
    approve(A)
    site = Site(*A, 0)
    evening = stored_run(site, EVENING, 0.75)
    evening.published_at = last_look(DAY) + timedelta(hours=1)
    evening.save()
    CentreRun.objects.create(
        source=Source.WEATHERNEXT,
        starts_at=DAWN.starts_at,
        day=DAY,
        gap="missing",
        read_at=NOW,
        layout={"points": [B]},
    )
    before = read_source(Source.WEATHERNEXT, site, DAY, DAY, known_at=NOW)
    assert before.runs == [evening]
    pinned = RecordedRuns([evening.pk], (Source.WEATHERNEXT,))

    deliver(DAWN)
    after = read_source(Source.WEATHERNEXT, site, DAY, DAY, known_at=NOW)
    replay = read_source(Source.WEATHERNEXT, site, DAY, DAY, known_at=NOW, recorded=pinned)

    assert after.runs[0].part == 1
    assert after.by_day[DAY].tobytes() != before.by_day[DAY].tobytes()
    assert replay.runs == before.runs
    assert replay.by_day[DAY].tobytes() == before.by_day[DAY].tobytes()


def test_a_box_without_publication_metadata_keeps_its_read_time(store: Store) -> None:
    approve(A)
    box = box_of(DAWN)
    WeatherNextBox.objects.create(
        starts_at=DAWN.starts_at,
        published_at=NOW,
        first_seen_at=NOW,
        downloaded_bytes=box.downloaded_bytes,
        content=box.content,
    )
    deliver(DAWN)
    deliver(EVENING)

    assert CentreRun.objects.get(starts_at=DAWN.starts_at).gap == "missing"
    assert store.asked == {EVENING: 1}
    assert WeatherNextBox.objects.get(pk=DAWN.starts_at).published_at == NOW


def test_dead_archive_request_gets_its_turn_after_other_days(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    approve(A)
    monkeypatch.setattr(point_history, "HISTORY_DAYS", 2)
    store.gaps[DAWN] = "provider_request_failed"
    deliver(DAWN)
    assert not CentreRun.objects.filter(starts_at=DAWN.starts_at).exists()
    deliver(CLOUDS)
    days = [DAY, DAY - timedelta(days=1)]
    pending = {run for day in days for run in (cloud_run(day), weathernext_runs(day)[0])}
    without = {
        candidate.job for candidate in collection._wanted(NOW, set()) if candidate not in pending
    }
    other = weathernext_runs(days[1])[0]
    assert collection.next_run(NOW, without=without) == cloud_run(days[1])
    without.add(cloud_run(days[1]).job)
    assert collection.next_run(NOW, without=without) == other
    deliver(other)
    assert WeatherNextBox.objects.filter(pk=other.starts_at).exists()


def _paid_answer(run: Run, points: Sequence[tuple[float, float]]) -> httpx.Response:
    stamps = [
        (run.starts_at + timedelta(hours=hour)).strftime("%Y-%m-%dT%H:%M") for hour in range(72)
    ]
    variables = ("cloud_cover_low", "cloud_cover_mid", "cloud_cover_high")
    answers = [
        {
            "latitude": latitude,
            "longitude": longitude,
            "utc_offset_seconds": 0,
            "hourly_units": {"time": "iso8601", **dict.fromkeys(variables, "%")},
            "hourly": {
                "time": stamps,
                **{name: [hour % 100 for hour in range(72)] for name in variables},
            },
        }
        for latitude, longitude in points
    ]
    return httpx.Response(200, json=answers if len(answers) > 1 else answers[0])


@pytest.mark.parametrize("interrupted", [False, True])
def test_paid_clouds_batch_ordered_points_and_recovery_never_pays_for_them_twice(
    store: Store,
    settings: LazySettings,
    monkeypatch: pytest.MonkeyPatch,
    interrupted: bool,
) -> None:
    settings.PYRACAST_OPENMETEO_API_KEY = "test-cloud-history"
    run = cloud_run(DAY - timedelta(days=1))
    store.gaps[run] = NOT_READY
    approve(A)
    approve(B)
    sent: list[list[tuple[float, float]]] = []

    def exchange(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        assert request.url.host == "customer-single-runs-api.open-meteo.com"
        assert params["run"] == run.starts_at.strftime("%Y-%m-%dT%H:%M")
        assert (params["models"], params["forecast_hours"]) == ("ecmwf_ifs", "72")
        points = [
            (float(latitude), float(longitude))
            for latitude, longitude in zip(
                params["latitude"].split(","), params["longitude"].split(","), strict=True
            )
        ]
        sent.append(points)
        if interrupted and len(sent) == 1:
            raise SystemExit
        return _paid_answer(run, points)

    monkeypatch.setattr(
        paid_clouds,
        "open_client",
        lambda _, **hooks: open_client(httpx.MockTransport(exchange), **hooks),
    )
    if interrupted:
        with pytest.raises(SystemExit):
            deliver(run)
        assert not CentreRun.objects.exists()
        approve((39.0, 33.05))
        monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(minutes=2))
    deliver(run)
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(minutes=4))
    deliver(run)
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(minutes=6))
    deliver(run)

    receipt = WeatherReceipt.objects.order_by("pk").first()
    assert receipt is not None
    assert (receipt.estimated_weight, receipt.usage_class, receipt.possible_transmission) == (
        Decimal("2"),
        "history_entry",
        True,
    )
    row = CentreRun.objects.get(part=0)
    assert row.layout["points"] == [list(A), list(B)]
    assert sent == ([[A, B], [(39.0, 33.05)]] if interrupted else [[A, B]])
    if interrupted:
        assert row.gap == "missing"
        assert CentreRun.objects.get(part=1).road == "paid"
    else:
        assert row.road == "paid"
        values = read_source(
            Source.CLOUD_LAYERS, Site(*B, 0), run.day, run.day, known_at=NOW
        ).by_day[run.day]
        assert values[:, 0].tolist() == [37, 37, 37]


@pytest.mark.parametrize(
    ("damage", "kept", "gap_kind"),
    [
        ("offset", [], "unreadable"),
        ("coordinates", [], "unreadable"),
        ("hour", [], "unreadable"),
        ("units", [], "unreadable"),
        ("batch_length", [], "unreadable"),
        ("batch_item", [], "unreadable"),
        ("missing", [B], "missing"),
        ("all_missing", [], "missing"),
    ],
)
def test_paid_clouds_keep_gaps_for_invalid_or_incomplete_answers(
    store: Store,
    settings: LazySettings,
    monkeypatch: pytest.MonkeyPatch,
    damage: str,
    kept: list[tuple[float, float]],
    gap_kind: str,
) -> None:
    settings.PYRACAST_OPENMETEO_API_KEY = "test-cloud-history"
    run = cloud_run(DAY - timedelta(days=1))
    approve(A)
    approve(B)
    store.gaps[run] = NOT_READY

    def exchange(_: httpx.Request) -> httpx.Response:
        payload = _paid_answer(run, [A, B]).json()
        damaged = payload[0]
        match damage:
            case "offset":
                damaged["utc_offset_seconds"] = 10800
            case "coordinates":
                damaged["latitude"], damaged["longitude"] = B
            case "hour":
                damaged["hourly"]["time"].pop()
            case "units":
                damaged["hourly_units"]["cloud_cover_low"] = "W/m²"
            case "batch_length":
                payload.pop()
            case "batch_item":
                payload[0] = None
            case "missing":
                damaged["hourly"]["cloud_cover_low"][40] = None
            case "all_missing":
                for answer in payload:
                    answer["hourly"]["cloud_cover_low"][40] = None
        return httpx.Response(200, json=payload)

    monkeypatch.setattr(
        paid_clouds,
        "open_client",
        lambda _, **hooks: open_client(httpx.MockTransport(exchange), **hooks),
    )
    deliver(run)
    gap = CentreRun.objects.exclude(gap="").get()
    assert gap.gap == gap_kind
    assert gap.layout["points"] == [list(point) for point in (A, B) if point not in kept]
    assert list(CentreRun.objects.filter(gap="").values_list("layout__points", flat=True)) == (
        [[list(point) for point in kept]] if kept else []
    )
    deliver(run)
    assert WeatherReceipt.objects.count() == 1


def test_archive_keeps_a_run_finished_late_on_its_own_day(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    approve(A)
    original = box_of(DAWN)

    monkeypatch.setattr(
        collection,
        "read_apart",
        lambda *_args, **_kwargs: replace(
            original, published_at=last_look(DAY) + timedelta(hours=3)
        ),
    )
    deliver(DAWN)
    reading = read_source(Source.WEATHERNEXT, Site(*A, 0), DAY, DAY, known_at=NOW)
    assert reading.runs[0].starts_at == DAWN.starts_at
    history = read_source(
        Source.WEATHERNEXT, Site(*A, 0), DAY, DAY + timedelta(days=1), known_at=NOW
    )
    assert not history.runs


def test_clouds_are_read_of_no_day_that_is_only_learnt_from(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    monkeypatch.setattr(point_history, "HISTORY_DAYS", 365)
    settings.PYRACAST_WEATHERNEXT_PAST = "all"
    now = datetime(2026, 12, 8, 12, tzinfo=UTC)
    work = [run for run, _ in point_history.past_work(now, {A}, {})]
    assert min(run.day for run in work if run.source == Source.CLOUD_LAYERS) == date(2026, 1, 1)


def test_archive_does_not_ask_for_weather_next_before_the_first_day(store: Store) -> None:
    approve(A)
    deliver(weathernext_runs(date(2026, 8, 28))[0])
    assert not store.asked


def test_unavailable_cloud_run_applies_to_later_points(
    store: Store, settings: LazySettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.PYRACAST_OPENMETEO_API_KEY = "test-cloud-history"
    approve(A)
    run = cloud_run(DAY - timedelta(days=1))
    store.gaps[run] = NOT_READY
    calls: list[tuple[object, ...]] = []

    def absent(*args: object) -> None:
        calls.append(args)
        raise OpenMeteoError("provider_run_unavailable", retryable=False)

    monkeypatch.setattr(collection, "read_paid_clouds", absent)
    deliver(run)
    approve(B)
    deliver(run)
    assert len(calls) == 1
    assert CentreRun.objects.get().gap == "missing"


def test_legacy_in_time_rows_keep_teaching_when_a_new_point_is_cut(store: Store) -> None:
    legacy_points = [(37.80, 34.46), (36.90, 34.74)]
    legacy = []
    for part, point in enumerate(legacy_points):
        approve(point)
        row = (
            keep(Site(*point, 0), EVENING)[0]
            if not part
            else stored_run(Site(*point, 0), EVENING, 0.75)
        )
        if part:
            row.part = part
            row.save()
        legacy.append(row)
    approve(B)
    deliver(DAWN)
    for point, row in zip(legacy_points, legacy, strict=True):
        reading = read_source(
            Source.WEATHERNEXT, Site(*point, 0), DAY, DAY + timedelta(days=1), known_at=NOW
        )
        assert reading.runs == [row]
    assert read_source(Source.WEATHERNEXT, Site(*B, 0), DAY, DAY, known_at=NOW).runs


def test_dev_without_key_leaves_cloud_history_pending(
    store: Store, settings: LazySettings, pyracast_logs: pytest.LogCaptureFixture
) -> None:
    settings.DEBUG = True
    settings.PYRACAST_OPENMETEO_API_KEY = ""
    approve(A)
    run = cloud_run(DAY - timedelta(days=1))
    store.gaps[run] = NOT_READY
    deliver(run)
    assert "code=paid_mode_required" in pyracast_logs.text
    assert not WeatherReceipt.objects.exists()
    assert not CentreRun.objects.exists()


@pytest.mark.parametrize(
    ("error", "gaps"),
    [("", [""]), ("invalid_provider_schema", ["unreadable"]), ("provider_request_failed", [])],
)
def test_an_archive_turn_continues_after_an_old_cloud_file(
    store: Store, monkeypatch: pytest.MonkeyPatch, error: str, gaps: list[str]
) -> None:
    approve(A)
    previous = cloud_run(DAY - timedelta(days=1))
    older = cloud_run(DAY - timedelta(days=2))
    store.gaps[previous] = error
    monkeypatch.setattr(collection, "_wanted", lambda *_: iter(()))
    monkeypatch.setattr(point_history, "HISTORY_DAYS", 3)
    monkeypatch.setattr(archive, "FIRST_WEATHERNEXT_DAY", DAY + timedelta(days=2))
    collection.deliver_centre_run(previous.job, paid_meter=centre_run_meter)
    cloud_rows = CentreRun.objects.filter(source=Source.CLOUD_LAYERS)
    earlier = cloud_rows.filter(day=previous.day)
    assert list(earlier.values_list("gap", flat=True)) == gaps
    if gaps:
        assert earlier.get().layout["points"] == [list(A)]
    assert list(cloud_rows.filter(day=older.day).values_list("gap", flat=True)) == (
        [""] if gaps else []
    )


def test_a_young_unreadable_cloud_file_can_still_supply_the_plant(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    approve(A)
    live_plant(*A)
    tomorrow = cloud_run(DAY + timedelta(days=1))
    store.gaps[tomorrow] = "invalid_provider_schema"
    deliver(tomorrow)
    assert not CentreRun.objects.exists()
    assert not WeatherReceipt.objects.exists()

    del store.gaps[tomorrow]
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(hours=1))
    deliver(tomorrow)
    assert CentreRun.objects.get(gap="").layout["points"] == [list(A)]


def test_a_queued_point_run_with_no_active_point_reads_nothing(store: Store) -> None:
    with CaptureQueriesContext(connection) as queries:
        deliver(CLOUDS)
    assert all(CentreRun._meta.db_table not in query["sql"] for query in queries)
    assert not store.asked
    assert not CentreRun.objects.exists()
    assert not WeatherReceipt.objects.exists()


def test_a_legacy_insert_without_part_still_creates_part_zero() -> None:

    with connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO weather_centres_centrerun
                (source, starts_at, day, gap, road, read_at, seconds,
                 downloaded_bytes, layout, sha256)
            VALUES (%s, %s, %s, 'missing', '', %s, 0, 0, '{}', '')
            RETURNING part
            """,
            [Source.WEATHERNEXT, DAWN.starts_at, DAY, NOW],
        )
        assert cursor.fetchone() == (0,)


def test_a_missing_archive_can_still_arrive_after_the_last_look(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    approve(A)
    now = last_look(DAY) + timedelta(hours=1)
    monkeypatch.setattr(timezone, "now", lambda: now)
    store.gaps[DAWN] = NOT_READY
    deliver(DAWN)
    assert not CentreRun.objects.exists()

    now += timedelta(hours=3)
    store.gaps.clear()
    deliver(DAWN)
    assert CentreRun.objects.get(day=DAY).road == "google"


def test_a_global_gap_from_an_earlier_release_is_not_asked_again(store: Store) -> None:
    approve(A)
    CentreRun.objects.create(
        source=Source.WEATHERNEXT, starts_at=DAWN.starts_at, day=DAY, gap="missing", read_at=NOW
    )
    deliver(DAWN)
    deliver(EVENING)
    assert store.asked == {EVENING: 1}


def test_stopped_points_are_not_asked_for(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    _, plant, _ = retrospective_plant(monkeypatch)
    weather_feed(plant, status="stopped")
    approve(A)
    deliver(CLOUDS)
    assert CentreRun.objects.get().layout["points"] == [list(A)]


def test_archive_clouds_cannot_spend_the_morning_reserve(
    store: Store, settings: LazySettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.PYRACAST_OPENMETEO_API_KEY = "test-cloud-history"
    service = WeatherService.objects.get(mode="paid")
    assert service.active_terms is not None
    guard = capacity(service, service.active_terms, NOW).guard
    WeatherUsage.objects.create(
        service=service,
        utc_date=NOW.date(),
        usage_class=Usage.ENTRY,
        calls=guard,
        billed_weight=guard,
    )
    approve(A)
    run = cloud_run(DAY - timedelta(days=1))
    store.gaps[run] = NOT_READY
    paid_requests: list[httpx.Request] = []

    def exchange(request: httpx.Request) -> httpx.Response:
        paid_requests.append(request)
        return _paid_answer(run, [A])

    monkeypatch.setattr(
        paid_clouds, "open_client", lambda _, **kw: open_client(httpx.MockTransport(exchange), **kw)
    )
    deliver(run)

    assert not paid_requests
    assert not WeatherReceipt.objects.exists()
    spec = ExchangeSpec(Mode.PAID, Endpoint.ENSEMBLE, ExchangeKind.ENSEMBLE, "/v1/ensemble", 1, 24)
    charge = centre_run_meter(configured_access()).prepare(spec, NOW)
    charge.before_send()
    charge.finish(ExchangeOutcome(status_code=200), NOW)
    assert WeatherReceipt.objects.get().usage_class == Usage.MORNING


def test_archive_cloud_purchase_cannot_reserve_during_morning_protection(
    settings: LazySettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.PYRACAST_OPENMETEO_API_KEY = "test-cloud-history"
    run = cloud_run(DAY - timedelta(days=1))
    now = NOW.replace(hour=5, minute=30)
    monkeypatch.setattr(timezone, "now", lambda: now)
    paid_requests: list[httpx.Request] = []

    def exchange(request: httpx.Request) -> httpx.Response:
        paid_requests.append(request)
        return _paid_answer(run, [A])

    monkeypatch.setattr(
        paid_clouds, "open_client", lambda _, **kw: open_client(httpx.MockTransport(exchange), **kw)
    )
    access = configured_access()
    meter = centre_run_meter(access, points=[A])
    with pytest.raises(OpenMeteoError, match="live_priority") as refused:
        paid_clouds.read_paid_clouds(run, [A], access, meter, timezone.now)
    assert refused.value.retryable
    assert not paid_requests
    assert not WeatherReceipt.objects.exists()

    now = now.replace(hour=6, minute=11)
    answer = paid_clouds.read_paid_clouds(run, [A], access, meter, timezone.now)
    assert answer is not None
    assert answer.layout["points"] == [A]
    assert len(paid_requests) == 1
    assert WeatherReceipt.objects.get().possible_transmission


def test_an_expired_history_turn_leaves_the_run_for_the_next_delivery(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    approve(A)
    elapsed = iter((0.0, 95.0))
    monkeypatch.setattr(collection, "monotonic", lambda: next(elapsed, 95.0))
    with CaptureQueriesContext(connection) as queries:
        collection.deliver_centre_run(CLOUDS.job, paid_meter=centre_run_meter)
    assert len(queries) == 2  # Only taking and releasing the advisory lock.
    assert not store.asked
    assert not CentreRun.objects.exists()

    deliver(CLOUDS)
    assert CentreRun.objects.get(gap="").layout["points"] == [list(A)]


def test_a_stored_run_can_exhaust_the_history_turn(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    approve(A)
    elapsed = 0.0
    monkeypatch.setattr(collection, "monotonic", lambda: elapsed)
    monkeypatch.setattr(collection, "_wanted", lambda *_: iter(()))

    def slow_archive(
        run: Run, road: Road, points: list[tuple[float, float]], *, seconds: float
    ) -> ReadRun:
        nonlocal elapsed
        elapsed += 95
        return store(run, road, points, seconds=seconds)

    monkeypatch.setattr(collection, "read_apart", slow_archive)
    collection.deliver_centre_run(CLOUDS.job, paid_meter=centre_run_meter)

    assert store.asked == {CLOUDS: 1}
    assert CentreRun.objects.get().starts_at == CLOUDS.starts_at


@pytest.mark.parametrize("already", [True, False])
@pytest.mark.parametrize("live_run", ["due", "sent", "read"])
def test_a_history_turn_reads_no_run_while_a_live_one_waits(
    store: Store, monkeypatch: pytest.MonkeyPatch, live_run: str, already: bool
) -> None:
    approve(A)
    older = cloud_run(DAY - timedelta(days=1))
    live = morning_run(DAY + timedelta(days=1))
    monkeypatch.setattr(point_history, "HISTORY_DAYS", 2)
    monkeypatch.setattr(collection, "_wanted", lambda *_: iter((live,)))
    monkeypatch.setattr(archive, "FIRST_WEATHERNEXT_DAY", DAY + timedelta(days=2))

    def goes_live() -> None:
        live_plant(*A)
        if live_run == "sent":
            assert claim_dispatch(live, NOW)
        elif live_run == "read":
            keep(Site(*A, 0), live)

    def reading(
        run: Run, road: Road, points: list[tuple[float, float]], *, seconds: float
    ) -> ReadRun:
        if not already and not store.asked:
            goes_live()
        return store(run, road, points, seconds=seconds)

    monkeypatch.setattr(collection, "read_apart", reading)
    if already:
        goes_live()
        following = collection.next_run(NOW, past_only=True)
        assert following == (CLOUDS if live_run == "read" else None)

    collection.deliver_centre_run(CLOUDS.job, paid_meter=centre_run_meter)

    if live_run == "read":
        assert store.asked == {CLOUDS: 1, older: 1}
    else:
        assert store.asked == ({} if already else {CLOUDS: 1})


def test_history_that_was_sent_before_a_plant_went_live_lets_its_run_go_first(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    approve(A)
    live = morning_run(DAY + timedelta(days=1))
    monkeypatch.setattr(point_history, "HISTORY_DAYS", 2)
    monkeypatch.setattr(collection, "_wanted", lambda *_: iter((live,)))
    monkeypatch.setattr(archive, "FIRST_WEATHERNEXT_DAY", DAY + timedelta(days=2))
    actor = MagicMock()
    for _ in range(2):
        assert collection.dispatch_centre_run(actor, now=NOW) == 1
    sent = [call.args[0] for call in actor.send.call_args_list]
    live_plant(*A)

    for job in sent:
        collection.deliver_centre_run(job, paid_meter=centre_run_meter)

    assert not store.asked
    assert collection.next_run(NOW) == live
    keep(Site(*A, 0), live)
    for _ in range(2):
        assert collection.dispatch_centre_run(actor, now=NOW) == 1
    assert [call.args[0] for call in actor.send.call_args_list[2:]] == sent


def test_a_live_run_that_finds_the_worker_busy_is_sent_again_at_once(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    live_plant(*A)
    live = morning_run(DAY + timedelta(days=1))
    monkeypatch.setattr(collection, "_wanted", lambda *_: iter((live,)))
    actor = MagicMock()
    assert collection.dispatch_centre_run(actor, now=NOW) == 1
    with ThreadPoolExecutor(1) as other, collection.only_reading() as free:
        assert free
        other.submit(deliver, live).result(timeout=10)
        other.submit(connections.close_all).result(timeout=10)
    assert not store.asked

    assert collection.dispatch_centre_run(actor, now=NOW) == 1

    assert {call.args for call in actor.send.call_args_list} == {(live.job,)}


def test_weather_is_read_from_where_the_learning_of_the_first_past_day_begins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    approve(A)
    for module in (point_history, collection):
        monkeypatch.setattr(module, "HISTORY_DAYS", 365)
    late = datetime(2027, 12, 8, 12, tzinfo=UTC)

    def first_days() -> set[date]:
        due = _due(late)
        return {
            min(run.day for run in due if run.source == source)
            for source in (Source.ENSEMBLE, Source.MET_OFFICE, Source.CLOUD_LAYERS)
        }

    first = date(2026, 2, 1)
    assert first_days() == {first}
    for run in (ensemble_run(first), morning_run(first), cloud_run(first)):
        stored_run(Site(*A, 0), run, 1.0).save()
    assert first_days() == {first + ONE_DAY}
    moved_to(date(2026, 10, 1))
    assert first_days() == {date(2026, 8, 1)}
    moved_to(date(2027, 11, 1))
    assert first_days() == {date(2026, 12, 9)}


def test_history_turn_ends_when_the_paid_read_no_longer_fits(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    approve(A)
    missing = cloud_run(DAY - timedelta(days=1))
    store.gaps[missing] = NOT_READY
    elapsed = [0.0]
    monkeypatch.setattr(point_history, "HISTORY_DAYS", 3)
    monkeypatch.setattr(archive, "FIRST_WEATHERNEXT_DAY", DAY + timedelta(days=2))
    monkeypatch.setattr(collection, "_wanted", lambda *_: iter(()))
    monkeypatch.setattr(collection, "monotonic", lambda: elapsed[0])

    def slow_archive(
        run: Run, road: Road, points: list[tuple[float, float]], *, seconds: float
    ) -> ReadRun:
        elapsed[0] += 60 if run == CLOUDS else 15
        return store(run, road, points, seconds=seconds)

    monkeypatch.setattr(collection, "read_apart", slow_archive)
    paid = MagicMock()
    collection.deliver_centre_run(CLOUDS.job, paid_meter=paid)

    assert store.asked == {CLOUDS: 1, missing: 1}
    assert list(CentreRun.objects.values_list("starts_at", flat=True)) == [CLOUDS.starts_at]
    paid.assert_not_called()


@pytest.mark.parametrize("refusal", ["paid_mode_required", "monthly_limit"])
def test_unfillable_cloud_archive_gets_only_one_attempt_per_poll_for_an_hour(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    pyracast_logs: pytest.LogCaptureFixture,
    refusal: str,
) -> None:
    approve(A)
    start = NOW + timedelta(hours=1)
    now = start
    monkeypatch.setattr(timezone, "now", lambda: now)
    monkeypatch.setattr(collection, "_wanted", lambda *_: iter(()))
    monkeypatch.setattr(point_history, "HISTORY_DAYS", 275)
    monkeypatch.setattr(archive, "FIRST_WEATHERNEXT_DAY", DAY + timedelta(days=2))
    store.gaps.update({cloud_run(DAY - timedelta(days=day)): NOT_READY for day in range(275)})
    if refusal == "paid_mode_required":
        settings.DEBUG = True
        settings.PYRACAST_OPENMETEO_API_KEY = ""
    else:
        settings.PYRACAST_OPENMETEO_API_KEY = "test-monthly-limit"
        WeatherService.objects.filter(mode="free").update(in_use=False)
        service = WeatherService.objects.get(mode="paid")
        assert service.active_terms is not None
        guard = capacity(service, service.active_terms, NOW).guard
        WeatherUsage.objects.create(
            service=service,
            utc_date=NOW.date(),
            usage_class=Usage.ENTRY,
            calls=guard,
            billed_weight=guard,
        )
    actor = MagicMock()
    for tick in range(120):
        now = start + timedelta(seconds=30 * tick)
        assert collection.dispatch_centre_run(actor, now=now) == 1
        job = actor.send.call_args.args[0]
        collection.deliver_centre_run(job, paid_meter=centre_run_meter)
        assert store.asked.total() == tick + 1

    assert len(store.asked) == 120
    assert f"road=paid code={refusal}" in pyracast_logs.text
    assert not CentreRun.objects.exists()
    assert not WeatherReceipt.objects.exists()


def test_a_settled_absence_stays_global_after_a_worker_crash(
    store: Store, settings: LazySettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.PYRACAST_OPENMETEO_API_KEY = "test-cloud-history"
    run = cloud_run(DAY - timedelta(days=1))
    store.gaps[run] = NOT_READY
    approve(A)

    def interrupted(
        run: Run, points: object, access: object, meter: ExchangeMeter, now: Callable[[], datetime]
    ) -> None:
        spec = ExchangeSpec(
            Mode.PAID, Endpoint.SINGLE_RUNS, ExchangeKind.SINGLE_RUNS, "/v1/forecast", 3, 72
        )
        exchange = meter.prepare(spec, now())
        exchange.before_send()
        exchange.finish(
            ExchangeOutcome(status_code=400, error_code="provider_run_unavailable"), now()
        )
        raise SystemExit

    monkeypatch.setattr(collection, "read_paid_clouds", interrupted)
    with pytest.raises(SystemExit):
        deliver(run)
    approve(B)
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(minutes=2))
    deliver(run)
    assert CentreRun.objects.get().layout == {}
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(minutes=4))
    deliver(run)
    assert WeatherReceipt.objects.count() == 1


def test_missing_archive_box_does_not_erase_an_existing_point(store: Store) -> None:
    approve(A)
    site = Site(*A, 0)
    (kept,) = keep(site, DAWN)
    store.gaps[DAWN] = NOT_READY

    deliver(DAWN)
    deliver(DAWN)

    assert store.asked == {DAWN: 1}
    assert CentreRun.objects.get(gap="missing").layout == {}
    assert read_source(Source.WEATHERNEXT, site, DAY, DAY, known_at=NOW).runs == [kept]


def test_a_history_turn_continues_after_storing_only_a_box(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    approve(A)
    keep(Site(*A, 0), DAWN)
    monkeypatch.setattr(collection, "_wanted", lambda *_: iter(()))

    collection.deliver_centre_run(DAWN.job, paid_meter=centre_run_meter)

    assert WeatherNextBox.objects.filter(pk=DAWN.starts_at).exists()
    assert CentreRun.objects.filter(source=Source.CLOUD_LAYERS, day=DAY, gap="").exists()


def test_history_turn_propagates_an_unexpected_write_failure(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    approve(A)
    write = MagicMock(side_effect=IntegrityError("write failed"))
    monkeypatch.setattr(CentreRun.objects, "bulk_create", write)

    with pytest.raises(IntegrityError, match="write failed"):
        collection.deliver_centre_run(CLOUDS.job, paid_meter=centre_run_meter)

    assert store.asked == {CLOUDS: 1}
    assert not CentreRun.objects.exists()


def test_live_targets_use_the_layout_on_each_local_day(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    today_only = live_plant(*A)
    tomorrow_only = live_plant(*B)
    future = live_plant(38, 34)
    unsupported = live_plant(38, 35)

    def change(plant: Plant, *, starts: int, fault: bool = False) -> None:
        capacity = latest_capacity(plant.pk)
        assert capacity is not None
        (row,) = capacity_rows(capacity)
        first = DAY + timedelta(days=starts)
        rows: tuple[Row, ...]
        if fault:
            rows = (row, replace(row, entry=2, first_day=first, export_limit_mw=None))
        else:
            rows = (replace(row, first_day=first),)
        replace_capacity_rows(plant, rows)

    change(today_only, starts=1, fault=True)
    change(tomorrow_only, starts=1)
    change(future, starts=4)
    change(unsupported, starts=0, fault=True)
    today_only.region.delivery_ends_at = NOW - timedelta(hours=15)
    today_only.region.save(update_fields=("delivery_ends_at",))
    now = NOW.replace(hour=20, minute=59)
    monkeypatch.setattr(timezone, "now", lambda: now)
    assert collection._points(now).live == {A, B}
    now += timedelta(minutes=1)
    assert collection._points(now).live == {B}
    live_plant(41.0001, 39.0001)
    run = cloud_run(DAY + timedelta(days=2))
    deliver(run)
    assert store.asked == {run: 1}
    assert CentreRun.objects.get().layout["points"] == [list(B)]


@pytest.mark.parametrize("change", ["suspended", "moved", "trashed", "internal", "zone"])
def test_queued_cloud_and_grid_jobs_recheck_the_approved_site(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    with monkeypatch.context() as clock:
        system, _ = make_plant(clock, mounting_type="tracking")
    region = system.region
    now = NOW.replace(hour=18)
    monkeypatch.setattr(timezone, "now", lambda: now)
    run = cloud_run(DAY + timedelta(days=2))
    actor = MagicMock()
    assert collection.dispatch_centre_run(actor, now=now) == 1
    queued = Run.of_job(actor.send.call_args.args[0])
    if change == "moved":
        correct_location(
            Platform(system.admin),
            region.pk,
            expected_revision=region.revision,
            latitude=38.5,
            longitude=32.0,
            reason="Correct the pin",
        )
        region.refresh_from_db()
        with transaction.atomic():
            set_review_status(region, RegionStatus.APPROVED)
    elif change == "suspended":
        with transaction.atomic():
            set_review_status(region, RegionStatus.SUSPENDED)
    elif change == "trashed":
        trash_region(Member(system.member), system.tenant.pk, region.pk)
    elif change == "internal":
        system.tenant.is_internal = True
        system.tenant.save(update_fields=("is_internal",))
    else:
        region.timezone = "UTC"
        region.save(update_fields=("timezone",))
    approve(A)
    deliver(queued)
    deliver(run)
    deliver(ensemble_run(run.day))
    deliver(morning_run(DAY + timedelta(days=1)))
    assert not store.asked
    assert not CentreRun.objects.exists()
    settled = now + DISPATCH_COOL
    assert collection.next_run(settled) == collection.next_run(settled, past_only=True)
    deliver(CLOUDS)
    assert CentreRun.objects.get().layout["points"] == [list(A)]


def _store_box(run: Run, *, refuse: bool = False) -> None:
    box = box_of(run)
    WeatherNextBox.objects.create(
        starts_at=run.starts_at,
        published_at=box.published_at,
        first_seen_at=box.first_seen_at,
        downloaded_bytes=box.downloaded_bytes,
        content=packed(np.full(BOX_SHAPE, float(MISSING_LIGHT)), 1) if refuse else box.content,
    )


@pytest.mark.parametrize("cached", [False, True])
def test_late_dawn_still_supplies_both_days_after_evening_arrived(
    store: Store, monkeypatch: pytest.MonkeyPatch, cached: bool
) -> None:
    now = last_look(DAY) + timedelta(minutes=31)
    monkeypatch.setattr(timezone, "now", lambda: now)
    monkeypatch.setattr(collection, "_wanted", lambda *_: iter((DAWN, EVENING)))
    weather_feed(live_plant(*B), status="stopped")
    keep(Site(*B, 0), EVENING)
    if cached:
        _store_box(DAWN)
    actor = MagicMock()
    assert collection.dispatch_centre_run(actor, now=now) == 1
    actor.send.assert_called_once_with(DAWN.job)
    deliver(DAWN)
    deliver(DAWN)
    rows = CentreRun.objects.filter(starts_at=DAWN.starts_at, gap="")
    assert rows.get(day=DAY).layout["points"] == [list(B)]
    assert rows.get(day=DAY - timedelta(days=1)).layout["points"] == [list(B)]
    assert read_source(Source.WEATHERNEXT, Site(*B, 0), DAY, DAY, known_at=NOW).runs == [
        rows.get(day=DAY)
    ]
    assert store.asked == {DAWN: 1 if cached else 2}
    assert collection.next_run(now) is None


@pytest.mark.parametrize("cached", [False, True])
def test_refused_late_dawn_uses_evening_without_a_fictitious_gap(
    store: Store, monkeypatch: pytest.MonkeyPatch, cached: bool
) -> None:
    now = last_look(DAY) + timedelta(minutes=31)
    monkeypatch.setattr(timezone, "now", lambda: now)
    monkeypatch.setattr(collection, "_wanted", lambda *_: iter((DAWN, EVENING)))
    live_plant(*B)
    _store_box(DAWN, refuse=True)
    if cached:
        _store_box(EVENING)
    deliver(DAWN)
    connection.close()
    actor = MagicMock()
    assert collection.dispatch_centre_run(actor, now=now) == 1
    actor.send.assert_called_once_with(EVENING.job)
    deliver(EVENING)
    deliver(DAWN)
    assert collection.next_run(now) is None
    assert not CentreRun.objects.exclude(gap="").exists()
    reading = read_source(Source.WEATHERNEXT, Site(*B, 0), DAY, DAY, known_at=NOW)
    assert reading.runs[0].starts_at == EVENING.starts_at
    assert store.asked == ({DAWN: 1} if cached else {DAWN: 1, EVENING: 1})
    assert not WeatherReceipt.objects.exists()


def test_approval_after_batch_selection_leaves_dawn_for_the_live_worker(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = last_look(DAY) + timedelta(minutes=31)
    monkeypatch.setattr(timezone, "now", lambda: now)
    monkeypatch.setattr(collection, "_wanted", lambda *_: iter((DAWN,)))
    approve(A)
    select = collection.next_run

    def approve_after_selection(at: datetime, *, past_only: bool) -> Run:
        assert past_only
        assert select(at, past_only=True) == DAWN
        transaction.on_commit(lambda: live_plant(*B))
        return DAWN

    monkeypatch.setattr(collection, "next_run", approve_after_selection)
    previous = cloud_run(DAY - timedelta(days=1))
    collection.deliver_centre_run(previous.job, paid_meter=centre_run_meter)
    assert store.asked == {previous: 1}
    assert not CentreRunState.objects.filter(starts_at=DAWN.starts_at).exists()
    assert select(now) == DAWN
    deliver(DAWN)
    assert CentreRun.objects.get(starts_at=DAWN.starts_at, day=DAY).layout["points"] == [
        list(A),
        list(B),
    ]


def test_an_expired_icon_job_cannot_use_history_authority(store: Store) -> None:
    approve(A)
    deliver(icon_run(DAY))
    assert not store.asked
    assert not CentreRun.objects.exists()


def test_history_batch_leaves_tomorrow_unfinished_until_live_work_is_done(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = last_look(DAY) + timedelta(minutes=31)
    monkeypatch.setattr(timezone, "now", lambda: now)
    monkeypatch.setattr(collection, "_wanted", lambda *_: iter((DAWN,)))
    approve(A)
    assert collection.next_run(now, past_only=True) == DAWN
    live_plant(*B)
    assert collection.next_run(now, past_only=True) is None
    previous = cloud_run(DAY - timedelta(days=1))
    collection.deliver_centre_run(previous.job, paid_meter=centre_run_meter)
    states = CentreRunState.objects.filter(source=DAWN.source, starts_at=DAWN.starts_at)
    assert not states.filter(held_at__isnull=False).exists()
    assert collection.next_run(now) == DAWN
    deliver(DAWN)
    assert states.get().held_at == now
    assert CentreRun.objects.get(starts_at=DAWN.starts_at, day=DAY - timedelta(days=1)).layout[
        "points"
    ] == [list(B)]
    assert store.asked[DAWN] == 2


@pytest.mark.parametrize("history", [False, True])
def test_after_last_look_new_live_points_get_both_days_from_public_files(
    store: Store, monkeypatch: pytest.MonkeyPatch, history: bool
) -> None:
    now = last_look(DAY) + timedelta(minutes=31)
    monkeypatch.setattr(timezone, "now", lambda: now)
    if history:
        approve(A)
    plant = live_plant(*B)
    weather_feed(plant, status="stopped")
    others = [r.job for r in collection._wanted(now, ()) if r != DAWN]
    assert collection.next_run(now, without=others) == DAWN
    if not history:
        assert all(due.live for due in collection._due_runs_with_mode(now))
    collection.deliver_centre_run(DAWN.job, paid_meter=centre_run_meter)
    held = CentreRun.objects.filter(starts_at=DAWN.starts_at)
    assert held.get(day=DAY).layout["points"] == ([list(A), list(B)] if history else [list(B)])
    assert held.get(day=DAY - timedelta(days=1)).layout["points"] == [list(B)]
    assert store.asked == {DAWN: 2}
    late = (40.0, 32.0)
    live_plant(*late)
    assert collection.next_run(now, without=others) == DAWN
    deliver(DAWN)
    deliver(DAWN)
    assert store.asked == {DAWN: 2}
    assert list(held.filter(part=1).values_list("layout__points", flat=True)) == [[list(late)]] * 2
    assert collection.next_run(now, without=others) != DAWN
    assert not WeatherReceipt.objects.exists()


def test_archive_stopped_during_public_failure_cannot_open_a_metered_road(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plant = live_plant(*A)
    approve(A)
    run = cloud_run(DAY - timedelta(days=3))
    calls = []

    def fail(
        asked: Run, road: Road, points: list[tuple[float, float]], *, seconds: float
    ) -> ReadRun:
        calls.append((asked, road, points))
        weather_feed(plant, status="stopped")
        raise OpenMeteoError(NOT_READY, retryable=True)

    monkeypatch.setattr(collection, "read_apart", fail)
    reserve = MagicMock(side_effect=AssertionError("No archive fallback"))
    monkeypatch.setattr(collection, "ask_open_road", reserve)
    deliver(run)
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(hours=2))
    for stale in (run, DAWN, morning_run(DAY), ensemble_run(DAY)):
        collection.deliver_centre_run(stale.job, paid_meter=centre_run_meter)
    assert calls == [(run, Road.AWS, [A])]
    assert not CentreRun.objects.exists()
    assert not WeatherNextBox.objects.exists()
    assert not WeatherReceipt.objects.exists()
    assert all(due.live for due in collection._due_runs_with_mode(NOW))
    reserve.assert_not_called()
