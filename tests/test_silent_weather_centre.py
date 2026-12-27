"""A source that the forecast can do without falls silent in no figure, so it alarms."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest
from django.db.models import F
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
TOMORROW = date(2026, 12, 25)
BEFORE_THE_LAST_LOOK = datetime(2026, 12, 24, 5, 49, tzinfo=UTC)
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


@pytest.mark.parametrize("source", sources_of(PRESENT_VERSION))
def test_every_source_of_the_version_rings_after_three_days_without_a_run(source: Source) -> None:
    others = set(sources_of(PRESENT_VERSION)) - {source}
    keep(SITE, *(_run(other, TOMORROW) for other in others))
    keep(SITE, _run(source, TOMORROW - 4 * DAY), _run(source, TOMORROW - 3 * DAY))

    assert KEY not in delivery_health(BEFORE_THE_LAST_LOOK).alarms
    assert delivery_health(AFTER_THE_LAST_LOOK).alarms[KEY] == 1

    keep(SITE, _run(source, TOMORROW - 2 * DAY))
    assert KEY not in delivery_health(AFTER_THE_LAST_LOOK).alarms


def test_only_a_kept_run_ends_the_silence() -> None:
    keep(SITE, evening_run(TOMORROW - 5 * DAY), ensemble_run(TOMORROW - 5 * DAY))
    _gap(morning_run(TOMORROW))
    assert delivery_health(AFTER_THE_LAST_LOOK).alarms[KEY] == 2

    keep(SITE, evening_run(TOMORROW))
    assert delivery_health(AFTER_THE_LAST_LOOK).alarms[KEY] == 1


def test_runs_that_come_after_the_last_look_do_not_end_the_silence() -> None:
    keep(SITE, *(ensemble_run(TOMORROW - back * DAY) for back in range(5)))
    late = CentreRun.objects.filter(day__gt=TOMORROW - 3 * DAY)
    late.update(published_at=F("read_at") + DAY)

    assert delivery_health(AFTER_THE_LAST_LOOK).alarms[KEY] == 1


def test_the_run_before_the_bid_ends_no_silence_and_is_no_late_run_of_the_morning() -> None:
    keep(SITE, *(weathernext_runs(TOMORROW - back * DAY)[0] for back in range(4, 6)))
    before = {state.source: state for state in source_states()}

    keep(SITE, *(bid_run(TOMORROW - back * DAY) for back in range(6)))

    assert delivery_health(AFTER_THE_LAST_LOOK).alarms[KEY] == 1
    assert {state.source: state for state in source_states()} == before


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
