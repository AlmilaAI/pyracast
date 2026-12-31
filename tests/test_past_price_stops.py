from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import date, datetime, timedelta
from io import BytesIO
from runpy import run_path
from typing import Any
from unittest.mock import MagicMock

import pytest
from django.conf import LazySettings
from django.core.exceptions import ImproperlyConfigured
from django.utils import timezone
from openpyxl import load_workbook

from pyracast.accounts.authorization import Member
from pyracast.background.failures import BACK_OFF, Deferrals
from pyracast.incidents.evidence import select_incidents
from pyracast.incidents.models import IncidentRevision, PlantIncident
from pyracast.incidents.operations import create_incidents, finish_incident
from pyracast.method_forecasts import inputs, price_stop_past, price_stop_runtime
from pyracast.method_forecasts.forecast_update_scope import assess_plant_calls
from pyracast.method_forecasts.inputs import Prepared, prepare, recorded_call
from pyracast.method_forecasts.price_stop_limits import days_with_limit
from pyracast.method_forecasts.price_stop_past import enter_past_price_stops
from pyracast.method_forecasts.price_stop_runtime import enter_price_stops
from pyracast.method_forecasts.price_stops import past_price_stops
from pyracast.method_forecasts.retrospective_runtime import past_weather_site
from pyracast.openmeteo.access import Mode
from pyracast.plants.incident_forecasts import known_outages
from pyracast.plants.incident_policy import excludes_meter_hours
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueOrigin,
    Plant,
    PlantMethodFacts,
    RegimeOrigin,
)
from pyracast.plants.present_version import PRESENT_VERSION
from pyracast.plants.regime import RegimeRow, record_regime
from pyracast.regions.models import RegionStatus
from pyracast.regions.operations import approve_location_change, request_location_change
from pyracast.regions.review import set_review_status
from pyracast.trash import plant_records
from tests.support.domain import System
from tests.support.meter_periods import Meter, attach
from tests.support.method_issues import capacity_of
from tests.support.price_stops import DAY, HOUR, MONDAY, grid_fee, meter, prices, site
from tests.support.price_stops import market_fixture as market_fixture
from tests.support.production_history import upload
from tests.support.retrospective import held_issue
from tests.support.workspace_screens import client_for

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.usefixtures("market")]

NIGHT = MONDAY + 6 * DAY + 4 * HOUR
TOLD, SEEN = True, False

type Clock = Callable[[datetime], None]


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> Clock:
    settings.PYRACAST_PRICE_STOP_PAST = "all"
    monkeypatch.setattr(price_stop_past, "_settled", {})
    monkeypatch.setattr(price_stop_past, "_failed", Deferrals(BACK_OFF))
    monkeypatch.setattr(price_stop_runtime, "_tried", {})
    return lambda moment: monkeypatch.setattr(timezone, "now", lambda: moment)


def night(clock: Clock, moment: datetime = NIGHT) -> None:
    clock(moment)
    enter_past_price_stops(moment)


def week(
    clock: Clock,
    *,
    label: str = "plant",
    fourth: Sequence[str] = ("0", "0", "0"),
    at: datetime = NIGHT,
) -> tuple[System, Plant]:
    """The plant stood at 100 TL/MWh and below on three days and ran at 100.01. Of the fourth
    day the output of its three cheap hours is given."""
    system, plant = site(label)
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
        + [meter(3, output, hour) for hour, output in enumerate(fourth, start=11)],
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


def history_of_the_week(system: System, plant: Plant) -> PlantMethodFacts:
    return PlantMethodFacts.objects.create(
        plant=plant,
        revision=1,
        altitude_m=0,
        latitude=system.region.latitude,
        longitude=system.region.longitude,
        history_from=MONDAY.date(),
        recorded_at=MONDAY,
        actor=system.admin,
        reason="History of the week",
    )


def move(system: System) -> None:
    change = request_location_change(
        Member(system.member),
        system.region.pk,
        system.tenant.pk,
        expected_revision=system.region.revision,
        latitude=41,
        longitude=36,
    )
    approve_location_change(system.admin, change.pk, expected_revision=change.base_revision)


def slot_for(day: int) -> datetime:
    return MONDAY + (day - 1) * DAY + timedelta(hours=8, minutes=40)


def read_for(facts: PlantMethodFacts, day: int, *, past: bool = False) -> Prepared:
    """What a forecast made in the morning before a day of the week reads, now or then."""
    plant, now = facts.plant, timezone.now()
    assert plant.current_configuration is not None
    basis = plant.current_configuration.measurement_basis
    site = past_weather_site(plant, facts, capacity_of(plant), slot_for(day), Mode.PAID, basis)
    target = (MONDAY + day * DAY).date()
    known_by = now if past else None
    return prepare(site, now, {}, meter_known_by=known_by, target_days=(target,))


def live(
    facts: PlantMethodFacts,
    day: int,
    prepared: Prepared | None = None,
    *,
    at: datetime | None = None,
) -> MethodIssue:
    """A forecast of a day of the week that was issued then, in its morning unless told."""
    slot = at or slot_for(day)
    return held_issue(
        facts,
        day=(MONDAY + day * DAY).date(),
        slot=slot,
        origin=MethodIssueOrigin.LIVE,
        inputs=(prepared or read_for(facts, day)).manifest,
        issued_at=slot + timedelta(minutes=5),
        cutoff_at=MONDAY + day * DAY + 7 * HOUR,
        version=PRESENT_VERSION,
    )


def standing(prepared: Prepared) -> list[tuple[int, int]]:
    """The day and hour of each reading without output that teaches the forecast."""
    hours = [(hour.start - MONDAY) // HOUR for hour in prepared.meter if not hour.energy_mwh]
    return [divmod(hour, 24) for hour in hours]


WEEK = {(1, SEEN): (11, 13), (2, SEEN): (11, 13), (3, TOLD): (11, 14)}


def test_past_days_hold_what_the_rule_would_have_told_and_what_it_only_saw(clock: Clock) -> None:
    _, plant = week(clock, fourth=("0", "5", "0"))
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


@pytest.mark.parametrize("hours_later", [0, 4, 30])
def test_a_day_with_a_live_forecast_keeps_what_was_told(clock: Clock, hours_later: int) -> None:
    system, plant = week(clock)
    week_prices()
    live(history_of_the_week(system, plant), 3, at=slot_for(3) + hours_later * HOUR)
    night(clock)
    assert stops(plant) == {(1, SEEN): (11, 13), (2, SEEN): (11, 13), (3, SEEN): (11, 14)}


def test_what_a_persons_plan_left_of_a_stop_told_live_stays_told(clock: Clock) -> None:
    before, day = MONDAY + 3 * DAY + 15 * HOUR, MONDAY + 4 * DAY
    system, plant = week(clock, at=before)
    week_prices(MONDAY, seen=MONDAY)
    cheap = range(11, 16)
    prices(4, before, 1, **{str(hour): "0" if hour in cheap else "500" for hour in range(24)})
    enter_price_stops(before)
    live(history_of_the_week(system, plant), 4)
    clock(day + timedelta(hours=11, minutes=30))
    record(system, plant, 4, 12, 13)
    record(system, plant, 4, 14, 15)
    left = PlantIncident.objects.filter(automatic=True, cancelled_at__isnull=True)
    told = set(left.values_list("pk", "starts_at"))
    assert {start for _, start in told} == {day + hour * HOUR for hour in (11, 13, 15)}
    entered = IncidentRevision.objects.filter(incident__in=left, revision=1)
    assert {datetime.fromisoformat(row.snapshot["stated_at"]) for row in entered} == {before}
    night(clock)
    assert set(left.filter(starts_at__gte=day).values_list("pk", "starts_at")) == told


def test_the_systems_past_stops_update_no_forecast_that_was_issued(clock: Clock) -> None:
    at = MONDAY + 4 * DAY + 9 * HOUR
    system, plant = week(clock, at=at)
    week_prices()
    facts = history_of_the_week(system, plant)
    past, ahead = live(facts, 5), live(facts, 6)
    Plant.objects.filter(pk=plant.pk).update(forecast_updates_dirty_since=None)
    night(clock)
    assert stops(plant) == WEEK
    plant.refresh_from_db()
    assert plant.forecast_updates_dirty_since is None
    assert plant.forecast_incident_revision_id is None
    assert not assess_plant_calls(plant, NIGHT).due

    record(system, plant, 1, 13, 14)
    plant.refresh_from_db()
    due = assess_plant_calls(plant, NIGHT + HOUR).due
    assert {pk for call in due for pk in call.issue_ids} == {past.pk, ahead.pk}


def test_a_firm_reads_only_the_stops_that_were_told(clock: Clock) -> None:
    system, plant = week(clock)
    week_prices()
    night(clock)
    assert stops(plant) == WEEK
    client = client_for(system.member)
    path = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}"
    page = client.get(f"{path}/outages/").json()
    assert (page["count"], [row["planned"] for row in page["results"]]) == (1, [True])
    export = client.get(f"{path}/export/")
    assert load_workbook(BytesIO(export.getvalue()))["Outages"].max_row == 2
    assert plant_records(plant).outages == 1


def test_stops_teach_the_forecast_while_a_moved_plant_waits_for_its_configuration(
    clock: Clock,
) -> None:
    system, plant = week(clock)
    week_prices()
    night(clock)
    facts = history_of_the_week(system, plant)
    clock(NIGHT + HOUR)
    assert standing(read_for(facts, 7)) == [(0, 11), (0, 12)]
    move(system)
    stood = [(day, hour) for day in range(3) for hour in (11, 12)]
    assert standing(read_for(facts, 7)) == [*stood, (3, 11), (3, 12), (3, 13)]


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
    facts = history_of_the_week(system, plant)
    stood = [(day, hour) for day in range(3) for hour in (11, 12)]
    everything = [*stood, (3, 11), (3, 12), (3, 13)]
    # Before the night in which the stops themselves learn of the change.
    clock(NIGHT + HOUR)
    assert standing(read_for(facts, 5, past=True)) == everything

    night(clock, NIGHT + HOUR)
    assert stops(plant) == WEEK
    rows = select_incidents(plant.pk, MONDAY, NIGHT, NIGHT + HOUR, learning=True)
    assert {row.learnt_from for row in rows} == {fixed}
    assert standing(read_for(facts, 4, past=True)) == stood[:2]
    assert standing(read_for(facts, 5, past=True)) == everything


@pytest.mark.parametrize("past", [True, False])
@pytest.mark.parametrize(
    ("fourth", "learnt"),
    [
        (("0", "0", "0"), [(0, 11), (0, 12)]),
        (("5", "5", "5"), [(0, 11), (0, 12), (1, 11), (1, 12), (2, 11), (2, 12)]),
    ],
)
def test_stops_teach_the_forecast_that_no_limit_protects(
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
    past: bool,
    fourth: Sequence[str],
    learnt: list[tuple[int, int]],
) -> None:
    system, plant = week(clock, fourth=fourth)
    week_prices()
    night(clock)
    assert stops(plant) == WEEK
    clock(NIGHT + 6 * HOUR)
    facts = history_of_the_week(system, plant)
    prepared = read_for(facts, 7, past=past)
    assert standing(prepared) == learnt

    # What was made is read again as it was, whatever the rule would say by now.
    issue = live(facts, 7, prepared)
    monkeypatch.setattr(inputs, "days_with_limit", MagicMock(side_effect=AssertionError))
    assert standing(recorded_call(issue).prepare()) == learnt


def test_the_stops_are_hidden_on_exactly_the_days_with_a_limit(clock: Clock) -> None:
    # That it ran on the fourth day ends the learned limit two days later.
    system, plant = week(clock, fourth=("5", "5", "5"))
    week_prices()
    facts = history_of_the_week(system, plant)
    days = range(3, 7)

    def hidden(at: datetime) -> list[bool]:
        night(clock, at)
        entered = {day for day, _ in stops(plant)}
        found = []
        for day in days:
            learnt = {stood for stood, _ in standing(read_for(facts, day, past=True))}
            read = {stood for stood in entered if stood < min(day - 1, 3)}
            assert learnt & read in (set(), read)
            found.append(not read <= learnt)
        dates = [(MONDAY + day * DAY).date() for day in days]
        limits = days_with_limit(plant, dates, as_of=at)
        assert found == [day in limits for day in dates]
        return found

    assert hidden(NIGHT + DAY) == [True, True, False, False]
    # With a fee no day is left on which nothing is called and the stops teach nothing.
    grid_fee(date(2026, 1, 1), NIGHT + DAY, transmission="170.39")
    assert hidden(NIGHT + 2 * DAY) == [True] * 4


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
        move(system)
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


def test_a_price_agreed_without_an_end_holds_up_no_plant(clock: Clock) -> None:
    system, plant = week(clock)
    week_prices()
    row = RegimeRow(1, date(2026, 10, 1), "licensed", "self", scheme="other")
    record_regime(
        plant,
        [replace(row, scheme_ends_on=date.max)],
        actor=system.member,
        revision=2,
        recorded_at=NIGHT,
        origin=RegimeOrigin.WORKSPACE,
    )
    _, other = week(clock, label="other")
    night(clock)
    assert (stops(plant), stops(other)) == ({}, WEEK)


def test_an_unknown_scope_stops_the_start(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYRACAST_PRICE_STOP_PAST", "some")
    with pytest.raises(ImproperlyConfigured, match="PYRACAST_PRICE_STOP_PAST"):
        run_path("src/pyracast/settings.py")
