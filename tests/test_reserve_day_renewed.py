"""A morning on which version 7 failed, until its day is renewed, by the real versions."""

from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, time
from typing import Any

import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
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
        assert other_version_days([plant.pk]) == {plant.pk: {TOMORROW}}
        return plant

    return morning


def _renewed(request: RetrospectiveRequest) -> MethodIssue:
    unit = request.units.get()
    assert unit.target_date == TOMORROW
    RETROSPECTIVE_UNIT.deliver(unit.pk)
    unit.refresh_from_db()
    assert (unit.outcome, unit.reason) == ("replaced", "")
    row = MethodIssue.objects.get(target_date=TOMORROW)
    assert (row.version, row.origin, row.status) == (PRESENT_VERSION, "retrospective", "issued")
    assert row.inputs["calculation"]["corrected"]
    assert RESERVE_FOR not in row.diagnostics
    assert other_version_days([request.plant_id]) == {request.plant_id: frozenset()}
    return row


def test_the_day_of_a_failed_morning_is_put_right_alone_when_it_is_over(
    reserve_morning: Callable[[int], Plant],
) -> None:
    plant = reserve_morning(SHORT_RECORD)
    reserve = MethodIssue.objects.get(target_date=TOMORROW)
    after = MethodIssue.objects.get(target_date=AFTER)
    since = reserve.issued_at
    sent_mail(plant.region, since, TODAY, tomorrow=reserve)
    sent_mail(plant.region, since, TOMORROW, today=reserve, tomorrow=after)

    reconcile(timezone.now())

    renewed = _renewed(RetrospectiveRequest.objects.get(plant=plant, origin="automatic"))
    assert renewed.steps != reserve.steps
    mails: Any = NotificationDelivery.objects.order_by("scheduled_for").values_list(
        "status", "method_issue", "today_issue"
    )
    assert list(mails) == [("sent", None, None), ("sent", after.pk, None)]
    reconcile(timezone.now())
    assert RetrospectiveRequest.objects.count() == 1


def test_a_press_renews_a_day_of_a_long_record_by_the_present_version(
    reserve_morning: Callable[[int], Plant],
) -> None:
    plant = Plant.objects.select_related("region", "current_configuration").get(
        pk=reserve_morning(LONG_RECORD).pk
    )
    now = timezone.now()
    selection = read_selection(plant, now)
    assert selection is not None
    assert selection.period is not None
    _renewed(
        start_retrospective(
            User.objects.get(is_superuser=True),
            plant.region_id,
            TOMORROW,
            TOMORROW,
            selection.period.times,
            expected_facts=selection.facts.pk,
            expected_capacity=selection.capacity.pk,
            now=now,
        )
    )
