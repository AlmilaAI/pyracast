"""The German run from its own centre in the morning forecast."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager
from threading import Barrier
from typing import Any

import httpx
import pytest
from django.db import connections
from django.urls import reverse

from pyracast.hosted_weather.models import (
    HostedRun,
    MorningOpportunity,
    WeatherReceipt,
    WeatherUsage,
)
from pyracast.method_forecasts.morning_opportunities import deliver_morning_opportunity
from pyracast.method_forecasts.morning_schedule import schedule_morning_opportunities
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.public_store.child import NOT_READY
from pyracast.openmeteo.series import Model, Point
from pyracast.weather_centres import reads
from pyracast.weather_centres.models import CentreRun
from pyracast.weather_centres.runs import Source
from tests.support.api import verified_admin
from tests.support.morning import (
    AFTER,
    CATCH_UP,
    DAYS,
    GATE_ICON,
    HOUR,
    ICON,
    REFERENCE,
    TICK,
    TOMORROW,
    WINDOW,
    Morning,
    is_gate,
    morning_version,
    weather,
)
from tests.support.morning import morning as morning
from tests.support.refused_tables import application_role as application_role
from tests.support.refused_tables import locked, revoked
from tests.support.weather_loads import verified_absence
from tests.support.weather_roads import CENTRE, asked, centre_keeps, refused, weather_roads

pytestmark = pytest.mark.django_db(transaction=True)


def _lacks_icon(request: httpx.Request) -> httpx.Response:
    return verified_absence(request) if is_gate(request, ICON) else weather(request)


def _not_there(request: httpx.Request) -> httpx.Response:
    return httpx.Response(404) if is_gate(request, ICON) else weather(request)


def _nobody_has_icon(morning: Morning) -> None:
    morning.hold_previous()
    morning_version(morning)
    weather_roads(morning, _not_there, paid=_lacks_icon, free=_lacks_icon)


def _look(morning: Morning, *checks: Any) -> None:
    for at in checks:
        morning.cycle(at + TICK)


def _icon_runs(morning: Morning, **chosen: Any) -> list[str]:
    rows = morning.rows().filter(**chosen).order_by("target_date")
    return [row.inputs["target_runs"][ICON]["initialised_at"] for row in rows]


def _icon_roads(morning: Morning) -> list[str]:
    return [road for road, model in asked(morning) if model == ICON]


def test_run_that_is_there_in_time_serves_the_first_look(morning: Morning) -> None:
    _nobody_has_icon(morning)
    centre_keeps(GATE_ICON)

    _look(morning, REFERENCE)

    assert _icon_runs(morning) == [GATE_ICON.isoformat()] * len(DAYS)
    # The paid service is asked first; what comes after the centre is not needed.
    assert _icon_roads(morning) == ["paid"]
    run = HostedRun.objects.get(model=ICON, run_time=GATE_ICON)
    assert (run.mode, run.version, run.request["host"]) == ("paid", 1, CENTRE)
    receipt = WeatherReceipt.objects.get(service__mode="dwd")
    assert (receipt.outcome, receipt.status) == ("success", "settled")
    assert receipt.billed_weight == 0
    assert WeatherUsage.objects.get(service__mode="dwd").billed_weight == 0
    assert CENTRE not in str(list(morning.rows().values("inputs", "payloads")))


@pytest.mark.parametrize(
    ("language", "sentence"),
    [
        ("en", "The last weather came from the German weather service on"),
        ("tr", "Son hava verisi Alman Meteoroloji Servisi'nden geldi:"),
    ],
)
def test_settings_name_the_german_service_after_its_run(
    morning: Morning, language: str, sentence: str
) -> None:
    _nobody_has_icon(morning)
    _look(morning, REFERENCE)
    centre_keeps(GATE_ICON)
    _look(morning, WINDOW[-1])
    client, _ = verified_admin()

    page = client.get(reverse("admin:workspace_settings"), HTTP_ACCEPT_LANGUAGE=language)

    assert sentence in page.content.decode()


def test_run_of_the_paid_service_goes_first(morning: Morning) -> None:
    morning_version(morning)
    weather_roads(morning, refused, paid=weather, free=refused)
    centre_keeps(GATE_ICON)

    _look(morning, REFERENCE)

    assert not WeatherReceipt.objects.filter(service__mode="dwd").exists()
    assert HostedRun.objects.get(model=ICON).request["host"] != CENTRE


def test_run_that_comes_between_two_looks_serves_the_next(morning: Morning) -> None:
    _nobody_has_icon(morning)

    _look(morning, REFERENCE)
    assert not morning.rows().exists()
    # A worker that starts anew finds the run in the database.
    centre_keeps(GATE_ICON)
    _look(morning, WINDOW[-1])

    assert _icon_runs(morning) == [GATE_ICON.isoformat()] * len(DAYS)


def test_run_that_comes_after_the_last_look_serves_the_catch_up(morning: Morning) -> None:
    _nobody_has_icon(morning)
    _look(morning, *WINDOW)
    assert GATE_ICON.isoformat() not in _icon_runs(morning)

    centre_keeps(GATE_ICON)
    _look(morning, CATCH_UP[0])

    assert set(_icon_runs(morning, slot_at=CATCH_UP[0])) == {GATE_ICON.isoformat()}


def test_two_workers_keep_one_run(morning: Morning) -> None:
    _nobody_has_icon(morning)
    centre_keeps(GATE_ICON)
    schedule_morning_opportunities(REFERENCE)
    opportunity = MorningOpportunity.objects.get().pk
    both = Barrier(2)

    def deliver() -> None:
        try:
            both.wait()
            deliver_morning_opportunity(opportunity)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(2) as pool:
        for done in [pool.submit(deliver) for _ in range(2)]:
            done.result()

    assert HostedRun.objects.filter(model=ICON, run_time=GATE_ICON).count() == 1
    assert WeatherReceipt.objects.filter(service__mode="dwd").count() == 1


@pytest.mark.parametrize("trouble", ["never", "other_point", "damaged", "gap"])
def test_without_the_run_the_morning_is_as_before(morning: Morning, trouble: str) -> None:
    _nobody_has_icon(morning)
    match trouble:
        case "other_point":
            centre_keeps(GATE_ICON, Point(41, 29))
        case "damaged":
            centre_keeps(GATE_ICON, damaged=True)
        case "gap":
            CentreRun.objects.create(
                source=Source.ICON,
                starts_at=GATE_ICON,
                day=TOMORROW,
                gap="missing",
                read_at=REFERENCE,
            )

    _look(morning, *WINDOW)

    assert _icon_roads(morning)[:3] == ["paid", "store", "free"]
    assert morning.rows().filter(status="issued").count() == len(DAYS)
    assert GATE_ICON.isoformat() not in _icon_runs(morning)
    assert _icon_runs(morning, target_date=AFTER) == [(GATE_ICON - 6 * HOUR).isoformat()]


@pytest.mark.usefixtures("application_role")
@pytest.mark.parametrize("trouble", [revoked, locked])
def test_stored_runs_that_cannot_be_read_leave_the_other_roads(
    morning: Morning, trouble: Callable[[str], AbstractContextManager[None]]
) -> None:
    morning_version(morning)
    centre_keeps(GATE_ICON)
    weather_roads(morning, _not_there, paid=_lacks_icon, free=weather)

    with trouble(CentreRun._meta.db_table):
        _look(morning, REFERENCE)

    assert _icon_roads(morning) == ["paid", "store", "free"]
    assert _icon_runs(morning) == [GATE_ICON.isoformat()] * len(DAYS)


def test_only_the_german_run_of_midnight_is_asked_of_its_centre(morning: Morning) -> None:
    morning_version(morning)
    weather_roads(morning, weather, free=refused)

    _look(morning, REFERENCE)

    receipts = WeatherReceipt.objects.filter(service__mode="dwd").select_related("attempt__item")
    assert [receipt.attempt.item.model for receipt in receipts if receipt.attempt] == [ICON]


def test_run_answers_without_the_clouds_and_the_hours_of_night() -> None:
    centre_keeps(GATE_ICON)

    answer: Any = reads.icon_answer(Model.ICON_GLOBAL, Point(39, 35), GATE_ICON, 73)

    light = answer["hourly"]["shortwave_radiation"]
    assert not any("cloud" in name for name in answer["hourly"])
    assert light[0] is None
    assert light[10] is not None
    assert len(answer["hourly"]["time"]) == len(light) == 73
    with pytest.raises(OpenMeteoError, match=NOT_READY):
        reads.icon_answer(Model.GFS_GLOBAL, Point(39, 35), GATE_ICON, 73)
# Run once beside this change.
