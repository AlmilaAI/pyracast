"""A morning on which version 7 failed, and its day once it is over, by the real versions."""

from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, time
from typing import Any

import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.db.models import QuerySet
from django.utils import timezone

from pyracast.method_forecasts import calculation
from pyracast.method_forecasts.models import RetrospectiveRequest
from pyracast.method_forecasts.other_versions import other_version_days
from pyracast.method_forecasts.retrospective import read_selection, start_retrospective
from pyracast.notifications.models import NotificationDelivery
from pyracast.orchestration.kinds import RETROSPECTIVE_UNIT
from pyracast.orchestration.reconcile import reconcile
from pyracast.plants.models import RESERVE_FOR, MethodIssue, Plant
from pyracast.plants.present_version import PRESENT_VERSION
from pyracast.shared_correction.centre_version import CENTRE_VERSIONS, OPEN_BLEND_V6
from pyracast.weather_centres.runs import cloud_run, ensemble_run, evening_run
from tests.support.centre_weather import keep
from tests.support.clouded_morning import SITE, clouded_plant
from tests.support.morning_history import AFTER, REFERENCE, TODAY, TOMORROW, run_morning_schedule
from tests.support.past_days import sent_mail
from tests.support.weather_loads import weather_feed

pytestmark = pytest.mark.django_db(transaction=True)

SHORT_RECORD, LONG_RECORD = 30, 181


@pytest.fixture
def reserve_morning(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> Callable[[int], Plant]:
    """The morning on which the present version failed; its day is over by now."""

    def morning(record_days: int) -> Plant:
        _, plant = clouded_plant(monkeypatch, settings, record_days)
        keep(SITE, *(run(TOMORROW) for run in (ensemble_run, evening_run, cloud_run)))
        present = CENTRE_VERSIONS[PRESENT_VERSION]
        damaged = tuple(replace(fit, net_sha256="0" * 64) for fit in present.fits)
        with monkeypatch.context() as failing:
            failing.setattr(
                calculation,
                "CENTRE_VERSIONS",
                {**CENTRE_VERSIONS, PRESENT_VERSION: replace(present, fits=damaged)},
            )
            run_morning_schedule(plant, failing)
        now = datetime.combine(AFTER, time(8), REFERENCE.tzinfo)
        monkeypatch.setattr(timezone, "now", lambda: now)
        # Yesterday's morning, which this plant did not have yet, holds today.
        MethodIssue.objects.filter(target_date=TODAY).delete()
        weather_feed(plant, entry_complete_at=REFERENCE, recent_entry_complete_at=REFERENCE)
        reserve = MethodIssue.objects.get(target_date=TOMORROW)
        assert (reserve.version, reserve.status) == (OPEN_BLEND_V6, "issued")
        assert reserve.diagnostics[RESERVE_FOR] == PRESENT_VERSION
        assert other_version_days([plant.pk]) == {plant.pk: frozenset()}
        return Plant.objects.select_related("region", "current_configuration").get(pk=plant.pk)

    return morning


def _pressed(plant: Plant) -> tuple[str, str]:
    now = timezone.now()
    selection = read_selection(plant, now)
    assert selection is not None
    assert selection.period is not None
    request = start_retrospective(
        User.objects.get(is_superuser=True),
        plant.region_id,
        TOMORROW,
        TOMORROW,
        selection.period.times,
        expected_facts=selection.facts.pk,
        expected_capacity=selection.capacity.pk,
        now=now,
    )
    unit = request.units.get()
    RETROSPECTIVE_UNIT.deliver(unit.pk)
    unit.refresh_from_db()
    return unit.outcome, unit.reason


def test_the_day_of_a_failed_morning_keeps_the_forecast_that_stood_in(
    reserve_morning: Callable[[int], Plant],
) -> None:
    plant = reserve_morning(SHORT_RECORD)
    reserve = MethodIssue.objects.get(target_date=TOMORROW)
    after = MethodIssue.objects.get(target_date=AFTER)
    sent_mail(plant.region, reserve.issued_at, TODAY, tomorrow=reserve)
    sent_mail(plant.region, reserve.issued_at, TOMORROW, today=reserve, tomorrow=after)
    tables: tuple[QuerySet[Any], ...] = (
        MethodIssue.objects.all(),
        NotificationDelivery.objects.all(),
    )
    before = [list(rows.order_by("pk").values()) for rows in tables]

    reconcile(timezone.now())
    assert not RetrospectiveRequest.objects.exists()
    selection = read_selection(plant, timezone.now())
    assert selection is not None
    assert selection.period is None
    assert [list(rows.order_by("pk").values()) for rows in tables] == before


def test_a_day_of_a_long_record_without_a_forecast_is_calculated_by_the_present_version(
    reserve_morning: Callable[[int], Plant],
) -> None:
    plant = reserve_morning(LONG_RECORD)
    MethodIssue.objects.filter(target_date=TOMORROW).delete()
    assert _pressed(plant) == ("computed", "")
    row = MethodIssue.objects.get(target_date=TOMORROW)
    assert (row.version, row.origin, row.status) == (PRESENT_VERSION, "retrospective", "issued")
    assert row.inputs["calculation"]["corrected"]
    assert RESERVE_FOR not in row.diagnostics
