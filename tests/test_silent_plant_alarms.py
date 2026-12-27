"""A plant that nobody outside Pyracast sees raises no alarm and hides none of a customer's."""

from collections.abc import Callable
from datetime import timedelta

import pytest
from django.contrib.auth.models import User
from django.utils import timezone

from pyracast.accounts.models import Tenant
from pyracast.metering.models import (
    EpiasCollectionJob,
    LookupOutcome,
    MeterCollection,
    MeterIncident,
    PlantCodeProposal,
)
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.plants.models import FAILED_VERSIONS, Plant, PlantMethodFacts
from pyracast.platform_admin.health import HealthCheck
from pyracast.platform_admin.operations_page import operations_context
from pyracast.regions.models import Region, RegionStatus
from tests.support.api import verified_admin
from tests.support.customer_ranks import mail_to, only_pyracast_looks
from tests.support.delivery_health import alarm_count
from tests.support.domain import NOW, System
from tests.support.meter_periods import job_for
from tests.support.metering import connect
from tests.support.method_email import issue
from tests.support.method_issues import enroll
from tests.support.plant_operations import make_plant
from tests.support.weather_loads import weather_feed

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])

DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
STEPS = "steps_waiting_for_platform_admin"


def code_unresolved(_system: System, plant: Plant) -> None:
    PlantCodeProposal.objects.create(
        plant=plant, eic="48W0000000001234", available_at=NOW, outcome=LookupOutcome.NOT_FOUND
    )


def reading_failed(system: System, plant: Plant) -> None:
    linked = connect(plant, system.admin)
    configuration = plant.current_configuration
    assert configuration is not None
    job_for(
        linked, configuration, "realtime_generation", NOW.date() - 2 * DAY, NOW, status="failed"
    )


def meter_answer_changed(system: System, plant: Plant) -> None:
    connect(plant, system.admin)
    feed = MeterCollection.objects.get(
        source_kind="realtime_generation", metersubscription__plant=plant
    )
    MeterIncident.objects.create(collection=feed, fault_kind="response_changed", opened_at=NOW)


def weather_stopped(_system: System, plant: Plant) -> None:
    weather_feed(plant, "stopped")


@pytest.mark.parametrize(
    ("key", "trouble"),
    [
        (STEPS, code_unresolved),
        ("failed_metering", reading_failed),
        ("open_market_incidents", meter_answer_changed),
        ("market_response_changed", meter_answer_changed),
        ("weather_history_stopped", weather_stopped),
    ],
)
def test_a_trouble_is_counted_apart_while_only_pyracast_sees_the_plant(
    monkeypatch: pytest.MonkeyPatch, key: str, trouble: Callable[[System, Plant], None]
) -> None:
    system, plant = make_plant(monkeypatch)
    trouble(system, plant)

    report = delivery_health(NOW)
    assert (report.alarms[key], report.silent_counts[key]) == (1, 0)

    only_pyracast_looks(system)
    report = delivery_health(NOW)
    assert key not in report.alarms
    assert report.silent_counts[key] == 1
    assert report.as_json()["silent"] == report.silent_counts

    mail_to(plant)
    assert delivery_health(NOW).alarms[key] == 1


def test_the_live_plants_stop_starts_an_alarm_that_a_silent_plant_left_quiet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    silent, unseen = make_plant(monkeypatch, label="unseen")
    only_pyracast_looks(silent)
    connect(unseen, silent.admin)
    live, mailed = make_plant(monkeypatch, label="live")
    only_pyracast_looks(live)
    User.objects.filter(pk=live.member.pk).update(email="engineer@example.com")
    mail_to(mailed)
    later = NOW + 5 * DAY
    assert "meter_days_missing" not in delivery_health(later).alarms

    connect(mailed, live.admin)

    report = delivery_health(later)
    assert report.alarms["meter_days_missing"] == 1
    assert report.silent_counts["meter_days_missing"] == 1
    monkeypatch.setattr(timezone, "now", lambda: later)
    console, _ = verified_admin()
    [check] = [
        item
        for item in console.get("/admin/").context["health_summary"].checks
        if item.key == "meter_days_missing"
    ]
    assert (check.count, check.category) == (2, "action")
    assert check.help.endswith("At plants that nobody outside Pyracast sees: 1.")
    listed = console.get("/admin/plants/", {"issue": "meter_days_missing"}).context["plants"]
    assert [plant.id for plant in listed] == [mailed.region_id, unseen.region_id]
    assert [str(plant.seen_by) for plant in listed] == [
        "Daily email goes out",
        "Only Pyracast",
    ]


def test_the_console_keeps_a_silent_plants_trouble_for_review(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    only_pyracast_looks(system)
    connect(plant, system.admin)
    code_unresolved(system, plant)
    later = NOW + 5 * DAY
    monkeypatch.setattr(timezone, "now", lambda: later)
    console, _ = verified_admin()

    checks = {item.key: item for item in console.get("/admin/").context["health_summary"].checks}

    calm = (
        "Only at plants that nobody outside Pyracast sees, so no alarm email was sent. "
        "Look when you have time."
    )
    assert checks[STEPS].help == calm
    meter = checks["meter_days_missing"]
    assert meter.help.startswith(f"{calm} EPİAŞ has given fewer than 12 hours")
    assert {(item.category, item.recent, item.count) for item in (checks[STEPS], meter)} == {
        ("review", False, 1)
    }


def test_operations_lists_a_customers_failed_reading_before_newer_silent_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live, seen = make_plant(monkeypatch, label="live")
    reading_failed(live, seen)
    silent, unseen = make_plant(monkeypatch, label="unseen")
    only_pyracast_looks(silent)
    reading_failed(silent, unseen)
    customers = EpiasCollectionJob.objects.get(plant=seen, status="failed")
    newer = EpiasCollectionJob.objects.get(plant=unseen, status="failed")
    EpiasCollectionJob.objects.filter(pk=customers.pk).update(scheduled_for=NOW - 2 * HOUR)
    EpiasCollectionJob.objects.filter(pk=newer.pk).update(scheduled_for=NOW - HOUR)

    page = operations_context("failed_metering")

    assert [row["id"] for row in page["metering"]] == [customers.pk, newer.pk]
    assert page["health_filter"].count == 2


def test_a_strangers_registration_rings_and_our_own_does_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _ = make_plant(monkeypatch)
    Region.objects.update(status=RegionStatus.PENDING)
    assert delivery_health(NOW).alarms[STEPS] == 1

    only_pyracast_looks(system)
    report = delivery_health(NOW)
    assert STEPS not in report.alarms
    assert report.silent_counts[STEPS] == 1


def test_settings_lists_a_customers_weather_point_first_and_says_what_is_unseen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live, seen = make_plant(monkeypatch, label="live")
    silent, unseen = make_plant(monkeypatch, label="unseen")
    only_pyracast_looks(silent)
    # The point with the lower latitude leads the plain list.
    Region.objects.filter(pk=unseen.region_id).update(latitude=39)
    unseen.region.refresh_from_db()
    customers, others = weather_feed(seen, "stopped"), weather_feed(unseen, "stopped")
    console, _ = verified_admin()

    def page() -> tuple[list[int], HealthCheck]:
        context = console.get("/admin/settings/", {"issue": "weather_history_stopped"}).context
        return [point.pk for point in context["weather_points"]], context["health_filter"]

    points, shown = page()
    assert points == [customers.pk, others.pk]
    assert (shown.count, shown.category) == (2, "action")
    assert shown.help.endswith("At plants that nobody outside Pyracast sees: 1.")

    only_pyracast_looks(live)
    _, shown = page()
    assert (shown.count, shown.category) == (2, "review")
    assert shown.help.startswith("Only at plants that nobody outside Pyracast sees")


def test_a_weather_point_without_a_plant_still_raises_the_alarm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    only_pyracast_looks(system)
    weather_feed(plant, "stopped")
    assert "weather_history_stopped" not in delivery_health(NOW).alarms

    Region.objects.filter(pk=plant.region_id).update(deleted_at=NOW)
    assert alarm_count("weather_history_stopped", NOW) == 1


OLDER, NEWEST = "open-blend-v5-shared", "open-blend-v6"


def _forecast_plant(
    monkeypatch: pytest.MonkeyPatch, label: str, *, seen: bool = False
) -> PlantMethodFacts:
    system, plant = make_plant(monkeypatch, label=label)
    if not seen:
        only_pyracast_looks(system)
    return enroll(system, plant, monkeypatch, at=NOW - 2 * DAY)


def _forecast(
    facts: PlantMethodFacts,
    minute: int,
    *,
    failed: bool,
    version: str = OLDER,
    days_ahead: int = 1,
    **noted: str,
) -> None:
    issue(
        facts,
        NOW.date() + days_ahead * DAY,
        NOW - HOUR,
        10,
        delay=timedelta(minutes=minute),
        version=version if failed else NEWEST,
        diagnostics={**noted, **({FAILED_VERSIONS: {NEWEST: "ValueError"}} if failed else {})},
    )


def _version_alarms() -> tuple[int, int, int]:
    report = delivery_health(NOW)
    return (
        report.alarms.get("forecast_version_failed", 0),
        report.silent_counts["forecast_version_failed"],
        report.alarms.get("forecast_version_broken", 0),
    )


def test_a_failed_version_rings_for_a_mailed_plant_and_not_for_one_silent_plant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    facts = _forecast_plant(monkeypatch, "alone")
    _forecast(facts, 0, failed=True)
    assert _version_alarms() == (0, 1, 0)

    mail_to(facts.plant)
    assert _version_alarms() == (1, 0, 0)


def test_a_version_that_fails_at_every_silent_plant_rings_before_the_mailed_one_is_hit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mailed = _forecast_plant(monkeypatch, "mailed", seen=True)
    first, second, third = (_forecast_plant(monkeypatch, f"silent-{n}") for n in range(3))
    _forecast(mailed, 0, failed=False)
    _forecast(first, 1, failed=True)
    assert _version_alarms() == (0, 1, 0)

    _forecast(second, 2, failed=True)
    assert _version_alarms() == (0, 2, 2)

    _forecast(third, 3, failed=False)
    assert _version_alarms() == (0, 2, 0)


def test_its_own_base_or_another_day_does_not_clear_the_alarm_of_a_broken_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plants = [_forecast_plant(monkeypatch, f"silent-{n}") for n in range(3)]
    for minute, facts in enumerate(plants[:2]):
        _forecast(facts, minute, failed=True, version=NEWEST, correction="none")
        _forecast(facts, minute, failed=False, days_ahead=2)
    _forecast(plants[2], 3, failed=False, correction="none")

    assert _version_alarms() == (0, 2, 2)


def made_internal(plant: Plant) -> None:
    Tenant.objects.filter(pk=plant.region.tenant_id).update(is_internal=True)


def suspended(plant: Plant) -> None:
    Region.objects.filter(pk=plant.region_id).update(status=RegionStatus.SUSPENDED)


@pytest.mark.parametrize("set_apart", [made_internal, suspended])
def test_a_plant_set_apart_neither_raises_nor_clears_the_alarm_of_a_broken_version(
    monkeypatch: pytest.MonkeyPatch, set_apart: Callable[[Plant], None]
) -> None:
    first, second, failing, working = (
        _forecast_plant(monkeypatch, f"silent-{n}") for n in range(4)
    )
    set_apart(failing.plant)
    set_apart(working.plant)
    _forecast(first, 0, failed=True)
    _forecast(failing, 1, failed=True)
    assert _version_alarms() == (0, 1, 0)

    _forecast(second, 2, failed=True)
    _forecast(working, 3, failed=False)
    assert _version_alarms() == (0, 2, 2)


def test_a_version_that_never_worked_rings_for_all_plants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for minute, (label, seen) in enumerate((("mailed", True), ("silent", False))):
        _forecast(_forecast_plant(monkeypatch, label, seen=seen), minute, failed=True)

    assert _version_alarms() == (1, 1, 2)
