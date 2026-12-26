from collections import Counter
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import httpx
import numpy as np
import pytest
from django.conf import LazySettings
from django.utils import timezone

from pyracast.forecast_method.contract import Site
from pyracast.hosted_weather.models import WeatherReceipt
from pyracast.method_forecasts.centre_weather import RecordedRuns, pins_of, read_source, sources_of
from pyracast.openmeteo.client import OpenMeteoError, open_client
from pyracast.openmeteo.public_store.child import NOT_READY
from pyracast.weather_centres import collection, point_history
from pyracast.weather_centres.models import CentreRun, WeatherNextBox
from pyracast.weather_centres.reading import paid_clouds
from pyracast.weather_centres.reading.child import ReadRun
from pyracast.weather_centres.reading.cloud_layers import HOURS
from pyracast.weather_centres.reading.weathernext_files import BOX_SHAPE, WRITTEN_LATE
from pyracast.weather_centres.reads import newest_light_runs, source_states
from pyracast.weather_centres.runs import (
    Road,
    Run,
    Source,
    cloud_run,
    ensemble_run,
    last_look,
    morning_run,
    weathernext_runs,
)
from pyracast.weather_centres.values import packed
from tests.support.centre_weather import keep
from tests.support.method_issues import open_point_feed
from tests.support.weather_centres import deliver

pytestmark = pytest.mark.django_db(transaction=True)

DAY = date(2026, 12, 1)
NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)
A, B = (39.0, 41.0), (41.0, 39.0)
DAWN, EVENING = weathernext_runs(DAY)
CLOUDS = cloud_run(DAY)


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    monkeypatch.setattr(point_history, "HISTORY_DAYS", 1)
    monkeypatch.setattr(collection, "HISTORY_DAYS", 1)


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
    ) -> ReadRun:
        self.asked[run] += 1
        if error := self.gaps.get(run):
            raise OpenMeteoError(error, retryable=error == NOT_READY)
        if run.source == Source.WEATHERNEXT:
            assert (road, points) == (Road.GOOGLE, [])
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
    states = source_states()
    newest = {row.pk for row in newest_light_runs()}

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
    assert source_states() == states
    assert {row.pk for row in newest_light_runs()} == newest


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


def test_a_weather_point_halfway_between_cells_uses_the_float32_grid(store: Store) -> None:
    point = (39.0, 33.05)
    approve(point)
    deliver(DAWN)
    reading = read_source(Source.WEATHERNEXT, Site(*point, 0), DAY, DAY, known_at=NOW)
    assert reading.by_day[DAY].tolist() == [331] * 24


def test_a_pinned_point_keeps_its_evening_values_after_a_dawn_part_arrives(store: Store) -> None:
    approve(A)
    site = Site(*A, 0)
    [evening] = keep(site, EVENING)
    CentreRun.objects.create(
        source=Source.WEATHERNEXT, starts_at=DAWN.starts_at, day=DAY, gap="missing", read_at=NOW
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
    assert collection.next_run(NOW, without=without, tries={DAWN.job: 1}) == cloud_run(days[1])
    without.add(cloud_run(days[1]).job)
    assert collection.next_run(NOW, without=without, tries={DAWN.job: 1}) == other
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
    deliver(run)
    deliver(run)
    deliver(run)

    receipt = WeatherReceipt.objects.order_by("pk").first()
    assert receipt is not None
    assert (receipt.estimated_weight, receipt.usage_class, receipt.possible_transmission) == (
        Decimal("2"),
        "morning",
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


@pytest.mark.parametrize("damage", ["offset", "coordinates", "hour", "units", "missing"])
def test_paid_clouds_keep_gaps_for_invalid_or_incomplete_answers(
    store: Store, settings: LazySettings, monkeypatch: pytest.MonkeyPatch, damage: str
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
            case "missing":
                damaged["hourly"]["cloud_cover_low"][40] = None
        return httpx.Response(200, json=payload)

    monkeypatch.setattr(
        paid_clouds,
        "open_client",
        lambda _, **hooks: open_client(httpx.MockTransport(exchange), **hooks),
    )
    deliver(run)
    deliver(run)

    assert WeatherReceipt.objects.count() == 1
    gap = CentreRun.objects.exclude(gap="").get()
    assert gap.layout["points"] == ([list(A)] if damage == "missing" else [list(A), list(B)])
    assert CentreRun.objects.filter(gap="").exists() == (damage == "missing")
