"""Alarms for work that stops for one plant and leaves nothing behind that could fail."""

from collections.abc import Callable
from contextlib import suppress
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from typing import Any

import pytest
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.background.failures import ItemsFailedError
from pyracast.epias import TIMEZONE
from pyracast.metering.models import EpiasConnection
from pyracast.method_forecasts import stop_judgement_runtime, stop_light
from pyracast.notifications import scheduler
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.notifications.scheduler import enqueue_due
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.plants.models import (
    MeasurementBasis,
    Plant,
    PlantConfiguration,
)
from pyracast.plants.operations import revise_plant
from pyracast.plants.parameters import declared_parameters
from pyracast.regions.models import Region, RegionStatus
from tests.support.api import verified_admin
from tests.support.domain import NOW
from tests.support.immutable_rows import replace_rows
from tests.support.meter_periods import job_for, snapshot_of
from tests.support.metering import connect, connected, disconnect
from tests.support.notifications import SLOT, configured
from tests.support.provisional_measurements import hourly_readings
from tests.support.restore_hold import hold
from tests.support.stop_questions import DAY, HOUR, StandingPlant
from tests.support.trash_operations import sibling_plant

pytestmark = pytest.mark.django_db(transaction=True)

MINUTE = timedelta(minutes=1)
MONDAY, TUESDAY, WEDNESDAY = date(2026, 11, 2), date(2026, 11, 3), date(2026, 11, 4)
MAIL_ALARM = SLOT + 15 * MINUTE


def alarms(at: datetime) -> dict[str, int]:
    silent = ("regular_mail_not_planned", "full_stops_not_checked", "meter_days_missing")
    raised = delivery_health(at).alarms
    return {key: raised[key] for key in silent if key in raised}


def test_a_daily_email_that_fails_to_be_planned_raises_an_alarm_until_it_is_planned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _ = configured()

    def fail(*_args: object) -> None:
        raise RuntimeError("planning failed")

    with monkeypatch.context() as fault:
        fault.setattr(scheduler, "_create_slot", fail)
        with pytest.raises(ItemsFailedError):
            enqueue_due(SLOT)
    assert not NotificationDelivery.objects.exists()

    assert alarms(MAIL_ALARM - MINUTE) == {}
    assert alarms(MAIL_ALARM) == {"regular_mail_not_planned": 1}
    monkeypatch.setattr(timezone, "now", lambda: MAIL_ALARM)
    console, _ = verified_admin()
    listing = console.get("/admin/plants/", {"issue": "regular_mail_not_planned"})
    assert system.region.name in listing.content.decode()

    # The next day's slot is due too, and the first one still has no delivery.
    assert alarms(MAIL_ALARM + DAY) == {"regular_mail_not_planned": 1}
    enqueue_due(MAIL_ALARM)
    assert alarms(MAIL_ALARM) == {}


@pytest.mark.parametrize("case", ["switched off", "approved later", "trashed", "enabled later"])
def test_a_plant_whose_daily_email_is_not_due_raises_nothing(case: str) -> None:
    system, schedule = configured()
    later = SLOT + MINUTE
    region = Region.objects.filter(pk=system.region.pk)
    if case == "switched off":
        ReminderSchedule.objects.update(enabled=False)
    elif case == "approved later":
        region.update(approved_at=later)
    elif case == "trashed":
        region.update(deleted_at=SLOT)
    else:
        ReminderSchedule.objects.filter(pk=schedule.pk).update(effective_from=later)
    assert alarms(MAIL_ALARM) == {}


@pytest.mark.parametrize("reason", ["no_recipients", "provisional_forecast"])
def test_a_daily_email_that_was_rightly_not_sent_raises_nothing(reason: str) -> None:
    configured()
    [delivery] = enqueue_due(SLOT)
    NotificationDelivery.objects.filter(pk=delivery).update(status="skipped", last_error=reason)
    assert alarms(MAIL_ALARM) == {}


def test_a_restore_hold_raises_its_own_alarm_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    configured()
    assert alarms(MAIL_ALARM) == {"regular_mail_not_planned": 1}
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    hold()
    raised = delivery_health(MAIL_ALARM).alarms
    assert "restore_hold" in raised
    assert "regular_mail_not_planned" not in raised


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch, settings: Any) -> StandingPlant:
    built = StandingPlant(monkeypatch, settings)
    built.clock(built.at(TUESDAY, 3))
    return built


def _refused(*_args: object, **_options: object) -> None:
    raise OpenMeteoError("request_refused", retryable=False)


def _broken(*_args: object, **_options: object) -> None:
    raise RuntimeError("the judgement failed")


@pytest.mark.parametrize(
    "fault",
    [(stop_light, "fetch_light", _refused), (stop_judgement_runtime, "decide_stops", _broken)],
)
def test_days_that_no_judgement_reaches_raise_an_alarm_until_they_are_judged(
    site: StandingPlant,
    monkeypatch: pytest.MonkeyPatch,
    fault: tuple[Any, str, Callable[..., None]],
) -> None:
    def judge() -> None:
        with suppress(RuntimeError):
            site.judge()

    with monkeypatch.context() as broken:
        broken.setattr(*fault)
        for day in (MONDAY, TUESDAY, WEDNESDAY):
            site.clock(site.at(day + DAY, 3))
            site.measure(day)
            judge()
        assert alarms(site.at(WEDNESDAY + DAY, 2, 59)) == {}
        assert alarms(site.at(WEDNESDAY + DAY, 3)) == {"full_stops_not_checked": 1}
    site.judge()
    assert alarms(timezone.now()) == {}


def test_a_stop_that_the_satellites_stay_silent_about_raises_an_alarm(
    site: StandingPlant,
) -> None:
    site.sky(lambda _model, _start: None)
    site.measure(MONDAY, range(10, 13))
    site.judge()
    assert site.verdicts() == ["light_missing"]
    assert alarms(site.at(WEDNESDAY, 20)) == {}
    site.clock(site.at(WEDNESDAY + DAY, 4))
    site.judge()
    assert alarms(timezone.now()) == {"full_stops_not_checked": 1}


def test_a_plant_outside_the_satellites_area_raises_nothing(site: StandingPlant) -> None:
    site.measure(MONDAY)
    replace_rows(PlantConfiguration.objects, longitude=80)
    assert alarms(site.at(WEDNESDAY + 5 * DAY, 3)) == {}


def test_old_days_that_were_stored_just_now_raise_nothing_yet(site: StandingPlant) -> None:
    site.clock(site.at(MONDAY + 20 * DAY, 3))
    site.measure(MONDAY)
    assert site.marks()[0] == site.at(MONDAY, 0)
    assert alarms(timezone.now() + DAY) == {}
    assert alarms(timezone.now() + 2 * DAY) == {"full_stops_not_checked": 1}


def test_a_new_location_gives_the_judgement_its_time_again(site: StandingPlant) -> None:
    site.measure(MONDAY)
    site.judge()
    site.clock(site.at(MONDAY + 20 * DAY, 3))
    site.plant.refresh_from_db()
    parameters = declared_parameters(site.plant)
    assert parameters is not None
    region = site.system.region
    Region.objects.filter(pk=region.pk).update(latitude=41)
    revise_plant(
        Member(site.system.member),
        site.system.tenant.pk,
        region.pk,
        site.plant.pk,
        replace(parameters, measurement_basis=MeasurementBasis.AC_GENERATION),
    )
    assert site.marks()[0] == site.at(MONDAY, 0)
    assert alarms(timezone.now()) == {}
    assert alarms(timezone.now() + 2 * DAY) == {"full_stops_not_checked": 1}


def test_metered_days_wait_from_the_moment_they_were_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, plant, linked = connected(monkeypatch)
    day = NOW.date() - 10 * DAY
    metered(linked, day, at=NOW)
    midnight = datetime.combine(day, time.min, TIMEZONE)
    Plant.objects.filter(pk=plant.pk).update(
        stops_unjudged_since=midnight, stop_judgement_due_at=NOW
    )
    assert alarms(NOW + 2 * DAY - MINUTE) == {}
    assert alarms(NOW + 2 * DAY) == {"full_stops_not_checked": 1}


@pytest.mark.parametrize(("hours", "raised"), [(22, {"full_stops_not_checked": 1}), (23, {})])
def test_a_partial_metered_day_waits_from_its_last_change(
    monkeypatch: pytest.MonkeyPatch, hours: int, raised: dict[str, int]
) -> None:
    _, plant, linked = connected(monkeypatch)
    day = NOW.date() - 10 * DAY
    metered(linked, day, at=NOW, hours=22)
    metered(linked, day, at=NOW + DAY, hours=hours)
    Plant.objects.filter(pk=plant.pk).update(
        stops_unjudged_since=datetime.combine(day, time.min, TIMEZONE), stop_judgement_due_at=NOW
    )
    assert alarms(NOW + 2 * DAY) == raised


def metered(linked: EpiasConnection, day: date, *, at: datetime, hours: int = 24) -> None:
    configuration = linked.plant.current_configuration
    assert configuration is not None
    job = job_for(linked, configuration, "realtime_generation", day, at, status="succeeded")
    readings = hourly_readings(["1"] * hours, day)
    snapshot_of(job, day, at, complete=hours == 24, readings=readings)


def on(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime.combine(day, time(hour, minute), TIMEZONE)


def test_a_meter_that_gives_no_day_raises_an_alarm_once_three_days_are_due(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, plant, linked = connected(monkeypatch)
    connected_on = NOW.date()
    for offset in range(1, 4):
        metered(linked, connected_on + offset * DAY, at=NOW, hours=0)

    fourth = connected_on + 4 * DAY
    assert alarms(on(fourth, 8, 59)) == {}
    assert alarms(on(fourth, 9)) == {"meter_days_missing": 1}
    monkeypatch.setattr(timezone, "now", lambda: on(fourth, 9))
    console, _ = verified_admin()
    listing = console.get("/admin/plants/", {"issue": "meter_days_missing"}).content.decode()
    assert plant.name in listing
    assert "EPİAŞ has not given a day of data yet." in listing

    metered(linked, connected_on + 2 * DAY, at=NOW + HOUR)
    assert alarms(on(fourth + 2 * DAY, 8, 59)) == {}
    assert alarms(on(fourth + 2 * DAY, 9)) == {"meter_days_missing": 1}


def test_a_plant_whose_last_evening_hours_never_come_raises_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, linked = connected(monkeypatch)
    for offset in range(1, 22):
        metered(linked, NOW.date() + offset * DAY, at=NOW, hours=19)

    mornings = [on(NOW.date() + offset * DAY, 9) for offset in (4, 13, 22)]
    assert [alarms(morning) for morning in mornings] == [{}, {}, {}]
    assert alarms(mornings[-1] + 3 * DAY) == {"meter_days_missing": 1}


@pytest.mark.parametrize(("hours", "raised"), [(11, {"meter_days_missing": 1}), (12, {})])
def test_a_day_counts_as_given_from_half_of_its_hours_on(
    monkeypatch: pytest.MonkeyPatch, hours: int, raised: dict[str, int]
) -> None:
    _, _, linked = connected(monkeypatch)
    for offset in range(1, 4):
        metered(linked, NOW.date() + offset * DAY, at=NOW, hours=hours)

    assert alarms(on(NOW.date() + 4 * DAY, 9)) == raised


@pytest.mark.parametrize("case", ["disconnected", "measured elsewhere", "not producing yet"])
def test_a_plant_that_awaits_no_meter_days_raises_nothing(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    system, plant, _ = connected(monkeypatch)
    later = NOW + 10 * DAY
    configurations = PlantConfiguration.objects.filter(plant=plant)
    assert alarms(later) == {"meter_days_missing": 1}
    if case == "disconnected":
        disconnect(plant, system.admin)
    elif case == "measured elsewhere":
        replace_rows(configurations, measurement_basis=MeasurementBasis.AC_GENERATION)
    else:
        replace_rows(configurations, production_start=later.date())
    assert alarms(later) == {}


def test_a_stop_at_one_plant_reads_unlike_a_stop_at_all(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant, linked = connected(monkeypatch)
    metered(linked, NOW.date() + DAY, at=NOW)
    neighbour = connect(sibling_plant(system), system.admin)
    metered(neighbour, NOW.date() + 4 * DAY, at=NOW)
    suspended = connect(sibling_plant(system), system.admin)
    metered(suspended, NOW.date() + 4 * DAY, at=NOW)
    Region.objects.filter(plant=suspended.plant).update(status=RegionStatus.SUSPENDED)
    console, _ = verified_admin()

    def reasons(at: datetime) -> dict[int, tuple[str, ...]]:
        monkeypatch.setattr(timezone, "now", lambda: at)
        page = console.get("/admin/plants/", {"issue": "meter_days_missing"})
        plants = page.context["plants"]
        assert all(row.review_url.endswith("#production-data-title") for row in plants)
        return {row.id: row.issue_reasons for row in plants}

    alone = reasons(on(NOW.date() + 5 * DAY, 9))
    assert alone.keys() == {plant.region_id}
    last_day, elsewhere = alone[plant.region_id]
    assert last_day == "Last day with data: 10 Nov 2026."
    assert elsewhere.startswith("Data still comes for 1 other plant. Check that EPİAŞ")

    together = reasons(on(NOW.date() + 8 * DAY, 9))
    assert {row[0] for row in together.values()} == {
        "Last day with data: 10 Nov 2026.",
        "Last day with data: 13 Nov 2026.",
    }
    assert {row[1].split(".")[0] for row in together.values()} == {
        "No other plant has data for these days either"
    }
