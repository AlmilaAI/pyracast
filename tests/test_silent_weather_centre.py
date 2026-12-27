"""A watched weather source alarms past its learnt arrival habit or a decision deadline, once per
source, and clears with the arrival itself."""

from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta

import pytest
from django.utils import timezone

from pyracast.method_forecasts.centre_weather import sources_of
from pyracast.orchestration.delivery_health import CHECKS, Told, delivery_health
from pyracast.plants.present_version import PRESENT_VERSION
from pyracast.weather_centres.models import CentreRun
from pyracast.weather_centres.reads import source_states
from pyracast.weather_centres.runs import (
    Run,
    Source,
    bid_run,
    cloud_run,
    ensemble_run,
    evening_run,
    morning_run,
    weathernext_runs,
)
from tests.support.api import verified_admin
from tests.support.centre_weather import keep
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

    target = _run(source, TOMORROW)
    threshold = target.starts_at + normal + HOUR

    assert KEY not in delivery_health(threshold - timedelta(seconds=1)).alarms
    assert delivery_health(threshold).alarms[KEY] == 1

    # Arrival itself clears the alarm immediately, even if it arrives late.
    _keep_at_delay(target, normal + 2 * HOUR)
    assert KEY not in delivery_health(threshold + 2 * HOUR).alarms


def test_only_a_kept_run_ends_the_silence() -> None:
    keep(SITE, evening_run(TOMORROW - 5 * DAY), ensemble_run(TOMORROW - 5 * DAY))
    _gap(morning_run(TOMORROW))
    assert delivery_health(AFTER_THE_LAST_LOOK).alarms[KEY] == 2

    keep(SITE, evening_run(TOMORROW))
    assert delivery_health(AFTER_THE_LAST_LOOK).alarms[KEY] == 1


def test_late_arrival_and_pre_bid_arrival_end_silence_without_affecting_morning_table() -> None:
    for back in range(1, 15):
        _keep_at_delay(weathernext_runs(TOMORROW - back * DAY)[0], timedelta(hours=7))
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

    morning_round = datetime.combine(TOMORROW - DAY, time(5, 40), UTC)
    assert KEY not in delivery_health(morning_round - MINUTE).alarms
    assert delivery_health(morning_round).alarms[KEY] == 1
    # Past both the 08:40 deadline and the drifted habit (+14h = 08:00 UTC): still one alarm.
    assert delivery_health(datetime.combine(TOMORROW - DAY, time(8, 30), UTC)).alarms[KEY] == 1

    # Pre-bid 00Z run missing by 12:10 Istanbul (09:10 UTC, before 12:30 offer) also warns once.
    _keep_at_delay(weathernext_runs(TOMORROW)[0], timedelta(hours=7))
    for back in range(1, 15):
        delay = timedelta(hours=10) if back in (1, 2) else timedelta(hours=7)
        _keep_at_delay(bid_run(TOMORROW - back * DAY), delay)

    bid_deadline = datetime.combine(TOMORROW - DAY, time(9, 10), UTC)
    assert KEY not in delivery_health(bid_deadline - MINUTE).alarms
    assert delivery_health(bid_deadline).alarms[KEY] == 1
    _keep_at_delay(bid_run(TOMORROW), timedelta(hours=9, minutes=20))
    assert KEY not in delivery_health(bid_deadline + 25 * MINUTE).alarms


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
