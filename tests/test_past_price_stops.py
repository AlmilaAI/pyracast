from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any

import pytest
from django.conf import LazySettings
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.background.failures import BACK_OFF, Deferrals
from pyracast.incidents.evidence import select_incidents
from pyracast.incidents.models import IncidentRevision, PlantIncident
from pyracast.incidents.operations import create_incidents, finish_incident
from pyracast.method_forecasts import price_stop_past, price_stop_runtime
from pyracast.method_forecasts.price_stop_past import enter_past_price_stops
from pyracast.method_forecasts.price_stop_runtime import enter_price_stops
from pyracast.method_forecasts.price_stops import past_price_stops
from pyracast.plants.incident_forecasts import known_outages
from pyracast.plants.incident_policy import excludes_meter_hours
from pyracast.plants.models import Plant, RegimeOrigin
from pyracast.plants.regime import RegimeRow, record_regime
from pyracast.regions.models import RegionStatus
from pyracast.regions.operations import approve_location_change, request_location_change
from pyracast.regions.review import set_review_status
from tests.support.domain import System
from tests.support.meter_periods import Meter, attach
from tests.support.price_stops import DAY, HOUR, MONDAY, meter, prices, site
from tests.support.price_stops import market_fixture as market_fixture
from tests.support.production_history import upload

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.usefixtures("market")]

NIGHT = MONDAY + 6 * DAY + 4 * HOUR
TOLD, SEEN = True, False

type Clock = Callable[[datetime], None]


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> Clock:
    settings.PYRACAST_PRICE_STOP_PAST = "all"
    monkeypatch.setattr(price_stop_past, "_settled", {})
    monkeypatch.setattr(price_stop_past, "_failed", Deferrals(BACK_OFF))
    monkeypatch.setattr(price_stop_runtime, "_settled", {})
    return lambda moment: monkeypatch.setattr(timezone, "now", lambda: moment)


def night(clock: Clock, moment: datetime = NIGHT) -> None:
    clock(moment)
    enter_past_price_stops(moment)


def week(clock: Clock, *, runs: bool = False, at: datetime = NIGHT) -> tuple[System, Plant]:
    """The plant stood at 100 TL/MWh and below on three days and ran at 100.01. On the fourth it
    stood for three hours, or ran in one of them."""
    system, plant = site("plant")
    clock(at)
    upload(
        system,
        plant,
        [meter(-4, "5")]
        + [
            meter(day, output, hour)
            for day in range(3)
            for hour, output in ((11, "0"), (12, "0"), (13, "4"))
        ]
        + [
            meter(3, output, hour)
            for hour, output in ((11, "0"), (12, "5" if runs else "0"), (13, "0"))
        ],
    )
    return system, plant


def week_prices(fourth_seen: datetime = NIGHT, *, seen: datetime = NIGHT) -> None:
    def day(**hours: str) -> dict[str, str]:
        return {str(hour): hours.get(f"h{hour}", "500") for hour in range(24)}

    for offset in range(3):
        prices(offset, seen, 1, **day(h11="20", h12="100", h13="100.01"))
    prices(3, fourth_seen, 1, **day(h11="0", h12="0", h13="0"))


def stops(plant: Plant) -> dict[tuple[int, bool], tuple[int, int]]:
    """The first and last hour of the system's stop on each day of the week, told or only seen."""
    return {
        ((row.starts_at - MONDAY).days, row.planned): (
            round((row.starts_at - MONDAY) / HOUR) % 24,
            round(((row.ends_at or NIGHT) - MONDAY) / HOUR) % 24,
        )
        for row in PlantIncident.objects.filter(
            plant=plant, automatic=True, cancelled_at__isnull=True
        )
    }


def record(system: System, plant: Plant, day: int, first: int, last: int) -> PlantIncident:
    start = MONDAY + day * DAY
    (row,) = create_incidents(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        periods=[(start + first * HOUR, start + last * HOUR)],
        kind="price",
        title="",
        notes="",
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )
    return row


WEEK = {(1, SEEN): (11, 13), (2, SEEN): (11, 13), (3, TOLD): (11, 14)}


def test_past_days_hold_what_the_rule_would_have_told_and_what_it_only_saw(clock: Clock) -> None:
    _, plant = week(clock, runs=True)
    week_prices()
    night(clock)
    assert stops(plant) == WEEK
    told = IncidentRevision.objects.get(incident__planned=True)
    assert told.snapshot["stated_at"] == (MONDAY + 2 * DAY + 14 * HOUR).isoformat()
    assert told.created_at == NIGHT

    # What was only seen is a stop for the learning alone, never a part of a shown forecast.
    shown = known_outages(plant.pk, MONDAY, NIGHT, NIGHT).stops
    assert [(row.starts_at, row.called) for row in shown] == [(MONDAY + 3 * DAY + 11 * HOUR, True)]
    learnt = select_incidents(plant.pk, MONDAY, NIGHT, NIGHT, learning=True)
    assert [excludes_meter_hours(row) for row in learnt] == [True] * 3

    price_stop_past._settled.clear()
    night(clock, NIGHT + HOUR)
    assert IncidentRevision.objects.count() == 3


@pytest.mark.parametrize(("minute", "told"), [(0, True), (91, False)])
def test_prices_published_after_the_deadline_would_have_told_nothing(
    clock: Clock, minute: int, told: bool
) -> None:
    _, plant = week(clock)
    week_prices(MONDAY + 2 * DAY + timedelta(hours=14, minutes=minute))
    night(clock)
    # Else the hours in which it stood are kept from the learning all the same.
    assert stops(plant) == {(1, SEEN): (11, 13), (2, SEEN): (11, 13), (3, told): (11, 14)}


def test_a_day_shown_live_keeps_what_was_told(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, plant = week(clock)
    week_prices()
    fourth = (MONDAY + 3 * DAY).date()
    monkeypatch.setattr(price_stop_past, "days_shown_live", lambda *_: frozenset({fourth}))
    night(clock)
    assert stops(plant) == {(1, SEEN): (11, 13), (2, SEEN): (11, 13), (3, SEEN): (11, 14)}


def test_what_a_person_recorded_or_removed_is_left_alone(clock: Clock) -> None:
    system, plant = week(clock)
    week_prices()
    clock(NIGHT)
    record(system, plant, 1, 11, 12)
    night(clock)
    assert stops(plant) == {**WEEK, (1, SEEN): (12, 13)}

    # A later record takes its hours from a stop that the system saw.
    clock(NIGHT + HOUR)
    record(system, plant, 2, 12, 13)
    assert stops(plant)[2, SEEN] == (11, 12)
    removed = PlantIncident.objects.get(planned=True)
    finish_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=removed.pk,
        expected_revision=removed.revision,
        cancel=True,
    )
    price_stop_past._settled.clear()
    night(clock, NIGHT + 2 * HOUR)
    assert stops(plant) == {(1, SEEN): (12, 13), (2, SEEN): (11, 12)}


def test_a_forecast_under_fixed_pay_learns_from_the_stops_again(clock: Clock) -> None:
    system, plant = week(clock)
    week_prices()
    night(clock)
    fixed = MONDAY + 5 * DAY
    base = RegimeRow(1, date(2026, 10, 1), "licensed", "self", scheme="market")
    record_regime(
        plant,
        [base, replace(base, entry=2, first_day=fixed.date(), scheme="yekdem")],
        actor=system.member,
        revision=2,
        recorded_at=NIGHT,
        origin=RegimeOrigin.WORKSPACE,
    )
    night(clock, NIGHT + HOUR)
    assert stops(plant) == WEEK
    rows = select_incidents(plant.pk, MONDAY, NIGHT, NIGHT + HOUR, learning=True)
    assert {row.learnt_from for row in rows} == {fixed}
    assert [excludes_meter_hours(row, fixed - DAY) for row in rows] == [True] * 3
    assert [excludes_meter_hours(row, fixed) for row in rows] == [False] * 3


@pytest.mark.parametrize(("scope", "entered"), [("", 0), ("measured", 0), ("all", 3)])
def test_the_setting_leaves_the_plants_of_customers_for_later(
    clock: Clock, settings: LazySettings, scope: str, entered: int
) -> None:
    week(clock)
    site("supported", "yekdem")
    week_prices()
    settings.PYRACAST_PRICE_STOP_PAST = scope
    night(clock)
    assert PlantIncident.objects.count() == entered


def test_a_stop_told_live_stays_as_it_was_told_when_fixed_pay_begins(clock: Clock) -> None:
    before = MONDAY + 3 * DAY + 15 * HOUR
    system, plant = week(clock, at=before)
    week_prices(MONDAY, seen=MONDAY)
    prices(4, before, 1, **{str(hour): "0" if hour == 12 else "500" for hour in range(24)})
    enter_price_stops(before)
    live = PlantIncident.objects.get()
    fixed = MONDAY + 5 * DAY
    base = RegimeRow(1, date(2026, 10, 1), "licensed", "self", scheme="market")
    record_regime(
        plant,
        [base, replace(base, entry=2, first_day=fixed.date(), scheme="yekdem")],
        actor=system.member,
        revision=2,
        recorded_at=NIGHT,
        origin=RegimeOrigin.WORKSPACE,
    )
    night(clock)
    assert stops(plant) == {**WEEK, (4, TOLD): (12, 13)}
    [row] = [
        row
        for row in select_incidents(plant.pk, MONDAY, NIGHT, NIGHT, learning=True)
        if row.incident_id == live.pk
    ]
    assert (row.revision, row.learnt_from) == (2, fixed)


def test_a_plant_on_the_public_support_list_gets_none(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant = week(clock)
    week_prices()
    clock(NIGHT)
    attach(monkeypatch, plant, system.admin, NIGHT, Meter(3208, code="40W000005014943Y"))
    night(clock, NIGHT + HOUR)
    assert not PlantIncident.objects.exists()


def test_nothing_is_written_where_the_plant_changed_or_waits_for_its_configuration(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant = week(clock)
    week_prices()
    read = past_price_stops

    def moved_meanwhile(*args: Any, **values: Any) -> Any:
        found = read(*args, **values)
        change = request_location_change(
            Member(system.member),
            system.region.pk,
            system.tenant.pk,
            expected_revision=system.region.revision,
            latitude=41,
            longitude=36,
        )
        approve_location_change(system.admin, change.pk, expected_revision=change.base_revision)
        return found

    monkeypatch.setattr(price_stop_past, "past_price_stops", moved_meanwhile)
    night(clock)
    assert not PlantIncident.objects.exists()
    monkeypatch.setattr(price_stop_past, "past_price_stops", read)
    system.region.refresh_from_db()
    set_review_status(system.region, RegionStatus.APPROVED, now=NIGHT)
    night(clock, NIGHT + HOUR)
    assert plant.pk in price_stop_past._settled
    assert not PlantIncident.objects.exists()
