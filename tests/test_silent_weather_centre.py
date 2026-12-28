"""A watched weather source alarms past its learnt arrival habit or a decision deadline, once per
source, and clears with the arrival itself."""

from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from time import monotonic

import pytest
from django.utils import timezone

from pyracast.method_forecasts.centre_weather import sources_of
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
from pyracast.weather_centres.models import CentreRun
from pyracast.weather_centres.reads import (
    habits_by_cycle,
    newest_arrived_runs,
    silent_condition,
    source_states,
)
from pyracast.weather_centres.runs import (
    Run,
    Source,
    bid_run,
    cloud_run,
    ensemble_run,
    evening_run,
    later_runs,
    morning_run,
    weathernext_runs,
)
from tests.support.api import verified_admin
from tests.support.centre_weather import keep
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


def test_late_arrival_and_pre_bid_arrival_end_silence_without_affecting_morning_table() -> None:
    for back in range(1, 15):
        _keep_at_delay(weathernext_runs(TOMORROW - back * DAY)[0], timedelta(hours=7))
    _keep_at_delay(bid_run(TOMORROW - DAY), timedelta(hours=7))
    _keep_at_delay(weathernext_runs(TOMORROW)[1], timedelta(hours=7))
    before = {state.source: state for state in source_states()}

    # At 03:00 UTC (18Z + 9h), WeatherNext 18Z is past its +8h threshold.
    late_check = datetime(2026, 12, 24, 3, 0, tzinfo=UTC)
    assert delivery_health(late_check).alarms[KEY] == 1

    # A late 18Z arrival (after last_look) ends the alarm immediately.
    _keep_at_delay(weathernext_runs(TOMORROW)[0], timedelta(hours=12, minutes=10))
    assert KEY not in delivery_health(datetime(2026, 12, 24, 6, 15, tzinfo=UTC)).alarms

    # If the next 18Z is lost but the newer 00Z pre-bid run arrives, silence ends with the arrival,
    # while Console Settings' morning-run stats stay untouched by pre-bid runs.
    CentreRun.objects.filter(starts_at=weathernext_runs(TOMORROW)[0].starts_at).delete()
    assert delivery_health(late_check).alarms[KEY] == 1
    _keep_at_delay(bid_run(TOMORROW), timedelta(hours=7))
    assert KEY not in delivery_health(datetime(2026, 12, 24, 7, 10, tzinfo=UTC)).alarms
    assert {state.source: state for state in source_states()} == before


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

    started = monotonic()
    report = delivery_health(AFTER_THE_LAST_LOOK)
    elapsed_ms = (monotonic() - started) * 1000
    assert report.alarms[KEY] == 4
    assert elapsed_ms < 1000.0


def test_a_source_without_any_run_and_one_the_version_does_not_read_ring_nothing() -> None:
    _gap(weathernext_runs(TOMORROW - 9 * DAY)[0])
    unread = (set(Source) - set(sources_of(PRESENT_VERSION))).pop()
    keep(SITE, replace(cloud_run(TOMORROW - 9 * DAY), source=unread))

    assert KEY not in delivery_health(AFTER_THE_LAST_LOOK).alarms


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
