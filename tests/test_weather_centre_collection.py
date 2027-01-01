from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from unittest.mock import MagicMock
from uuid import uuid4

import numpy as np
import psycopg
import pytest
from django.db import IntegrityError, OperationalError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from pytest_django import DjangoAssertNumQueries

from pyracast.hosted_weather.contracts import CONTRACT_VERSION, contract_sha256
from pyracast.hosted_weather.models import HostedRun, HostedRunAvailability, HostedRunEvidence
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.method_forecasts.models import MethodSlotJob, SlotStatus
from pyracast.method_forecasts.weather_requests import centre_run_meter
from pyracast.openmeteo.access import Mode
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.public_store.child import NOT_READY
from pyracast.openmeteo.series import Point
from pyracast.plants.models import Plant
from pyracast.update_clock import morning_of
from pyracast.weather_centres import collection, point_history, reads
from pyracast.weather_centres.damaged_runs import empty_damaged_run
from pyracast.weather_centres.models import CentreRun, CentreRunState
from pyracast.weather_centres.reading import content
from pyracast.weather_centres.reading.child import MOST_ICON_SECONDS, MOST_SECONDS, ReadRun
from pyracast.weather_centres.runs import (
    HOSTED_MODELS,
    HOSTED_SOURCES,
    Road,
    Run,
    Source,
    aifs_runs,
    cloud_run,
    ensemble_run,
    evening_run,
    gfs_evening_run,
    icon_run,
    ifs_runs,
    last_look,
    morning_run,
    weathernext_runs,
)
from pyracast.weather_centres.schedule import GAP_AFTER
from pyracast.weather_centres.values import Values, digest, packed
from tests.support import weather_centres as recorded
from tests.support.api import verified_admin
from tests.support.weather_centres import (
    ENSEMBLE_RUN,
    MET_OFFICE_RUN,
    CentreStores,
    deliver,
    live_point_feed,
)

pytestmark = pytest.mark.django_db

DAY = date(2026, 12, 25)
TODAY = date(2026, 12, 24)
MORNING = datetime(2026, 12, 24, 5, 46, tzinfo=UTC)
EVENING = datetime(2026, 12, 23, 21, 0, tzinfo=UTC)
NIGHT = datetime(2026, 12, 24, 1, 0, tzinfo=UTC)
MINUTE = timedelta(minutes=1)
LAYOUT = {"shape": [1, 1, 2], "per_unit": 16}


@pytest.fixture(autouse=True)
def silent_weather_centres(monkeypatch: pytest.MonkeyPatch) -> None:
    """Here they are asked, each test with few days of history."""
    monkeypatch.setattr(collection, "HISTORY_DAYS", 3)
    monkeypatch.setattr(point_history, "HISTORY_DAYS", 3)


@pytest.fixture
def feed() -> None:
    live_point_feed(38.81, 29.94, "Europe/Istanbul", MORNING)


@pytest.fixture
def at(monkeypatch: pytest.MonkeyPatch) -> Callable[[datetime], None]:
    return lambda moment: monkeypatch.setattr(timezone, "now", lambda: moment)


def answer(
    run: Run, light: Sequence[float] = (100, 200), *, before_look: timedelta = 5 * MINUTE
) -> ReadRun:
    return ReadRun(
        published_at=last_look(run.day) - before_look,
        first_seen_at=last_look(run.day) - timedelta(minutes=4),
        downloaded_bytes=7_000_000,
        layout=LAYOUT,
        content=packed(np.array(light, dtype=np.float64), 16),
    )


type Said = ReadRun | str


class Roads:
    """What each road says, and how it was asked."""

    def __init__(self, said: dict[Road, Said]) -> None:
        self.said = said
        # What each says of the day before the run's own, where that differs.
        self.today: Said | Callable[[], ReadRun] | None = None
        self.asked: list[tuple[Road, float, bool]] = []
        self.points: list[tuple[float, float]] = []

    def __call__(
        self,
        run: Run,
        road: Road,
        points: list[tuple[float, float]],
        *,
        seconds: float,
        wait: bool = False,
        day: date | None = None,
    ) -> ReadRun:
        self.asked.append((road, round(seconds), wait))
        self.points = points
        said = self.today if day and self.today else self.said[road]
        if isinstance(said, str):
            raise OpenMeteoError(said, retryable=True)
        return said() if callable(said) else said


@pytest.fixture
def roads(monkeypatch: pytest.MonkeyPatch) -> Callable[..., Roads]:
    def say(**said: Said) -> Roads:
        roads = Roads({Road(name): value for name, value in said.items()})
        monkeypatch.setattr(collection, "read_apart", roads)
        return roads

    return say


def keep(run: Run, *, gap: str = "", before_look: timedelta = 5 * MINUTE) -> None:
    if run.source in HOSTED_SOURCES:
        model = HOSTED_MODELS[run.source]
        hours = 72
        zeros = [0.0] * hours
        full_mask = "f" * 18
        at = min(timezone.now(), run.starts_at + timedelta(hours=2))
        hosted = HostedRun.objects.create(
            latitude=coordinate_decimal(38.81),
            longitude=coordinate_decimal(29.94),
            mode=Mode.PAID.value,
            model=model.value,
            kind="single_run",
            first_hour=run.starts_at,
            hour_count=hours,
            version=1,
            cell_latitude=38.81,
            cell_longitude=29.94,
            elevation_m=900.0,
            run_time=run.starts_at,
            ghi=zeros,
            dni=zeros,
            dhi=zeros,
            temperature_2m=zeros,
            wind_speed_10m=zeros,
            request={},
            fetched_at=at,
            sha256="0" * 64,
        )
        HostedRunEvidence.objects.create(
            run=hosted,
            contract_version=CONTRACT_VERSION,
            contract_sha256=contract_sha256(Mode.PAID, model, "single_run"),
            contract={},
            domain_evidence={},
            provenance_sha256="0" * 64,
            received_at=at,
            ghi_mask=full_mask,
            dni_mask=full_mask,
            dhi_mask=full_mask,
            temperature_2m_mask=full_mask,
            wind_speed_10m_mask=full_mask,
        )
        HostedRunAvailability.objects.create(run=hosted, available_at=at - MINUTE)
        return
    row = collection._row(run, Road.AWS, answer(run, before_look=before_look))
    if gap:
        row = CentreRun(source=run.source, starts_at=run.starts_at, day=run.day, gap=gap)
    if run.source in (Source.CLOUD_LAYERS, Source.WEATHERNEXT):
        row.layout = {"points": [[38.81, 29.94]]}
    row.read_at = timezone.now()
    row.save()


def keep_younger(run: Run) -> None:
    """What the run says of the day before its own."""
    row = collection._row(run, Road.AWS, answer(run), day=run.day - timedelta(days=1))
    row.read_at = timezone.now()
    row.save()


def runs_from(now: datetime) -> list[Run]:
    found: list[Run] = []
    while run := collection.next_run(now, without=tuple(run.job for run in found)):
        found.append(run)
    return found


@pytest.mark.usefixtures("feed")
def test_night_collects_the_day_ahead_first_and_then_the_days_before() -> None:
    before = DAY - timedelta(days=1)

    found = runs_from(NIGHT)

    assert found[:10] == [
        ifs_runs(DAY)[0],
        aifs_runs(DAY)[0],
        gfs_evening_run(DAY),
        ensemble_run(DAY),
        evening_run(DAY),
        cloud_run(DAY),
        weathernext_runs(DAY)[0],
        weathernext_runs(DAY)[1],
        Run(Source.WEATHERNEXT, datetime(2026, 12, 23, 6, tzinfo=UTC)),
        Run(Source.MET_OFFICE, datetime(2026, 12, 23, 6, tzinfo=UTC)),
    ]
    assert found[10:13] == [morning_run(before), ensemble_run(before), evening_run(before)]
    assert {run.day for run in found} == {DAY - timedelta(days=back) for back in range(4)}
    assert [run.source for run in found].count(Source.CLOUD_LAYERS) == 4
    assert [run.source for run in found].count(Source.WEATHERNEXT) == 6


@pytest.mark.usefixtures("feed")
def test_evening_run_is_history_only_where_the_morning_run_did_not_come_in_time() -> None:
    late, missing, kept = (DAY - timedelta(days=back) for back in (1, 2, 3))
    keep(morning_run(late), before_look=-MINUTE)
    keep(morning_run(missing), gap="missing")
    keep(morning_run(kept), before_look=timedelta(0))

    found = runs_from(NIGHT)

    assert [run.day for run in found if run in map(evening_run, (late, missing, kept))] == [
        late,
        missing,
    ]
    assert not {morning_run(day) for day in (late, missing, kept)} & set(found)


@pytest.mark.usefixtures("feed")
def test_runs_that_fail_do_not_keep_the_older_ones_from_their_turn(
    at: Callable[[datetime], None],
    roads: Callable[..., Roads],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(collection, "HISTORY_DAYS", 60)
    for run in runs_from(NIGHT):
        if run.starts_at >= NIGHT - GAP_AFTER:
            keep(run)
    for run in (morning_run(DAY), icon_run(DAY)):
        keep(run)
    keep_younger(evening_run(DAY))
    roads(
        azure=NOT_READY,
        google=NOT_READY,
        aws=NOT_READY,
        dwd=NOT_READY,
    )
    actor = MagicMock()
    for tick in range(240):
        now = NIGHT + tick * timedelta(seconds=10)
        at(now)
        if collection.dispatch_centre_run(actor, now=now):
            deliver(Run.of_job(actor.send.call_args.args[0]))

    sent = {Run.of_job(call.args[0]) for call in actor.send.call_args_list}

    assert ensemble_run(DAY - timedelta(days=60)) in sent
    assert morning_run(DAY - timedelta(days=60)) in sent


@pytest.mark.usefixtures("feed")
@pytest.mark.parametrize(
    ("moment", "expected"),
    [("05:45:00", 1), ("05:46:00", 1), ("05:49:50", 0), ("05:50:00", 1), ("06:19:00", 1)],
)
def test_dispatcher_asks_the_database_only_while_a_run_may_start(
    moment: str, expected: int
) -> None:
    now = datetime.combine(MORNING, time.fromisoformat(moment), UTC)
    with CaptureQueriesContext(connection) as asked:
        collection.dispatch_centre_run(MagicMock(), now=now)

    statements = [query["sql"] for query in asked.captured_queries]
    assert bool(statements) == bool(expected)
    assert any("statement_timeout" in statement for statement in statements) == bool(expected)


@pytest.mark.usefixtures("feed")
@pytest.mark.parametrize(
    ("clock", "expected"),
    [
        ((5, 26), "all"),
        ((5, 28), "mail"),
        ((5, 45), "mail"),
        ((5, 46), "morning"),
        ((5, 49), "morning"),
        ((5, 50), "live"),
        ((6, 20), "live"),
        ((6, 21), "all"),
    ],
)
def test_minutes_around_the_mail_belong_to_its_runs_and_then_to_newer_ones(
    clock: tuple[int, int], expected: str
) -> None:
    found = runs_from(MORNING.replace(hour=clock[0], minute=clock[1]))

    if expected == "morning":
        assert found == [morning_run(DAY)]
    elif expected == "mail":
        assert found
        assert all(run.day == DAY for run in found)
        assert morning_run(DAY) in found
    elif expected == "live":
        assert morning_run(DAY) in found
        assert aifs_runs(DAY)[1] in found
        assert min(run.day for run in found) == DAY
        assert weathernext_runs(DAY)[0] not in found
    else:
        assert any(run.day < DAY for run in found)


def test_nothing_is_collected_before_a_plant_has_weather() -> None:
    assert runs_from(NIGHT) == []


@pytest.mark.usefixtures("feed")
def test_run_is_sent_once_and_again_after_a_pause() -> None:
    actor = MagicMock()

    for _ in range(2):
        assert collection.dispatch_centre_run(actor, now=NIGHT) == 1
    first, second = (Run.of_job(call.args[0]) for call in actor.send.call_args_list)
    assert (first, second) == (ifs_runs(DAY)[0], aifs_runs(DAY)[0])

    for later, run in (
        (NIGHT + timedelta(minutes=6), ifs_runs(DAY)[0]),
        (MORNING, morning_run(DAY)),
        (MORNING + timedelta(seconds=30), morning_run(DAY)),
    ):
        collection.dispatch_centre_run(actor, now=later)
        assert Run.of_job(actor.send.call_args.args[0]) == run


@pytest.mark.usefixtures("feed")
def test_question_for_the_next_run_costs_the_same_with_more_runs_kept(
    django_assert_num_queries: DjangoAssertNumQueries,
) -> None:
    for index, run in enumerate([None, *runs_from(NIGHT)[:4]]):
        if run:
            keep(run)
        # 8 while the 3 hosted runs remain due (store check + held_named_runs), 6 once dispatched.
        with django_assert_num_queries(8 if index < 3 else 6):
            assert collection.dispatch_centre_run(MagicMock(), now=NIGHT) == 1


@pytest.mark.usefixtures("feed")
def test_old_run_that_was_not_read_rests_an_hour(
    at: Callable[[datetime], None], roads: Callable[..., Roads], monkeypatch: pytest.MonkeyPatch
) -> None:
    old = morning_run(DAY - timedelta(days=3))
    monkeypatch.setattr(collection, "_wanted", lambda *_: iter([old]))
    monkeypatch.setattr(collection, "_younger_light", lambda *_: [])
    monkeypatch.setattr(point_history, "HISTORY_DAYS", 0)
    roads(aws="provider_request_failed", azure=NOT_READY)

    at(NIGHT)
    assert collection.dispatch_centre_run(MagicMock(), now=NIGHT) == 1
    deliver(old)
    assert collection.dispatch_centre_run(MagicMock(), now=NIGHT + timedelta(minutes=59)) == 0
    assert collection.dispatch_centre_run(MagicMock(), now=NIGHT + timedelta(minutes=61)) == 1


@pytest.mark.usefixtures("feed")
def test_failure_to_send_stays_in_the_log(pyracast_logs: pytest.LogCaptureFixture) -> None:
    actor = MagicMock()
    actor.send.side_effect = OSError

    assert collection.dispatch_centre_run(actor, now=NIGHT) == 0
    assert "centre_run_not_sent error_type=OSError" in pyracast_logs.text


@pytest.fixture
def elsewhere() -> Iterator[None]:
    """Another worker reads a run."""
    settings = connection.settings_dict
    with psycopg.connect(
        host=settings["HOST"],
        port=settings["PORT"],
        user=settings["USER"],
        password=settings["PASSWORD"],
        dbname=settings["NAME"],
    ) as other:
        other.execute("SELECT pg_advisory_lock(%s)", [collection._READING_LOCK])
        yield


def renewals(now: datetime) -> list[Run]:
    """Of Met Office, for the light of the day before their own."""
    due = collection._due_runs_with_mode(now)
    return [item.run for item in due if item.renewal and item.run.source == Source.MET_OFFICE]


def deliver_younger(run: Run) -> None:
    collection.deliver_centre_run(-run.job, paid_meter=centre_run_meter)


def rows_of(run: Run) -> list[CentreRun]:
    return list(CentreRun.objects.filter(source=run.source, starts_at=run.starts_at))


def work(now: datetime, at: Callable[[datetime], None]) -> int:
    """One turn of the dispatcher and of the worker that gets its message."""
    actor = MagicMock()
    at(now)
    assert collection.dispatch_centre_run(actor, now=now) == 1
    job: int = actor.send.call_args.args[0]
    collection.deliver_centre_run(job, paid_meter=centre_run_meter)
    return job


@pytest.fixture
def only_met_office(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing else is due, nor a day before tomorrow."""
    wanted = collection._wanted
    monkeypatch.setattr(
        collection,
        "_wanted",
        lambda *args: (
            run for run in wanted(*args) if run.source == Source.MET_OFFICE and run.day == DAY
        ),
    )
    monkeypatch.setattr(collection, "past_work", lambda *_, **__: iter(()))


@pytest.mark.usefixtures("feed", "only_met_office")
def test_a_run_of_met_office_brings_tomorrow_and_then_today_and_only_once(
    at: Callable[[datetime], None], roads: Callable[..., Roads]
) -> None:
    run, light = morning_run(DAY), answer(morning_run(DAY), (300, 400))
    asked = roads(aws=answer(run))
    asked.today = light

    assert [work(MORNING + tick * MINUTE / 6, at) for tick in range(2)] == [run.job, -run.job]
    assert not collection.dispatch_centre_run(MagicMock(), now=MORNING + MINUTE / 3)

    rows = {row.day: row for row in rows_of(run)}
    assert bytes(rows[DAY].content or b"") == answer(run).content
    assert bytes(rows[TODAY].content or b"") == light.content
    assert (rows[TODAY].part, rows[TODAY].read_at) == (0, MORNING + MINUTE / 6)
    assert [wait for *_, wait in asked.asked] == [True, False]
    # The same messages again, and the dispatcher at any later look.
    at(MORNING + MINUTE)
    deliver(run)
    deliver_younger(run)
    assert len(asked.asked) == 2
    assert run not in runs_from(MORNING.replace(hour=7))
    assert len(rows_of(run)) == 2


@pytest.mark.usefixtures("feed", "only_met_office")
def test_today_gets_its_light_while_tomorrow_still_lacks_the_run(
    at: Callable[[datetime], None], roads: Callable[..., Roads]
) -> None:
    run, now = morning_run(DAY), MORNING.replace(hour=6, minute=30)
    keep(evening_run(DAY))
    roads(aws=NOT_READY, azure=NOT_READY).today = answer(run)

    assert [work(now + tick * MINUTE / 6, at) for tick in range(2)] == [run.job, -run.job]

    assert [row.day for row in rows_of(run)] == [TODAY]
    # Tomorrow keeps its own tries.
    assert run in runs_from(now + 5 * MINUTE)
    assert run not in renewals(now + 5 * MINUTE)


@pytest.mark.usefixtures("feed", "only_met_office")
def test_the_evening_run_serves_today_when_only_tomorrow_has_the_one_of_the_morning(
    at: Callable[[datetime], None], roads: Callable[..., Roads]
) -> None:
    midnight, evening, now = morning_run(DAY), evening_run(DAY), MORNING.replace(hour=7)
    keep(midnight)
    asked = roads(aws=answer(evening), azure=answer(evening))
    asked.today = NOT_READY
    assert work(now, at) == -midnight.job
    asked.today = answer(evening)
    asked.asked.clear()

    assert work(now + MINUTE / 6, at) == -evening.job

    assert [row.day for row in rows_of(evening)] == [TODAY]
    assert len(asked.asked) == 1
    # The newest is asked for on, the one before the evening's no more.
    assert renewals(now + 10 * MINUTE) == [midnight]


@pytest.mark.usefixtures("feed")
@pytest.mark.parametrize(
    "status", [SlotStatus.PENDING, SlotStatus.RETRY, SlotStatus.RUNNING], ids=str
)
def test_nothing_newer_is_read_while_a_customer_waits_for_the_morning(status: SlotStatus) -> None:
    now = MORNING + 2 * MINUTE
    keep(morning_run(DAY))
    lease = {"lease_token": uuid4(), "lease_expires_at": now + 5 * MINUTE}
    job = MethodSlotJob.objects.create(
        plant=Plant.objects.get(),
        slot_at=morning_of(now),
        status=status,
        available_at=MORNING + 4 * MINUTE,
        **(lease if status == SlotStatus.RUNNING else {}),
    )

    assert set(runs_from(now)) == {
        ensemble_run(DAY),
        cloud_run(DAY),
        icon_run(DAY),
        *weathernext_runs(DAY),
    }

    MethodSlotJob.objects.filter(pk=job.pk).update(
        status=SlotStatus.SUCCEEDED, lease_token=None, lease_expires_at=None
    )
    assert runs_from(now)[0] == ensemble_run(DAY)
    assert {morning_run(DAY), aifs_runs(DAY)[1]} <= set(runs_from(now))


@pytest.mark.usefixtures("feed")
def test_a_run_with_a_gap_in_todays_light_is_asked_again_until_it_is_whole(
    at: Callable[[datetime], None], roads: Callable[..., Roads]
) -> None:
    run = morning_run(DAY)
    asked = roads(aws=answer(run), azure=answer(run))
    asked.today = "invalid_provider_schema"
    at(MORNING)
    deliver(run)
    deliver_younger(run)

    # Tomorrow has the run, and today goes on with the one it has.
    assert CentreRun.objects.get().day == DAY
    state = CentreRunState.objects.get()
    assert (state.next_ask_at, state.renewal_next_ask_at) == (None, MORNING + MINUTE)
    questions = len(asked.asked)
    deliver_younger(run)
    assert len(asked.asked) == questions

    later = MORNING.replace(hour=7)
    assert run in renewals(later)
    at(later)
    light = answer(run, (300, 400))
    asked.today = light
    deliver_younger(run)
    assert CentreRun.objects.get(day=TODAY).content == light.content
    assert run not in renewals(later)


@pytest.mark.usefixtures("feed")
def test_a_run_that_stays_away_for_days_leaves_no_gap_and_no_question_behind(
    at: Callable[[datetime], None], roads: Callable[..., Roads]
) -> None:
    run = Run(Source.MET_OFFICE, datetime(2026, 12, 24, 6, tzinfo=UTC))
    asked = roads(aws=NOT_READY, azure=NOT_READY)
    moments = [run.starts_at + timedelta(hours=hours) for hours in (6, 12, 24, 30)]
    for moment in moments:
        assert run in runs_from(moment)
        at(moment)
        deliver_younger(run)
    assert len(asked.asked) == 2 * len(moments)

    # Its day is over, and with it the last plan that could still change.
    over = datetime(2026, 12, 25, 21, tzinfo=UTC)
    assert run not in runs_from(over)
    at(over + timedelta(days=3))
    deliver_younger(run)
    assert len(asked.asked) == 2 * len(moments)
    assert not CentreRun.objects.exists()


@pytest.mark.usefixtures("feed")
def test_a_day_waits_only_for_runs_newer_than_the_one_it_has(
    at: Callable[[datetime], None],
) -> None:
    midnight, evening = morning_run(DAY), evening_run(DAY)
    dawn, next_dawn = (
        Run(Source.MET_OFFICE, datetime(2026, 12, day, 6, tzinfo=UTC)) for day in (23, 24)
    )
    at(NIGHT)
    keep(evening)
    assert set(renewals(NIGHT)) == {evening, dawn}
    keep_younger(evening)
    assert renewals(NIGHT) == []

    now = MORNING.replace(hour=11, minute=50)
    at(now)
    keep(midnight)
    assert set(renewals(now)) == {midnight, next_dawn}
    keep_younger(next_dawn)
    assert renewals(now) == [midnight]
    # Nothing can be traded or planned for today any more.
    assert renewals(now.replace(hour=17)) == []


@pytest.mark.usefixtures("feed")
def test_two_workers_store_todays_light_once(
    at: Callable[[datetime], None], roads: Callable[..., Roads]
) -> None:
    run = morning_run(DAY)

    def while_another_stores_it() -> ReadRun:
        keep_younger(run)
        return answer(run)

    roads(aws=answer(run)).today = while_another_stores_it
    at(MORNING)
    deliver(run)

    deliver_younger(run)

    assert CentreRun.objects.filter(day=TODAY).count() == 1
    assert run not in runs_from(MORNING.replace(hour=7))


@pytest.mark.usefixtures("feed")
def test_damaged_light_of_today_is_read_again_into_the_same_row(
    at: Callable[[datetime], None], roads: Callable[..., Roads]
) -> None:
    run = morning_run(DAY)
    asked = roads(aws=answer(run), azure=answer(run))
    at(MORNING)
    deliver(run)
    deliver_younger(run)
    row = CentreRun.objects.get(day=TODAY)
    CentreRun.objects.filter(pk=row.pk).update(content=b"damaged")
    empty_damaged_run(row.pk)
    later = MORNING.replace(hour=7)
    at(later)

    assert run in renewals(later)
    deliver_younger(run)

    again = CentreRun.objects.get(day=TODAY)
    assert (again.pk, again.content) == (row.pk, answer(run).content)
    assert len(asked.asked) == 3


@pytest.mark.usefixtures("feed")
def test_the_new_year_begins_with_the_runs_of_the_old_one(
    at: Callable[[datetime], None], roads: Callable[..., Roads]
) -> None:
    new_year = date(2027, 1, 1)
    dawn = Run(Source.MET_OFFICE, datetime(2026, 12, 31, 6, tzinfo=UTC))
    # 01:47 in Istanbul on the first of January.
    now = datetime(2026, 12, 31, 23, 47, tzinfo=UTC)
    midnight, evening = morning_run(new_year), evening_run(new_year + timedelta(days=1))
    keep(midnight)
    keep_younger(dawn)
    roads(aws=answer(evening))
    at(now)

    assert evening in runs_from(now)
    deliver(evening)
    deliver_younger(evening)

    days = CentreRun.objects.filter(starts_at=evening.starts_at).values_list("day", flat=True)
    assert set(days) == {new_year, new_year + timedelta(days=1)}
    reading = CentreRun.objects.filter(reads.FOR_TODAY, day=new_year).latest("starts_at")
    assert reading.starts_at == evening.starts_at


@pytest.mark.usefixtures("feed", "elsewhere")
def test_one_run_is_read_at_a_time(
    at: Callable[[datetime], None], roads: Callable[..., Roads]
) -> None:
    asked = roads()
    at(NIGHT)

    assert collection.dispatch_centre_run(MagicMock(), now=NIGHT) == 0
    deliver(ensemble_run(DAY))

    assert asked.asked == []


@pytest.mark.usefixtures("feed")
def test_run_is_kept_with_its_provenance(
    at: Callable[[datetime], None], roads: Callable[..., Roads]
) -> None:
    run = ensemble_run(DAY)
    asked = roads(azure=answer(run))
    at(NIGHT)

    deliver(run)

    row = CentreRun.objects.get()
    assert (row.source, row.starts_at, row.day, row.road, row.gap) == (
        1,
        run.starts_at,
        DAY,
        "azure",
        "",
    )
    assert row.sha256 == digest(answer(run).content)
    assert (row.published_at, row.first_seen_at, row.read_at) == (
        answer(run).published_at,
        answer(run).first_seen_at,
        NIGHT,
    )
    assert (row.downloaded_bytes, row.layout) == (7_000_000, LAYOUT)
    assert asked.asked == [(Road.AZURE, round(MOST_SECONDS / 3), False)]


@pytest.mark.usefixtures("feed")
def test_run_read_again_keeps_the_first_values(
    at: Callable[[datetime], None], roads: Callable[..., Roads], monkeypatch: pytest.MonkeyPatch
) -> None:
    run = ensemble_run(DAY)
    at(NIGHT)
    roads(azure=answer(run))
    deliver(run)
    asked = roads(azure=answer(run, (1, 2)))
    deliver(run)
    assert asked.asked == []

    # A worker that had asked before the first one kept its values.
    monkeypatch.setattr(collection, "_held", lambda _: False)
    deliver(run)

    assert CentreRun.objects.get().sha256 == digest(answer(run).content)


@pytest.mark.usefixtures("feed")
def test_worker_that_ends_in_the_middle_leaves_the_run_to_the_next(
    at: Callable[[datetime], None],
    roads: Callable[..., Roads],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = ensemble_run(DAY)
    at(NIGHT)
    monkeypatch.setattr(collection, "read_apart", MagicMock(side_effect=SystemExit))
    with pytest.raises(SystemExit):
        deliver(run)
    assert not CentreRun.objects.exists()

    # After an interrupted read the run backs off for one minute, then another worker collects it.
    at(NIGHT + MINUTE)
    roads(azure=answer(run))
    deliver(run)

    assert CentreRun.objects.get().gap == ""


@pytest.mark.parametrize("first", [NOT_READY, "invalid_provider_schema", "provider_request_failed"])
@pytest.mark.usefixtures("feed")
def test_second_road_serves_what_the_first_refuses(
    at: Callable[[datetime], None], roads: Callable[..., Roads], first: str
) -> None:
    run = ensemble_run(DAY)
    at(NIGHT)
    asked = roads(azure=first, google=answer(run))

    deliver(run)

    assert CentreRun.objects.get().road == "google"
    assert asked.asked == [
        (Road.AZURE, round(MOST_SECONDS / 3), False),
        (Road.GOOGLE, MOST_SECONDS / 2, False),
    ]


@pytest.mark.usefixtures("feed")
def test_third_road_serves_when_first_two_refuse(
    at: Callable[[datetime], None], roads: Callable[..., Roads]
) -> None:
    run = ensemble_run(DAY)
    at(NIGHT)
    asked = roads(azure="provider_request_failed", google=NOT_READY, aws=answer(run))

    deliver(run)

    assert CentreRun.objects.get().road == "aws"
    assert asked.asked == [
        (Road.AZURE, round(MOST_SECONDS / 3), False),
        (Road.GOOGLE, MOST_SECONDS / 2, False),
        (Road.AWS, MOST_SECONDS, False),
    ]


@pytest.mark.parametrize(
    ("aws", "azure", "days", "gap"),
    [
        (NOT_READY, NOT_READY, 0, None),
        (NOT_READY, NOT_READY, 3, "missing"),
        ("invalid_provider_schema", NOT_READY, 0, None),
        ("invalid_provider_schema", "invalid_provider_schema", 3, "unreadable"),
        ("provider_request_failed", NOT_READY, 3, None),
    ],
)
@pytest.mark.usefixtures("feed")
def test_gap_is_kept_only_when_no_road_will_have_the_run(
    at: Callable[[datetime], None],
    roads: Callable[..., Roads],
    aws: str,
    azure: str,
    days: int,
    gap: str | None,
) -> None:
    at(MORNING.replace(hour=7) + timedelta(days=days))
    roads(aws=aws, azure=azure)

    deliver(morning_run(DAY))

    assert [row.gap for row in CentreRun.objects.all()] == ([] if gap is None else [gap])


@pytest.fixture
def gap(
    at: Callable[[datetime], None],
    roads: Callable[..., Roads],
    monkeypatch: pytest.MonkeyPatch,
) -> CentreRun:
    """Of the evening run, two days after its start."""
    run = ensemble_run(DAY)
    live_point_feed(38.81, 29.94, "Europe/Istanbul", MORNING)
    monkeypatch.setattr(collection, "_wanted", lambda *_: iter([run]))
    monkeypatch.setattr(collection, "_younger_light", lambda *_: [])
    monkeypatch.setattr(collection, "past_work", lambda *_, **__: iter(()))
    monkeypatch.setattr(collection, "HISTORY_DAYS", 40)
    at(run.starts_at + GAP_AFTER)
    roads(**dict.fromkeys(("azure", "google", "aws"), "invalid_provider_schema"))
    deliver(run)
    return CentreRun.objects.get(gap="unreadable")


@pytest.mark.parametrize("error", [NOT_READY, "provider_request_failed"])
def test_a_gap_is_asked_about_again_whenever_the_run_has_twice_its_age(
    at: Callable[[datetime], None],
    roads: Callable[..., Roads],
    monkeypatch: pytest.MonkeyPatch,
    gap: CentreRun,
    error: str,
) -> None:
    run = ensemble_run(DAY)
    roads(azure=error, google=error, aws=error)
    days = []
    for age in range(2, 40):
        now = run.starts_at + timedelta(days=age)
        at(now)
        if collection.next_run(now) == run:
            days.append(age)
        deliver(run)
        assert collection.next_run(now + timedelta(hours=2)) is None

    assert days == [4, 8, 16, 32]
    assert list(CentreRun.objects.values_list("pk", "read_at")) == [(gap.pk, gap.read_at)]
    now = run.starts_at + timedelta(days=64)
    live = ensemble_run(now.date() + timedelta(days=1))
    monkeypatch.setattr(collection, "_wanted", lambda *_: iter([run, live]))
    monkeypatch.setattr(collection, "HISTORY_DAYS", 70)
    assert runs_from(now) == [live, run]


@pytest.mark.parametrize("late", [False, True])
def test_a_gap_is_filled_by_a_file_that_was_there_in_time(
    at: Callable[[datetime], None], roads: Callable[..., Roads], gap: CentreRun, late: bool
) -> None:
    run = ensemble_run(DAY)
    now = run.starts_at + timedelta(days=4)
    at(now)
    found = answer(run, before_look=(-1 if late else 1) * MINUTE)
    roads(azure=NOT_READY, google=found)

    deliver(run)

    assert collection.next_run(now + timedelta(hours=2)) is None
    row = CentreRun.objects.get()
    if late:
        assert row == gap
        return
    assert (row.gap, row.part, row.road, row.read_at) == ("", 0, "google", now)
    assert row.content == found.content
    assert collection.next_run(run.starts_at + timedelta(days=8)) is None


@pytest.mark.parametrize("missing", [False, True])
@pytest.mark.parametrize("light", [(100, 200), (100, 300)], ids=["same", "other"])
def test_a_damaged_run_is_filled_with_the_same_numbers_only(
    at: Callable[[datetime], None],
    roads: Callable[..., Roads],
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
    light: tuple[int, int],
    missing: bool,
) -> None:
    run = ensemble_run(DAY)
    live_point_feed(38.81, 29.94, "Europe/Istanbul", MORNING)
    monkeypatch.setattr(collection, "_wanted", lambda *_: iter([run]))
    monkeypatch.setattr(collection, "_younger_light", lambda *_: [])
    monkeypatch.setattr(collection, "past_work", lambda *_, **__: iter(()))
    now = run.starts_at + GAP_AFTER
    at(now)
    roads(azure=answer(run))
    deliver(run)
    row = CentreRun.objects.get()
    assert collection.next_run(now) is None
    CentreRun.objects.filter(pk=row.pk).update(content=packed(np.array([1.0, 2.0]), 16))

    empty_damaged_run(row.pk)
    empty_damaged_run(row.pk)

    assert pyracast_logs.text.count("centre_run_damaged") == 1
    assert collection.next_run(now) == run
    if missing:
        roads(**dict.fromkeys(("azure", "google", "aws"), "invalid_provider_schema"))
        deliver(run)
        assert collection.next_run(now) is None
        assert CentreRun.objects.get(gap="unreadable").part == 0
        now = run.starts_at + 2 * GAP_AFTER
        at(now)
    again = answer(run, light)
    roads(google=again, azure=NOT_READY)
    deliver(run)

    assert collection.next_run(now) is None
    named, *beside = CentreRun.objects.order_by("pk")
    assert (named.pk, named.sha256, named.road) == (row.pk, row.sha256, row.road)
    if light == (100, 200):
        assert (named.content, named.part, named.read_at) == (row.content, 0, row.read_at)
        assert not beside
    else:
        assert named.content == b""
        assert [(new.content, new.part, new.gap) for new in beside] == [(again.content, 0, "")]


def test_a_full_disk_leaves_the_gap_and_the_run_is_asked_for_again(
    at: Callable[[datetime], None],
    roads: Callable[..., Roads],
    monkeypatch: pytest.MonkeyPatch,
    gap: CentreRun,
) -> None:
    run = ensemble_run(DAY)
    roads(azure=answer(run))
    at(run.starts_at + timedelta(days=4))
    full = MagicMock(side_effect=OperationalError("No space left on device"))
    with monkeypatch.context() as disk:
        disk.setattr(CentreRun.objects, "bulk_create", full)
        with pytest.raises(OperationalError):
            deliver(run)
    assert CentreRun.objects.get() == gap

    later = run.starts_at + timedelta(days=8)
    at(later)
    assert collection.next_run(later) == run
    deliver(run)
    assert CentreRun.objects.get().gap == ""


@pytest.mark.parametrize("days", [0, 200])
@pytest.mark.usefixtures("feed")
def test_run_that_came_after_the_last_look_is_kept_with_its_true_time(
    at: Callable[[datetime], None], roads: Callable[..., Roads], days: int
) -> None:
    run = morning_run(DAY)
    late = answer(run, before_look=-5 * MINUTE)
    at(MORNING.replace(hour=7) + timedelta(days=days))
    asked = roads(aws=late)

    deliver(run)

    row = CentreRun.objects.get()
    assert (row.gap, row.day, row.content) == ("", DAY, late.content)
    assert row.published_at == last_look(DAY) + 5 * MINUTE
    assert [road for road, *_ in asked.asked] == [Road.AWS]


@pytest.mark.parametrize(("minute", "seconds"), [(46, 160), (48, 120)])
@pytest.mark.usefixtures("feed")
def test_morning_waits_on_one_road_and_ends_at_the_last_look(
    at: Callable[[datetime], None], roads: Callable[..., Roads], minute: int, seconds: int
) -> None:
    run = morning_run(DAY)
    asked = roads(aws=NOT_READY)
    at(MORNING.replace(minute=minute))

    deliver(run)

    assert asked.asked == [(Road.AWS, seconds, True)]
    assert MORNING.replace(minute=minute) + timedelta(seconds=seconds) <= last_look(DAY)
    assert not CentreRun.objects.exists()


@pytest.mark.parametrize(
    ("run", "moment"),
    [
        (morning_run(DAY), MORNING.replace(minute=49, second=50)),
        (ensemble_run(DAY), MORNING),
        (ensemble_run(DAY - timedelta(days=1)), MORNING.replace(minute=29)),
    ],
)
@pytest.mark.usefixtures("feed")
def test_message_that_waited_into_the_quiet_minutes_reads_nothing(
    at: Callable[[datetime], None], roads: Callable[..., Roads], run: Run, moment: datetime
) -> None:
    asked = roads()
    at(moment)

    deliver(run)

    assert asked.asked == []


@pytest.mark.parametrize("damaged", [False, True])
@pytest.mark.usefixtures("feed")
def test_last_minutes_go_to_other_runs_only_while_the_run_of_the_morning_is_whole(
    at: Callable[[datetime], None], roads: Callable[..., Roads], damaged: bool
) -> None:
    keep(morning_run(DAY))
    if damaged:
        CentreRun.objects.update(content=b"damaged")
        empty_damaged_run(CentreRun.objects.get().pk)
    asked = roads(azure=answer(ensemble_run(DAY)))
    at(MORNING)

    deliver(ensemble_run(DAY))

    assert bool(asked.asked) is not damaged


@pytest.mark.usefixtures("feed")
def test_wait_for_the_database_counts_against_the_last_look(
    at: Callable[[datetime], None], roads: Callable[..., Roads], monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = roads(aws=NOT_READY)

    def held_after(second: int) -> Callable[[Run], bool]:
        def held(_: Run) -> bool:
            at(MORNING.replace(minute=49, second=second))
            return False

        return held

    for second in (30, 45):
        at(MORNING.replace(minute=49, second=25))
        monkeypatch.setattr(collection, "_held", held_after(second))
        deliver(morning_run(DAY))

    assert asked.asked == [(Road.AWS, 30, True)]


@pytest.mark.usefixtures("feed")
def test_clouds_are_read_at_the_points_of_the_plants(
    at: Callable[[datetime], None], roads: Callable[..., Roads]
) -> None:
    received = answer(cloud_run(DAY))
    asked = roads(
        aws=ReadRun(
            received.published_at,
            received.first_seen_at,
            received.downloaded_bytes,
            {**received.layout, "points": [[38.81, 29.94]]},
            received.content,
        )
    )
    at(EVENING)

    deliver(cloud_run(DAY))

    assert asked.points == [(38.81, 29.94)]
    assert CentreRun.objects.get().source == Source.CLOUD_LAYERS


@pytest.mark.usefixtures("feed")
def test_clouds_of_12_utc_are_asked_from_two_hours_and_short_versions_wait(
    roads: Callable[..., Roads], at: Callable[[datetime], None]
) -> None:
    run = cloud_run(DAY)
    before = run.starts_at + timedelta(hours=1, minutes=59)
    early = run.starts_at + timedelta(hours=2)
    ready = run.starts_at + timedelta(hours=5, minutes=30)
    assert run not in runs_from(before)
    assert run in runs_from(early)

    # A preliminary +48 h cloud file returns NOT_READY: nothing is stored while live.
    at(ready)
    roads(aws=NOT_READY)
    deliver(run)
    assert not CentreRun.objects.filter(source=Source.CLOUD_LAYERS, day=DAY).exists()

    # Once the +72 h first version is available a minute later, it is stored for day+2.
    at(ready + MINUTE)
    received = answer(run)
    roads(
        aws=ReadRun(
            received.published_at,
            received.first_seen_at,
            received.downloaded_bytes,
            {**received.layout, "points": [[38.81, 29.94]]},
            received.content,
        )
    )
    deliver(run)
    assert CentreRun.objects.get(source=Source.CLOUD_LAYERS, day=DAY).gap == ""


@pytest.mark.usefixtures("feed")
@pytest.mark.parametrize(
    ("clock", "expected"),
    [
        ("01:59", False),
        ("02:00", True),
        ("05:22", True),
        ("05:45", True),
        ("05:48", False),
    ],
)
def test_german_run_is_read_before_the_update_window(clock: str, expected: bool) -> None:
    found = runs_from(datetime.combine(MORNING, time.fromisoformat(clock), UTC))

    assert (icon_run(DAY) in found) is expected


@pytest.mark.usefixtures("feed")
def test_german_run_comes_before_the_days_before_and_asks_every_minute_in_its_window(
    at: Callable[[datetime], None], roads: Callable[..., Roads]
) -> None:
    for run in (
        ifs_runs(DAY)[0],
        aifs_runs(DAY)[0],
        gfs_evening_run(DAY),
        morning_run(DAY),
        ensemble_run(DAY),
        evening_run(DAY),
        cloud_run(DAY),
        *weathernext_runs(DAY),
    ):
        keep(run)
    roads(dwd=NOT_READY)

    sent = []
    for minute in range(5):
        actor = MagicMock()
        now = NIGHT.replace(hour=3, minute=10) + timedelta(minutes=minute)
        at(now)
        collection.dispatch_centre_run(actor, now=now)
        if [Run.of_job(call.args[0]) for call in actor.send.call_args_list] == [icon_run(DAY)]:
            sent.append(minute)
            deliver(icon_run(DAY))

    assert sent == [0, 1, 2, 3, 4]


@pytest.mark.usefixtures("feed")
def test_german_run_is_kept_at_the_points_of_the_plants(
    at: Callable[[datetime], None], roads: Callable[..., Roads]
) -> None:
    asked = roads(dwd=answer(icon_run(DAY)))
    at(NIGHT.replace(hour=3, minute=10))

    for _ in range(2):
        deliver(icon_run(DAY))

    assert asked.asked == [(Road.DWD, MOST_ICON_SECONDS, False)]
    assert asked.points == [(38.81, 29.94)]
    row = CentreRun.objects.get()
    assert (row.source, row.road, row.starts_at) == (Source.ICON, "dwd", icon_run(DAY).starts_at)


@pytest.mark.parametrize("failure", [NOT_READY, "invalid_provider_schema"])
@pytest.mark.usefixtures("feed")
def test_german_run_is_given_up_after_its_last_look_without_reading_it(
    at: Callable[[datetime], None], roads: Callable[..., Roads], failure: str
) -> None:
    asked = roads(dwd=failure)
    at(NIGHT.replace(hour=4))
    deliver(icon_run(DAY))
    assert not CentreRun.objects.exists()

    at(NIGHT.replace(hour=7))
    deliver(icon_run(DAY))

    assert len(asked.asked) == 1
    assert CentreRun.objects.get().gap == "missing"


@pytest.fixture
def stored(
    at: Callable[[datetime], None], monkeypatch: pytest.MonkeyPatch
) -> Callable[[Run], CentreRun]:
    """A run as the reader of its own keeps it, from the recorded files."""

    for point in recorded.CLOUD_POINTS:
        recorded.live_plant(*point)

    def store(run: Run) -> CentreRun:
        at(last_look(run.day) + timedelta(hours=2))
        with recorded.opened(CentreStores(), monkeypatch):
            deliver(run)
        return CentreRun.objects.get(source=run.source, starts_at=run.starts_at)

    return store


def _light_at(run: CentreRun, latitude: float, longitude: float) -> Values:
    light = reads.RunValues(run).at(reads.place_in_run(run, Point(latitude, longitude)))
    assert light is not None
    return light


def test_forecast_reads_the_light_and_clouds_of_a_place(
    stored: Callable[[Run], CentreRun],
) -> None:
    ensemble, met_office = stored(ENSEMBLE_RUN), stored(MET_OFFICE_RUN)
    clouds = stored(recorded.CLOUD_RUN)

    assert _light_at(ensemble, 38.81, 29.94).tolist() == [
        pytest.approx([230.625, 218.5], abs=0.13),
        pytest.approx([376.25, 364.0], abs=0.13),
    ]
    assert _light_at(met_office, 38.374, 43.2182)[:, 0].tolist() == pytest.approx(
        [62.125, 31.4325], abs=1e-4
    )
    held = reads.values_at_point(clouds, 37.19, 36.68)
    assert held is not None
    assert held[2, 6:10].tolist() == [3, 20, 20, 2]
    assert reads.values_at_point(clouds, 39.0, 35.0) is None
    for latitude in (content.SOUTH, content.NORTH):
        for longitude in (content.WEST, content.EAST):
            assert np.isfinite(_light_at(met_office, latitude, longitude)).all()
            assert np.isfinite(_light_at(ensemble, latitude, longitude)).all()
    with pytest.raises(ValueError, match="outside"):
        _light_at(met_office, 43.0, 30.0)


def test_newest_run_of_each_day_is_read_and_gaps_are_left_out() -> None:
    before = DAY - timedelta(days=1)
    for run in (evening_run(DAY), morning_run(DAY), evening_run(before)):
        keep(run)
    keep(morning_run(before), gap="missing")

    came = CentreRun.objects.get(starts_at=morning_run(DAY).starts_at).published_at
    assert came is not None

    def starts(known_at: datetime) -> dict[date, datetime]:
        held = reads.runs_by_day(Source.MET_OFFICE, before, DAY, known_at)
        return {day: run.starts_at for day, run in held.items()}

    CentreRun.objects.filter(starts_at=evening_run(DAY).starts_at).update(
        published_at=came - timedelta(hours=6)
    )
    assert starts(came) == {
        before: evening_run(before).starts_at,
        DAY: morning_run(DAY).starts_at,
    }
    assert starts(came - timedelta(seconds=1))[DAY] == evening_run(DAY).starts_at


def test_late_run_is_read_for_its_own_day_and_not_as_the_history_of_a_later_one() -> None:
    before = DAY - timedelta(days=1)
    for day in (before, DAY):
        keep(evening_run(day))
        keep(morning_run(day), before_look=-5 * MINUTE)

    def starts(last: date, known_at: datetime) -> list[datetime]:
        return [
            run.starts_at
            for run in reads.runs_by_day(Source.MET_OFFICE, before, last, known_at).values()
        ]

    came = last_look(DAY) + 5 * MINUTE
    history = evening_run(before).starts_at
    assert starts(DAY, last_look(DAY)) == [history, evening_run(DAY).starts_at]
    assert starts(DAY, came) == [history, morning_run(DAY).starts_at]
    assert starts(before, came) == [morning_run(before).starts_at]


@pytest.mark.parametrize(
    "fields",
    [
        {"source": 9},
        {"gap": "late", "content": None, "sha256": "", "road": ""},
        {"gap": "missing"},
        {"road": "post"},
        {"road": ""},
        {"content": None},
        {"sha256": "short"},
    ],
)
def test_database_refuses_a_run_that_is_neither_whole_nor_a_gap(fields: dict[str, Any]) -> None:
    keep(ensemble_run(DAY))

    with pytest.raises(IntegrityError), transaction.atomic():
        CentreRun.objects.update(**fields)


def test_settings_tell_the_state_of_each_source(at: Callable[[datetime], None]) -> None:
    at(MORNING)
    client, _ = verified_admin()
    before, gone = DAY - timedelta(days=1), DAY - timedelta(days=2)
    keep(morning_run(DAY))
    keep(evening_run(before))
    keep(morning_run(before), before_look=-MINUTE)
    for run in (ensemble_run(before), ensemble_run(DAY)):
        keep(run, gap="missing")
    for run in (morning_run(gone), evening_run(gone)):
        keep(run, gap="missing")

    page = client.get(reverse("admin:workspace_settings"))

    text = " ".join(page.content.decode().split())
    assert "days held:" not in text
    for source, state in (
        ("ECMWF ensemble", "No run yet"),
        (
            "Met Office global model",
            "Last run 24 Dec 00:00 UTC · arrived 24 Dec 05:45 UTC",
        ),
        ("ECMWF cloud layers", "No run yet"),
        ("Google WeatherNext 3 mean", "No run yet"),
        ("German ICON model", "No run yet"),
        ("ECMWF IFS", "No run yet"),
        ("ECMWF AIFS", "No run yet"),
        ("NOAA GFS", "No run yet"),
    ):
        assert f'<strong>{source}</strong> <p class="row-meta">{state}</p>' in text


@pytest.mark.usefixtures("feed")
def test_ensemble_comes_from_azure_when_google_is_silent_and_amazon_returns_503(
    at: Callable[[datetime], None],
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    stores = CentreStores()
    stores.down = {"storage.googleapis.com"}
    stores.status_by_host["ecmwf-forecasts.s3.eu-central-1.amazonaws.com"] = 503
    at(last_look(ENSEMBLE_RUN.day) + timedelta(hours=2))

    with recorded.opened(stores, monkeypatch):
        deliver(ENSEMBLE_RUN)

    row = CentreRun.objects.get(source=Source.ENSEMBLE, starts_at=ENSEMBLE_RUN.starts_at)
    assert (row.road, row.gap) == ("azure", "")
    assert "sig=" not in pyracast_logs.text
    assert "sig=" not in repr(row.layout)
    assert b"sig=" not in bytes(row.content or b"")
    asked_hosts = {
        request.url.path.removeprefix("/").partition("/")[0] for request in stores.requests
    }
    assert asked_hosts == {
        "planetarycomputer.microsoft.com",
        "ai4edataeuwest.blob.core.windows.net",
    }


@pytest.mark.parametrize("trouble", ["host_down", "ended", "refused"])
@pytest.mark.usefixtures("feed")
def test_ensemble_moves_on_to_google_when_azure_token_fails(
    at: Callable[[datetime], None],
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
    trouble: str,
) -> None:
    stores = CentreStores()
    match trouble:
        case "host_down":
            stores.down = {"planetarycomputer.microsoft.com"}
        case "ended":
            stores.token_lifetime = timedelta(minutes=-5)
        case "refused":
            stores.status_by_host["ai4edataeuwest.blob.core.windows.net"] = 403
    at(last_look(ENSEMBLE_RUN.day) + timedelta(hours=2))

    with recorded.opened(stores, monkeypatch):
        deliver(ENSEMBLE_RUN)

    row = CentreRun.objects.get(source=Source.ENSEMBLE, starts_at=ENSEMBLE_RUN.starts_at)
    assert (row.road, row.gap) == ("google", "")
    assert "centre_run_not_read source=ENSEMBLE" in pyracast_logs.text
    assert "road=azure code=provider_request_failed" in pyracast_logs.text
    assert "sig=" not in pyracast_logs.text
