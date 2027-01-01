from base64 import b64decode
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from functools import partial
from typing import Any
from unittest.mock import MagicMock

import httpx
import numpy as np
import pytest
from django.conf import LazySettings
from django.db import IntegrityError, transaction
from django.utils import timezone
from pytest_django import DjangoAssertNumQueries

from pyracast.background.deadlines import DISPATCH_RESERVATION
from pyracast.hosted_weather.contracts import weather_hosts
from pyracast.hosted_weather.plan import HistoryItem
from pyracast.method_forecasts import background_admission
from pyracast.method_forecasts.background_admission import (
    COUNTRY_RUN_PAUSE,
    CycleAdmission,
    country_run_pause,
)
from pyracast.method_forecasts.weather_history_spending import STORE_HISTORY_DAYS
from pyracast.openmeteo.access import Mode
from pyracast.openmeteo.client import Endpoint, OpenMeteoError
from pyracast.openmeteo.public_store.child import NOT_READY
from pyracast.openmeteo.public_store.objects import STORE_ADDRESS
from pyracast.openmeteo.series import HourWindow, Model, Point
from pyracast.orchestration.kinds import COUNTRY_RUN
from pyracast.weather_centres import country, country_runs
from pyracast.weather_centres.archive import (
    archived_runs,
    held_boxes,
    past_runs,
    rest_of_the_archive,
)
from pyracast.weather_centres.country_runs import (
    COPY_AFTER,
    COUNTS_AS_MISSING_AFTER,
    FIRST_RETRY,
    LONGEST_RETRY,
    OLDER_WEATHER_UNREAD,
    deliver_country_run,
    dispatch_country_run,
    held_items,
    held_steps,
    lost_items,
    older_runs,
    refuse_copied,
    wanted_runs,
)
from pyracast.weather_centres.models import CentreRun, CentreRunState, CountryRun, WeatherNextBox
from pyracast.weather_centres.reading import roads
from pyracast.weather_centres.reading.child import MOST_SECONDS, ReadRun
from pyracast.weather_centres.reading.light import RefusedLightError
from pyracast.weather_centres.reading.order import answered
from pyracast.weather_centres.reading.weathernext_files import BOX_SHAPE
from pyracast.weather_centres.runs import (
    FIRST_ARCHIVED_DAY,
    Road,
    Run,
    Source,
    bid_run,
    weathernext_runs,
)
from pyracast.weather_centres.values import digest, packed
from tests.support.api import verified_admin
from tests.support.country_weather import (
    country_numbers,
    keep_country_run,
    keep_the_whole_copy,
)
from tests.support.delivery_health import alarm_count
from tests.support.ecmwf_files import (
    LAST_STEP,
    STEP_HOURS,
    EcmwfFiles,
    mean_light,
    temperature,
    wind,
)
from tests.support.past_start import moved_to
from tests.support.retrospective import past_day_unit, retrospective_plant

JUNE = datetime(2026, 6, 20, 18, tzinfo=UTC)
CHANGED = datetime(2026, 6, 21, 1, 3, tzinfo=UTC)
NOW = datetime(2026, 12, 23, 12, tzinfo=UTC)
MINUTE = timedelta(minutes=1)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
IFS, AIFS = Run(Source.IFS, JUNE), Run(Source.AIFS, JUNE)
PLACE = Point(38.81, 29.94)

_dispatch = country_runs._dispatch
_deliver = partial(deliver_country_run, pause=lambda *_: timedelta())


def missing_archived_runs(now: datetime) -> list[Run]:
    held = held_boxes()
    return [run for run in archived_runs(now) if run.starts_at not in held]


def _read(files: EcmwfFiles, monkeypatch: pytest.MonkeyPatch, road: Road = Road.GOOGLE) -> Any:
    def client(address: str, _token: object = None) -> httpx.Client:
        return httpx.Client(base_url=address, transport=httpx.MockTransport(files))

    monkeypatch.setattr(roads, "store_client", client)
    order = {"job": files.run.job, "road": road, "points": [], "seconds": 60.0, "wait": False}
    return answered(order)


@pytest.mark.parametrize(
    ("run", "stream", "first_longitude"), [(IFS, "oper", 180), (AIFS, "scda", 0)]
)
def test_the_country_is_cut_from_the_centres_own_files(
    monkeypatch: pytest.MonkeyPatch, run: Run, stream: str, first_longitude: float
) -> None:
    files = EcmwfFiles(run, CHANGED, stream=stream, first_longitude=first_longitude)
    answer = _read(files, monkeypatch)

    assert datetime.fromisoformat(answer["published_at"]) == CHANGED
    hours = range(0, LAST_STEP[run.source] + 1, STEP_HOURS[run.source])
    for latitude, longitude in ((38.81, 29.94), (36.0, 26.0), (42.0, 45.0)):
        held = country.steps_around(
            run.source, Road.GOOGLE, b64decode(answer["content"]), latitude, longitude
        )
        for row in range(3):
            for column in range(3):
                cell = (held.row + row) / 4 - 90, (held.column + column) / 4 - 180
                at = {name: steps[row][column] for name, steps in held.steps.items()}
                assert abs(cell[0] - latitude) <= 0.375
                assert abs(cell[1] - longitude) <= 0.375
                assert at["temperature_2m"] == pytest.approx(
                    [temperature(*cell, hour) for hour in hours], abs=1e-5
                )
                assert at["wind_u_component_10m"] == pytest.approx(
                    [wind(*cell, hour) for hour in hours], abs=1e-5
                )
                assert at["wind_v_component_10m"] == pytest.approx(
                    [-wind(*cell, hour) for hour in hours], abs=1e-5
                )
                assert np.isnan(at["shortwave_radiation"][0])
                assert at["shortwave_radiation"][1:] == [
                    mean_light(run, hour) for hour in hours[1:]
                ]
    assert max(mean_light(run, hour) for hour in hours) > 300
    assert held.host == "storage.googleapis.com"


@pytest.mark.parametrize(
    ("change", "answer"),
    [
        ({"missing_step": 84}, {"failure": NOT_READY}),
        ({"missing_step": 30}, {"failure": NOT_READY}),
        ({"written_as": JUNE - DAY}, {"failure": "invalid_provider_schema"}),
        ({"warmer": 100}, {"failure": "invalid_provider_schema"}),
        ({"sum_begins": 6}, {"failure": "invalid_provider_schema"}),
        ({"means": {30: -13}}, {"refused_light": (27 * 79, "negative_light")}),
        ({"light": 2.6}, {"refused_light": (216, "bright_day")}),
        ({"light": 0.0}, {"refused_light": (27 * 79, "daylight_zero")}),
    ],
    ids=[
        "unfinished",
        "hole",
        "another_run",
        "too_warm",
        "sum_from_a_later_hour",
        "falling_sum",
        "too_bright",
        "dark",
    ],
)
def test_a_run_that_is_unfinished_or_damaged_is_not_kept(
    monkeypatch: pytest.MonkeyPatch, change: dict[str, Any], answer: dict[str, Any]
) -> None:
    files = replace(EcmwfFiles(AIFS, CHANGED), **change)
    assert _read(files, monkeypatch) == answer


@pytest.mark.parametrize(
    ("ending", "spoil"),
    [
        (".index", lambda index: b"{" + index),
        (".index", lambda index: index.replace(b'"2t"', b'"2d"')),
        (".grib2", lambda message: message[:-4] + b"0000"),
        (".grib2", lambda message: message[:16] + bytes(len(message) - 20) + b"7777"),
    ],
    ids=["broken_index", "field_not_listed", "cut_message", "unreadable_message"],
)
def test_a_spoilt_index_or_message_refuses_the_run(
    monkeypatch: pytest.MonkeyPatch, ending: str, spoil: Callable[[bytes], bytes]
) -> None:
    def spoilt(name: str, body: bytes) -> bytes:
        return spoil(body) if name.endswith(ending) else body

    files = EcmwfFiles(AIFS, CHANGED, spoilt=spoilt)
    assert _read(files, monkeypatch) == {"failure": "invalid_provider_schema"}


@pytest.mark.parametrize(
    ("source", "dark", "fall"),
    [(Source.IFS, 27, -12), (Source.IFS, 75, -24), (Source.AIFS, 30, -6), (Source.AIFS, 78, -12)],
)
def test_a_step_that_the_packing_puts_below_zero_is_kept_as_the_store_keeps_it(
    monkeypatch: pytest.MonkeyPatch, source: Source, dark: int, fall: int
) -> None:
    """It takes part in the hours of the dawn that follows."""
    run = Run(source, datetime(2026, 12, 8, 18, tzinfo=UTC))
    files = EcmwfFiles(run, CHANGED, means={dark: fall})
    content = b64decode(_read(files, monkeypatch)["content"])

    held = country.steps_around(source, Road.GOOGLE, content, 38.81, 29.94)

    light = held.steps["shortwave_radiation"][1][1]
    hours = STEP_HOURS[source]
    assert light[dark // hours] == fall
    assert light[dark // hours + 1] == mean_light(run, dark + hours)


def _answer(run: Run, light: float = 100) -> ReadRun:
    archived = run.source == Source.WEATHERNEXT
    content = packed(np.zeros(BOX_SHAPE), 1) if archived else country_numbers(run, light)
    return ReadRun(run.starts_at + 7 * HOUR, NOW, 95_000_000, {}, content)


def _item(model: Model, starts_at: datetime) -> HistoryItem:
    return HistoryItem(model, "single_run", starts_at, HourWindow(starts_at, starts_at + 3 * DAY))


class Centre:
    """The reading process of a run; each road gives its answer or its refusal."""

    def __init__(self) -> None:
        self.asked: list[tuple[Run, Road]] = []
        self.answers: dict[Road, ReadRun | OpenMeteoError] = {}

    def __call__(self, run: Run, road: Road, points: object, *, seconds: float) -> ReadRun:
        assert not points
        assert 0 < seconds <= (MOST_SECONDS if run.source == Source.WEATHERNEXT else 90)
        self.asked.append((run, road))
        answer = self.answers.get(road) or _answer(run)
        if isinstance(answer, OpenMeteoError):
            raise answer
        return answer


@pytest.fixture
def centre(monkeypatch: pytest.MonkeyPatch) -> Centre:
    centre = Centre()
    monkeypatch.setattr(country_runs, "_dispatch", _dispatch)
    monkeypatch.setattr(country_runs, "read_apart", centre)
    monkeypatch.setattr(country_runs, "queue_full", lambda *_: False)
    return centre


@pytest.fixture
def at(monkeypatch: pytest.MonkeyPatch) -> Callable[[datetime], None]:
    def move(now: datetime) -> None:
        monkeypatch.setattr(timezone, "now", lambda: now)

    move(NOW)
    return move


def _sent(now: datetime = NOW, pause: timedelta | None = timedelta()) -> list[Run]:
    actor = MagicMock()
    count = dispatch_country_run(actor, now=now, pause=lambda *_: pause)
    sent = [Run.of_job(call.args[0]) for call in actor.send.call_args_list]
    assert len(sent) == count
    return sent


@pytest.mark.django_db
def test_only_runs_that_the_store_will_soon_have_lost_are_wanted() -> None:
    wanted = wanted_runs(NOW)
    last = (NOW - COPY_AFTER).replace(hour=0)

    assert wanted[:4] == [
        Run(Source.IFS, last + 18 * HOUR),
        Run(Source.AIFS, last + 18 * HOUR),
        Run(Source.IFS, last),
        Run(Source.AIFS, last),
    ]
    assert timedelta() < STORE_HISTORY_DAYS - COPY_AFTER
    # The provider's archive of named runs begins on 2 April.
    assert wanted[-1] == Run(Source.AIFS, datetime(2026, 4, 2, tzinfo=UTC))
    assert len(wanted) == len(set(wanted)) == 4 * ((last - wanted[-1].starts_at).days + 1)
    # Later the first past day decides, and a year where that is shorter.
    later = datetime(2027, 12, 23, 12, tzinfo=UTC)
    assert wanted_runs(later)[-1] == wanted[-1]
    moved_to(date(2026, 11, 1))
    assert wanted_runs(later)[-1].starts_at == datetime(2026, 8, 29, tzinfo=UTC)
    moved_to(date(2027, 11, 1))
    assert wanted_runs(later)[-1].starts_at == datetime(2026, 12, 21, tzinfo=UTC)


@pytest.mark.django_db(transaction=True)
def test_runs_are_filled_one_after_the_other_newest_first(
    centre: Centre, at: Callable[[datetime], None]
) -> None:
    first, second = wanted_runs(NOW)[:2]
    assert _sent() == [first]
    # Its message is on the way.
    CountryRun.objects.get(source=first.source, next_ask_at__gt=NOW)
    _deliver(first.job)
    # The same message once more.
    _deliver(first.job)

    assert centre.asked == [(first, Road.GOOGLE)]
    row = CountryRun.objects.get()
    assert (row.source, row.starts_at, row.road) == (first.source, first.starts_at, "google")
    assert (row.published_at, row.read_at) == (first.starts_at + 7 * HOUR, NOW)
    assert (row.downloaded_bytes, row.next_ask_at) == (95_000_000, None)
    assert row.sha256 == digest(bytes(row.content or b""))
    assert _sent() == [second]


@pytest.mark.django_db(transaction=True)
def test_with_the_whole_archive_the_copy_goes_back_to_what_1_january_2026_reads(
    centre: Centre, at: Callable[[datetime], None], settings: LazySettings
) -> None:
    settings.PYRACAST_WEATHERNEXT_PAST = "all"
    wanted = wanted_runs(NOW)
    assert wanted[-1] == Run(Source.AIFS, datetime(2025, 12, 30, tzinfo=UTC))
    keep_the_whole_copy(NOW)
    last = wanted[-3:]
    for run in last:
        CountryRun.objects.filter(source=run.source, starts_at=run.starts_at).delete()
    for run in last:
        assert _sent() == [run]
        _deliver(run.job)
    assert _sent() == []
    assert older_runs(NOW).held == len(wanted)


@pytest.mark.django_db(transaction=True)
def test_a_run_that_is_held_is_never_replaced(
    centre: Centre, at: Callable[[datetime], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    first = wanted_runs(NOW)[0]
    assert _sent() == [first]

    def slowly(run: Run, road: Road, points: object, *, seconds: float) -> ReadRun:
        CountryRun.objects.all().delete()
        keep_country_run(first, light=200)
        return _answer(run, light=300)

    monkeypatch.setattr(country_runs, "read_apart", slowly)
    _deliver(first.job)
    assert CountryRun.objects.get().sha256 == digest(country_numbers(first, 200))


@pytest.mark.django_db(transaction=True)
def test_the_second_road_is_asked_and_a_run_that_none_has_waits_longer_each_time(
    centre: Centre, at: Callable[[datetime], None], pyracast_logs: pytest.LogCaptureFixture
) -> None:
    first, second = wanted_runs(NOW)[:2]
    centre.answers = {
        Road.GOOGLE: OpenMeteoError(NOT_READY, retryable=True),
        Road.AWS: RefusedLightError((3, "bright_day")),
    }
    now = NOW
    for wait in (FIRST_RETRY, 4 * FIRST_RETRY):
        at(now)
        assert _sent(now) == [first]
        _deliver(first.job)
        row = CountryRun.objects.get(source=first.source)
        assert (row.next_ask_at, row.content) == (now + wait, None)
        # Meanwhile the next run is asked for.
        assert _sent(now) == [second]
        CountryRun.objects.filter(source=second.source).delete()
        now += wait
    assert centre.asked == [(first, Road.GOOGLE), (first, Road.AWS)] * 2
    assert "country_run_not_read source=IFS" in pyracast_logs.text

    _hold(*missing_archived_runs(now), *rest_of_the_archive(now))
    CountryRun.objects.filter(source=first.source).update(failures=30)
    at(now)
    assert _sent(now) == [first]
    _deliver(first.job)
    row = CountryRun.objects.get(source=first.source, starts_at=first.starts_at)
    assert row.next_ask_at == now + LONGEST_RETRY

    centre.answers = {Road.GOOGLE: OpenMeteoError(NOT_READY, retryable=True)}
    CountryRun.objects.filter(pk=row.pk).update(next_ask_at=now)
    assert _sent(now) == [first]
    _deliver(first.job)
    assert CountryRun.objects.filter(pk=row.pk, road="aws", next_ask_at=None).exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("clock", "free"),
    [((5, 19), True), ((5, 20), False), ((6, 0), False), ((6, 59), False), ((7, 0), True)],
    ids=lambda value: ":".join(map(str, value)) if isinstance(value, tuple) else "",
)
def test_nothing_is_read_from_0820_to_1000_in_istanbul(
    centre: Centre, at: Callable[[datetime], None], clock: tuple[int, int], free: bool
) -> None:
    now = NOW.replace(hour=clock[0], minute=clock[1])
    first = wanted_runs(now)[0]
    assert _sent(now) == ([first] if free else [])
    CountryRun.objects.get_or_create(
        source=first.source, starts_at=first.starts_at, defaults={"next_ask_at": now}
    )
    at(now)
    _deliver(first.job)
    assert bool(centre.asked) == free


@pytest.mark.django_db(transaction=True)
def test_other_work_and_a_full_queue_go_first(
    centre: Centre, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = wanted_runs(NOW)[:2]
    assert _sent(pause=None) == []
    keep_country_run(first)
    CountryRun.objects.update(read_at=NOW - 4 * MINUTE)
    assert _sent(pause=5 * MINUTE) == []
    assert _sent(pause=4 * MINUTE) == [second]
    CountryRun.objects.filter(content__isnull=True).delete()
    monkeypatch.setattr(country_runs, "queue_full", lambda *_: True)
    assert _sent() == []


@pytest.mark.django_db(transaction=True)
def test_one_run_is_on_its_way_at_a_time_and_is_sent_again_when_its_message_is_lost(
    centre: Centre,
) -> None:
    first = wanted_runs(NOW)[0]
    assert _sent() == [first]
    lost = NOW + DISPATCH_RESERVATION
    assert _sent(lost - MINUTE) == []
    assert _sent(lost) == [first]


@pytest.mark.django_db(transaction=True)
def test_a_run_that_failed_counts_for_the_pause_and_a_second_message_does_not_shorten_its_wait(
    centre: Centre, at: Callable[[datetime], None]
) -> None:
    first, second = wanted_runs(NOW)[:2]
    centre.answers = dict.fromkeys(country.COUNTRY_ROADS, OpenMeteoError(NOT_READY, retryable=True))
    assert _sent() == [first]
    _deliver(first.job)
    asked = len(centre.asked)

    at(NOW + MINUTE)
    _deliver(first.job)
    assert len(centre.asked) == asked
    row = CountryRun.objects.get()
    assert (row.failures, row.next_ask_at) == (1, NOW + FIRST_RETRY)

    assert _sent(NOW + 4 * MINUTE, pause=5 * MINUTE) == []
    assert _sent(NOW + 5 * MINUTE, pause=5 * MINUTE) == [second]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("before", ["live", "updates", "pause"])
def test_what_came_after_the_message_goes_first_and_the_run_has_not_failed(
    centre: Centre, at: Callable[[datetime], None], monkeypatch: pytest.MonkeyPatch, before: str
) -> None:
    first, second = wanted_runs(NOW)[:2]
    keep_country_run(first, read_at=NOW - MINUTE)
    assert _sent() == [second]
    busy = True
    monkeypatch.setattr(CycleAdmission, "live_priority", lambda *_, **__: busy and before == "live")
    monkeypatch.setattr(
        background_admission, "forward_update_active", lambda _: busy and before == "updates"
    )
    monkeypatch.setattr(
        background_admission, "free_places", lambda *_: int(not (busy and before == "pause"))
    )

    COUNTRY_RUN.deliver(second.job)
    assert centre.asked == []
    row = CountryRun.objects.get(source=second.source)
    assert (row.failures, row.next_ask_at) == (0, NOW)

    busy = False
    COUNTRY_RUN.deliver(second.job)
    assert centre.asked == [(second, Road.GOOGLE)]


@pytest.mark.django_db(transaction=True)
def test_a_reading_that_finds_another_under_way_is_asked_for_again_at_once(
    centre: Centre, at: Callable[[datetime], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    first = wanted_runs(NOW)[0]
    assert _sent() == [first]
    monkeypatch.setattr(country_runs, "only_reading", lambda: nullcontext(False))
    _deliver(first.job)
    assert centre.asked == []
    assert _sent() == [first]


def _hold(*runs: Run) -> None:
    WeatherNextBox.objects.bulk_create(
        WeatherNextBox(
            starts_at=run.starts_at,
            published_at=NOW,
            first_seen_at=NOW,
            downloaded_bytes=1,
            content=b"held",
        )
        for run in runs
    )


@pytest.mark.django_db(transaction=True)
def test_the_archived_runs_follow_newest_first_and_only_their_boxes_are_kept(
    centre: Centre, at: Callable[[datetime], None]
) -> None:
    # 28 August is the last day without a live run.
    first, second = (weathernext_runs(date(2026, 8, day))[0] for day in (28, 27))
    now = NOW + HOUR
    at(now)
    assert _sent(now) == [first]
    _deliver(first.job)
    _deliver(first.job)

    assert centre.asked == [(first, Road.GOOGLE)]
    box = WeatherNextBox.objects.get()
    answer = _answer(first)
    assert (box.starts_at, bytes(box.content)) == (first.starts_at, answer.content)
    assert (box.published_at, box.downloaded_bytes) == (answer.published_at, 95_000_000)
    assert not CountryRun.objects.filter(source=Source.WEATHERNEXT).exists()
    assert not CentreRun.objects.exists()
    assert _sent(now) == [second]


def _reads_next(at: Callable[[datetime], None], now: datetime) -> Run:
    at(now)
    [run] = _sent(now)
    _deliver(run.job)
    return run


@pytest.mark.django_db(transaction=True)
def test_a_source_whose_older_runs_fail_for_days_alarms_until_one_is_kept(
    centre: Centre, at: Callable[[datetime], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    for of_the_archive in ("archived_runs", "rest_of_the_archive"):
        monkeypatch.setattr(country_runs, of_the_archive, lambda _now: [])
    refused = OpenMeteoError("provider_request_failed", retryable=True)
    centre.answers = dict.fromkeys(Road, refused)
    assert {_reads_next(at, NOW).source for _ in range(2)} == {Source.IFS, Source.AIFS}
    for day in range(1, 5):
        _reads_next(at, NOW + day * DAY)
    assert alarm_count(OLDER_WEATHER_UNREAD, NOW + 3 * DAY - MINUTE) == 0
    assert alarm_count(OLDER_WEATHER_UNREAD, NOW + 3 * DAY) == 2

    now = NOW + 4 * DAY + HOUR
    centre.answers = {}
    kept = _reads_next(at, now)
    assert alarm_count(OLDER_WEATHER_UNREAD, now) == 1
    while _reads_next(at, now).source == kept.source:
        pass
    assert alarm_count(OLDER_WEATHER_UNREAD, now) == 0


@pytest.mark.django_db(transaction=True)
def test_a_repeated_message_of_a_kept_run_leaves_the_alarm_of_another(
    centre: Centre, at: Callable[[datetime], None]
) -> None:
    now = NOW + HOUR
    kept, lacking, *others = missing_archived_runs(now)
    _hold(*others)
    assert _reads_next(at, now) == kept
    centre.answers = {Road.GOOGLE: OpenMeteoError("provider_request_failed", retryable=True)}
    assert _reads_next(at, now) == lacking
    later = now + 3 * DAY
    at(later)
    assert alarm_count(OLDER_WEATHER_UNREAD, later) == 1

    _deliver(kept.job)

    assert alarm_count(OLDER_WEATHER_UNREAD, later) == 1
    centre.answers = {}
    _deliver(_reads_next(at, later).job)
    assert alarm_count(OLDER_WEATHER_UNREAD, later) == 0


@pytest.mark.django_db(transaction=True)
def test_a_run_that_another_reader_kept_meanwhile_is_left_as_it_is(
    centre: Centre, at: Callable[[datetime], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    now = NOW + HOUR
    run, *_ = missing_archived_runs(now)

    def late(*asked: Any, **limits: Any) -> ReadRun:
        _hold(run)
        return centre(*asked, **limits)

    with monkeypatch.context() as reading:
        reading.setattr(country_runs, "read_apart", late)
        assert _reads_next(at, now) == run
    assert bytes(WeatherNextBox.objects.get().content) == b"held"
    assert not CountryRun.objects.filter(starts_at=run.starts_at).exists()

    centre.answers = {Road.GOOGLE: OpenMeteoError("provider_request_failed", retryable=True)}
    _reads_next(at, now + 2 * DAY)
    assert alarm_count(OLDER_WEATHER_UNREAD, now + 3 * DAY) == 1


@pytest.mark.django_db(transaction=True)
def test_one_bad_run_among_good_ones_does_not_alarm(
    centre: Centre, at: Callable[[datetime], None]
) -> None:
    now = NOW + HOUR
    bad = missing_archived_runs(now)[0]
    centre.answers = {Road.GOOGLE: OpenMeteoError("invalid_provider_schema", retryable=True)}
    assert _reads_next(at, now) == bad
    centre.answers = {}
    assert _reads_next(at, now) != bad
    assert CountryRun.objects.get(source=Source.WEATHERNEXT).failures == 1
    assert alarm_count(OLDER_WEATHER_UNREAD, now + 30 * DAY) == 0


@pytest.mark.django_db(transaction=True)
def test_a_run_that_fails_time_and_again_counts_as_missing_is_said_once_and_alarms(
    centre: Centre,
    at: Callable[[datetime], None],
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    bad = wanted_runs(NOW)[0]
    item = _item(Model.ECMWF_IFS025, bad.starts_at)
    monkeypatch.setattr(country_runs, "archived_runs", lambda _now: [])
    monkeypatch.setattr(country_runs, "rest_of_the_archive", lambda _now: [])

    def read(run: Run, *asked: Any, **limits: Any) -> ReadRun:
        if run == bad:
            raise OpenMeteoError("provider_run_not_ready", retryable=True)
        return centre(run, *asked, **limits)

    monkeypatch.setattr(country_runs, "read_apart", read)
    row = CountryRun.objects.filter(source=bad.source, starts_at=bad.starts_at)
    now = NOW
    tries: list[datetime] = []
    while len(tries) < COUNTS_AS_MISSING_AFTER + 1:
        assert lost_items(PLACE, [item]) == (
            {item} if len(tries) == COUNTS_AS_MISSING_AFTER else set()
        )
        if _reads_next(at, now) == bad:
            tries.append(now)
        due = row.get().next_ask_at
        assert due
        now = due if row.get().failures > 1 else now + MINUTE
    # Within a day, and then once in a while, as it may come yet.
    assert tries[COUNTS_AS_MISSING_AFTER - 1] - tries[0] < DAY
    assert pyracast_logs.text.count("country_run_counts_as_missing") == 1
    # Others of its source are kept after it and leave its alarm.
    assert _reads_next(at, now - MINUTE) != bad
    assert alarm_count(OLDER_WEATHER_UNREAD, now + 3 * DAY) == 1

    monkeypatch.setattr(country_runs, "read_apart", centre)
    due = row.get().next_ask_at
    assert due
    # Those that became due since go first.
    while _reads_next(at, due) != bad:
        pass
    assert not lost_items(PLACE, [item])
    assert alarm_count(OLDER_WEATHER_UNREAD, due + 30 * DAY) == 0

    # What was kept cannot be used: it is missing again, and that is said and alarms again.
    refuse_copied(item)
    assert row.get().failures > COUNTS_AS_MISSING_AFTER
    assert lost_items(PLACE, [item]) == {item}
    assert pyracast_logs.text.count("country_run_counts_as_missing") == 2
    assert alarm_count(OLDER_WEATHER_UNREAD, due + 3 * DAY) == 1


@pytest.mark.django_db
def test_of_a_place_outside_the_country_the_copy_lacks_every_run() -> None:
    items = [_item(Model.ECMWF_IFS025, JUNE)]
    assert lost_items(Point(42.02, 35.15), items) == set(items)
    assert not lost_items(Point(42, 35.15), items)


@pytest.mark.django_db(transaction=True)
def test_the_last_run_that_the_archive_lacks_alarms_as_long_as_it_is_wanted(
    centre: Centre, at: Callable[[datetime], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The archive opens only whole, and nobody else says that it stays shut."""
    now = NOW + HOUR
    *held, last = missing_archived_runs(now)
    _hold(*held)

    def killed(*_: object, **__: object) -> ReadRun:
        raise SystemExit

    # What ends the worker in the middle of a reading leaves no failure behind.
    monkeypatch.setattr(country_runs, "read_apart", killed)
    with pytest.raises(SystemExit):
        _reads_next(at, now)
    assert CountryRun.objects.get(starts_at=last.starts_at).failures == 0
    assert alarm_count(OLDER_WEATHER_UNREAD, now + 3 * DAY) == 1
    # The learning for the first past day reads it, whatever the year.
    assert alarm_count(OLDER_WEATHER_UNREAD, datetime(2028, 4, 4, 12, tzinfo=UTC)) == 1
    # For a later one a year of history reaches its day until 3 April 2027.
    moved_to(date(2026, 8, 1))
    assert alarm_count(OLDER_WEATHER_UNREAD, datetime(2027, 4, 3, 12, tzinfo=UTC)) == 1
    assert alarm_count(OLDER_WEATHER_UNREAD, datetime(2027, 4, 4, 12, tzinfo=UTC)) == 0
    # Another worker kept it while the message was on its way.
    near = weathernext_runs(now.date())[0]
    CountryRun.objects.create(source=near.source, starts_at=near.starts_at, next_ask_at=now)
    _hold(last)
    _deliver(last.job)
    assert alarm_count(OLDER_WEATHER_UNREAD, now + 3 * DAY) == 0


def test_the_rest_of_the_archive_is_what_the_first_past_days_need_beside_it() -> None:
    rest = rest_of_the_archive(datetime(2027, 1, 1, 12, tzinfo=UTC))
    # The 00 UTC runs until the first live one, for the day after them.
    midnight = {run.starts_at.date() for run in rest if run.starts_at.hour == 0}
    assert (min(midnight), max(midnight), len(midnight)) == (
        date(2026, 1, 1),
        date(2026, 12, 25),
        359,
    )
    # The runs of 18 UTC before those that are kept already.
    evening = {run.starts_at for run in rest if run.starts_at.hour == 18}
    assert (min(evening), len(evening)) == (datetime(2026, 1, 1, 18, tzinfo=UTC), 91)
    assert max(evening) == weathernext_runs(FIRST_ARCHIVED_DAY)[0].starts_at - DAY
    assert len(rest) == 450
    assert rest == sorted(rest, reverse=True)
    # A run whose day has not come is a live one.
    assert rest_of_the_archive(NOW)[0] == bid_run(NOW.date())


@pytest.mark.django_db
def test_the_rest_opens_without_the_runs_that_history_no_longer_reaches(
    settings: LazySettings,
) -> None:
    settings.PYRACAST_WEATHERNEXT_PAST = "all"
    now = datetime(2027, 9, 1, 12, tzinfo=UTC)
    moved_to(date(2027, 8, 1))
    reached = {run for run in rest_of_the_archive(now) if run.day >= date(2026, 9, 2)}
    boxes = {run.starts_at for run in reached}
    assert past_runs(now, boxes=boxes).others == reached
    boxes.remove(min(boxes))
    assert past_runs(now, boxes=boxes).others == set()


@pytest.mark.django_db(transaction=True)
def test_the_rest_of_the_archive_is_read_after_it_and_before_the_centres_runs(
    centre: Centre, at: Callable[[datetime], None]
) -> None:
    *held, last = missing_archived_runs(NOW)
    _hold(*held)
    now = NOW + HOUR
    at(now)
    assert _sent(now) == [last]
    _deliver(last.job)
    rest = rest_of_the_archive(now)
    assert _sent(now) == [rest[0]]
    _deliver(rest[0].job)
    assert WeatherNextBox.objects.filter(starts_at=rest[0].starts_at).exists()
    _hold(*rest[1:])
    assert _sent(now) == [wanted_runs(now)[0]]


@pytest.mark.django_db(transaction=True)
def test_a_run_that_the_rest_of_the_archive_lacks_alarms(
    centre: Centre, at: Callable[[datetime], None]
) -> None:
    now = datetime(2026, 12, 27, 13, tzinfo=UTC)
    _hold(*missing_archived_runs(now))
    lacking, *others = rest_of_the_archive(now)
    _hold(*others)
    centre.answers = {Road.GOOGLE: OpenMeteoError("provider_unavailable", retryable=True)}
    assert _reads_next(at, now) == lacking
    later = now + 3 * DAY
    assert alarm_count(OLDER_WEATHER_UNREAD, later) == 1
    centre.answers = {}
    assert _reads_next(at, later) == lacking
    assert alarm_count(OLDER_WEATHER_UNREAD, later) == 0


@pytest.mark.django_db
def test_an_archived_run_that_is_held_is_neither_asked_for_nor_replaced(
    centre: Centre, at: Callable[[datetime], None]
) -> None:
    runs = missing_archived_runs(NOW)
    assert runs[-1] == weathernext_runs(FIRST_ARCHIVED_DAY)[0]
    assert len(runs) == (date(2026, 8, 28) - FIRST_ARCHIVED_DAY).days + 1
    _hold(*runs[1:])
    assert missing_archived_runs(NOW) == runs[:1]
    # The past of a point goes back a year, and as far as the first past day needs.
    later = datetime(2027, 8, 28, tzinfo=UTC)
    assert missing_archived_runs(later) == runs[:1]
    moved_to(date(2027, 8, 1))
    assert missing_archived_runs(later) == []

    CountryRun.objects.create(
        source=Source.WEATHERNEXT, starts_at=runs[0].starts_at, next_ask_at=NOW
    )
    _hold(runs[0])
    at(NOW + HOUR)
    _deliver(runs[0].job)
    assert bytes(WeatherNextBox.objects.get(starts_at=runs[0].starts_at).content) == b"held"
    # Another worker kept it while the message was on its way.
    assert centre.asked == []
    assert not CountryRun.objects.filter(source=Source.WEATHERNEXT).exists()


@pytest.mark.django_db(transaction=True)
def test_an_archived_run_whose_values_cannot_be_unpacked_is_not_kept(
    centre: Centre, at: Callable[[datetime], None]
) -> None:
    first = missing_archived_runs(NOW)[0]
    centre.answers = {Road.GOOGLE: replace(_answer(first), content=b"damaged")}
    now = NOW + HOUR
    at(now)
    assert _sent(now) == [first]
    _deliver(first.job)
    assert missing_archived_runs(NOW)[0] == first
    row = CountryRun.objects.get(source=Source.WEATHERNEXT)
    assert (row.failures, row.next_ask_at) == (1, now + FIRST_RETRY)


@pytest.mark.django_db(transaction=True)
def test_a_live_run_that_came_after_the_message_puts_the_archive_off_without_a_failure(
    centre: Centre,
    at: Callable[[datetime], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(CycleAdmission, "live_priority", lambda *_, **__: False)
    first = missing_archived_runs(NOW)[0]
    now = NOW + HOUR
    assert _sent(now) == [first]
    CentreRunState.objects.create(
        source=Source.MET_OFFICE, starts_at=NOW - 6 * HOUR, dispatched_at=now
    )
    at(now + MINUTE / 6)
    COUNTRY_RUN.deliver(first.job)
    assert centre.asked == []
    row = CountryRun.objects.get(source=Source.WEATHERNEXT)
    assert (row.failures, row.next_ask_at) == (0, now + MINUTE / 6)

    at(now + MINUTE)
    COUNTRY_RUN.deliver(first.job)
    assert centre.asked == [(first, Road.GOOGLE)]


@pytest.mark.django_db(transaction=True)
def test_an_archived_run_that_fails_waits_and_the_next_one_is_read(
    centre: Centre, at: Callable[[datetime], None]
) -> None:
    centre.answers = {Road.GOOGLE: OpenMeteoError("weathernext_written_late", retryable=False)}
    first, second = missing_archived_runs(NOW)[:2]
    now = NOW + HOUR
    at(now)
    assert _sent(now) == [first]
    _deliver(first.job)
    assert centre.asked == [(first, Road.GOOGLE)]
    row = CountryRun.objects.get(source=Source.WEATHERNEXT)
    assert row.next_ask_at == now + FIRST_RETRY
    assert not WeatherNextBox.objects.exists()
    assert _sent(now) == [second]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("clock", "free"),
    [((5, 17), True), ((5, 18), False), ((7, 0), False), ((12, 29), False), ((12, 30), True)],
    ids=lambda value: ":".join(map(str, value)) if isinstance(value, tuple) else "",
)
def test_from_0820_to_1530_in_istanbul_ecmwf_is_read_and_not_the_archive(
    centre: Centre,
    at: Callable[[datetime], None],
    clock: tuple[int, int],
    free: bool,
) -> None:
    now = NOW.replace(hour=clock[0], minute=clock[1])
    first = missing_archived_runs(now)[0]
    assert _sent(now) == [first if free else wanted_runs(now)[0]]
    CountryRun.objects.get_or_create(
        source=first.source, starts_at=first.starts_at, defaults={"next_ask_at": now}
    )
    at(now)
    _deliver(first.job)
    assert bool(centre.asked) == free


@pytest.mark.django_db(transaction=True)
def test_ecmwf_is_read_while_other_work_goes_before_the_archive(centre: Centre) -> None:
    def pause(_now: datetime, source: Source) -> timedelta | None:
        return None if source == Source.WEATHERNEXT else 10 * MINUTE

    now, actor = NOW + HOUR, MagicMock()
    first, second = wanted_runs(now)[:2]
    keep_country_run(first, read_at=now - 9 * MINUTE)
    assert dispatch_country_run(actor, now=now, pause=pause) == 0
    assert dispatch_country_run(actor, now=now + MINUTE, pause=pause) == 1
    actor.send.assert_called_once_with(second.job)


@pytest.mark.django_db(transaction=True)
def test_a_wait_written_since_the_choice_is_neither_shortened_nor_sent(
    centre: Centre, at: Callable[[datetime], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    first = wanted_runs(NOW)[0]
    CountryRun.objects.create(source=first.source, starts_at=first.starts_at, next_ask_at=NOW)
    centre.answers = dict.fromkeys(country.COUNTRY_ROADS, OpenMeteoError(NOT_READY, retryable=True))

    def a_late_worker_fails(*_: object) -> bool:
        _deliver(first.job)
        return False

    monkeypatch.setattr(country_runs, "queue_full", a_late_worker_fails)
    assert _sent() == []
    row = CountryRun.objects.get()
    assert (row.failures, row.next_ask_at, row.read_at) == (1, NOW + FIRST_RETRY, NOW)


@pytest.mark.django_db
def test_a_dispatch_that_fails_ends_no_cycle(
    centre: Centre, pyracast_logs: pytest.LogCaptureFixture
) -> None:
    def broken(_now: datetime, _source: Source) -> timedelta:
        raise ValueError

    assert dispatch_country_run(MagicMock(), now=NOW, pause=broken) == 0
    assert "country_run_not_sent error_type=ValueError" in pyracast_logs.text


@pytest.mark.django_db
def test_the_dispatchers_question_stays_the_same_as_the_copy_grows(
    centre: Centre, django_assert_num_queries: DjangoAssertNumQueries
) -> None:
    keep_the_whole_copy(NOW)
    _hold(*missing_archived_runs(NOW), *rest_of_the_archive(NOW))
    # The archive rests at the first of these hours and not at the second.
    for now in (NOW, NOW + HOUR):
        with django_assert_num_queries(1):
            assert _sent(now) == []


@pytest.mark.django_db
def test_a_row_without_its_values_or_their_origin_is_refused() -> None:
    row = keep_country_run(IFS)
    for change in ({"content": None}, {"road": ""}, {"sha256": ""}, {"next_ask_at": NOW}):
        with pytest.raises(IntegrityError), transaction.atomic():
            CountryRun.objects.filter(pk=row.pk).update(**change)


@pytest.mark.django_db
def test_runs_of_the_copy_serve_the_points_of_the_country() -> None:
    keep_country_run(IFS, light=200)
    keep_country_run(AIFS, light=300, road=Road.AWS)
    keep_country_run(Run(Source.IFS, JUNE - DAY), light=400)
    CountryRun.objects.create(source=Source.IFS, starts_at=JUNE - 2 * DAY, next_ask_at=NOW)
    ifs, aifs = Model.ECMWF_IFS025, Model.ECMWF_AIFS025_SINGLE
    held = _item(ifs, JUNE), _item(aifs, JUNE)
    other = (
        _item(ifs, JUNE - 2 * DAY),
        _item(aifs, JUNE - DAY),
        _item(Model.ICON_GLOBAL, JUNE),
        HistoryItem(ifs, "fixed_24h", None, HourWindow(JUNE, JUNE + DAY)),
    )

    assert held_items(PLACE, (*held, *other)) == set(held)
    steps = held_steps(PLACE, (*held, *other))
    assert set(steps) == {(ifs, JUNE), (aifs, JUNE)}
    assert {
        (len(one.steps["temperature_2m"][0][0]), one.steps["shortwave_radiation"][0][0][1])
        for one in steps.values()
    } == {(27, 200), (15, 300)}
    assert {one.host for one in steps.values()} == {
        "storage.googleapis.com",
        "ecmwf-forecasts.s3.eu-central-1.amazonaws.com",
    }
    for place in (Point(42.01, 30), Point(39, 45.01)):
        assert not held_items(place, held)
        assert not held_steps(place, held)
    assert not held_items(PLACE, other[2:])
    assert not held_steps(PLACE, other[2:])


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("damage", "said"),
    [(b"no zlib", None), (country_numbers(IFS, 1), None), (packed(np.zeros((2, 2)), 1),) * 2],
    ids=["unreadable", "other", "shape"],
)
def test_a_damaged_copy_counts_as_none_and_is_read_again(
    damage: bytes,
    said: bytes | None,
    centre: Centre,
    at: Callable[[datetime], None],
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    run = wanted_runs(NOW)[0]
    item = _item(Model.ECMWF_IFS025, run.starts_at)
    row = keep_country_run(run, light=200)
    declared = digest(said) if said else row.sha256
    CountryRun.objects.filter(pk=row.pk).update(content=damage, sha256=declared)
    counted = older_runs(NOW).held

    assert held_steps(PLACE, [item]) == {}

    assert f"country_run_damaged id={row.pk}" in pyracast_logs.text
    assert not held_items(PLACE, [item])
    assert older_runs(NOW).held == counted - 1
    assert _sent() == [run]
    centre.answers = {Road.GOOGLE: _answer(run, light=300)}
    _deliver(run.job)
    (steps,) = held_steps(PLACE, [item]).values()
    assert steps.steps["shortwave_radiation"][0][0][1] == 300


@pytest.mark.django_db(transaction=True)
def test_a_copy_that_was_read_again_meanwhile_is_not_given_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = keep_country_run(IFS)
    whole = bytes(row.content or b"")
    CountryRun.objects.filter(pk=row.pk).update(content=b"no zlib")

    def healed_elsewhere(_: bytes) -> str:
        CountryRun.objects.filter(pk=row.pk).update(content=whole, read_at=NOW)
        return ""

    monkeypatch.setattr(country_runs, "digest", healed_elsewhere)
    item = _item(Model.ECMWF_IFS025, JUNE)
    assert held_steps(PLACE, [item]) == {}
    assert held_items(PLACE, [item]) == {item}


def test_weather_may_name_the_hosts_of_the_centres_files() -> None:
    hosts = {httpx.URL(address).host for address in country.COUNTRY_ROADS.values()}
    assert hosts <= weather_hosts(Mode.PAID, Endpoint.SINGLE_RUNS)
    assert not hosts & weather_hosts(Mode.PAID, Endpoint.PREVIOUS_RUNS)
    assert httpx.URL(STORE_ADDRESS).host not in hosts


@pytest.mark.django_db
def test_the_filling_rests_while_past_days_are_calculated_and_stops_for_forecasts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admission = CycleAdmission(NOW)
    updating = live = False
    places = 1
    ecmwf, archive = Source.IFS, Source.WEATHERNEXT
    monkeypatch.setattr(background_admission, "forward_update_active", lambda _: updating)
    monkeypatch.setattr(background_admission, "free_places", lambda *_: places)
    monkeypatch.setattr(CycleAdmission, "live_priority", lambda *_, **__: live)

    for source in (ecmwf, archive):
        assert country_run_pause(NOW, source, admission=admission) == timedelta()
    places = 0
    assert country_run_pause(NOW, ecmwf, admission=admission) == COUNTRY_RUN_PAUSE
    assert country_run_pause(NOW, archive, admission=admission) is None
    places, live = 1, True
    for source in (ecmwf, archive):
        assert country_run_pause(NOW, source, admission=admission) is None
    live, updating = False, True
    for source in (ecmwf, archive):
        assert country_run_pause(NOW, source, admission=admission) is None


@pytest.mark.django_db
def test_the_archive_lets_past_days_that_are_due_and_live_runs_on_their_way_go_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, plant, facts = retrospective_plant(monkeypatch)
    admission = CycleAdmission(NOW)
    monkeypatch.setattr(CycleAdmission, "live_priority", lambda *_, **__: False)

    def pauses(now: datetime) -> tuple[timedelta | None, ...]:
        return tuple(
            country_run_pause(now, source, admission=admission)
            for source in (Source.IFS, Source.WEATHERNEXT)
        )

    unit = past_day_unit(plant, facts, available_at=NOW + MINUTE)
    assert pauses(NOW) == (timedelta(), timedelta())
    assert pauses(NOW + MINUTE) == (timedelta(), None)
    unit.delete()
    assert pauses(NOW + MINUTE) == (timedelta(), timedelta())

    live = CentreRunState.objects.create(
        source=Source.MET_OFFICE, starts_at=NOW - 6 * HOUR, dispatched_at=NOW
    )
    assert pauses(NOW + timedelta(seconds=29)) == (timedelta(), None)
    assert pauses(NOW + timedelta(seconds=30)) == (timedelta(), timedelta())
    # Its reading has begun.
    CentreRunState.objects.filter(pk=live.pk).update(dispatched_at=None)
    assert pauses(NOW) == (timedelta(), timedelta())


@pytest.mark.django_db
def test_settings_say_how_much_of_the_copy_is_there(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    client, _ = verified_admin()
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    wanted = wanted_runs(NOW)
    keep_country_run(wanted[0])
    keep_country_run(wanted[-1])
    # Too young to be counted, and one that is still to be read.
    keep_country_run(Run(Source.IFS, NOW.replace(hour=0)))
    CountryRun.objects.create(
        source=wanted[1].source, starts_at=wanted[1].starts_at, next_ask_at=NOW
    )
    page = client.get("/admin/settings/").content.decode()
    assert f"2 of {len(wanted)} runs kept" in page
    archive, rest = missing_archived_runs(NOW), rest_of_the_archive(NOW)
    assert f"0 of {len(archive) + len(rest)} runs kept" in page
    _hold(*archive[:3], rest[0])
    page = client.get("/admin/settings/").content.decode()
    assert f"4 of {len(archive) + len(rest)} runs kept" in page
    assert "Past days:" not in page
    settings.PYRACAST_WEATHERNEXT_PAST = "all"
    page = client.get("/admin/settings/").content.decode()
    assert "Past days: 0 renewed · 0 waiting · 0 failed" in page


@pytest.mark.django_db(transaction=True)
def test_near_hours_follow_the_country_copy_and_retry_independently(
    centre: Centre,
    at: Callable[[datetime], None],
    settings: LazySettings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.weather_centres.models import WeatherNextRenewal
    from pyracast.weather_centres.reading.content import RenewalSlice

    settings.PYRACAST_WEATHERNEXT_PAST = "all"
    now = NOW + HOUR
    at(now)
    keep_the_whole_copy(now)
    _hold(*missing_archived_runs(now), *rest_of_the_archive(now))
    actor = MagicMock()
    assert dispatch_country_run(actor, now=now, pause=lambda *_: timedelta()) == 1
    job = actor.send.call_args.args[0]
    run = Run.of_job(abs(job))
    assert run.starts_at == (now - 2 * DAY).replace(hour=18)
    assert not _sent(now)
    day = run.day - DAY
    content = np.zeros(BOX_SHAPE, "<f4").tobytes()

    def read(*args: Any, **kw: Any) -> ReadRun:
        assert kw["day"] == day
        return replace(_answer(run), renewal=RenewalSlice(("v",) * 24, content))

    monkeypatch.setattr(country_runs, "read_apart", read)
    _deliver(job)
    _deliver(job)
    stored = WeatherNextRenewal.objects.get(day=day)
    assert bytes(stored.content) == content
    assert not CountryRun.objects.filter(starts_at=run.starts_at, source=run.source).exists()
    assert dispatch_country_run(actor, now=now, pause=lambda *_: timedelta()) == 1
    later = actor.send.call_args.args[0]
    assert later != job
    monkeypatch.setattr(country_runs, "read_apart", lambda *a, **kw: _answer(run))
    _deliver(later)
    assert CountryRun.objects.get(source=run.source).failures == 1
    monkeypatch.setattr(country_runs, "_near_runs", lambda _: [run, Run.of_job(abs(later))])
    assert dispatch_country_run(actor, now=now, pause=lambda *_: timedelta()) == 0
