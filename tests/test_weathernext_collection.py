from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import httpx
import numpy as np
import pytest
from django.conf import LazySettings
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast.hosted_weather.models import (
    Usage,
    WeatherIncident,
    WeatherReceipt,
    WeatherService,
    WeatherUsage,
)
from pyracast.method_forecasts.weather_requests import DatabaseExchangeMeter, centre_run_meter
from pyracast.openmeteo.access import configured_access
from pyracast.openmeteo.client import (
    Endpoint,
    ExchangeKind,
    ExchangeOutcome,
    ExchangeSpec,
    OpenMeteoError,
    get_json,
    open_client,
)
from pyracast.openmeteo.public_store.child import NOT_READY
from pyracast.weather_centres import collection, point_history
from pyracast.weather_centres.models import CentreRun, CentreRunState, WeatherNextBox
from pyracast.weather_centres.reading.child import MOST_SECONDS, ReadRun
from pyracast.weather_centres.reading.weathernext_files import (
    BAD_INIT_TIME,
    BOX_SHAPE,
    WRITTEN_LATE,
    box_cell,
)
from pyracast.weather_centres.runs import Road, Run, Source, bid_run, last_look, weathernext_runs
from pyracast.weather_centres.state import ClaimedTry, claim_try
from pyracast.weather_centres.values import MISSING_LIGHT, packed, unpacked
from tests.support.weather_accounts import UNKNOWN_KEY, deny_access
from tests.support.weather_centres import deliver, live_plant, live_point_feed
from tests.support.weathernext import (
    ARRIVES_AFTER,
    LIGHT,
    MODEL,
    Answer,
    WeatherNextService,
    note_of,
    serve,
)

pytestmark = pytest.mark.django_db

DAY = date(2026, 12, 26)
DAWN_RUN, EVENING_RUN = weathernext_runs(DAY)
BID_RUN = bid_run(DAY)
LATER_RUN = Run(Source.WEATHERNEXT, DAWN_RUN.starts_at + timedelta(hours=6))
EVENING = datetime(2026, 12, 24, 22, 10, tzinfo=UTC)
DAWN = datetime(2026, 12, 25, 4, 10, tzinfo=UTC)
MINUTE = timedelta(minutes=1)
QUOTA = {"error": True, "reason": "Your API key is over quota."}
OTHER_LIGHT = tuple(value + 5 if value else 0 for value in LIGHT)


@pytest.fixture(autouse=True)
def key(settings: LazySettings) -> None:
    settings.PYRACAST_OPENMETEO_API_KEY = "test-only-WEATHER"


@pytest.fixture
def at(monkeypatch: pytest.MonkeyPatch) -> Callable[[datetime], None]:
    """Moves one clock, so that a reading under way sees the time pass."""
    clock = [DAWN]
    monkeypatch.setattr(timezone, "now", lambda: clock[0])
    return lambda moment: clock.__setitem__(0, moment)


@pytest.fixture(autouse=True)
def feed(at: Callable[[datetime], None], request: pytest.FixtureRequest) -> None:
    at(DAWN)
    latitude, longitude = getattr(request, "param", (39.05, 35.05))
    live_point_feed(latitude, longitude, "Europe/Istanbul", DAWN)


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch) -> WeatherNextService:
    return serve(monkeypatch, WeatherNextService([note_of(DAWN_RUN)]))


def values(row: CentreRun) -> list[list[float]]:
    held: list[list[float]] = unpacked(
        bytes(row.content or b""), row.layout["shape"], row.layout["per_unit"]
    ).tolist()
    return held


@dataclass
class Files:
    """Google's files, which hold no run until they are told to."""

    there: bool = False
    asked: list[Run] = field(default_factory=list)
    seconds: float = 0
    before_answer: Callable[[], None] = lambda: None

    def __call__(
        self,
        run: Run,
        road: Road,
        points: list[tuple[float, float]],
        *,
        seconds: float,
        day: date | None = None,
    ) -> ReadRun:
        assert road == Road.GOOGLE
        assert 0 < seconds <= MOST_SECONDS
        self.asked.append(run)
        self.seconds = seconds
        self.before_answer()
        if not self.there:
            raise OpenMeteoError(NOT_READY, retryable=True)
        if day is not None:
            assert points
            point_values = np.broadcast_to(np.array(OTHER_LIGHT), (len(points), 24))
            return ReadRun(
                published_at=run.starts_at + timedelta(hours=7, minutes=10),
                first_seen_at=timezone.now(),
                downloaded_bytes=450_000_000,
                layout={
                    "points": [list(point) for point in points],
                    "hours_end_utc": list(range(1, 25)),
                    "shape": list(point_values.shape),
                    "per_unit": 1,
                },
                content=packed(point_values, 1),
            )
        assert points == []
        values = np.broadcast_to(np.array(OTHER_LIGHT)[:, None, None], BOX_SHAPE)
        return ReadRun(
            published_at=run.starts_at + timedelta(hours=7, minutes=10),
            first_seen_at=timezone.now(),
            downloaded_bytes=450_000_000,
            layout={
                "hours_end_utc": list(range(1, 25)),
                "shape": list(BOX_SHAPE),
                "per_unit": 1,
            },
            content=packed(values, 1),
        )


@pytest.fixture(autouse=True)
def files(monkeypatch: pytest.MonkeyPatch) -> Files:
    files = Files()
    monkeypatch.setattr(point_history, "HISTORY_DAYS", 1)
    monkeypatch.setattr(collection, "HISTORY_DAYS", 1)
    monkeypatch.setattr(collection, "read_apart", files)
    monkeypatch.setattr(collection, "_younger_light", lambda *_: [])
    return files


def _on_the_25th(clock: str) -> datetime:
    return datetime.combine(date(2026, 12, 25), time.fromisoformat(clock), UTC)


def test_the_run_before_the_bid_comes_from_the_files_without_the_paid_service(
    service: WeatherNextService, files: Files, at: Callable[[datetime], None]
) -> None:
    at(_on_the_25th("07:10"))
    deliver(BID_RUN)
    assert not CentreRun.objects.exists()

    at(_on_the_25th("07:11"))
    files.there = True
    deliver(BID_RUN)

    tomorrow_row = CentreRun.objects.get(day=DAY)
    today_row = CentreRun.objects.get(day=DAY - timedelta(days=1))
    assert (tomorrow_row.starts_at, tomorrow_row.day, tomorrow_row.road, tomorrow_row.gap) == (
        datetime(2026, 12, 25, tzinfo=UTC),
        DAY,
        "google",
        "",
    )
    assert (today_row.starts_at, today_row.day, today_row.road, today_row.gap) == (
        datetime(2026, 12, 25, tzinfo=UTC),
        DAY - timedelta(days=1),
        "google",
        "",
    )
    assert values(tomorrow_row) == [list(OTHER_LIGHT)]
    assert values(today_row) == [list(OTHER_LIGHT)]
    assert (files.asked, service.requests) == ([BID_RUN] * 3, [])


@pytest.mark.parametrize(("clock", "road"), [("08:39", None), ("08:40", "paid")])
def test_the_paid_service_brings_the_run_that_the_files_still_lack(
    service: WeatherNextService, at: Callable[[datetime], None], clock: str, road: str | None
) -> None:
    now = _on_the_25th(clock)
    at(now)
    service.notes = [note_of(BID_RUN, there_at=now - 10 * MINUTE)]

    deliver(BID_RUN)

    assert [row.road for row in CentreRun.objects.all()] == ([road] if road else [])
    assert bool(service.requests) == bool(road)


def test_a_wrong_paid_run_costs_eighteen_units_for_one_point_in_a_day(
    service: WeatherNextService,
    at: Callable[[datetime], None],
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    now = _on_the_25th("08:40")
    service.notes = [note_of(BID_RUN, there_at=now - 10 * MINUTE)]
    service.light = {"39.05": (*LIGHT[:10], 0, *LIGHT[11:])}
    for minute in range(0, 180, 4):
        at(now + minute * MINUTE)
        deliver(BID_RUN)

    assert not CentreRun.objects.exists()
    assert len(service.requests) == 18
    assert WeatherUsage.objects.get().billed_weight == 18
    assert pyracast_logs.text.count("reason=daylight_zero") == 6
    assert "39.05" not in pyracast_logs.text


@pytest.mark.parametrize("whole", [False, True])
def test_the_bid_keeps_a_public_box_point_beside_a_refused_point(
    service: WeatherNextService,
    files: Files,
    at: Callable[[datetime], None],
    monkeypatch: pytest.MonkeyPatch,
    whole: bool,
) -> None:
    live_point_feed(41.27, 32.68, "Europe/Istanbul", DAWN)
    at(_on_the_25th("08:39"))
    files.there = True

    def read(*args: Any, **kwargs: Any) -> ReadRun:
        answer = files(*args, **kwargs)
        if kwargs.get("day") is not None:
            return answer
        cell = box_cell(39.05, 35.05)
        assert cell is not None
        values = unpacked(answer.content, BOX_SHAPE, 1)
        values[:, cell[0], cell[1]] = MISSING_LIGHT
        if whole:
            values.fill(MISSING_LIGHT)
        return replace(answer, content=packed(values, 1))

    monkeypatch.setattr(collection, "read_apart", read)
    deliver(BID_RUN)
    if whole:
        assert not CentreRun.objects.exists()
    else:
        assert CentreRun.objects.get(day=DAY, gap="").layout["points"] == [[41.27, 32.68]]
        assert CentreRun.objects.get(day=DAY - timedelta(days=1), gap="").layout["points"] == [
            [41.27, 32.68]
        ]
        assert CentreRun.objects.get(day=DAY, gap="missing").layout["points"] == [[39.05, 35.05]]
    assert service.requests == []


def test_a_wrong_paid_point_leaves_a_gap_beside_the_good_point(
    service: WeatherNextService, pyracast_logs: pytest.LogCaptureFixture
) -> None:
    live_point_feed(41.27, 32.68, "Europe/Istanbul", DAWN)
    service.light = {"39.05": (*LIGHT[:10], 0, *LIGHT[11:])}
    deliver(DAWN_RUN)

    assert CentreRun.objects.get(gap="").layout["points"] == [[41.27, 32.68]]
    assert CentreRun.objects.get(gap="missing").layout["points"] == [[39.05, 35.05]]
    assert "points=1 reason=daylight_zero" in pyracast_logs.text


@pytest.mark.parametrize(("clock", "gaps"), [("11:39", 0), ("11:40", 1)])
def test_a_run_that_no_longer_helps_the_bid_is_a_gap_and_nothing_is_asked(
    service: WeatherNextService,
    files: Files,
    at: Callable[[datetime], None],
    clock: str,
    gaps: int,
) -> None:
    at(_on_the_25th(clock))

    deliver(BID_RUN)
    if gaps:
        deliver(BID_RUN)

    assert CentreRun.objects.filter(gap="missing").count() == gaps
    assert len(files.asked) == 1 - gaps
    assert bool(service.requests) == (not gaps)


def test_files_that_fail_at_the_last_use_leave_nothing_to_ask_of_the_paid_service(
    service: WeatherNextService, files: Files, at: Callable[[datetime], None]
) -> None:
    at(_on_the_25th("11:39"))
    files.before_answer = lambda: at(_on_the_25th("11:40"))

    deliver(BID_RUN)

    assert (files.asked, files.seconds) == ([BID_RUN], 60)
    assert service.requests == []
    assert not CentreRun.objects.exists()


def test_the_run_before_the_bid_waits_for_a_point_that_the_paid_service_lacks(
    service: WeatherNextService, files: Files, at: Callable[[datetime], None]
) -> None:
    live_point_feed(41.27, 32.68, "Europe/Istanbul", DAWN)
    now = _on_the_25th("08:40")
    at(now)
    service.notes = [note_of(BID_RUN, there_at=now - 10 * MINUTE)]
    service.light = {"41.27": (None,) * 24}

    deliver(BID_RUN)
    assert len(service.requests) == 3
    assert not CentreRun.objects.exists()

    at(now + MINUTE)
    files.there = True
    deliver(BID_RUN)
    tomorrow_row = CentreRun.objects.get(day=DAY)
    today_row = CentreRun.objects.get(day=DAY - timedelta(days=1))
    assert (tomorrow_row.road, tomorrow_row.layout["points"]) == (
        "google",
        [[39.05, 35.05], [41.27, 32.68]],
    )
    assert (today_row.road, today_row.layout["points"]) == (
        "google",
        [[39.05, 35.05], [41.27, 32.68]],
    )


@pytest.mark.parametrize(
    ("clock", "road"), [("00:39", "google"), ("00:40", "google"), ("04:45", "google")]
)
def test_google_is_first_for_the_morning_forecast(
    service: WeatherNextService,
    files: Files,
    at: Callable[[datetime], None],
    clock: str,
    road: str | None,
) -> None:
    at(_on_the_25th(clock))
    files.there = True

    deliver(DAWN_RUN)

    assert [row.road for row in CentreRun.objects.filter(day=DAY)] == ([road] if road else [])
    assert [row.day for row in CentreRun.objects.order_by("day")] == (
        [DAY - timedelta(days=1), DAY] if road else []
    )
    assert files.asked == ([DAWN_RUN, DAWN_RUN] if road else [])
    assert service.requests == []


@pytest.mark.parametrize(("clock", "road"), [("04:10", "paid"), ("05:26", None)])
def test_a_slow_google_road_leaves_time_for_the_paid_road_outside_the_update_window(
    service: WeatherNextService,
    files: Files,
    at: Callable[[datetime], None],
    monkeypatch: pytest.MonkeyPatch,
    clock: str,
    road: str | None,
) -> None:
    start = _on_the_25th(clock)
    at(start)
    elapsed = [0.0]
    monkeypatch.setattr(collection, "monotonic", lambda: elapsed[0])

    def timeout() -> None:
        elapsed[0] += 25 if road else MOST_SECONDS
        at(start + timedelta(seconds=elapsed[0]))

    files.before_answer = timeout
    deliver(DAWN_RUN)

    assert files.asked == [DAWN_RUN] * (2 if road else 1)
    assert [row.road for row in CentreRun.objects.all()] == ([road] if road else [])
    assert bool(service.requests) == bool(road)


def test_the_run_of_the_evening_stays_beside_the_one_of_dawn_and_a_new_point_joins(
    service: WeatherNextService, at: Callable[[datetime], None]
) -> None:
    at(EVENING)
    service.notes = [note_of(EVENING_RUN)]
    deliver(EVENING_RUN)
    [asked] = [request for request in service.requests if request.url.path == "/v1/ensemble"]
    at(DAWN)
    live_point_feed(41.27, 32.68, "Europe/Istanbul", DAWN)
    service.notes = [note_of(DAWN_RUN)]
    service.light = {"39.05": OTHER_LIGHT}
    deliver(DAWN_RUN)

    evening, dawn = CentreRun.objects.order_by("starts_at")
    assert dict(asked.url.params) == {
        "latitude": "39.05",
        "longitude": "35.05",
        "models": MODEL,
        "hourly": "shortwave_radiation",
        "timezone": "GMT",
        "cell_selection": "nearest",
        "start_hour": "2026-12-26T01:00",
        "end_hour": "2026-12-27T00:00",
        "apikey": "test-only-WEATHER",
    }
    assert (evening.starts_at, evening.layout["points"], values(evening)) == (
        datetime(2026, 12, 24, 12, tzinfo=UTC),
        [[39.05, 35.05]],
        [list(LIGHT)],
    )
    assert (dawn.source, dawn.day, dawn.road, dawn.gap) == (5, DAY, "paid", "")
    assert (dawn.published_at, dawn.first_seen_at) == (DAWN_RUN.starts_at + ARRIVES_AFTER, DAWN)
    assert dawn.layout == {
        "points": [[39.05, 35.05], [41.27, 32.68]],
        "hours_end_utc": list(range(1, 25)),
        "shape": [2, 24],
        "per_unit": 1,
    }
    assert values(dawn) == [list(OTHER_LIGHT), list(LIGHT)]
    receipts = WeatherReceipt.objects.filter(exchange_kind="ensemble").order_by("pk")
    assert [receipt.reported_weight for receipt in receipts] == [1, 2]
    assert [receipt.estimated_weight for receipt in receipts] == [1, 2]
    assert set(
        WeatherReceipt.objects.values_list("usage_class", "purpose", "endpoint", "outcome")
    ) == {
        ("morning", f"weathernext:{run.job}", "ensemble", "success")
        for run in (EVENING_RUN, DAWN_RUN)
    }


@pytest.mark.parametrize(
    ("notes", "gap", "requests"),
    [
        ([note_of(EVENING_RUN)], None, 1),
        ([note_of(DAWN_RUN, there_at=DAWN - 9 * MINUTE)], None, 1),
        ([note_of(LATER_RUN)], None, 1),
        ([note_of(DAWN_RUN), note_of(LATER_RUN)], None, 3),
        ([note_of(DAWN_RUN), note_of(EVENING_RUN)], None, 3),
        ([note_of(DAWN_RUN), note_of(DAWN_RUN, there_at=DAWN)], None, 3),
        ([note_of(DAWN_RUN, there_at=DAWN - 10 * MINUTE)], "", 3),
    ],
)
def test_run_is_kept_only_when_the_note_names_it_before_and_after(
    service: WeatherNextService, notes: list[Answer], gap: str | None, requests: int
) -> None:
    service.notes = list(notes)

    deliver(DAWN_RUN)

    assert [row.gap for row in CentreRun.objects.all()] == ([] if gap is None else [gap])
    assert len(service.requests) == requests


@pytest.mark.parametrize(
    ("answer_takes", "stamped_anew_at", "requests"),
    [
        # Settled by the time of the last note, but not when the light was asked.
        (timedelta(seconds=15), DAWN - 10 * MINUTE + timedelta(seconds=15), 3),
        # The last request could end inside the update window.
        (timedelta(seconds=51), DAWN_RUN.starts_at + ARRIVES_AFTER, 2),
    ],
)
def test_a_run_read_too_early_or_too_slowly_is_asked_again(
    service: WeatherNextService,
    at: Callable[[datetime], None],
    answer_takes: timedelta,
    stamped_anew_at: datetime,
    requests: int,
) -> None:
    service.notes = [note_of(DAWN_RUN), note_of(DAWN_RUN, there_at=stamped_anew_at)]
    service.before_answer = lambda: at(DAWN + len(service.requests) * answer_takes)

    deliver(DAWN_RUN)

    assert not CentreRun.objects.exists()
    assert len(service.requests) == requests


def test_numbers_of_the_evening_under_the_name_of_dawn_are_asked_again(
    service: WeatherNextService,
    at: Callable[[datetime], None],
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    service.notes = [note_of(EVENING_RUN)]
    deliver(EVENING_RUN)
    service.notes = [note_of(DAWN_RUN)]
    for step in range(5):
        at(DAWN + step * 5 * MINUTE)
        deliver(DAWN_RUN)
        assert [row.starts_at for row in CentreRun.objects.all()] == [EVENING_RUN.starts_at]
    assert "source=WEATHERNEXT" in pyracast_logs.text
    assert "code=provider_run_not_ready" in pyracast_logs.text

    at(DAWN + 25 * MINUTE)
    service.light = {"39.05": OTHER_LIGHT}
    deliver(DAWN_RUN)

    assert CentreRun.objects.get(starts_at=DAWN_RUN.starts_at, gap="").road == "paid"


@pytest.mark.parametrize("change", ["a point more", "a point less"])
def test_numbers_of_the_evening_are_known_by_the_points_that_both_runs_hold(
    service: WeatherNextService, at: Callable[[datetime], None], change: str
) -> None:
    if change == "a point less":
        live_point_feed(41.27, 32.68, "Europe/Istanbul", DAWN)
    service.notes = [note_of(EVENING_RUN)]
    deliver(EVENING_RUN)
    if change == "a point more":
        live_point_feed(41.27, 32.68, "Europe/Istanbul", DAWN)
    else:
        service.light = {"41.27": (None,) * 24}
    service.notes = [note_of(DAWN_RUN)]

    deliver(DAWN_RUN)
    assert [row.starts_at for row in CentreRun.objects.all()] == [EVENING_RUN.starts_at]

    at(DAWN + 5 * MINUTE)
    service.light["39.05"] = OTHER_LIGHT
    deliver(DAWN_RUN)
    assert CentreRun.objects.filter(gap="").get(starts_at=DAWN_RUN.starts_at).gap == ""


@pytest.mark.parametrize("damage", [{"content": b"damaged"}, {"layout": {"points": None}}])
def test_a_damaged_run_of_the_evening_does_not_keep_that_of_dawn_out(
    service: WeatherNextService, damage: dict[str, Any], pyracast_logs: pytest.LogCaptureFixture
) -> None:
    service.notes = [note_of(EVENING_RUN)]
    deliver(EVENING_RUN)
    CentreRun.objects.update(**damage)
    service.notes = [note_of(DAWN_RUN)]
    service.light = {"39.05": OTHER_LIGHT}

    deliver(DAWN_RUN)

    assert values(CentreRun.objects.filter(gap="").get(starts_at=DAWN_RUN.starts_at)) == [
        list(OTHER_LIGHT)
    ]
    assert "centre_run_not_compared" in pyracast_logs.text


def test_numbers_of_the_evening_are_known_though_its_own_were_damaged(
    service: WeatherNextService,
) -> None:
    service.notes = [note_of(EVENING_RUN)]
    deliver(EVENING_RUN)
    CentreRun.objects.update(content=b"damaged")
    service.notes = [note_of(DAWN_RUN)]

    deliver(DAWN_RUN)

    assert [row.starts_at for row in CentreRun.objects.all()] == [EVENING_RUN.starts_at]


def test_after_the_last_look_only_the_public_archive_is_asked(
    service: WeatherNextService, files: Files, at: Callable[[datetime], None]
) -> None:
    at(last_look(DAY) + timedelta(hours=1))
    files.there = True

    deliver(DAWN_RUN)

    assert CentreRun.objects.get(day=DAY).road == "google"
    assert CentreRun.objects.get(day=DAY - timedelta(days=1)).road == "google"
    assert files.asked == [DAWN_RUN, DAWN_RUN]
    assert service.requests == []


@pytest.mark.parametrize("clock", ["05:25", "21:00"])
def test_today_skips_the_last_collection_slot_and_expired_hours(
    files: Files, at: Callable[[datetime], None], clock: str
) -> None:
    at(_on_the_25th(clock))
    files.there = True
    deliver(DAWN_RUN)
    assert CentreRun.objects.get(day=DAY).road == "google"
    assert files.asked == [DAWN_RUN]


def test_today_does_not_cover_a_point_still_waiting_for_tomorrow(
    files: Files, at: Callable[[datetime], None], service: WeatherNextService
) -> None:
    live_point_feed(35.2, 33.3, "Europe/Istanbul", DAWN)
    at(_on_the_25th("01:20"))
    files.there = True
    deliver(DAWN_RUN)
    assert CentreRun.objects.get(day=DAY - timedelta(days=1)).layout["points"] == [[39.05, 35.05]]
    at(DAWN)
    deliver(DAWN_RUN)
    assert CentreRun.objects.get(day=DAY, road="paid").layout["points"] == [[35.2, 33.3]]


def test_today_is_kept_once_when_another_collector_was_faster(
    files: Files, at: Callable[[datetime], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    at(_on_the_25th("01:20"))
    files.there = True

    def after_another(run: Run, road: Road, points: Any, **options: Any) -> Any:
        answer = files(run, road, points, **options)
        if day := options.get("day"):
            row = collection._row(run, road, answer, day=day)
            row.part, row.seconds, row.read_at = 0, 0, timezone.now()
            row.save()
        return answer

    monkeypatch.setattr(collection, "read_apart", after_another)
    deliver(DAWN_RUN)
    assert CentreRun.objects.filter(day=DAY - timedelta(days=1)).count() == 1
    assert CentreRun.objects.filter(day=DAY).count() == 1


def test_runs_are_wanted_from_two_hours_after_start_and_past_starts_with_dawn() -> None:
    def wanted(now: datetime) -> list[Run]:
        found: list[Run] = []
        while run := collection.next_run(now, without=tuple(run.job for run in found)):
            found.append(run)
        return [run for run in found if run.source == Source.WEATHERNEXT]

    past, _ = weathernext_runs(DAY - timedelta(days=1))
    afternoon = Run(Source.WEATHERNEXT, datetime(2026, 12, 24, 6, tzinfo=UTC))
    assert wanted(_on_the_25th("01:59")) == [DAWN_RUN, EVENING_RUN, afternoon, past]
    assert wanted(_on_the_25th("02:00")) == [DAWN_RUN, EVENING_RUN, afternoon, BID_RUN, past]
    assert wanted(_on_the_25th("06:21")) == [BID_RUN, DAWN_RUN, past]


@pytest.mark.parametrize("wrong", [None, -1, 1501, 1601, "40"])
def test_a_point_without_a_whole_possible_day_is_left_out_and_not_asked_again(
    service: WeatherNextService, wrong: object, pyracast_logs: pytest.LogCaptureFixture
) -> None:
    live_point_feed(41.27, 32.68, "Europe/Istanbul", DAWN)
    service.light = {"39.05": (*LIGHT[:9], wrong, *LIGHT[10:])}
    deliver(DAWN_RUN)
    row = CentreRun.objects.get(gap="")
    assert (row.layout["points"], row.layout["shape"]) == ([[41.27, 32.68]], [1, 24])
    assert CentreRun.objects.get(gap="missing").layout["points"] == [[39.05, 35.05]]
    assert "points_asked=2 points_kept=1" in pyracast_logs.text
    requests = len(service.requests)
    deliver(DAWN_RUN)
    assert len(service.requests) == requests

    CentreRun.objects.all().delete()
    service.light["41.27"] = service.light["39.05"]
    deliver(DAWN_RUN)
    assert not CentreRun.objects.exists()


@pytest.mark.parametrize(
    "damage",
    [
        {"utc_offset_seconds": 10800},
        {"latitude": 41.31},
        {"longitude": 32.64},
        {"hourly_units": {"time": "iso8601", "shortwave_radiation": "kWh/m²"}},
        {"hourly": {"time": ["2026-12-26T00:00"], "shortwave_radiation": [0]}},
    ],
)
def test_an_answer_for_another_place_hour_or_unit_is_refused_whole(
    service: WeatherNextService, damage: Answer, pyracast_logs: pytest.LogCaptureFixture
) -> None:
    live_point_feed(41.27, 32.68, "Europe/Istanbul", DAWN)
    service.damage = damage

    deliver(DAWN_RUN)

    assert not CentreRun.objects.exists()
    assert "code=invalid_provider_schema" in pyracast_logs.text


@pytest.mark.parametrize("there_at", [None, 0, "now", 10**100])
def test_an_incomplete_answer_or_an_invalid_note_is_refused(
    service: WeatherNextService, there_at: int | str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    live_point_feed(41.27, 32.68, "Europe/Istanbul", DAWN)
    service.lost_answers = 1
    deliver(DAWN_RUN)
    service.lost_answers = 0
    service.notes = [note_of(DAWN_RUN) | {"last_run_availability_time": there_at}]
    before = len(service.requests)
    monkeypatch.setattr(timezone, "now", lambda: DAWN + timedelta(minutes=5))
    deliver(DAWN_RUN)

    assert len(service.requests) > before
    assert not CentreRun.objects.exists()


REFUSALS = [
    (httpx.Response(401, json={}), "provider_authentication_failed"),
    (httpx.Response(400, json=UNKNOWN_KEY), "provider_authentication_failed"),
    (httpx.Response(402, json={}), "provider_access_denied"),
    (httpx.Response(403, json={}), "provider_access_denied"),
    (httpx.Response(403, json=QUOTA), "provider_quota_exceeded"),
    (httpx.Response(400, json={"error": True, "reason": "Bad window"}), "provider_refused"),
    (httpx.Response(429, json={}, headers={"Retry-After": "3600"}), "provider_request_failed"),
]


def _ask_the_forecast_address(answer: httpx.Response) -> object:
    """As the morning asks for its own weather."""
    access = configured_access()
    meter = DatabaseExchangeMeter(access, Usage.MORNING, timezone.now)
    spec = ExchangeSpec(
        access.mode, Endpoint.SINGLE_RUNS, ExchangeKind.SINGLE_RUNS, "/v1/forecast", 5, 73
    )
    with open_client(httpx.MockTransport(lambda _: answer), meter=meter) as client:
        return get_json(
            client, access, spec.endpoint, spec.path, (), timezone.now, meter=meter, spec=spec
        )[0]


def _paused() -> bool:
    return WeatherService.objects.get(mode="paid").rate_limited_until is not None


@pytest.mark.parametrize(("refusal", "code"), REFUSALS)
def test_a_refusal_of_this_address_leaves_the_road_of_the_morning_open(
    service: WeatherNextService,
    refusal: httpx.Response,
    code: str,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    service.refusal = refusal

    deliver(DAWN_RUN)

    assert not CentreRun.objects.exists()
    assert (
        sum(
            "centre_run_not_read" in line and "road=paid" in line
            for line in pyracast_logs.text.splitlines()
        )
        == 1
    )
    assert f"code={code}" in pyracast_logs.text
    receipts = list(WeatherReceipt.objects.order_by("pk"))
    assert [(r.service.mode, r.outcome, r.http_status) for r in receipts] == [
        ("paid", code, refusal.status_code),
        ("free", code, refusal.status_code),
    ]
    assert not WeatherIncident.objects.exists()
    if refusal.status_code == 429:
        assert _paused()
        with pytest.raises(OpenMeteoError, match="rate_limited"):
            _ask_the_forecast_address(httpx.Response(200, json={"open": True}))
    else:
        assert not _paused()
        assert _ask_the_forecast_address(httpx.Response(200, json={"open": True})) == {"open": True}


@pytest.mark.parametrize(("refusal", "code"), REFUSALS)
def test_the_same_refusal_of_another_address_still_counts(
    refusal: httpx.Response, code: str
) -> None:
    with pytest.raises(OpenMeteoError, match=code):
        _ask_the_forecast_address(refusal)

    assert WeatherIncident.objects.filter(status="open").exists() != _paused()


def test_a_higher_price_is_charged_and_blocks_nobody() -> None:
    access = configured_access()
    spec = ExchangeSpec(
        access.mode, Endpoint.ENSEMBLE, ExchangeKind.ENSEMBLE, "/v1/ensemble", 1, 24
    )
    handle = centre_run_meter(access).prepare(spec, DAWN)
    handle.before_send()
    handle.finish(ExchangeOutcome(200, Decimal(7)), DAWN)

    assert WeatherUsage.objects.get().billed_weight == 7
    assert not WeatherIncident.objects.exists()


def _deny() -> None:
    deny_access(DAWN)


def _pause_requests() -> None:
    WeatherService.objects.filter(mode="paid").update(rate_limited_until=DAWN + MINUTE)


def _pause_the_account() -> None:
    WeatherService.objects.filter(mode="paid").update(admission_paused=True)


def _switch_paid_off() -> None:
    WeatherService.objects.filter(mode="paid").update(in_use=False)


@pytest.mark.parametrize("close", [_deny, _pause_requests, _pause_the_account, _switch_paid_off])
def test_a_closed_paid_road_falls_back_to_the_free_host(
    service: WeatherNextService, close: Callable[[], None]
) -> None:
    close()

    deliver(DAWN_RUN)

    assert len(service.requests) == 3
    assert {request.url.host for request in service.requests} == {"ensemble-api.open-meteo.com"}
    assert all("apikey" not in request.url.params for request in service.requests)
    assert CentreRun.objects.filter(source=Source.WEATHERNEXT, gap="").count() == 1
    assert set(WeatherReceipt.objects.values_list("service__mode", flat=True)) == {"free"}


def test_nothing_is_asked_when_both_paid_and_free_roads_are_closed(
    service: WeatherNextService,
) -> None:
    _switch_paid_off()
    WeatherService.objects.filter(mode="free").update(rate_limited_until=DAWN + MINUTE)

    deliver(DAWN_RUN)

    assert service.requests == []
    assert not CentreRun.objects.exists()


@pytest.mark.parametrize("debug", [True, False])
def test_without_a_key_dev_asks_nothing_and_production_uses_the_free_host(
    service: WeatherNextService, settings: LazySettings, debug: Any
) -> None:
    settings.DEBUG = debug
    settings.PYRACAST_OPENMETEO_API_KEY = ""

    deliver(DAWN_RUN)

    if debug:
        assert service.requests == []
        assert not CentreRun.objects.exists()
    else:
        assert {request.url.host for request in service.requests} == {"ensemble-api.open-meteo.com"}
        assert all("apikey" not in request.url.params for request in service.requests)
        assert CentreRun.objects.filter(source=Source.WEATHERNEXT, gap="").count() == 1


@pytest.mark.parametrize(
    ("feed", "bid", "google", "paid"),
    [
        ((39.05, 35.05), False, [[39.05, 35.05]], [[35.2, 33.3]]),
        ((35.3, 33.4), False, [], [[35.2, 33.3], [35.3, 33.4]]),
        ((39.05, 35.05), True, [[39.05, 35.05]], [[35.2, 33.3]]),
    ],
    indirect=["feed"],
)
def test_live_points_outside_the_box_use_the_paid_road(
    service: WeatherNextService,
    files: Files,
    at: Callable[[datetime], None],
    bid: bool,
    google: list[list[float]],
    paid: list[list[float]],
) -> None:
    live_point_feed(35.2, 33.3, "Europe/Istanbul", DAWN)
    files.there = True
    run = BID_RUN if bid else DAWN_RUN
    if bid:
        now = _on_the_25th("08:40")
        at(now)
        service.notes = [note_of(run, there_at=now - 10 * MINUTE)]

    deliver(run)

    assert WeatherNextBox.objects.filter(pk=run.starts_at).exists()
    if bid:
        assert CentreRun.objects.get(day=DAY - timedelta(days=1)).layout["points"] == google
    assert list(
        CentreRun.objects.filter(road="google", day=run.day).values_list(
            "layout__points", flat=True
        )
    ) == ([google] if google else [])
    row = CentreRun.objects.get(road="paid", gap="")
    assert row.layout["points"] == paid
    assert values(row) == [list(LIGHT)] * len(paid)
    [request] = [item for item in service.requests if item.url.path == "/v1/ensemble"]
    assert request.url.params["latitude"] == ",".join(str(point[0]) for point in paid)
    assert request.url.params["longitude"] == ",".join(str(point[1]) for point in paid)


def test_archive_keeps_a_box_even_when_the_paid_run_already_covers_the_point(
    service: WeatherNextService, files: Files, at: Callable[[datetime], None]
) -> None:
    deliver(DAWN_RUN)
    live = CentreRun.objects.get(road="paid", gap="")
    service.requests.clear()
    files.there = True
    at(datetime.combine(DAY, time(12), UTC))

    deliver(DAWN_RUN)

    assert WeatherNextBox.objects.filter(pk=DAWN_RUN.starts_at).exists()
    assert list(CentreRun.objects.values_list("pk", flat=True)) == [live.pk]
    assert service.requests == []


def test_a_replaced_bid_run_is_kept_as_a_gap(
    files: Files, service: WeatherNextService, at: Callable[[datetime], None]
) -> None:
    now = _on_the_25th("08:40")
    at(now)
    service.notes = [note_of(Run(Source.WEATHERNEXT, BID_RUN.starts_at + timedelta(hours=6)))]
    deliver(BID_RUN)
    assert CentreRun.objects.get().gap == "missing"
    deliver(BID_RUN)
    assert files.asked == [BID_RUN]


def test_a_new_point_can_use_six_while_the_first_point_already_has_twelve(
    files: Files, at: Callable[[datetime], None]
) -> None:
    at(EVENING)
    files.there = True
    afternoon = Run(Source.WEATHERNEXT, EVENING_RUN.starts_at - timedelta(hours=6))
    deliver(EVENING_RUN)
    assert set(CentreRun.objects.values_list("day", flat=True)) == {DAY, DAY - timedelta(days=1)}
    files.asked.clear()
    deliver(afternoon)
    assert not files.asked
    live_point_feed(41.27, 32.68, "Europe/Istanbul", EVENING)
    deliver(afternoon)
    assert files.asked == [afternoon]
    row = CentreRun.objects.get(starts_at=afternoon.starts_at)
    assert row.day == DAY - timedelta(days=1)
    assert row.layout["points"] == [[41.27, 32.68]]
    deliver(EVENING_RUN)
    parts = CentreRun.objects.filter(starts_at=EVENING_RUN.starts_at, part=1)
    assert {part.day for part in parts} == {DAY, DAY - timedelta(days=1)}
    assert all(part.layout["points"] == [[41.27, 32.68]] for part in parts)
    files.asked.clear()
    deliver(afternoon)
    deliver(EVENING_RUN)
    assert not files.asked


def test_dawn_resumes_after_tomorrow_was_saved_and_adds_a_later_point(
    files: Files, at: Callable[[datetime], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    at(DAWN)
    files.there = True
    today = DAY - timedelta(days=1)

    def interrupt(run: Run, road: Road, points: Any, **options: Any) -> ReadRun:
        if options.get("day") == today:
            raise OpenMeteoError("request_time_spent", retryable=True)
        return files(run, road, points, **options)

    with monkeypatch.context() as change:
        change.setattr(collection, "read_apart", interrupt)
        deliver(DAWN_RUN)
    assert CentreRun.objects.get().day == DAY
    others = [r.job for r in collection._wanted(DAWN, ()) if r != DAWN_RUN]
    assert collection.next_run(DAWN + MINUTE, without=others) == DAWN_RUN
    at(DAWN + MINUTE)
    deliver(DAWN_RUN)
    live_point_feed(41.27, 32.68, "Europe/Istanbul", DAWN + MINUTE)
    deliver(DAWN_RUN)
    parts = CentreRun.objects.filter(day=today).order_by("part")
    assert [row.layout["points"] for row in parts] == [[[39.05, 35.05]], [[41.27, 32.68]]]
    assert collection.next_run(DAWN + MINUTE, without=others) != DAWN_RUN
    assert files.asked == [DAWN_RUN] * 3


@pytest.mark.parametrize("cycle", [6, 12])
@pytest.mark.parametrize("failure", ["point", "invalid_provider_schema", "late"])
def test_unusable_renewal_points_are_settled_for_their_own_day(
    files: Files,
    at: Callable[[datetime], None],
    monkeypatch: pytest.MonkeyPatch,
    cycle: int,
    failure: str,
) -> None:
    at(EVENING)
    files.there = True
    run = Run(Source.WEATHERNEXT, EVENING_RUN.starts_at.replace(hour=cycle))
    earlier = DAY - timedelta(days=1)
    live_point_feed(41.27, 32.68, "Europe/Istanbul", EVENING)
    attempts = []

    def incomplete(run: Run, road: Road, points: Any, **options: Any) -> ReadRun:
        if options.get("day") == earlier:
            attempts.append(run)
            if failure != "point":
                code = WRITTEN_LATE if failure == "late" else failure
                raise OpenMeteoError(code, retryable=False)
            if len(attempts) > 1:
                assert points == [(41.27, 32.68)]
                raise OpenMeteoError("invalid_provider_schema", retryable=False)
            points = points[:1]
        return files(run, road, points, **options)

    monkeypatch.setattr(collection, "read_apart", incomplete)
    for offset in (0, 2):
        at(EVENING + offset * MINUTE)
        deliver(run)
        assert not CentreRun.objects.filter(day=earlier).exclude(gap="").exists()
    at(EVENING + 6 * MINUTE)
    deliver(run)
    at(EVENING + 12 * MINUTE)
    deliver(run)
    assert attempts == [run] * 3
    rows = CentreRun.objects.filter(day=earlier)
    assert rows.filter(gap="").count() == int(failure == "point")
    gap = rows.exclude(gap="").get()
    assert gap.layout["points"] == (
        [[41.27, 32.68]] if failure == "point" else [[39.05, 35.05], [41.27, 32.68]]
    )
    assert CentreRun.objects.filter(day=DAY, gap="").count() == int(cycle == 12)
    others = [r.job for r in collection._wanted(EVENING + 12 * MINUTE, ()) if r != run]
    assert collection.next_run(EVENING + 12 * MINUTE, without=others) != run


def test_bad_weathernext_init_time_writes_nothing_and_retries_until_genuine(
    service: WeatherNextService,
    files: Files,
    at: Callable[[datetime], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Keep a prior usable run intact while a later run's files carry a mismatched init_time.
    service.notes = [note_of(EVENING_RUN)]
    at(EVENING)
    files.there = True
    deliver(EVENING_RUN)
    kept = CentreRun.objects.get(starts_at=EVENING_RUN.starts_at, day=DAY)

    at(DAWN)
    bad = True

    def checked(run: Run, road: Road, points: Any, **options: Any) -> ReadRun:
        if run == DAWN_RUN and bad:
            raise OpenMeteoError(BAD_INIT_TIME, retryable=True)
        return files(run, road, points, **options)

    monkeypatch.setattr(collection, "read_apart", checked)
    # Try repeatedly on live and archive/past; neither writes a row, box, arrival or gap.
    for moment in (DAWN, DAWN + 5 * MINUTE, datetime.combine(DAY, time(12), UTC)):
        at(moment)
        deliver(DAWN_RUN)
        assert not WeatherNextBox.objects.filter(pk=DAWN_RUN.starts_at).exists()
        assert not CentreRun.objects.filter(starts_at=DAWN_RUN.starts_at).exists()
        state = CentreRunState.objects.get(source=Source.WEATHERNEXT, starts_at=DAWN_RUN.starts_at)
        assert state.last_error == BAD_INIT_TIME
        assert state.held_at is None
        assert state.first_seen_at is None
        assert state.broken_answers >= 1
    assert CentreRun.objects.get(pk=kept.pk).sha256 == kept.sha256

    # Also prove renewal does not settle BAD_INIT_TIME into a permanent unreadable gap.
    earlier = DAY - timedelta(days=1)
    at(EVENING + 15 * MINUTE)
    live_point_feed(41.27, 32.68, "Europe/Istanbul", EVENING + 15 * MINUTE)
    renewal = Run(Source.WEATHERNEXT, EVENING_RUN.starts_at.replace(hour=6))

    def bad_renewal(run: Run, road: Road, points: Any, **options: Any) -> ReadRun:
        if run == renewal and options.get("day") == earlier and bad:
            raise OpenMeteoError(BAD_INIT_TIME, retryable=True)
        return files(run, road, points, **options)

    monkeypatch.setattr(collection, "read_apart", bad_renewal)
    for offset in (0, 5, 15, 35):
        at(EVENING + (15 + offset) * MINUTE)
        deliver(renewal)
    assert not CentreRun.objects.filter(starts_at=renewal.starts_at).exists()
    renewal_state = CentreRunState.objects.get(
        source=Source.WEATHERNEXT, starts_at=renewal.starts_at
    )
    assert renewal_state.last_error == BAD_INIT_TIME
    assert renewal_state.point_refusals == {}

    # Once a genuine run arrives after backoff, it is stored cleanly.
    bad = False
    monkeypatch.setattr(collection, "read_apart", checked)
    at(datetime.combine(DAY, time(13), UTC))
    deliver(DAWN_RUN)
    assert WeatherNextBox.objects.filter(pk=DAWN_RUN.starts_at).exists()
    assert CentreRun.objects.filter(starts_at=DAWN_RUN.starts_at, day=DAY, gap="").exists()


def test_failed_public_read_reserves_only_the_authorized_live_remainder(
    service: WeatherNextService, files: Files
) -> None:
    live_plant(41.27, 32.68)
    live_plant(35.2, 33.3)
    deliver(DAWN_RUN)
    assert files.asked == [DAWN_RUN, DAWN_RUN]
    [request] = [r for r in service.requests if r.url.path == "/v1/ensemble"]
    assert request.url.params["latitude"] == "39.05"
    assert request.url.params["longitude"] == "35.05"
    assert CentreRun.objects.get().layout["points"] == [[39.05, 35.05]]
    assert WeatherReceipt.objects.get(exchange_kind="ensemble").reported_weight == 1
    assert CentreRunState.objects.get().held_at is None


def test_bid_keeps_public_points_beside_unreachable_unfunded_points(
    service: WeatherNextService,
    files: Files,
    at: Callable[[datetime], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = _on_the_25th("08:40")
    at(now)
    live_plant(35.2, 33.3)
    live_plant(41.27, 32.68)
    files.there = True
    outside = [r.job for r in collection._wanted(now, ()) if r != BID_RUN]
    cell = box_cell(41.27, 32.68)
    assert cell is not None

    def read(*args: Any, **kwargs: Any) -> ReadRun:
        answer = files(*args, **kwargs)
        if kwargs.get("day") is not None:
            return answer
        data = unpacked(answer.content, BOX_SHAPE, 1)
        data[:, cell[0], cell[1]] = MISSING_LIGHT
        return replace(answer, content=packed(data, 1))

    monkeypatch.setattr(collection, "read_apart", read)
    assert collection.next_run(now, without=outside) == BID_RUN
    deliver(BID_RUN)
    assert CentreRunState.objects.get().held_at == now
    assert collection.next_run(now + MINUTE, without=outside) != BID_RUN
    deliver(BID_RUN)
    assert files.asked == [BID_RUN, BID_RUN]
    assert list(CentreRun.objects.values_list("day", "layout__points", "gap").order_by("day")) == [
        (day, [[39.05, 35.05]], "") for day in (DAY - timedelta(days=1), DAY)
    ]
    assert not service.requests
    assert not WeatherReceipt.objects.exists()


@pytest.mark.parametrize("run", [DAWN_RUN, BID_RUN])
@pytest.mark.parametrize("spent", [100, 155])
def test_slow_first_day_leaves_the_second_due_for_a_full_turn(
    at: Callable[[datetime], None],
    files: Files,
    monkeypatch: pytest.MonkeyPatch,
    run: Run,
    spent: int,
) -> None:
    start = _on_the_25th("01:10" if run == DAWN_RUN else "07:10")
    at(start)
    elapsed = [0.0]
    monkeypatch.setattr(collection, "monotonic", lambda: elapsed[0])
    files.there = True

    def slow() -> None:
        elapsed[0] += spent
        at(start + timedelta(seconds=elapsed[0]))

    files.before_answer = slow
    deliver(run)
    state = CentreRunState.objects.get()
    assert CentreRun.objects.get().day == (DAY - timedelta(days=1) if run == DAWN_RUN else DAY)
    assert state.held_at is state.next_ask_at is state.renewal_next_ask_at is None
    assert state.broken_answers == state.renewal_broken_answers == 0
    others = [r.job for r in collection._wanted(start, ()) if r != run]
    assert collection.next_run(timezone.now(), without=others) == run
    deliver(run)
    assert set(CentreRun.objects.values_list("day", flat=True)) == {DAY, DAY - timedelta(days=1)}
    assert len(files.asked) == 2
    assert files.seconds == MOST_SECONDS
    assert not WeatherReceipt.objects.exists()


def test_midnight_rechecks_held_public_points_after_a_primary_failure(
    at: Callable[[datetime], None],
    files: Files,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    start = _on_the_25th("07:10")
    at(start)
    files.there = True
    first = files(BID_RUN, Road.GOOGLE, [(39.05, 35.05)], day=DAY, seconds=100)
    row = collection._row(BID_RUN, Road.GOOGLE, first)
    row.read_at = start
    row.save()
    live_plant(41.27, 32.68)

    def read(run: Run, road: Road, points: collection.Points, **options: Any) -> ReadRun:
        if not options.get("day"):
            raise OpenMeteoError(BAD_INIT_TIME, retryable=True)
        return files(run, road, points, **options)

    monkeypatch.setattr(collection, "read_apart", read)
    deliver(BID_RUN)
    assert CentreRun.objects.get(day=DAY - timedelta(days=1)).layout["points"] == [[39.05, 35.05]]
    state = CentreRunState.objects.get()
    assert state.broken_answers == 1
    assert state.renewal_broken_answers == 0
    assert state.next_ask_at == start + MINUTE
    assert state.held_at is None
    assert not state.road_waits
    assert not WeatherReceipt.objects.exists()


def test_reserve_stops_when_a_note_consumes_the_turn(
    service: WeatherNextService, monkeypatch: pytest.MonkeyPatch
) -> None:
    elapsed = 0.0
    monkeypatch.setattr(collection, "monotonic", lambda: elapsed)

    def spend_turn() -> None:
        nonlocal elapsed
        elapsed = MOST_SECONDS

    service.before_answer = spend_turn
    deliver(DAWN_RUN)
    assert len(service.requests) == 1
    assert not WeatherReceipt.objects.filter(exchange_kind=ExchangeKind.ENSEMBLE).exists()
    assert not CentreRun.objects.exists()


def test_reserve_only_primary_stays_due_when_the_turn_has_thirty_seconds_left(
    at: Callable[[datetime], None], service: WeatherNextService, monkeypatch: pytest.MonkeyPatch
) -> None:
    elapsed = 0
    monkeypatch.setattr(collection, "monotonic", lambda: elapsed)

    def slow_throttle(*args: object, day: date | None = None, **kwargs: object) -> ReadRun:
        nonlocal elapsed
        assert day == DAY - timedelta(days=1)
        elapsed = 130
        at(DAWN + timedelta(seconds=elapsed))
        raise OpenMeteoError(
            "provider_request_failed", retryable=True, status_code=429, retry_after_seconds=600
        )

    monkeypatch.setattr(collection, "read_apart", slow_throttle)
    deliver(DAWN_RUN)
    state = CentreRunState.objects.get()
    assert state.next_ask_at is None
    assert state.broken_answers == 0
    assert not service.requests
    others = [r.job for r in collection._wanted(timezone.now(), ()) if r != DAWN_RUN]
    assert collection.next_run(timezone.now(), without=others) == DAWN_RUN
    deliver(DAWN_RUN)
    assert CentreRun.objects.get().road == Road.PAID


def test_reserve_errors_back_off_while_google_still_polls_every_minute(
    at: Callable[[datetime], None], files: Files, monkeypatch: pytest.MonkeyPatch
) -> None:
    start = _on_the_25th("08:40")
    calls = []

    def broken(*args: object) -> list[CentreRun]:
        calls.append(timezone.now())
        raise OpenMeteoError("provider_request_failed", retryable=True, status_code=502)

    monkeypatch.setattr(collection, "_from_the_paid_service", broken)
    for minute in range(31):
        at(start + minute * MINUTE)
        deliver(BID_RUN)
    assert files.asked == [BID_RUN] * 31
    assert calls == [start + minute * MINUTE for minute in (0, 1, 3, 7, 15, 30)]


def test_throttled_runs_share_one_arrival_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(collection, "_wanted", lambda *_: iter((DAWN_RUN, BID_RUN)))
    for run in DAWN_RUN, BID_RUN:
        CentreRunState.objects.create(
            source=run.source,
            starts_at=run.starts_at,
            road_waits={Road.GOOGLE.value: (DAWN + 10 * MINUTE).isoformat()},
        )
    with CaptureQueriesContext(connection) as one:
        assert collection.next_run(DAWN, without=[BID_RUN.job]) == DAWN_RUN
    with CaptureQueriesContext(connection) as both:
        assert collection.next_run(DAWN) == DAWN_RUN
    assert len(both) == len(one)


def test_short_turn_cuts_the_box_and_leaves_the_outside_point_due(
    files: Files,
    at: Callable[[datetime], None],
    service: WeatherNextService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live_point_feed(35.2, 33.3, "Europe/Istanbul", DAWN)
    files.there = True
    box = files(DAWN_RUN, Road.GOOGLE, [], seconds=160)
    WeatherNextBox.objects.create(
        starts_at=DAWN_RUN.starts_at,
        published_at=box.published_at,
        first_seen_at=box.first_seen_at,
        downloaded_bytes=box.downloaded_bytes,
        content=box.content,
    )
    elapsed = 0
    monkeypatch.setattr(collection, "monotonic", lambda: elapsed)

    def slow() -> None:
        nonlocal elapsed
        elapsed = 130
        at(DAWN + timedelta(seconds=elapsed))

    files.before_answer = slow
    deliver(DAWN_RUN)
    assert CentreRun.objects.get(day=DAY).layout["points"] == [[39.05, 35.05]]
    assert CentreRunState.objects.get().next_ask_at is None
    assert not service.requests
    deliver(DAWN_RUN)
    assert CentreRun.objects.get(road=Road.PAID).layout["points"] == [[35.2, 33.3]]


def test_bid_with_less_than_twenty_seconds_left_cannot_start_a_read(
    at: Callable[[datetime], None], files: Files, service: WeatherNextService
) -> None:
    deadline = _on_the_25th("11:40")
    now = deadline - timedelta(seconds=19)
    at(now)
    others = [r.job for r in collection._wanted(now, ()) if r != BID_RUN]
    assert collection.next_run(now, without=others) != BID_RUN
    deliver(BID_RUN)
    assert not files.asked
    assert not service.requests
    assert CentreRunState.objects.get().last_asked_at is None
    at(deadline)
    deliver(BID_RUN)
    assert CentreRun.objects.get().gap == "missing"


def test_google_miss_just_before_reserve_opening_wakes_at_opening(
    at: Callable[[datetime], None], service: WeatherNextService
) -> None:
    opening = _on_the_25th("08:40")
    service.notes = [note_of(BID_RUN, there_at=opening - 10 * MINUTE)]
    at(opening - timedelta(seconds=15))
    deliver(BID_RUN)
    assert not service.requests
    assert CentreRunState.objects.get().next_ask_at == opening
    at(opening)
    deliver(BID_RUN)
    assert CentreRun.objects.get().road == Road.PAID


@pytest.mark.parametrize("contested", [True, False])
def test_losing_a_target_claim_leaves_the_other_day_free(
    contested: bool, at: Callable[[datetime], None], files: Files, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = _on_the_25th("01:20")
    at(now)
    files.there = True

    def claim(run: Run, now: datetime, *, renewal: bool = False) -> ClaimedTry | None:
        if renewal == contested:
            assert claim_try(run, now, renewal=renewal) is not None
        return claim_try(run, now, renewal=renewal)

    with monkeypatch.context() as competing:
        competing.setattr(collection, "claim_try", claim)
        deliver(DAWN_RUN)
    state = CentreRunState.objects.get()
    assert (state.broken_answers, state.renewal_broken_answers) == (
        int(not contested),
        int(contested),
    )
    assert CentreRun.objects.get().day == (DAY if contested else DAY - timedelta(days=1))
    assert state.held_at is None
    deliver(DAWN_RUN)
    assert files.asked == [DAWN_RUN]
    at(now + MINUTE)
    deliver(DAWN_RUN)
    assert files.asked == [DAWN_RUN, DAWN_RUN]
    assert CentreRunState.objects.get().held_at == now + MINUTE


def test_a_slow_bid_miss_leaves_no_time_to_start_the_reserve(
    at: Callable[[datetime], None],
    files: Files,
    service: WeatherNextService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    start = _on_the_25th("08:40")
    at(start)
    monkeypatch.setattr(collection, "monotonic", lambda: (timezone.now() - start).total_seconds())
    files.before_answer = lambda: at(start + 2 * MINUTE)
    deliver(BID_RUN)
    assert files.asked == [BID_RUN]
    assert not service.requests
    assert not WeatherReceipt.objects.exists()
    state = CentreRunState.objects.get()
    assert state.next_ask_at == start + 3 * MINUTE
    assert state.held_at is None
