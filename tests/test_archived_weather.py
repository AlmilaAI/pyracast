"""How far the past days are that WeatherNext's archive renews for the market's closing."""

from datetime import date, timedelta
from runpy import run_path

import pytest
from django.conf import LazySettings
from django.core.exceptions import ImproperlyConfigured

from pyracast.forecast_method.contract import Site
from pyracast.method_forecasts.archived_weather import PastDays, archived_past_days
from pyracast.plants.models import MethodIssueOrigin, PlantMethodFacts
from pyracast.plants.present_version import PRESENT_VERSION
from pyracast.regions.models import Region
from pyracast.weather_centres.runs import bid_run, weathernext_runs
from tests.support.centre_weather import stored_run
from tests.support.retrospective import (
    NOW,
    SLOT,
    held_inputs,
    held_issue,
    past_day_unit,
    retrospective_plant,
)

pytestmark = pytest.mark.django_db

LAST = date(2026, 11, 20)
STEP = timedelta(days=1)
HOUR = timedelta(hours=1)


def _estimate(
    facts: PlantMethodFacts, day: date, *, closing: bool = False, version: str = PRESENT_VERSION
) -> int:
    inputs = held_inputs() | ({"weather_until": "2026-11-19T09:30:00+00:00"} if closing else {})
    return held_issue(facts, day=day, inputs=inputs, version=version).pk


def test_each_past_day_is_renewed_waiting_or_failed(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _, plant, facts = retrospective_plant(monkeypatch)
    _estimate(facts, LAST, closing=True)
    waiting, failed = (_estimate(facts, LAST - n * STEP) for n in (1, 200))
    # A day that shows its live forecast and another version's estimate do not wait.
    _estimate(facts, LAST - 3 * STEP)
    held_issue(facts, day=LAST - 3 * STEP, slot=SLOT + HOUR, origin=MethodIssueOrigin.LIVE)
    _estimate(facts, LAST - 4 * STEP, version="open-blend-v6")
    settings.PYRACAST_WEATHERNEXT_PAST = "read"
    assert archived_past_days(NOW) is None
    settings.PYRACAST_WEATHERNEXT_PAST = "all"
    assert archived_past_days(NOW) == PastDays(renewed=1, waiting=2, failed=0)

    def refused(issue: int, reason: str, hours: int) -> None:
        past_day_unit(
            plant,
            facts,
            day=LAST,
            status="done",
            outcome="not_computed",
            reason=reason,
            finished_at=NOW + hours * HOUR,
            replaces_issue_id=issue,
            replacement_key=f"{issue:064x}",
        )

    refused(failed, "method_error", 2)
    # A live run of the morning opens nothing.
    for run, hours in ((weathernext_runs(LAST)[0], 0), (bid_run(LAST), 1)):
        assert archived_past_days(NOW) == PastDays(renewed=1, waiting=2, failed=0)
        row = stored_run(Site(39, 35, 0), run, 0.5)
        row.read_at = NOW + hours * HOUR
        row.save()
    refused(waiting, "method_error", 0)
    refused(waiting, "superseded_inputs", 2)
    assert archived_past_days(NOW) == PastDays(renewed=1, waiting=1, failed=1)

    Region.objects.filter(pk=plant.region_id).update(deleted_at=NOW)
    assert archived_past_days(NOW) == PastDays(renewed=0, waiting=0, failed=0)


def test_an_unknown_value_of_the_switch_stops_the_start(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYRACAST_WEATHERNEXT_PAST", "yes")
    with pytest.raises(ImproperlyConfigured, match="PYRACAST_WEATHERNEXT_PAST"):
        run_path("src/pyracast/settings.py")
