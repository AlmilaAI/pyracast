"""A watched weather source alarms past its learnt arrival habit or a decision deadline, once per
source, and clears with the arrival itself."""

from datetime import UTC, date, datetime, time, timedelta
from time import monotonic

import pytest
from django.db import connection
from django.utils import timezone

from pyracast.hosted_weather.contracts import CONTRACT_VERSION, contract_sha256
from pyracast.hosted_weather.models import HostedRun, HostedRunAvailability, HostedRunEvidence
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.method_forecasts.centre_weather import sources_of
from pyracast.openmeteo.access import Mode
from pyracast.orchestration.delivery_health import (
    CHECKS,
    DISPATCH_LAG,
    Told,
    Window,
    delivery_health,
)
from pyracast.orchestration.fault_observation import observation
from pyracast.orchestration.models import HealthFault
from pyracast.orchestration.standing_faults import State, acknowledge, record
from pyracast.plants.present_version import PRESENT_VERSION
from pyracast.weather_centres.models import CentreRun, CentreRunState
from pyracast.weather_centres.reads import (
    habits_by_cycle,
    newest_arrived_runs,
    silent_condition,
    silent_sources,
    watched_source_states,
)
from pyracast.weather_centres.runs import (
    HOSTED_MODELS,
    Run,
    Source,
    aifs_runs,
    bid_run,
    cloud_run,
    ensemble_run,
    evening_run,
    gfs_evening_run,
    icon_run,
    ifs_runs,
    later_runs,
    morning_run,
    weathernext_runs,
)
from pyracast.weather_centres.state import claim_try, record_hosted_arrival
from tests.support.api import verified_admin
from tests.support.centre_weather import keep, light_for_today
from tests.support.delivery_health import dispatched
from tests.support.shared_correction import SITE

pytestmark = pytest.mark.django_db

DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)
TOMORROW = date(2026, 12, 25)
AFTER_THE_LAST_LOOK = datetime(2026, 12, 24, 5, 50, tzinfo=UTC)
KEY = "weather_centre_silent"


def _run(source: Source, day: date) -> Run:
    return {
        Source.ENSEMBLE: ensemble_run(day),
        Source.MET_OFFICE: morning_run(day),
        Source.CLOUD_LAYERS: cloud_run(day),
        Source.WEATHERNEXT: weathernext_runs(day)[0],
    }[source]


def _gap(run: Run) -> None:
    """The run was looked for, and no road brought it."""
    CentreRun.objects.create(
        source=run.source,
        starts_at=run.starts_at,
        day=run.day,
        road="",
        gap="missing",
        layout={},
        read_at=run.starts_at + DAY,
    )


def _keep_at_delay(run: Run, delay: timedelta) -> CentreRun:
    (row,) = keep(SITE, run)
    published = run.starts_at + delay
    CentreRun.objects.filter(pk=row.pk).update(
        published_at=published,
        first_seen_at=published + MINUTE,
        read_at=published + 2 * MINUTE,
    )
    row.refresh_from_db()
    return row


@pytest.mark.parametrize("source", sources_of(PRESENT_VERSION))
def test_silence_uses_second_latest_of_last_14_plus_one_hour_and_ignores_one_outlier(
    source: Source,
) -> None:
    # 13 normal arrivals at +7 h and one bad outlier at +11 h -> second latest is +7 h,
    # so silence threshold for the next run is +8 h (capped at the morning decision deadline).
    normal = timedelta(hours=4, minutes=30)
    outlier = timedelta(hours=8, minutes=30)
    for back in range(1, 15):
        _keep_at_delay(_run(source, TOMORROW - back * DAY), outlier if back == 3 else normal)
    if source == Source.MET_OFFICE:
        _keep_at_delay(evening_run(TOMORROW), normal)
    elif source == Source.WEATHERNEXT:
        _keep_at_delay(bid_run(TOMORROW - DAY), normal)
        _keep_at_delay(weathernext_runs(TOMORROW)[1], normal)

    target = _run(source, TOMORROW)
    threshold = target.starts_at + normal + HOUR

    assert KEY not in delivery_health(threshold - timedelta(seconds=1)).alarms
    assert delivery_health(threshold).alarms[KEY] == 1

    # Arrival itself clears the alarm immediately, even if it arrives late.
    _keep_at_delay(target, normal + 2 * HOUR)
    assert KEY not in delivery_health(threshold + 2 * HOUR).alarms


def test_only_a_kept_run_ends_the_silence() -> None:
    keep(SITE, evening_run(TOMORROW - 5 * DAY), ensemble_run(TOMORROW - 5 * DAY))
    _gap(evening_run(TOMORROW))
    assert delivery_health(AFTER_THE_LAST_LOOK).alarms[KEY] == 2

    keep(SITE, morning_run(TOMORROW))
    assert delivery_health(AFTER_THE_LAST_LOOK).alarms[KEY] == 1


def test_late_arrival_and_pre_bid_arrival_end_silence_and_update_last_usable_run() -> None:
    for back in range(1, 15):
        _keep_at_delay(weathernext_runs(TOMORROW - back * DAY)[0], timedelta(hours=7))
    _keep_at_delay(bid_run(TOMORROW - DAY), timedelta(hours=7))
    _keep_at_delay(weathernext_runs(TOMORROW)[1], timedelta(hours=7))

    # At 03:00 UTC (18Z + 9h), WeatherNext 18Z is past its +8h threshold.
    late_check = datetime(2026, 12, 24, 3, 0, tzinfo=UTC)
    assert delivery_health(late_check).alarms[KEY] == 1

    # A late 18Z arrival (after last_look) ends the alarm immediately.
    _keep_at_delay(weathernext_runs(TOMORROW)[0], timedelta(hours=12, minutes=10))
    assert KEY not in delivery_health(datetime(2026, 12, 24, 6, 15, tzinfo=UTC)).alarms

    # If the next 18Z is lost but the newer 00Z pre-bid run arrives, silence ends with the arrival,
    # and Settings' last usable run advances to that pre-bid run.
    CentreRun.objects.filter(starts_at=weathernext_runs(TOMORROW)[0].starts_at).delete()
    assert delivery_health(late_check).alarms[KEY] == 1
    _keep_at_delay(bid_run(TOMORROW), timedelta(hours=7))
    after_bid = datetime(2026, 12, 24, 7, 10, tzinfo=UTC)
    assert KEY not in delivery_health(after_bid).alarms
    wn = next(
        state
        for state in watched_source_states(after_bid, [Source.WEATHERNEXT])
        if state.source == Source.WEATHERNEXT
    )
    assert wn.last_starts_at == bid_run(TOMORROW).starts_at
    assert wn.silent is False


def test_decision_deadlines_ring_even_when_habit_drifted_and_never_ring_twice() -> None:
    # Two slow nights push WeatherNext 18Z second-latest past the 08:40 Istanbul round (05:40 UTC).
    for back in range(1, 15):
        delay = timedelta(hours=13) if back in (1, 2) else timedelta(hours=7)
        _keep_at_delay(weathernext_runs(TOMORROW - back * DAY)[0], delay)
    _keep_at_delay(bid_run(TOMORROW - DAY), timedelta(hours=7))
    _keep_at_delay(weathernext_runs(TOMORROW)[1], timedelta(hours=7))

    morning_round = datetime.combine(TOMORROW - DAY, time(5, 40), UTC)
    assert KEY not in delivery_health(morning_round - MINUTE).alarms
    assert delivery_health(morning_round).alarms[KEY] == 1
    # Past both the 08:40 deadline and the drifted habit (+14h = 08:00 UTC): still one alarm.
    assert delivery_health(datetime.combine(TOMORROW - DAY, time(8, 30), UTC)).alarms[KEY] == 1

    # Pre-bid 00Z run missing by 12:10 Istanbul (09:10 UTC, before 12:30 offer) also warns once.
    _keep_at_delay(weathernext_runs(TOMORROW)[0], timedelta(hours=7))
    CentreRun.objects.filter(starts_at=bid_run(TOMORROW - DAY).starts_at).delete()
    for back in range(1, 15):
        delay = timedelta(hours=10) if back in (1, 2) else timedelta(hours=7)
        _keep_at_delay(bid_run(TOMORROW - back * DAY), delay)

    bid_deadline = datetime.combine(TOMORROW - DAY, time(9, 10), UTC)
    assert KEY not in delivery_health(bid_deadline - MINUTE).alarms
    assert delivery_health(bid_deadline).alarms[KEY] == 1
    _keep_at_delay(bid_run(TOMORROW), timedelta(hours=9, minutes=20))
    assert KEY not in delivery_health(bid_deadline + 25 * MINUTE).alarms


def test_unseen_midnight_cycles_still_ring_at_decision_deadlines() -> None:
    # Upgraded DB with only evening 18Z Met Office and 18Z WeatherNext rows (zero 00Z runs ever).
    _keep_at_delay(evening_run(TOMORROW), timedelta(hours=5, minutes=45))
    _keep_at_delay(weathernext_runs(TOMORROW)[0], timedelta(hours=6, minutes=40))

    # Missing Met Office 00Z rings at its 05:50 UTC decision deadline.
    assert delivery_health(AFTER_THE_LAST_LOOK).alarms[KEY] == 1
    _keep_at_delay(morning_run(TOMORROW), timedelta(hours=6))
    assert KEY not in delivery_health(AFTER_THE_LAST_LOOK + 15 * MINUTE).alarms

    # Missing WeatherNext 00Z pre-bid run rings by 09:10 UTC (12:10 Istanbul, before 12:30 offers).
    bid_deadline = datetime.combine(TOMORROW - DAY, time(9, 10), UTC)
    assert delivery_health(bid_deadline).alarms[KEY] == 1
    _keep_at_delay(bid_run(TOMORROW), timedelta(hours=9, minutes=15))
    assert KEY not in delivery_health(bid_deadline + 20 * MINUTE).alarms


def test_the_run_that_only_renews_tomorrow_is_missed_too() -> None:
    normal = timedelta(hours=5, minutes=46)
    dawns = [
        Run(Source.MET_OFFICE, datetime.combine(TOMORROW - back * DAY, time(6), UTC))
        for back in range(1, 16)
    ]
    for run in dawns[1:]:
        row = light_for_today(SITE, run, 0.5)
        row.published_at, row.read_at = run.starts_at + normal, run.starts_at + normal + MINUTE
        row.save()
    for source in (Source.ENSEMBLE, Source.MET_OFFICE, Source.CLOUD_LAYERS, Source.WEATHERNEXT):
        _keep_at_delay(_run(source, TOMORROW), normal)
    _keep_at_delay(bid_run(TOMORROW), normal)

    due = dawns[0].starts_at + normal + HOUR

    def silent(at: datetime) -> set[Source]:
        states = watched_source_states(at, (Source.MET_OFFICE,))
        return {state.source for state in states if state.silent}

    assert silent(due - MINUTE) == set()
    assert silent(due) == {Source.MET_OFFICE}
    light_for_today(SITE, dawns[0], 0.5).save()
    assert silent(due) == set()


def test_pre_bid_warning_is_immediate_and_two_silent_sources_are_independent() -> None:
    for back in range(1, 15):
        _keep_at_delay(ensemble_run(TOMORROW - back * DAY), timedelta(hours=7))
        _keep_at_delay(morning_run(TOMORROW - back * DAY), timedelta(hours=5, minutes=45))
        _keep_at_delay(evening_run(TOMORROW - back * DAY), timedelta(hours=5, minutes=45))
        _keep_at_delay(weathernext_runs(TOMORROW - back * DAY)[0], timedelta(hours=7))
        _keep_at_delay(bid_run(TOMORROW - back * DAY), timedelta(hours=10))
    _keep_at_delay(evening_run(TOMORROW), timedelta(hours=5, minutes=45))
    _keep_at_delay(weathernext_runs(TOMORROW)[0], timedelta(hours=7))

    def _observe_and_record(at: datetime) -> list[tuple[bool, dict[str, int]]]:
        dispatched(at)
        window = Window(at, DISPATCH_LAG)
        report = delivery_health(at, window=window)
        seen = observation(report, window)
        emitted: list[tuple[bool, dict[str, int]]] = []
        for notice in record(seen, at):
            emitted.append((notice.ended, notice.faults))
            acknowledge(notice.number, at, ended=notice.ended)
        return emitted

    # 1. At 05:40 UTC Ensemble misses 08:40 round -> immediate beginning notice.
    t1 = datetime.combine(TOMORROW - DAY, time(5, 40), UTC)
    assert _observe_and_record(t1) == [(False, {KEY: 0})]

    # 2. At 05:50 UTC Met Office 00Z also misses -> distinct State and independent notice.
    t2 = datetime.combine(TOMORROW - DAY, time(5, 50), UTC)
    window2 = Window(t2, DISPATCH_LAG)
    seen_both = observation(delivery_health(t2, window=window2), window2)
    silent_states = {s for s in seen_both.states if s.key == KEY}
    assert silent_states == {State(KEY, detail="ensemble"), State(KEY, detail="met_office")}
    assert _observe_and_record(t2) == [(False, {KEY: 0})]

    # 3. Ensemble arrives while Met Office stays silent -> Ensemble resolves independently.
    _keep_at_delay(ensemble_run(TOMORROW), timedelta(hours=12))
    t3 = datetime.combine(TOMORROW - DAY, time(6, 5), UTC)
    assert _observe_and_record(t3) == [(True, {KEY: 0})]
    assert list(
        HealthFault.objects.filter(key=KEY, ended_at__isnull=True).values_list("detail", flat=True)
    ) == ["met_office"]

    # 4. Met Office arrives -> resolves; then WeatherNext 00Z misses 09:10 UTC -> immediate notice
    #    at 12:10 Istanbul (20 min before 12:30 offers close, not delayed to 12:30).
    _keep_at_delay(morning_run(TOMORROW), timedelta(hours=6, minutes=10))
    assert _observe_and_record(datetime.combine(TOMORROW - DAY, time(6, 15), UTC)) == [
        (True, {KEY: 0})
    ]
    bid_at = datetime.combine(TOMORROW - DAY, time(9, 10), UTC)
    assert _observe_and_record(bid_at) == [(False, {KEY: 0})]


def test_silence_query_stays_fast_with_thousands_of_centre_runs() -> None:
    rows: list[CentreRun] = []
    for back in range(1, 700):
        day = TOMORROW - back * DAY
        for run in (
            ensemble_run(day),
            morning_run(day),
            evening_run(day),
            cloud_run(day),
            weathernext_runs(day)[0],
        ):
            pub = run.starts_at + timedelta(hours=6)
            rows.append(
                CentreRun(
                    source=run.source,
                    starts_at=run.starts_at,
                    day=run.day,
                    part=0,
                    road="aws",
                    gap="",
                    published_at=pub,
                    first_seen_at=pub + MINUTE,
                    read_at=pub + 2 * MINUTE,
                    layout={},
                    sha256="0" * 64,
                    content=b"x",
                )
            )
    CentreRun.objects.bulk_create(rows, ignore_conflicts=True)
    assert CentreRun.objects.count() >= 3000

    sources = sources_of(PRESENT_VERSION)
    qs = newest_arrived_runs(sources).filter(silent_condition(AFTER_THE_LAST_LOOK, sources))
    assert qs.count() == 4
    started_sql = monotonic()
    assert qs.count() == 4
    sql_ms = (monotonic() - started_sql) * 1000
    assert sql_ms < 50.0

    # A shared runner may stall during one report, not during every one.
    elapsed_ms = []
    for _ in range(3):
        started = monotonic()
        report = delivery_health(AFTER_THE_LAST_LOOK)
        elapsed_ms.append((monotonic() - started) * 1000)
        assert report.alarms[KEY] == 4
    assert min(elapsed_ms) < 1000.0


def _statement_timeout() -> str:
    with connection.cursor() as cursor:
        cursor.execute("SHOW statement_timeout")
        return str(cursor.fetchone()[0])


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("claimed", [False, True])
def test_first_watched_gfs_run_warns_until_an_arrival(
    claimed: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = gfs_evening_run(date(2026, 12, 30))
    due = datetime(2026, 12, 29, 1, 30, tzinfo=UTC)
    if claimed:
        assert claim_try(first, due - MINUTE) is not None
    else:
        assert not CentreRunState.objects.exists()

    def check(at: datetime, *, silent: bool, notices: list[bool]) -> None:
        dispatched(at)
        window = Window(at, DISPATCH_LAG)
        report = delivery_health(at, window=window)
        assert report.counts[KEY] == int(silent)
        assert report.silent_weather_sources == ((Source.GFS,) if silent else ())
        (state,) = watched_source_states(at, (Source.GFS,))
        assert state.silent is silent
        if silent:
            assert state.last_starts_at is state.last_arrived_at is None
        seen = observation(report, window)
        assert [s for s in seen.states if s.key == KEY] == (
            [State(KEY, detail="gfs")] if silent else []
        )
        emitted = record(seen, at)
        assert [(n.ended, n.faults) for n in emitted] == [(ended, {KEY: 0}) for ended in notices]
        for notice in emitted:
            acknowledge(notice.number, at, ended=notice.ended)

    check(due - MINUTE, silent=False, notices=[])
    check(due, silent=True, notices=[False])
    assert silent_sources(due, (Source.AIFS,)) == []
    if claimed:
        assert claim_try(first, due) is not None
    check(due + MINUTE, silent=True, notices=[])
    # Isolate GFS as the other sources reach their own deadlines.
    monkeypatch.setattr(
        "pyracast.orchestration.delivery_health.watched_sources", lambda sources: (Source.GFS,)
    )
    following = gfs_evening_run(first.day + DAY)
    check(following.starts_at + MINUTE, silent=True, notices=[])
    assert silent_sources(following.starts_at, (Source.ICON,)) == []
    arrived = following.starts_at + 6 * HOUR
    report_limit = _statement_timeout()
    record_hosted_arrival(HOSTED_MODELS[Source.GFS], following.starts_at, arrived)
    assert _statement_timeout() == report_limit
    check(arrived, silent=False, notices=[True])
    check(arrived + MINUTE, silent=False, notices=[])


def test_first_native_run_can_be_silent_but_hosted_icon_cannot_start_a_watch() -> None:
    watched = (Source.ICON, Source.WEATHERNEXT)
    assert silent_sources(datetime(2026, 12, 29, 2, 39, tzinfo=UTC), watched) == []
    assert silent_sources(datetime(2026, 12, 29, 2, 40, tzinfo=UTC), watched) == [
        Source.WEATHERNEXT
    ]
    day = date(2026, 12, 30)
    _gap(weathernext_runs(day)[0])
    _keep_hosted_state(icon_run(day), 3 * HOUR)
    assert silent_sources(datetime(2027, 1, 5, 6, tzinfo=UTC), watched) == [Source.WEATHERNEXT]


def test_the_operator_is_mailed_when_a_source_falls_silent_and_when_it_is_back() -> None:
    (check,) = (check for check in CHECKS if check.key == KEY)
    assert check.told is Told.BOTH_ENDS


def test_the_console_leads_from_a_silent_source_to_the_last_run_of_each(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    keep(SITE, ensemble_run(TOMORROW - 3 * DAY))
    monkeypatch.setattr(timezone, "now", lambda: AFTER_THE_LAST_LOOK)
    console, _ = verified_admin()

    checks = {c.key: c for c in console.get("/admin/").context["health_summary"].checks}
    page, anchor = checks[KEY].action_url.split("#")

    assert (checks[KEY].count, checks[KEY].category) == (1, "action")
    assert f'id="{anchor}"' in console.get(page).content.decode()


def test_backfilled_archive_row_inside_last_14_never_shrinks_habit_or_silence_sample() -> None:
    # 14 normal cloud arrivals at +4 h plus 1 backfilled paid-archive row with delay >= 2 days
    # inside the last 14 starts must still yield count=14 and second-latest=+4 h (threshold +5 h).
    normal = timedelta(hours=4)
    for back in range(1, 16):
        delay = timedelta(days=3) if back == 2 else normal
        _keep_at_delay(cloud_run(TOMORROW - back * DAY), delay)

    habit = habits_by_cycle([Source.CLOUD_LAYERS])[(Source.CLOUD_LAYERS, 12)]
    assert (habit.count, habit.earliest, habit.second_latest) == (14, normal, normal)

    target = cloud_run(TOMORROW)
    threshold = target.starts_at + normal + HOUR
    assert KEY not in delivery_health(threshold - timedelta(seconds=1)).alarms
    assert delivery_health(threshold).alarms[KEY] == 1


def test_legacy_empty_detail_silence_fault_reconciles_without_false_recovery() -> None:
    # Finding 4: an open pre-WX4 HealthFault with empty detail must be adopted by the first
    # source-specific state without emitting a false recovery or duplicate beginning notice.
    t0 = datetime.combine(TOMORROW - DAY, time(5, 40), UTC)
    for back in range(1, 15):
        _keep_at_delay(ensemble_run(TOMORROW - back * DAY), timedelta(hours=7))
    legacy = HealthFault.objects.create(
        key=KEY,
        region=None,
        detail="",
        began_at=t0 - HOUR,
        began_notice=42,
        told_at=t0 - HOUR,
    )

    dispatched(t0)
    window = Window(t0, DISPATCH_LAG)
    seen = observation(delivery_health(t0, window=window), window)
    assert record(seen, t0) == []
    legacy.refresh_from_db()
    assert (legacy.detail, legacy.ended_at) == ("ensemble", None)

    # Arrival of the run now emits the single genuine recovery notice.
    _keep_at_delay(ensemble_run(TOMORROW), timedelta(hours=12))
    t1 = t0 + 15 * MINUTE
    dispatched(t1)
    window1 = Window(t1, DISPATCH_LAG)
    notices = record(observation(delivery_health(t1, window=window1), window1), t1)
    assert [(n.ended, n.faults) for n in notices] == [(True, {KEY: 0})]
    acknowledge(notices[0].number, t1, ended=True)

    # A legacy empty-detail fault whose source already recovered before upgrade emits its real end.
    legacy2 = HealthFault.objects.create(
        key=KEY,
        region=None,
        detail="",
        began_at=t0 - HOUR,
        began_notice=99,
        told_at=t0 - HOUR,
    )
    t2 = t1 + 15 * MINUTE
    dispatched(t2)
    window2 = Window(t2, DISPATCH_LAG)
    recovered = record(observation(delivery_health(t2, window=window2), window2), t2)
    assert [(n.ended, n.faults) for n in recovered] == [(True, {KEY: 0})]
    legacy2.refresh_from_db()
    assert legacy2.ended_at == t2


def test_weathernext_06z_raises_and_resolves_silence() -> None:
    # Finding 5: WeatherNext 06 UTC stores only TOMORROW (FOR_TODAY), yet must raise silence when
    # missing past its learnt +5 h (+1 h = +6 h) habit and clear an open silence alarm on arrival.
    for back in range(1, 15):
        run_06 = later_runs(TOMORROW - back * DAY)[1]
        pub = run_06.starts_at + timedelta(hours=5)
        CentreRun.objects.create(
            source=Source.WEATHERNEXT,
            starts_at=run_06.starts_at,
            day=run_06.day - DAY,
            part=0,
            road="google",
            gap="",
            published_at=pub,
            first_seen_at=pub + MINUTE,
            read_at=pub + 2 * MINUTE,
            layout={"points": [[SITE.latitude, SITE.longitude]]},
            sha256="0" * 64,
            content=b"x",
        )
    _keep_at_delay(weathernext_runs(TOMORROW)[0], timedelta(hours=6, minutes=40))
    _keep_at_delay(bid_run(TOMORROW), timedelta(hours=6, minutes=40))

    target_06 = later_runs(TOMORROW)[1]
    assert KEY not in delivery_health(target_06.starts_at + timedelta(hours=5, minutes=59)).alarms
    assert delivery_health(target_06.starts_at + timedelta(hours=7)).alarms[KEY] == 1

    # Arrival of 06 UTC clears both its own silence and an open silence from a missed 00 UTC run.
    CentreRun.objects.filter(starts_at=bid_run(TOMORROW).starts_at).delete()
    assert delivery_health(target_06.starts_at + timedelta(hours=7)).alarms[KEY] == 1
    pub_late = target_06.starts_at + timedelta(hours=7, minutes=5)
    CentreRun.objects.create(
        source=Source.WEATHERNEXT,
        starts_at=target_06.starts_at,
        day=target_06.day - DAY,
        part=0,
        road="google",
        gap="",
        published_at=pub_late,
        first_seen_at=pub_late + MINUTE,
        read_at=pub_late + 2 * MINUTE,
        layout={"points": [[SITE.latitude, SITE.longitude]]},
        sha256="0" * 64,
        content=b"x",
    )
    assert KEY not in delivery_health(target_06.starts_at + timedelta(hours=7, minutes=10)).alarms


def _keep_hosted_state(run: Run, delay: timedelta) -> CentreRunState:
    seen = run.starts_at + delay
    return CentreRunState.objects.create(
        source=run.source,
        starts_at=run.starts_at,
        first_seen_at=seen,
        held_at=seen + MINUTE,
    )


def _keep_hosted_row(run: Run, available_at: datetime) -> HostedRun:
    model = HOSTED_MODELS[run.source]
    zeros = [0.0] * 72
    full_mask = "f" * 18
    hosted = HostedRun.objects.create(
        latitude=coordinate_decimal(SITE.latitude),
        longitude=coordinate_decimal(SITE.longitude),
        mode=Mode.PAID.value,
        model=model.value,
        kind="single_run",
        first_hour=run.starts_at,
        hour_count=72,
        version=1,
        cell_latitude=SITE.latitude,
        cell_longitude=SITE.longitude,
        elevation_m=SITE.altitude_m,
        run_time=run.starts_at,
        ghi=zeros,
        dni=zeros,
        dhi=zeros,
        temperature_2m=zeros,
        wind_speed_10m=zeros,
        request={},
        fetched_at=available_at,
        sha256="0" * 64,
    )
    HostedRunEvidence.objects.create(
        run=hosted,
        contract_version=CONTRACT_VERSION,
        contract_sha256=contract_sha256(Mode.PAID, model, "single_run"),
        contract={},
        domain_evidence={},
        provenance_sha256="0" * 64,
        received_at=available_at,
        ghi_mask=full_mask,
        dni_mask=full_mask,
        dhi_mask=full_mask,
        temperature_2m_mask=full_mask,
        wind_speed_10m_mask=full_mask,
    )
    HostedRunAvailability.objects.create(run=hosted, available_at=available_at)
    record_hosted_arrival(model, run.starts_at, available_at)
    return hosted


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("source", "missing_days"),
    [
        (Source.ICON, 1),
        (Source.ICON, 3),
        (Source.IFS, 1),
        (Source.IFS, 3),
        (Source.AIFS, 1),
        (Source.AIFS, 3),
        (Source.GFS, 1),
        (Source.GFS, 3),
    ],
)
def test_icon_and_hosted_sources_alarm_once_when_absent_and_clear_on_arrival(
    source: Source, missing_days: int
) -> None:
    def _evening_or_icon(day: date) -> Run:
        return {
            Source.ICON: icon_run(day),
            Source.IFS: ifs_runs(day)[0],
            Source.AIFS: aifs_runs(day)[0],
            Source.GFS: gfs_evening_run(day),
        }[source]

    delay = timedelta(hours=5)
    for back in range(missing_days, missing_days + 14):
        run = _evening_or_icon(TOMORROW - back * DAY)
        if source == Source.ICON:
            _keep_at_delay(run, delay)
        else:
            _keep_hosted_state(run, delay)
            if source in (Source.IFS, Source.AIFS):
                run_00 = (ifs_runs if source == Source.IFS else aifs_runs)(TOMORROW - back * DAY)[1]
                _keep_hosted_state(run_00, delay)

    check_at = datetime.combine(TOMORROW - DAY, time(5, 40), UTC)
    report = delivery_health(check_at)
    assert report.alarms[KEY] == 1
    dispatched(check_at)
    window = Window(check_at, DISPATCH_LAG)
    seen = observation(delivery_health(check_at, window=window), window)
    assert {s for s in seen.states if s.key == KEY} == {State(KEY, detail=source.name.lower())}

    target = _evening_or_icon(TOMORROW)
    if source == Source.ICON:
        _keep_at_delay(target, timedelta(hours=5, minutes=45))
    else:
        _keep_hosted_row(target, check_at + 5 * MINUTE)
    assert KEY not in delivery_health(check_at + 10 * MINUTE).alarms


def test_only_native_icon_starts_monitoring_and_teaches_the_arrival_time() -> None:
    previous = icon_run(TOMORROW - DAY)
    _keep_hosted_state(previous, timedelta(hours=3, minutes=15))
    onset = icon_run(TOMORROW).starts_at + 5 * HOUR
    assert silent_sources(AFTER_THE_LAST_LOOK) == []
    native = _keep_at_delay(previous, 4 * HOUR)
    (state,) = watched_source_states(onset - MINUTE, (Source.ICON,))
    assert state.last_arrived_at == native.published_at
    assert not state.silent
    assert silent_sources(onset) == [Source.ICON]


def test_gfs_silence_keeps_an_older_arrival_under_retry_in_the_sample() -> None:
    target = gfs_evening_run(TOMORROW)
    onset = target.starts_at + timedelta(hours=6, minutes=30)
    _keep_hosted_state(gfs_evening_run(TOMORROW - DAY), timedelta(hours=6, minutes=30))
    assert silent_sources(onset + HOUR - MINUTE) == []
    assert silent_sources(onset + HOUR) == [Source.GFS]

    older = gfs_evening_run(TOMORROW - 2 * DAY)
    _keep_hosted_state(older, timedelta(hours=5, minutes=30))
    assert claim_try(older, older.starts_at + 6 * HOUR) is not None
    assert claim_try(target, onset - MINUTE) is not None
    assert silent_sources(onset - MINUTE) == []
    assert claim_try(target, onset) is not None
    assert silent_sources(onset) == [Source.GFS]
    assert delivery_health(onset).silent_weather_sources == (Source.GFS,)
    (state,) = watched_source_states(onset, (Source.GFS,))
    assert state.silent


def test_hosted_00_utc_missing_past_pre_bid_deadline_alarms_independently_and_clears() -> None:
    for factory in (ifs_runs, aifs_runs):
        _keep_hosted_state(factory(TOMORROW)[0], 6 * HOUR)
        _keep_hosted_state(factory(TOMORROW - DAY)[1], timedelta(hours=8, minutes=25))

    pre_bid = datetime.combine(TOMORROW - DAY, time(9, 10), UTC)
    assert KEY not in delivery_health(pre_bid - MINUTE).alarms
    dispatched(pre_bid)
    window = Window(pre_bid, DISPATCH_LAG)
    report = delivery_health(pre_bid, window=window)
    assert report.alarms[KEY] == 2
    assert report.silent_weather_sources == (Source.IFS, Source.AIFS)

    # The watchdog must describe the report even if IFS arrives before it records the faults.
    _keep_hosted_state(ifs_runs(TOMORROW)[1], timedelta(hours=9, minutes=15))
    seen = observation(report, window)
    assert {s for s in seen.states if s.key == KEY} == {
        State(KEY, detail="ifs"),
        State(KEY, detail="aifs"),
    }
    assert delivery_health(pre_bid + 6 * MINUTE).silent_weather_sources == (Source.AIFS,)
    _keep_hosted_state(aifs_runs(TOMORROW)[1], timedelta(hours=9, minutes=20))
    assert KEY not in delivery_health(pre_bid + 11 * MINUTE).alarms


@pytest.mark.django_db(transaction=True)
def test_unusable_and_partial_hosted_runs_never_clear_silence_until_complete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 7: a stored_unusable row (all temperatures missing) or partial daylight response
    never closes CentreRunState or clears silence; only a complete one does."""
    from collections.abc import Callable
    from typing import Any

    import httpx

    from pyracast.hosted_weather.models import WeatherService
    from pyracast.hosted_weather.plan import HistoryItem
    from pyracast.method_forecasts import fetching
    from pyracast.openmeteo.access import Access
    from pyracast.openmeteo.fetch import fetch_from_files, weather_parameters
    from pyracast.openmeteo.series import HourWindow, Point
    from tests.support.morning import weather as morning_weather

    report_limit = _statement_timeout()

    WeatherService.objects.filter(mode__in=("paid", "store", "dwd")).update(in_use=False)
    delay = timedelta(hours=5)
    for back in range(1, 15):
        _keep_hosted_state(ifs_runs(TOMORROW - back * DAY)[0], delay)
        _keep_hosted_state(ifs_runs(TOMORROW - back * DAY)[1], timedelta(hours=7))
    check_at = datetime.combine(TOMORROW - DAY, time(5, 40), UTC)
    assert delivery_health(check_at).alarms[KEY] == 1

    target = ifs_runs(TOMORROW)[0]
    model = HOSTED_MODELS[Source.IFS]
    window = HourWindow(target.starts_at, target.starts_at + 3 * DAY)
    item = HistoryItem(model, "single_run", target.starts_at, window)

    def _deliver_payload(
        point: Point, at: datetime, mutate: Callable[[dict[str, Any]], None] | None = None
    ) -> None:
        _, params = weather_parameters(model, point, window, run=target.starts_at, suffix="")
        req = httpx.Request(
            "GET", "https://previous-runs-api.open-meteo.com/v1/forecast", params=params
        )
        payload: dict[str, Any] = morning_weather(req).json()
        if mutate is not None:
            mutate(payload)
        access = Access(key="", production=True)
        monkeypatch.setattr(
            fetching,
            "fetch_run",
            lambda road_access, *_a, before_send=None, **_k: fetch_from_files(
                lambda *_b: payload,
                road_access,
                model,
                point,
                target.starts_at,
                window,
                now=lambda: at,
                before_send=before_send,
            ),
        )
        fetches = fetching.Fetches(
            access=access,
            point=point,
            zone="Europe/Istanbul",
            slot=check_at,
            check_at=at,
            next_at=None,
            elapsed=lambda: 0.0,
            lease_deadline=lambda: at + timedelta(minutes=5),
            clock=lambda: at,
            wait=lambda _s: None,
            read_store=lambda *_a: {},
        )
        obs = fetches._purchase(item, (TOMORROW - DAY, TOMORROW), join=False)
        assert obs is not None
        assert obs.requested is True

    # 1. stored_unusable (all temperatures missing): silence stays open.
    def _drop_temps(payload: dict[str, Any]) -> None:
        payload["hourly"]["temperature_2m"] = [None] * len(payload["hourly"]["temperature_2m"])

    _deliver_payload(Point(SITE.latitude, SITE.longitude), check_at + MINUTE, _drop_temps)
    assert delivery_health(check_at + 2 * MINUTE).alarms[KEY] == 1

    # 2. Partial daylight response (missing midday hour): silence stays open.
    def _drop_midday(payload: dict[str, Any]) -> None:
        payload["hourly"]["shortwave_radiation"][16] = None

    _deliver_payload(Point(38.0, 34.0), check_at + 2 * MINUTE, _drop_midday)
    assert delivery_health(check_at + 3 * MINUTE).alarms[KEY] == 1

    # 3. Complete eligible response: closes CentreRunState and clears silence immediately.
    _deliver_payload(Point(37.0, 33.0), check_at + 3 * MINUTE)
    assert _statement_timeout() == report_limit
    assert KEY not in delivery_health(check_at + 4 * MINUTE).alarms


@pytest.mark.django_db(transaction=True)
def test_complete_hosted_icon_arrival_clears_icon_silence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 8: complete hosted ICON_GLOBAL arrival clears ICON silence when DWD missed."""
    from typing import Any

    import httpx

    from pyracast.hosted_weather.models import WeatherService
    from pyracast.hosted_weather.plan import HistoryItem
    from pyracast.method_forecasts import fetching
    from pyracast.openmeteo.access import Access
    from pyracast.openmeteo.fetch import fetch_from_files, weather_parameters
    from pyracast.openmeteo.series import HourWindow, Model, Point
    from tests.support.morning import weather as morning_weather

    WeatherService.objects.filter(mode__in=("paid", "store", "dwd")).update(in_use=False)
    _keep_at_delay(icon_run(TOMORROW - DAY), timedelta(hours=4))
    check_at = datetime.combine(TOMORROW - DAY, time(5, 40), UTC)
    assert delivery_health(check_at).alarms[KEY] == 1

    target = icon_run(TOMORROW)
    point = Point(SITE.latitude, SITE.longitude)
    window = HourWindow(target.starts_at, target.starts_at + 3 * DAY)
    item = HistoryItem(Model.ICON_GLOBAL, "single_run", target.starts_at, window)
    _, params = weather_parameters(
        Model.ICON_GLOBAL, point, window, run=target.starts_at, suffix=""
    )
    req = httpx.Request(
        "GET", "https://previous-runs-api.open-meteo.com/v1/forecast", params=params
    )
    payload: dict[str, Any] = morning_weather(req).json()
    access = Access(key="", production=True)
    at = check_at + MINUTE
    monkeypatch.setattr(
        fetching,
        "fetch_run",
        lambda road_access, *_a, before_send=None, **_k: fetch_from_files(
            lambda *_b: payload,
            road_access,
            Model.ICON_GLOBAL,
            point,
            target.starts_at,
            window,
            now=lambda: at,
            before_send=before_send,
        ),
    )
    fetches = fetching.Fetches(
        access=access,
        point=point,
        zone="Europe/Istanbul",
        slot=check_at,
        check_at=at,
        next_at=None,
        elapsed=lambda: 0.0,
        lease_deadline=lambda: at + timedelta(minutes=5),
        clock=lambda: at,
        wait=lambda _s: None,
        read_store=lambda *_a: {},
    )
    fetches._purchase(item, (TOMORROW - DAY, TOMORROW), join=False)
    assert KEY not in delivery_health(check_at + 2 * MINUTE).alarms
    assert claim_try(target, check_at + 3 * MINUTE) is not None
    assert KEY not in delivery_health(check_at + 3 * MINUTE).alarms
