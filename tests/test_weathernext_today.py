"""PostgreSQL tests for reading today's hours of WeatherNext runs."""

from copy import copy
from datetime import UTC, date, datetime, time, timedelta
from hashlib import sha256
from uuid import uuid4

import numpy as np
import pytest
from django.conf import LazySettings
from django.core import mail
from django.db import IntegrityError, connection, transaction
from django.utils import timezone
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.forecast_method.contract import Member, Site
from pyracast.forecast_method.weather_selection import daylight_starts, hours_on
from pyracast.hosted_weather.models import WeatherFeed, WeatherFeedStatus
from pyracast.hosted_weather.points import coordinate_decimal, rounded_point
from pyracast.incidents.operations import save_incident
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.centre_weather import read_source
from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
from pyracast.method_forecasts.inputs import prepare, recorded_call, recorded_inputs_match
from pyracast.method_forecasts.issue import row_that_knows_yesterday
from pyracast.method_forecasts.models import MethodCheck, MethodSlotJob, SlotStatus
from pyracast.method_forecasts.refresh_reads import refresh_plans
from pyracast.method_forecasts.retrospective import day_ahead_slot
from pyracast.method_forecasts.retrospective_runtime import compute_retrospective
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.method_forecasts.weather_requests import centre_run_meter
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.scheduler import enqueue_due
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import register_actors
from pyracast.plants.issue_choice import chosen_days
from pyracast.plants.issued_forecasts import day_ahead_issues
from pyracast.plants.models import (
    ForecastUpdateLane,
    ForecastUpdateState,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    MethodIssueVersion,
    Plant,
)
from pyracast.update_clock import GATHER_QUIET, morning_of
from pyracast.weather_centres import collection, point_history
from pyracast.weather_centres.models import (
    CentreRun,
    CentreRunState,
    WeatherNextBox,
    WeatherNextRenewal,
)
from pyracast.weather_centres.reading import child, order, weathernext_files
from pyracast.weather_centres.reading.child import ReadRun
from pyracast.weather_centres.reading.weathernext_files import WRITTEN_LATE, _cell
from pyracast.weather_centres.reads import newest_arrived_runs, watched_source_states
from pyracast.weather_centres.runs import (
    Road,
    Run,
    Source,
    bid_run,
    cloud_run,
    ensemble_run,
    evening_run,
    last_look,
    last_use,
    morning_run,
    weathernext_runs,
)
from pyracast.weather_centres.values import digest, packed, unpacked
from tests.support import morning_history
from tests.support.centre_weather import keep, weather_hour, weathernext_light
from tests.support.clouded_morning import SITE, clouded_plant
from tests.support.hosted_weather import seed_hosted_run
from tests.support.method_email import local_mail as local_mail
from tests.support.morning_history import (
    AFTER,
    DAY,
    REFERENCE,
    TODAY,
    TOMORROW,
    run_morning_schedule,
)
from tests.support.notifications import confirmed_save
from tests.support.public_store import whole
from tests.support.weather_centres import deliver, live_plant, live_point_feed
from tests.support.weathernext import LIGHT
from tests.support.weathernext_files import WeatherNextFiles, globe, serve

pytestmark = pytest.mark.django_db(transaction=True)

MINUTE = timedelta(minutes=1)
HOUR = timedelta(hours=1)
RECORD_DAYS = 181
DAWN_TOMORROW = weathernext_runs(TOMORROW)[0]
DAWN_TIME = datetime.combine(TODAY, time(1, 20), UTC)
REFRESH_TIME = datetime.combine(TODAY, time(6, 25), UTC)


@pytest.fixture(autouse=True)
def only_weathernext_brings_two_days(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(collection, "_younger_light", lambda *_: [])


def _both_day_files(
    monkeypatch: pytest.MonkeyPatch,
    run: Run,
    tomorrow_light: dict[tuple[int, int], tuple[float, ...]],
    today_light: dict[tuple[int, int], tuple[float, ...]],
    *,
    published_at: datetime,
) -> WeatherNextFiles:
    files = WeatherNextFiles(run, tomorrow_light)
    today = run.day - DAY
    for end in range(1, 25):
        lead_index = run.hours_to(end, day=today) - 1
        path = f"{files._folder}/c/{lead_index}/0/0"
        files.objects[path] = whole(
            globe({cell: day[end - 1] for cell, day in today_light.items()})
        )
    files.generations = dict.fromkeys(files.objects, int(published_at.timestamp() * 1_000_000))
    return serve(monkeypatch, files)


def _run_child_in_process(monkeypatch: pytest.MonkeyPatch) -> None:
    def run(_program: object, payload: dict[str, object], _seconds: float) -> dict[str, object]:
        answered = order.answered(payload)
        if failure := answered.get("failure"):
            assert isinstance(failure, str)
            raise OpenMeteoError(failure, retryable=True)
        return answered

    monkeypatch.setattr(child, "answer_apart", run)


def _keep_same_day(
    site: Site,
    dawn: Run,
    share: float,
    *,
    at: datetime = DAWN_TIME,
    points: list[tuple[float, float]] | None = None,
) -> CentreRun:
    today = dawn.day - DAY
    pts = (
        [
            (
                rounded_point(site.latitude, site.longitude).latitude,
                rounded_point(site.latitude, site.longitude).longitude,
            )
        ]
        if points is None
        else points
    )
    values = np.stack([weathernext_light(Site(lat, lon, 0.0), today, share) for lat, lon in pts])
    content = packed(values, 1)
    return CentreRun.objects.create(
        source=Source.WEATHERNEXT,
        starts_at=dawn.starts_at,
        day=today,
        part=0,
        road=Road.GOOGLE.value,
        published_at=at,
        first_seen_at=at,
        read_at=at,
        layout={
            "points": [[lat, lon] for lat, lon in pts],
            "hours_end_utc": list(range(1, 25)),
            "shape": list(values.shape),
            "per_unit": 1,
        },
        sha256=digest(content),
        content=content,
    )


def _seed_morning_centres(*, include_today_bid: bool = True) -> None:
    tomorrow_runs = keep(
        SITE,
        ensemble_run(TOMORROW),
        evening_run(TOMORROW),
        morning_run(TOMORROW),
        cloud_run(TOMORROW),
        *weathernext_runs(TOMORROW),
    )
    # Morning runs for tomorrow are already on hand at the 05:40 UTC morning calculation.
    CentreRun.objects.filter(pk__in=[r.pk for r in tomorrow_runs]).update(
        published_at=REFERENCE - 5 * MINUTE, read_at=REFERENCE - 4 * MINUTE
    )
    today_runs = [*weathernext_runs(TODAY)]
    if include_today_bid:
        today_runs.append(bid_run(TODAY))
    keep(SITE, *today_runs)


def _reset_morning_runs(plant: Plant) -> None:
    MethodIssue.objects.filter(plant=plant).delete()
    MethodCheck.objects.filter(job__plant=plant).delete()
    MethodSlotJob.objects.filter(plant=plant).delete()


def _dispatch_method(now: datetime, monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr(timezone, "now", lambda: now)
    actors = register_actors(StubBroker())
    outcome = dict(phases(actors, now))["method"]()
    assert not outcome.error
    return outcome.published or 0


def test_two_valid_days_share_one_initialization(monkeypatch: pytest.MonkeyPatch) -> None:
    point = (39.0, 35.0)
    cell = _cell(*point)
    box_corners = (_cell(35.8, 25.6), _cell(39.0, 35.0), _cell(42.3, 45.0))
    tomorrow_vals = tuple(value + 15 if value else 0 for value in LIGHT)
    today_vals = tuple(value + 45 if value else 0 for value in LIGHT)
    published = DAWN_TIME - 5 * MINUTE
    monkeypatch.setattr(timezone, "now", lambda: DAWN_TIME)
    monkeypatch.setattr(weathernext_files, "_now", lambda _: DAWN_TIME)
    live_point_feed(*point, "Europe/Istanbul", DAWN_TIME)
    files = _both_day_files(
        monkeypatch,
        DAWN_TOMORROW,
        dict.fromkeys((*box_corners, cell), tomorrow_vals),
        {cell: today_vals},
        published_at=published,
    )
    _run_child_in_process(monkeypatch)

    deliver(DAWN_TOMORROW)

    today_row = CentreRun.objects.get(
        source=Source.WEATHERNEXT, starts_at=DAWN_TOMORROW.starts_at, day=TODAY, part=0
    )
    tomorrow_row = CentreRun.objects.get(
        source=Source.WEATHERNEXT, starts_at=DAWN_TOMORROW.starts_at, day=TOMORROW, part=0
    )
    assert WeatherNextBox.objects.count() == 1
    assert (today_row.road, tomorrow_row.road) == ("google", "google")
    assert unpacked(bytes(today_row.content or b""), today_row.layout["shape"], 1).tolist() == [
        list(today_vals)
    ]
    assert unpacked(
        bytes(tomorrow_row.content or b""), tomorrow_row.layout["shape"], 1
    ).tolist() == [list(tomorrow_vals)]
    requested_paths = {req.url.path for req in files.requests}
    assert files.requests[0].url.path.endswith("/c/6/0/0")
    # Tomorrow uses leads 31..54 (chunks 30..53); today uses leads 7..30 (chunks 6..29).
    assert any(path.endswith("/c/6/0/0") for path in requested_paths)
    assert any(path.endswith("/c/29/0/0") for path in requested_paths)
    assert any(path.endswith("/c/30/0/0") for path in requested_paths)
    assert any(path.endswith("/c/53/0/0") for path in requested_paths)

    # Asking again when both days are stored makes no extra request.
    before_requests = len(files.requests)
    deliver(DAWN_TOMORROW)
    assert len(files.requests) == before_requests
    monkeypatch.setattr(timezone, "now", lambda: DAWN_TIME + DAY)
    deliver(weathernext_runs(TOMORROW + DAY)[0])
    assert WeatherNextRenewal.objects.filter(day=TODAY, starts_at=DAWN_TOMORROW.starts_at).exists()

    # Duplicate (source, starts_at, day, part) still violates centrerun_run_uniq.
    with pytest.raises(IntegrityError), transaction.atomic():
        CentreRun.objects.create(
            source=Source.WEATHERNEXT,
            starts_at=DAWN_TOMORROW.starts_at,
            day=TODAY,
            part=0,
            gap="missing",
            read_at=DAWN_TIME,
        )


@pytest.mark.parametrize(
    ("asked_at", "competing_writer"), [(DAWN_TIME, False), (REFRESH_TIME, False), (DAWN_TIME, True)]
)
def test_a_point_that_comes_after_the_run_was_read_gets_today_too(
    asked_at: datetime, competing_writer: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, later = (39.0, 35.0), (38.29, 34.96)
    cells = [_cell(*point) for point in (first, later)]
    box_corners = (_cell(35.8, 25.6), _cell(42.3, 45.0))
    clock = [DAWN_TIME]
    monkeypatch.setattr(timezone, "now", lambda: clock[0])
    monkeypatch.setattr(weathernext_files, "_now", lambda _: clock[0])
    monkeypatch.setattr(point_history, "HISTORY_DAYS", 1)
    live_point_feed(*first, "Europe/Istanbul", DAWN_TIME)
    files = _both_day_files(
        monkeypatch,
        DAWN_TOMORROW,
        dict.fromkeys((*box_corners, *cells), LIGHT),
        dict.fromkeys(cells, LIGHT),
        published_at=DAWN_TIME - 5 * MINUTE,
    )
    _run_child_in_process(monkeypatch)
    deliver(DAWN_TOMORROW)
    others = [run.job for run in collection._wanted(DAWN_TIME, set()) if run != DAWN_TOMORROW]

    initial_requests = len(files.requests)
    live_point_feed(*later, "Europe/Istanbul", asked_at)
    clock[0] = asked_at
    assert collection.next_run(asked_at, without=others) == DAWN_TOMORROW
    conflicts: list[date] = []
    if competing_writer:
        save = collection._save_rows

        def save_after_competitor(
            rows: list[CentreRun], *, instead_of: CentreRun | None = None
        ) -> bool:
            assert save([copy(row) for row in rows])
            conflicts.extend(row.day for row in rows)
            return save(rows, instead_of=instead_of)

        monkeypatch.setattr(collection, "_save_rows", save_after_competitor)
    collection.deliver_centre_run(DAWN_TOMORROW.job, paid_meter=centre_run_meter)
    if competing_writer:
        assert conflicts == [TODAY, TOMORROW]
        assert CentreRun.objects.get(day=TOMORROW, part=1).layout["points"] == [list(later)]
        state = CentreRunState.objects.get()
        assert state.next_ask_at is None
        assert not state.point_refusals

    today = CentreRun.objects.filter(starts_at=DAWN_TOMORROW.starts_at, day=TODAY)
    assert len(files.requests) == initial_requests
    assert today.get(part=1).read_at == asked_at
    assert today.get(part=1).published_at == today.get(part=0).published_at
    assert [row.layout["points"] for row in today.order_by("part")] == [[[*first]], [[*later]]]
    reading = read_source(
        Source.WEATHERNEXT,
        Site(*later, 0.0),
        TODAY,
        TODAY,
        known_at=asked_at,
        include_bid=True,
        include_today=True,
    )
    assert [run.starts_at for run in reading.runs] == [DAWN_TOMORROW.starts_at]

    requests = len(files.requests)
    assert collection.next_run(asked_at, without=others) != DAWN_TOMORROW
    deliver(DAWN_TOMORROW)
    assert len(files.requests) == requests


def test_a_point_whose_past_is_being_loaded_gets_the_run_with_the_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    points = [(38.29, 34.96), (39.0, 35.0)]
    cells = [_cell(*point) for point in points]
    monkeypatch.setattr(timezone, "now", lambda: DAWN_TIME)
    monkeypatch.setattr(weathernext_files, "_now", lambda _: DAWN_TIME)
    for point in points:
        live_point_feed(*point, "Europe/Istanbul", DAWN_TIME)
    loading = WeatherFeed.objects.filter(latitude=coordinate_decimal(points[0][0]))
    assert loading.update(
        status=WeatherFeedStatus.COLLECTING,
        lease_token=uuid4(),
        lease_expires_at=DAWN_TIME + HOUR,
    )
    _both_day_files(
        monkeypatch,
        DAWN_TOMORROW,
        dict.fromkeys((_cell(35.8, 25.6), *cells, _cell(42.3, 45.0)), LIGHT),
        dict.fromkeys(cells, LIGHT),
        published_at=DAWN_TIME - 5 * MINUTE,
    )
    _run_child_in_process(monkeypatch)

    deliver(DAWN_TOMORROW)

    kept = CentreRun.objects.filter(starts_at=DAWN_TOMORROW.starts_at).order_by("day")
    assert [(row.day, row.layout["points"]) for row in kept] == [
        (day, [[*point] for point in points]) for day in (TODAY, TOMORROW)
    ]


def test_a_point_refused_for_today_is_not_asked_for_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    point = (39.0, 35.0)
    cell = _cell(*point)
    clock = [DAWN_TIME]
    monkeypatch.setattr(timezone, "now", lambda: clock[0])
    monkeypatch.setattr(weathernext_files, "_now", lambda _: clock[0])
    live_point_feed(*point, "Europe/Istanbul", DAWN_TIME)
    files = _both_day_files(
        monkeypatch,
        DAWN_TOMORROW,
        dict.fromkeys((_cell(35.8, 25.6), cell, _cell(42.3, 45.0)), LIGHT),
        {cell: tuple(1600.0 if value else 0.0 for value in LIGHT)},
        published_at=DAWN_TIME - 5 * MINUTE,
    )
    _run_child_in_process(monkeypatch)

    for offset in (0, 2):
        clock[0] = DAWN_TIME + offset * MINUTE
        deliver(DAWN_TOMORROW)
        assert not CentreRun.objects.filter(day=TODAY).exists()
    clock[0] = DAWN_TIME + 6 * MINUTE
    deliver(DAWN_TOMORROW)
    (refused,) = CentreRun.objects.filter(starts_at=DAWN_TOMORROW.starts_at, day=TODAY)
    assert (refused.gap, refused.layout) == ("unreadable", {"points": [[*point]]})

    requests = len(files.requests)
    clock[0] = DAWN_TIME + 12 * MINUTE
    deliver(DAWN_TOMORROW)
    assert len(files.requests) == requests


@pytest.mark.parametrize(
    "failure", ["not_ready", "late", "bad_light", "out_of_time", "update_window", "after_commit"]
)
def test_today_failure_preserves_tomorrow_bytes(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    point = (39.0, 35.0)
    cell = _cell(*point)
    box_corners = (_cell(35.8, 25.6), _cell(39.0, 35.0), _cell(42.3, 45.0))
    tomorrow_vals = tuple(value + 15 if value else 0 for value in LIGHT)
    today_vals = tuple(value + 45 if value else 0 for value in LIGHT)
    published = DAWN_TIME - 5 * MINUTE
    monkeypatch.setattr(timezone, "now", lambda: DAWN_TIME)
    monkeypatch.setattr(weathernext_files, "_now", lambda _: DAWN_TIME)
    live_point_feed(*point, "Europe/Istanbul", DAWN_TIME)

    # Baseline: tomorrow only, without today's fetch.
    _both_day_files(
        monkeypatch,
        DAWN_TOMORROW,
        dict.fromkeys((*box_corners, cell), tomorrow_vals),
        {cell: today_vals},
        published_at=published,
    )
    _run_child_in_process(monkeypatch)
    monkeypatch.setattr(collection, "_wants_today", lambda _run, _now: False)
    deliver(DAWN_TOMORROW)
    baseline = CentreRun.objects.get(day=TOMORROW)
    baseline_snapshot = (
        bytes(baseline.content or b""),
        baseline.sha256,
        baseline.layout,
        baseline.published_at,
        baseline.road,
        baseline.part,
    )
    CentreRun.objects.all().delete()
    WeatherNextBox.objects.all().delete()

    # Now enable today's fetch and inject the chosen failure mode on today's hours only.
    monkeypatch.undo()
    clock = [DAWN_TIME]
    monkeypatch.setattr(timezone, "now", lambda: clock[0])
    monkeypatch.setattr(weathernext_files, "_now", lambda _: clock[0])
    files = _both_day_files(
        monkeypatch,
        DAWN_TOMORROW,
        dict.fromkeys((*box_corners, cell), tomorrow_vals),
        {cell: today_vals},
        published_at=published,
    )
    _run_child_in_process(monkeypatch)
    today_noon = f"{files._folder}/c/{DAWN_TOMORROW.hours_to(10, day=TODAY) - 1}/0/0"
    if failure == "not_ready":
        del files.objects[today_noon]
    elif failure == "late":
        real_read = child.read_apart

        def late_on_today(
            run: Run,
            road: Road,
            points: list[tuple[float, float]],
            *,
            seconds: float,
            wait: bool = False,
            day: date | None = None,
        ) -> ReadRun:
            if day == TODAY:
                raise OpenMeteoError(WRITTEN_LATE, retryable=False)
            return real_read(run, road, points, seconds=seconds, wait=wait, day=day)

        monkeypatch.setattr(collection, "read_apart", late_on_today)
    elif failure == "bad_light":
        # Over-solar irradiance at noon passes _follows_the_sun and fails reading/light.py.
        files.replace(today_noon, globe({cell: 1600.0}))
    elif failure == "out_of_time":
        real_read = child.read_apart

        def slow_on_today(
            run: Run,
            road: Road,
            points: list[tuple[float, float]],
            *,
            seconds: float,
            wait: bool = False,
            day: date | None = None,
        ) -> ReadRun:
            if day == TODAY:
                raise OpenMeteoError("request_time_spent", retryable=True)
            return real_read(run, road, points, seconds=seconds, wait=wait, day=day)

        monkeypatch.setattr(collection, "read_apart", slow_on_today)
    elif failure in ("update_window", "after_commit"):
        prepare_points = collection._renewal_work
        keep_rows = collection._keep

        def before_read(run: Run, now: datetime) -> tuple[collection.Points, int]:
            work = prepare_points(run, now)
            clock[0] = datetime.combine(TODAY, time(5, 35), UTC)
            return work

        def after_commit(
            run: Run,
            rows: list[CentreRun],
            part: int,
            started: float,
            *,
            asked: int,
            gap: CentreRun | None = None,
        ) -> bool:
            kept = keep_rows(run, rows, part, started, asked=asked, gap=gap)
            if rows[0].day == TODAY:
                transaction.on_commit(
                    lambda: clock.__setitem__(0, datetime.combine(TODAY, time(5, 35), UTC))
                )
            return kept

        if failure == "update_window":
            monkeypatch.setattr(collection, "_renewal_work", before_read)
        else:
            monkeypatch.setattr(collection, "_keep", after_commit)

    # Seed bid_run and morning dawn for today so fallback is verified.
    bid = keep(Site(*point, 0.0), bid_run(TODAY), weathernext_runs(TODAY)[0])[0]

    deliver(DAWN_TOMORROW)

    tomorrow = CentreRun.objects.get(
        source=Source.WEATHERNEXT, starts_at=DAWN_TOMORROW.starts_at, day=TOMORROW
    )
    assert (
        bytes(tomorrow.content or b""),
        tomorrow.sha256,
        tomorrow.layout,
        tomorrow.published_at,
        tomorrow.road,
        tomorrow.part,
    ) == baseline_snapshot
    if failure in ("late", "bad_light"):
        assert not CentreRun.objects.filter(day=TODAY, starts_at=DAWN_TOMORROW.starts_at).exists()
        clock[0] = DAWN_TIME + 2 * MINUTE
        deliver(DAWN_TOMORROW)
        clock[0] = DAWN_TIME + 6 * MINUTE
        deliver(DAWN_TOMORROW)
    today_rows = CentreRun.objects.filter(
        source=Source.WEATHERNEXT, starts_at=DAWN_TOMORROW.starts_at, day=TODAY
    )
    if failure == "after_commit":
        assert today_rows.get().read_at == DAWN_TIME
        assert tomorrow.read_at == datetime.combine(TODAY, time(5, 35), UTC)
        return
    assert list(today_rows.values_list("gap", flat=True)) == (
        ["unreadable"] if failure in ("late", "bad_light") else []
    )

    # Today keeps reading the bid run; no silence alarm is raised.
    reading = read_source(
        Source.WEATHERNEXT,
        Site(*point, 0.0),
        TODAY,
        TODAY,
        known_at=REFERENCE,
        include_bid=True,
        include_today=True,
    )
    assert [row.pk for row in reading.runs] == [bid.pk]
    assert "weather_centre_silent" not in delivery_health(REFERENCE).alarms


def test_today_run_never_teaches_or_clears_silence(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _owner, plant = clouded_plant(monkeypatch, settings, RECORD_DAYS)
    _seed_morning_centres(include_today_bid=True)
    # Seed day-ahead hosted single_run rows for TODAY so retrospective(TODAY) computes on V7.
    retro_slot = day_ahead_slot(TODAY)
    run_start = datetime.combine(TODAY - DAY, time(0), UTC)
    for member in Member:
        samples = [
            weather_hour(
                SITE, run_start + offset * HOUR, morning_history.MODEL_FACTORS[member.value]
            )
            for offset in range(72)
        ]
        seed_hosted_run(
            model=member,
            kind="single_run",
            first_hour=run_start,
            run_time=run_start,
            hour_count=72,
            latitude=coordinate_decimal(SITE.latitude),
            longitude=coordinate_decimal(SITE.longitude),
            mode="paid",
            cell_latitude=SITE.latitude,
            cell_longitude=SITE.longitude,
            elevation_m=SITE.altitude_m,
            ghi=[s[0] for s in samples],
            dni=[s[1] for s in samples],
            dhi=[s[2] for s in samples],
            temperature_2m=[s[3] for s in samples],
            wind_speed_10m=[s[4] for s in samples],
            request={},
            sha256=sha256(f"{member.value}-retro-today".encode()).hexdigest(),
            fetched_at=retro_slot.slot_at - HOUR,
        )

    # 1. Calculate tomorrow (morning) and retrospective(TODAY) WITHOUT the extra day=TODAY row.
    run_morning_schedule(plant, monkeypatch)
    tomorrow_before = MethodIssue.objects.get(
        plant=plant, target_date=TOMORROW, origin=MethodIssueOrigin.LIVE
    )
    retro_before = compute_retrospective(
        plant,
        tomorrow_before.facts,
        tomorrow_before.capacity,
        retro_slot.slot_at,
        REFERENCE,
        lambda: 0.0,
    )
    assert len(retro_before.rows) == 1
    assert retro_before.rows[0].status == MethodIssueStatus.ISSUED
    assert (
        retro_before.rows[0].inputs["centre_runs"]["target"]["weathernext"]["starts_at"]
        == weathernext_runs(TODAY)[0].starts_at.isoformat()
    )

    # 2. Insert the extra day=TODAY (D-1 18 UTC) row with wildly different irradiance AND backdated
    #    published_at, plus a hypothetical FOR_TODAY row for TOMORROW to test bid exclusion.
    same_day = _keep_same_day(SITE, DAWN_TOMORROW, 0.05, at=DAWN_TIME)
    CentreRun.objects.filter(pk=same_day.pk).update(published_at=last_look(TODAY) - HOUR)
    same_day.refresh_from_db()
    tomorrow_same_day = _keep_same_day(
        SITE, weathernext_runs(AFTER)[0], 0.05, at=REFERENCE - 5 * MINUTE
    )

    # Learning / history for TOMORROW never reads day=TODAY's 18 UTC row, even with
    # include_bid=True.
    learned = read_source(
        Source.WEATHERNEXT,
        SITE,
        TODAY - 3 * DAY,
        TOMORROW,
        known_at=REFERENCE + 3 * HOUR,
        include_bid=True,
        include_today=False,
    )
    assert same_day.pk not in {run.pk for run in learned.runs}
    assert tomorrow_same_day.pk not in {run.pk for run in learned.runs}
    today_in_history = [run for run in learned.runs if run.day == TODAY]
    assert today_in_history
    assert all(run.starts_at == weathernext_runs(TODAY)[0].starts_at for run in today_in_history)

    # Refresh planner for TOMORROW never sees a FOR_TODAY row for TOMORROW.
    plans = refresh_plans(morning_of(REFRESH_TIME), REFRESH_TIME, [plant.pk])
    assert TOMORROW not in plans[plant.pk].pending

    # Re-run morning calculation for TOMORROW and retrospective day WITH the extra rows present:
    # tomorrow and retrospective are equal to the byte.
    _reset_morning_runs(plant)
    run_morning_schedule(plant, monkeypatch)
    tomorrow_after = MethodIssue.objects.get(
        plant=plant, target_date=TOMORROW, origin=MethodIssueOrigin.LIVE
    )
    assert tomorrow_after.payloads == tomorrow_before.payloads
    assert tomorrow_after.inputs["centre_runs"] == tomorrow_before.inputs["centre_runs"]
    assert tomorrow_after.inputs["history_sha256"] == tomorrow_before.inputs["history_sha256"]

    retro_after = compute_retrospective(
        plant,
        tomorrow_after.facts,
        tomorrow_after.capacity,
        retro_slot.slot_at,
        REFERENCE,
        lambda: 0.0,
    )
    assert retro_after.rows[0].payloads == retro_before.rows[0].payloads
    assert retro_after.rows[0].inputs["centre_runs"] == retro_before.rows[0].inputs["centre_runs"]

    # 3. Source health ("silent") and point history ignore the extra row completely.
    CentreRun.objects.filter(source=Source.WEATHERNEXT).exclude(pk=same_day.pk).delete()
    # Add an old WeatherNext morning run 5 days ago so silence condition can trigger.
    old_day = TODAY - 5 * DAY
    keep(SITE, weathernext_runs(old_day)[0])
    assert {row.day for row in newest_arrived_runs([Source.WEATHERNEXT])} == {old_day}
    wn_state = next(
        state
        for state in watched_source_states(REFERENCE, [Source.WEATHERNEXT])
        if state.source == Source.WEATHERNEXT
    )
    assert wn_state.last_starts_at == weathernext_runs(old_day)[0].starts_at
    assert wn_state.silent is True
    assert delivery_health(REFERENCE).alarms["weather_centre_silent"] >= 1

    # Point history and new location's past ignore the same-day row.
    monkeypatch.setattr(point_history, "HISTORY_DAYS", 2)
    point = (39.0, 35.0)
    coverage = point_history.point_coverage(DAWN_TIME)
    assert DAWN_TOMORROW not in coverage
    assert point_history.missing_history_points(REFERENCE, {point}) == {point}


def test_missing_point_keeps_bid_run() -> None:
    point_a, point_b = (39.0, 35.0), (41.27, 32.68)
    site_a, site_b = Site(*point_a, 0.0), Site(*point_b, 0.0)

    # Same-day 18 UTC covers point A only; bid_run(TODAY) covers both A and B; dawn covers both.
    same_day = _keep_same_day(site_a, DAWN_TOMORROW, 0.25, at=DAWN_TIME, points=[point_a])
    bid = _keep_same_day(
        site_a,
        bid_run(TODAY),
        0.55,
        at=datetime.combine(TODAY - DAY, time(8, 0), UTC),
        points=[point_a, point_b],
    )
    CentreRun.objects.filter(pk=bid.pk).update(day=TODAY)
    bid.refresh_from_db()
    older = _keep_same_day(
        site_a,
        weathernext_runs(TODAY)[0],
        0.75,
        at=datetime.combine(TODAY - DAY, time(1, 10), UTC),
        points=[point_a, point_b],
    )
    CentreRun.objects.filter(pk=older.pk).update(day=TODAY)
    older.refresh_from_db()

    read_a = read_source(
        Source.WEATHERNEXT,
        site_a,
        TODAY,
        TODAY,
        known_at=REFERENCE,
        include_bid=True,
        include_today=True,
    )
    read_b = read_source(
        Source.WEATHERNEXT,
        site_b,
        TODAY,
        TODAY,
        known_at=REFERENCE,
        include_bid=True,
        include_today=True,
    )
    assert [row.pk for row in read_a.runs] == [same_day.pk]
    assert [row.pk for row in read_b.runs] == [bid.pk]

    # If the bid run also lacks point B, B falls back to the older dawn run.
    CentreRun.objects.filter(pk=bid.pk).update(layout=bid.layout | {"points": [list(point_a)]})
    read_b_fallback = read_source(
        Source.WEATHERNEXT,
        site_b,
        TODAY,
        TODAY,
        known_at=REFERENCE,
        include_bid=True,
        include_today=True,
    )
    assert [row.pk for row in read_b_fallback.runs] == [older.pk]


def test_morning_mail_changes_today_only(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, local_mail: None
) -> None:
    owner, plant = clouded_plant(monkeypatch, settings, RECORD_DAYS)
    _seed_morning_centres(include_today_bid=True)
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE)
    schedule = confirmed_save(
        owner,
        plant.region.tenant_id,
        plant.region_id,
        enabled=True,
        recipients=["trader@example.com"],
        hide_recipients=True,
        send_time=time(9, 0),
        language="en",
        now=REFERENCE,
    )

    # Morning calculation + daily mail WITHOUT today's 18 UTC row.
    run_morning_schedule(plant, monkeypatch)
    before = {
        row.target_date: row
        for row in MethodIssue.objects.filter(plant=plant, origin=MethodIssueOrigin.LIVE)
    }
    assert set(before) == {TODAY, TOMORROW, AFTER}
    assert (
        before[TODAY].inputs["centre_runs"]["target"]["weathernext"]["starts_at"]
        == bid_run(TODAY).starts_at.isoformat()
    )

    # Reset issues/jobs, add today's 18 UTC row with distinct irradiance, and run morning + mail.
    _reset_morning_runs(plant)
    same_day = _keep_same_day(SITE, DAWN_TOMORROW, 0.15, at=DAWN_TIME)
    run_morning_schedule(plant, monkeypatch)
    after = {
        row.target_date: row
        for row in MethodIssue.objects.filter(plant=plant, origin=MethodIssueOrigin.LIVE)
    }

    assert after[TODAY].inputs["centre_runs"]["target"]["weathernext"]["id"] == same_day.pk
    assert (
        after[TODAY].inputs["centre_runs"]["target"]["weathernext"]["starts_at"]
        == DAWN_TOMORROW.starts_at.isoformat()
    )
    after_today_payloads = after[TODAY].payloads
    before_today_payloads = before[TODAY].payloads
    assert after_today_payloads is not None
    assert before_today_payloads is not None
    assert after_today_payloads["60"]["energy_mwh"] != before_today_payloads["60"]["energy_mwh"]
    # Tomorrow and day-after-tomorrow are equal to the byte.
    assert after[TOMORROW].payloads == before[TOMORROW].payloads
    assert after[TOMORROW].inputs["centre_runs"] == before[TOMORROW].inputs["centre_runs"]
    assert after[AFTER].payloads == before[AFTER].payloads
    assert after[AFTER].inputs["centre_runs"] == before[AFTER].inputs["centre_runs"]

    nine_am = datetime.combine(TODAY, time(6, 0), UTC)
    monkeypatch.setattr(timezone, "now", lambda: nine_am)
    enqueue_due(nine_am)
    delivery = NotificationDelivery.objects.get(schedule=schedule, gate="")
    assert process_notification(delivery.pk, nine_am)
    assert len(mail.outbox) == 1
    delivery.refresh_from_db()
    assert delivery.method_issue_id == after[TOMORROW].pk


def test_outage_replay_keeps_both_day_pins(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    owner, plant = clouded_plant(monkeypatch, settings, RECORD_DAYS)
    _seed_morning_centres(include_today_bid=True)
    same_day = _keep_same_day(SITE, DAWN_TOMORROW, 0.2, at=DAWN_TIME)
    tomorrow_dawn = CentreRun.objects.get(
        source=Source.WEATHERNEXT, starts_at=DAWN_TOMORROW.starts_at, day=TOMORROW
    )

    run_morning_schedule(plant, monkeypatch)
    today_row = MethodIssue.objects.get(
        plant=plant, target_date=TODAY, origin=MethodIssueOrigin.LIVE
    )
    tomorrow_row = MethodIssue.objects.get(
        plant=plant, target_date=TOMORROW, origin=MethodIssueOrigin.LIVE
    )
    assert today_row.inputs["centre_runs"]["target"]["weathernext"]["id"] == same_day.pk
    assert tomorrow_row.inputs["centre_runs"]["target"]["weathernext"]["id"] == tomorrow_dawn.pk
    assert (
        today_row.inputs["centre_runs"]["target"]["weathernext"]["starts_at"]
        == tomorrow_row.inputs["centre_runs"]["target"]["weathernext"]["starts_at"]
        == DAWN_TOMORROW.starts_at.isoformat()
    )
    assert same_day.pk not in tomorrow_row.inputs["centre_runs"]["ids"]

    # Record an outage spanning today and tomorrow and replay both days.
    outage_at = datetime.combine(TODAY, time(7, 0), UTC)
    today_start, _ = local_day_bounds(TODAY, plant.region.timezone)
    monkeypatch.setattr(timezone, "now", lambda: outage_at)
    save_incident(
        WorkspaceMember(owner),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        kind="inverter",
        title="Partial inverter outage",
        notes="",
        starts_at=today_start,
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=90.0,
    )
    reconcile_forecast_updates(outage_at)
    for state in ForecastUpdateState.objects.filter(plant=plant, lane=ForecastUpdateLane.FORWARD):
        deliver_forecast_update(state.pk, lane=ForecastUpdateLane.FORWARD)

    today_version = MethodIssueVersion.objects.get(issue=today_row)
    tomorrow_version = MethodIssueVersion.objects.get(issue=tomorrow_row)
    assert today_version.payloads is not None
    assert tomorrow_version.payloads is not None
    assert recorded_inputs_match(today_row, recorded_call(today_row).prepare())
    assert recorded_inputs_match(tomorrow_row, recorded_call(tomorrow_row).prepare())
    assert today_row.inputs["centre_runs"]["target"]["weathernext"]["id"] == same_day.pk
    assert tomorrow_row.inputs["centre_runs"]["target"]["weathernext"]["id"] == tomorrow_dawn.pk


def test_today_refresh_runs_when_same_day_weathernext_arrives_after_morning(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _owner, plant = clouded_plant(monkeypatch, settings, RECORD_DAYS)
    _seed_morning_centres(include_today_bid=True)
    run_morning_schedule(plant, monkeypatch)

    morning_today = MethodIssue.objects.get(
        plant=plant, target_date=TODAY, origin=MethodIssueOrigin.LIVE
    )
    morning_tomorrow = MethodIssue.objects.get(
        plant=plant, target_date=TOMORROW, origin=MethodIssueOrigin.LIVE
    )
    assert (
        morning_today.inputs["centre_runs"]["target"]["weathernext"]["starts_at"]
        == bid_run(TODAY).starts_at.isoformat()
    )

    # Today's 18 UTC row arrives after the morning calculation and quiet protection window.
    same_day = _keep_same_day(SITE, DAWN_TOMORROW, 0.15, at=REFRESH_TIME)
    ready = REFRESH_TIME + GATHER_QUIET
    assert _dispatch_method(ready, monkeypatch) >= 1
    (refresh_job,) = MethodSlotJob.objects.filter(plant=plant, slot_at__gt=REFERENCE)
    monkeypatch.setattr(timezone, "now", lambda: ready)
    assert deliver_method_issue(refresh_job.pk)
    refresh_job.refresh_from_db()
    assert refresh_job.status == SlotStatus.SUCCEEDED

    today_issues = list(
        MethodIssue.objects.filter(
            plant=plant,
            target_date=TODAY,
            origin=MethodIssueOrigin.LIVE,
            status=MethodIssueStatus.ISSUED,
        ).order_by("reference_at", "slot_at", "pk")
    )
    assert len(today_issues) == 2
    refreshed_today = today_issues[1]
    assert refreshed_today.inputs["centre_runs"]["target"]["weathernext"]["id"] == same_day.pk
    assert (
        refreshed_today.inputs["centre_runs"]["target"]["weathernext"]["starts_at"]
        == DAWN_TOMORROW.starts_at.isoformat()
    )
    assert refreshed_today.payloads is not None
    assert morning_today.payloads is not None
    assert (
        refreshed_today.payloads["60"]["energy_mwh"] != morning_today.payloads["60"]["energy_mwh"]
    )
    assert recorded_inputs_match(refreshed_today, recorded_call(refreshed_today).prepare())

    # Tomorrow stayed untouched: only today refreshed.
    assert list(
        MethodIssue.objects.filter(
            plant=plant, target_date=TOMORROW, origin=MethodIssueOrigin.LIVE
        ).values_list("pk", flat=True)
    ) == [morning_tomorrow.pk]

    # Live readers show the refreshed today issue, while day-ahead scoring keeps tomorrow's morning.
    chosen = chosen_days(plant, TODAY, TOMORROW, now=ready + MINUTE)
    chosen_today = chosen[TODAY].issue
    chosen_tomorrow = chosen[TOMORROW].issue
    assert chosen_today is not None
    assert chosen_today.pk == refreshed_today.pk
    assert chosen_tomorrow is not None
    assert chosen_tomorrow.pk == morning_tomorrow.pk
    cutoff = local_day_bounds(TOMORROW, plant.region.timezone)[0]
    assert day_ahead_issues(plant.pk, {TOMORROW: cutoff})[TOMORROW].pk == morning_tomorrow.pk

    # Subsequent ticks open no second refresh job.
    assert _dispatch_method(ready + 10 * MINUTE, monkeypatch) == 0
    assert MethodSlotJob.objects.filter(plant=plant, slot_at__gt=REFERENCE).count() == 1


@pytest.mark.parametrize(("cycle", "arrival"), [(6, 13), (12, 19), (12, 22)])
def test_a_later_run_keeps_the_day_of_its_start_across_midnight_and_restart(
    monkeypatch: pytest.MonkeyPatch, cycle: int, arrival: int
) -> None:
    run = Run(Source.WEATHERNEXT, datetime.combine(TODAY, time(cycle), UTC))
    at = datetime.combine(TODAY, time(arrival, 40), UTC)
    monkeypatch.setattr(timezone, "now", lambda: at)
    monkeypatch.setattr(weathernext_files, "_now", lambda _: at)
    _run_child_in_process(monkeypatch)
    point = (39.0, 35.0)
    live_point_feed(*point, "Europe/Istanbul", at)
    cell = _cell(*point)
    other = tuple(value + 35 if value else 0 for value in LIGHT)
    files = _both_day_files(
        monkeypatch, run, {cell: other}, {cell: LIGHT}, published_at=at - MINUTE
    )
    # A previous worker already committed the more distant day.
    if cycle == 12:
        keep(Site(*point, 0), run)
    without = {r.job for r in collection._wanted(at, ()) if r != run}
    assert collection.next_run(at, without=without) == run
    deliver(run)
    row = CentreRun.objects.get(starts_at=run.starts_at, day=TOMORROW)
    assert unpacked(bytes(row.content or b""), row.layout["shape"], 1).tolist() == [list(LIGHT)]
    assert CentreRun.objects.filter(starts_at=run.starts_at, day=AFTER).count() == int(cycle == 12)
    assert collection.next_run(at, without=without) != run
    count = len(files.requests)
    deliver(run)
    assert len(files.requests) == count


def test_six_and_twelve_renew_tomorrow_without_teaching_or_replacing_a_newer_run(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _, plant = clouded_plant(monkeypatch, settings, RECORD_DAYS)
    _seed_morning_centres()
    run_morning_schedule(plant, monkeypatch)
    morning = MethodIssue.objects.get(plant=plant, target_date=TOMORROW)
    previous = morning
    for cycle, share in ((6, 0.25), (12, 0.8)):
        run = Run(Source.WEATHERNEXT, datetime.combine(TODAY, time(cycle), UTC))
        at = run.starts_at + 7 * HOUR + 40 * MINUTE
        near = _keep_same_day(SITE, run, share, at=at)
        ready = at + GATHER_QUIET
        assert _dispatch_method(ready, monkeypatch) == 1
        job = MethodSlotJob.objects.get(plant=plant, slot_at=ready)
        assert deliver_method_issue(job.pk)
        renewed = MethodIssue.objects.get(plant=plant, reference_at=ready)
        assert renewed.target_date == TOMORROW
        assert renewed.inputs["centre_runs"]["target"]["weathernext"]["id"] == near.pk
        assert renewed.steps != previous.steps
        assert renewed.inputs["history_sha256"] == morning.inputs["history_sha256"]
        assert recorded_inputs_match(renewed, recorded_call(renewed).prepare())
        previous = renewed
    late = keep(SITE, bid_run(TOMORROW))[0]
    CentreRun.objects.filter(pk=late.pk).update(read_at=ready, published_at=ready)
    assert not _dispatch_method(ready + 2 * MINUTE, monkeypatch)
    history = read_source(Source.WEATHERNEXT, SITE, TOMORROW, AFTER, known_at=REFERENCE + DAY)
    assert [row.starts_at for row in history.runs if row.day == TOMORROW] == [
        weathernext_runs(TOMORROW)[0].starts_at
    ]


def test_midnight_files_retry_only_today_until_the_last_plan_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = bid_run(TOMORROW)
    point = (39.0, 35.0)
    cell = _cell(*point)
    corners = (_cell(35.8, 25.6), cell, _cell(42.3, 45.0))
    arrival = datetime.combine(TODAY, time(7, 15), UTC)
    clock = [arrival]
    monkeypatch.setattr(timezone, "now", lambda: clock[0])
    monkeypatch.setattr(weathernext_files, "_now", lambda _: clock[0])
    live_point_feed(*point, "Europe/Istanbul", arrival)
    _run_child_in_process(monkeypatch)
    files = _both_day_files(
        monkeypatch,
        run,
        dict.fromkeys(corners, LIGHT),
        {cell: LIGHT},
        published_at=arrival - MINUTE,
    )
    chunk = f"{files._folder}/c/10/0/0"
    good = files.objects[chunk]
    files.objects[chunk] = whole(b"broken")
    deliver(run)
    (tomorrow,) = CentreRun.objects.all()
    assert tomorrow.day == TOMORROW
    assert not tomorrow.gap
    chunks = [
        int(r.url.path.rsplit("/c/", 1)[-1].split("/")[0])
        for r in files.requests
        if "/surface_solar_radiation_downwards_1hr_mean/c/" in r.url.path
    ]
    assert max(i for i, c in enumerate(chunks) if c >= 24) < min(
        i for i, c in enumerate(chunks) if c < 24
    )
    files.objects[chunk] = good
    files.generations.clear()
    deadline = (
        max(daylight_starts(Site(*point, 0.0), hours_on(TODAY, "Europe/Istanbul"))) - 30 * MINUTE
    )
    others = [r.job for r in collection._wanted(arrival, ()) if r != run]
    assert collection.next_run(deadline, without=others) != run
    requests = len(files.requests)
    prepare = collection._renewal_work

    def reach_gate(run: Run, now: datetime) -> tuple[collection.Points, int]:
        work = prepare(run, now)
        assert work[0] == [point]
        clock[0] = deadline
        return work

    with monkeypatch.context() as delayed:
        clock[0] = deadline - timedelta(seconds=1)
        delayed.setattr(collection, "_renewal_work", reach_gate)
        deliver(run)
        assert clock[0] == deadline
        assert len(files.requests) == requests
    deliver(run)
    assert len(files.requests) == requests
    clock[0] = deadline - MINUTE
    assert clock[0] > last_use(run)
    assert collection.next_run(clock[0], without=others) == run
    deliver(run)
    assert CentreRun.objects.get(day=TOMORROW).pk == tomorrow.pk
    assert not CentreRun.objects.get(day=TODAY).gap
    assert collection.next_run(clock[0], without=others) != run


@pytest.mark.parametrize("split", [False, True])
def test_midnight_forecasts_publish_tomorrow_first_and_only_once(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, split: bool
) -> None:
    _, plant = clouded_plant(monkeypatch, settings, RECORD_DAYS)
    _seed_morning_centres()
    _keep_same_day(SITE, DAWN_TOMORROW, 0.35)
    run_morning_schedule(plant, monkeypatch)
    bid = bid_run(TOMORROW)
    arrival = bid.starts_at + 7 * HOUR + 15 * MINUTE
    (far,) = keep(SITE, bid)
    CentreRun.objects.filter(pk=far.pk).update(published_at=arrival, read_at=arrival)
    for offset in [0, 150] if split else [0]:
        at = arrival + timedelta(seconds=offset)
        if not split or offset:
            near = _keep_same_day(SITE, bid, 0.15, at=at)
        ready = at + GATHER_QUIET
        assert _dispatch_method(ready, monkeypatch) == 1
        job = MethodSlotJob.objects.get(plant=plant, slot_at=ready)
        assert deliver_method_issue(job.pk)
        if split and not offset:
            assert MethodIssue.objects.filter(plant=plant, target_date=TODAY).count() == 1
    rows = MethodIssue.objects.filter(plant=plant, reference_at__gt=REFERENCE).order_by("pk")
    tomorrow, today = rows
    assert [tomorrow.target_date, today.target_date] == [TOMORROW, TODAY]
    for row, source in ((tomorrow, far), (today, near)):
        assert row.inputs["centre_runs"]["target"]["weathernext"]["id"] == source.pk
        assert recorded_inputs_match(row, recorded_call(row).prepare())
    site = recorded_call(today).site
    config = plant.current_configuration
    assert config is not None
    last = TODAY - timedelta(days=1)
    assert today.diagnostics["yesterday"] == {"day": last.isoformat(), "used": True, "why": None}
    full = prepare(site, ready, {}, target_days=(TODAY,), meter_known_by=ready, read_through=last)
    alone = row_that_knows_yesterday(site, config, full, lambda: 0.0, label=ready)
    assert isinstance(alone, MethodIssue)
    assert today.payloads == alone.payloads
    assert today.inputs["history_sha256"] == alone.inputs["history_sha256"]
    history = read_source(Source.WEATHERNEXT, SITE, TODAY, TOMORROW, known_at=ready)
    assert not {near.pk, far.pk}.intersection(r.pk for r in history.runs)
    assert not _dispatch_method(ready + 10 * MINUTE, monkeypatch)


def test_no_weather_cycle_can_replace_a_forecast_that_kept_the_ensemble(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _, plant = clouded_plant(monkeypatch, settings, RECORD_DAYS)
    _seed_morning_centres()
    run_morning_schedule(plant, monkeypatch)
    shown = MethodIssue.objects.get(plant=plant, target_date=TOMORROW)
    CentreRun.objects.filter(pk=shown.inputs["centre_runs"]["target"]["ensemble"]["id"]).delete()
    for cycle in (0, 6, 12, 18):
        run = Run(Source.WEATHERNEXT, datetime.combine(TODAY, time(cycle), UTC))
        at = run.starts_at + 7 * HOUR + 40 * MINUTE
        if cycle:
            _keep_same_day(SITE, run, 0.25, at=at)
        else:
            (far,) = keep(SITE, run)
            CentreRun.objects.filter(pk=far.pk).update(published_at=at, read_at=at)
        ready = at + GATHER_QUIET
        assert _dispatch_method(ready, monkeypatch) == 1
        job = MethodSlotJob.objects.get(plant=plant, slot_at=ready)
        assert deliver_method_issue(job.pk)
        job.refresh_from_db()
        assert (job.status, job.last_error) == (SlotStatus.NO_NEW_RUN, "knows_less")
        assert MethodIssue.objects.get(plant=plant, target_date=TOMORROW) == shown


@pytest.mark.parametrize("cycle", [0, 18])
def test_only_a_changed_refused_hour_is_downloaded_again(
    cycle: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = bid_run(TOMORROW) if cycle == 0 else DAWN_TOMORROW
    clock = REFRESH_TIME if cycle == 0 else DAWN_TIME
    monkeypatch.setattr(timezone, "now", lambda: clock)
    monkeypatch.setattr(weathernext_files, "_now", lambda _: clock)
    first, bad, late = (39.0, 35.0), (38.29, 34.96), (39.5, 32.5)
    cells = [_cell(*point) for point in (first, bad, late)]
    for point in first, bad:
        live_point_feed(*point, "Europe/Istanbul", clock)
    _run_child_in_process(monkeypatch)
    noon = 9
    wrong = list(LIGHT)
    wrong[noon] = 1600
    files = _both_day_files(
        monkeypatch,
        run,
        dict.fromkeys([*cells, _cell(35.8, 25.6), _cell(42.3, 45.0)], LIGHT),
        {cells[0]: LIGHT, cells[1]: tuple(wrong), cells[2]: LIGHT},
        published_at=clock - MINUTE,
    )
    path = f"{files._folder}/c/{run.hours_to(noon + 1, day=TODAY) - 1}/0/0"
    rows = CentreRun.objects.filter(starts_at=run.starts_at, day=TODAY).order_by("part")
    deliver(run)
    initial = rows.get()
    assert initial.layout["points"] == [list(first)]
    assert len(WeatherNextRenewal.objects.get().content) == 24 * 66 * 195 * 4
    first_reads = len(files.requests)
    connection.close()
    live_point_feed(*late, "Europe/Istanbul", clock)
    deliver(run)
    assert len(files.requests) == first_reads
    assert rows.get(part=1).layout["points"] == [list(late)]
    assert rows.get(part=1).downloaded_bytes == 0
    assert list(CentreRunState.objects.get().point_refusals.values()) == [1]
    clock += MINUTE
    deliver(run)
    probes = [r for r in files.requests[first_reads:] if "/0/0" in r.url.path]
    assert len(probes) == 24
    assert {r.headers["Range"] for r in probes} == {"bytes=0-63"}
    assert list(CentreRunState.objects.get().point_refusals.values()) == [2]
    before = len(files.requests)
    clock += 2 * MINUTE
    files.replace(path, globe(dict.fromkeys(cells, LIGHT[noon])))
    files.generations[path] = int(clock.timestamp() * 1_000_000)
    deliver(run)
    bulk = [r for r in files.requests[before:] if "/0/0" in r.url.path and "If-Match" in r.headers]
    assert [(r.url.path, r.headers["If-Match"]) for r in bulk] == [(f"/{path}", '"written-anew"')]
    assert rows.get(part=2).layout["points"] == [list(bad)]
    assert rows.get(part=2).published_at == clock
    assert rows.get(part=0).sha256 == initial.sha256
    assert not CentreRunState.objects.get().point_refusals
    assert CentreRunState.objects.get().held_at == clock


@pytest.mark.parametrize("missing", [30, 53])
def test_staggered_primary_never_repeats_the_committed_day(
    missing: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = DAWN_TIME
    monkeypatch.setattr(timezone, "now", lambda: clock)
    monkeypatch.setattr(weathernext_files, "_now", lambda _: clock)
    point = (39.0, 35.0)
    live_point_feed(*point, "Europe/Istanbul", clock)
    _run_child_in_process(monkeypatch)
    files = _both_day_files(
        monkeypatch,
        DAWN_TOMORROW,
        dict.fromkeys((_cell(35.8, 25.6), _cell(*point), _cell(42.3, 45.0)), LIGHT),
        {_cell(*point): LIGHT},
        published_at=clock - MINUTE,
    )
    path = f"{files._folder}/c/{missing}/0/0"
    held = files.objects.pop(path)
    deliver(DAWN_TOMORROW)
    assert CentreRun.objects.get().day == TODAY
    assert CentreRunState.objects.get().held_at is None
    reads = len(files.requests)
    connection.close()
    deliver(DAWN_TOMORROW)
    assert len(files.requests) == reads
    files.objects[path] = held
    clock += MINUTE
    deliver(DAWN_TOMORROW)
    assert CentreRun.objects.get(day=TOMORROW).read_at == clock
    ranges: dict[str, int] = {}
    for request in files.requests:
        if "/0/0" not in request.url.path:
            continue
        key = request.url.path
        start, end = map(int, request.headers["Range"][6:].split("-"))
        if start:
            assert start == ranges.get(key, 64)
            ranges[key] = end + 1
    assert len(ranges) == 48
    assert files.probes == 48 + missing - 29
    assert files.failed_ranges == [(path, 404)]
    assert files.bulk_bytes == {
        (key[1:], files.objects[key[1:]].etag): end - 64 for key, end in ranges.items()
    }


@pytest.mark.parametrize("paused", [False, True])
def test_late_point_needs_three_source_checks_before_a_gap(
    monkeypatch: pytest.MonkeyPatch, paused: bool
) -> None:
    clock = DAWN_TIME
    run = DAWN_TOMORROW
    monkeypatch.setattr(timezone, "now", lambda: clock)
    monkeypatch.setattr(weathernext_files, "_now", lambda _: clock)
    first, late = (39.0, 35.0), (38.29, 34.96)
    live_plant(*first)
    _run_child_in_process(monkeypatch)
    files = _both_day_files(
        monkeypatch,
        run,
        dict.fromkeys((_cell(*first), _cell(*late), _cell(35.8, 25.6)), LIGHT),
        {_cell(*first): LIGHT, _cell(*late): tuple(1600.0 if v else 0.0 for v in LIGHT)},
        published_at=clock - MINUTE,
    )
    deliver(run)
    state = CentreRunState.objects.get()
    if paused:
        state.road_waits = {Road.GOOGLE.value: (clock + 5 * MINUTE).isoformat()}
        state.save(update_fields=["road_waits"])
    live_plant(*late)
    others = [r.job for r in collection._wanted(clock, ()) if r != run]
    probes = files.probes
    if paused:
        deliver(run)
        connection.close()
        assert files.probes == probes
        state.refresh_from_db()
        assert not any(state.point_refusals.values())
        assert state.renewal_broken_answers == 0
        assert collection.next_run(clock, without=others) is None
        clock += 5 * MINUTE
    for attempt, wait in enumerate((1, 2, 0), 1):
        assert collection.next_run(clock, without=others) == run
        deliver(run)
        state.refresh_from_db()
        assert files.probes == probes + 24 * attempt
        assert collection.next_run(clock, without=others) is None
        gaps = CentreRun.objects.filter(day=TODAY, gap="unreadable")
        if wait:
            assert not gaps.exists()
            assert list(state.point_refusals.values()) == [attempt]
            assert state.renewal_next_ask_at == clock + wait * MINUTE
            clock += wait * MINUTE
        else:
            assert gaps.get().layout["points"] == [list(late)]


def test_renewal_alone_cannot_mark_a_refused_live_primary_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: DAWN_TIME)
    monkeypatch.setattr(weathernext_files, "_now", lambda _: DAWN_TIME)
    point = (39.0, 35.0)
    live_plant(*point)
    _run_child_in_process(monkeypatch)
    _both_day_files(
        monkeypatch,
        DAWN_TOMORROW,
        {_cell(35.8, 25.6): LIGHT, _cell(*point): (float("nan"),) * 24},
        {_cell(*point): LIGHT},
        published_at=DAWN_TIME - MINUTE,
    )
    deliver(DAWN_TOMORROW)
    assert CentreRun.objects.get().day == TODAY
    state = CentreRunState.objects.get()
    assert state.point_refusals
    assert state.held_at is None
