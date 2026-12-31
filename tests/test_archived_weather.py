"""How far the past days are that WeatherNext's archived runs change."""

from datetime import date, timedelta
from runpy import run_path

import pytest
from django.conf import LazySettings
from django.core.exceptions import ImproperlyConfigured

from pyracast.forecast_method.contract import Site
from pyracast.method_forecasts.archived_weather import PastDays, archived_past_days
from pyracast.plants.models import PlantMethodFacts
from pyracast.plants.present_version import PRESENT_VERSION
from pyracast.weather_centres.runs import weathernext_runs
from tests.support.centre_weather import stored_run
from tests.support.retrospective import (
    NOW,
    held_inputs,
    held_issue,
    past_day_unit,
    retrospective_plant,
)

pytestmark = pytest.mark.django_db

LAST = date(2026, 8, 28)
STEP = timedelta(days=1)
HOUR = timedelta(hours=1)


def _estimate(
    facts: PlantMethodFacts,
    day: date,
    *sources: str,
    pins: bool = True,
    version: str = PRESENT_VERSION,
) -> int:
    recorded = {"centre_runs": {"target": {name: {"id": 1} for name in sources}}} if pins else {}
    inputs = held_inputs() | recorded
    return held_issue(facts, day=day, inputs=inputs, version=version).pk


def test_each_past_day_is_renewed_waiting_or_failed(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _, plant, facts = retrospective_plant(monkeypatch)
    _estimate(facts, LAST, "ensemble", "weathernext")
    waiting, failed = (_estimate(facts, LAST - n * STEP, "ensemble") for n in (1, 2))
    # The live runs' first day, a plant without recorded runs and another version do not count.
    _estimate(facts, LAST + STEP, "ensemble")
    _estimate(facts, LAST - 3 * STEP, pins=False)
    _estimate(facts, LAST - 4 * STEP, "ensemble", version="open-blend-v6")
    assert archived_past_days() is None
    settings.PYRACAST_WEATHERNEXT_PAST = "read"
    assert archived_past_days() == PastDays(renewed=1, waiting=2, failed=0)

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
    assert archived_past_days() == PastDays(renewed=1, waiting=2, failed=0)
    run = stored_run(Site(39, 35, 0), weathernext_runs(LAST)[0], 0.5)
    run.read_at = NOW + HOUR
    run.save()
    refused(waiting, "method_error", 0)
    refused(waiting, "superseded_inputs", 2)
    assert archived_past_days() == PastDays(renewed=1, waiting=1, failed=1)


def test_an_unknown_value_of_the_switch_stops_the_start(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYRACAST_WEATHERNEXT_PAST", "yes")
    with pytest.raises(ImproperlyConfigured, match="PYRACAST_WEATHERNEXT_PAST"):
        run_path("src/pyracast/settings.py")
