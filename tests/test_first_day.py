"""A plant's first day from its approval on, every step taken by the dispatcher and workers."""

import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from functools import partial
from threading import Barrier
from time import perf_counter
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

import httpx
import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.db import connection, connections, reset_queries, transaction
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from dramatiq import Actor, Message
from dramatiq.brokers.stub import StubBroker

from pyracast import epias
from pyracast.accounts.authorization import Member
from pyracast.background.deadlines import LEASE
from pyracast.epias import EpiasClient
from pyracast.hosted_weather.models import WeatherFeed
from pyracast.incidents.operations import save_incident
from pyracast.metering import client as market_client
from pyracast.metering.code_state import reviewed_market_code
from pyracast.metering.models import EpiasConnection
from pyracast.method_forecasts import (
    operator,
    readiness,
    renewal_inputs,
    retrospective,
    runtime,
    scheduler,
    stop_light,
    weather_feeds,
    weather_history_eligibility,
)
from pyracast.method_forecasts.capacity_save import save_capacity
from pyracast.method_forecasts.inputs import recorded_call, recorded_inputs_match
from pyracast.method_forecasts.models import MethodSlotJob, SlotStatus
from pyracast.method_forecasts.overdue_first_forecasts import regions_without_their_first_forecast
from pyracast.method_forecasts.refresh_reads import due_refreshes
from pyracast.method_forecasts.weather_requests import fetch_outage_light
from pyracast.openmeteo import fetch
from pyracast.openmeteo.client import open_client
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import register_actors
from pyracast.plants.approval import decide_review
from pyracast.plants.capacity import Correct, StorageSpec, plant_capacity
from pyracast.plants.issued_forecasts import recalculated_issues
from pyracast.plants.models import (
    ArrayPlacement,
    CapacityOrigin,
    MeasurementBasis,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    MountKind,
    Plant,
    PlantCapacity,
    PlantCapacityArray,
    PlantCapacityRow,
    PlantConfiguration,
    PlantMethodFacts,
    ProductionObservation,
    ThermalClass,
)
from pyracast.plants.plan_source import plan_submission_deadline
from pyracast.plants.present_version import of_the_morning
from pyracast.plants.standing_forecast import rounds_before
from pyracast.regions.models import AuditAction, AuditEvent, Region, RegionStatus
from pyracast.regions.operations import approve_location_change, request_location_change
from pyracast.slow_statements import SLOW_SECONDS
from pyracast.trash import restore_region, trash_region
from pyracast.update_clock import morning_of
from tests.support.api import verified_admin
from tests.support.approvals import approve_region
from tests.support.domain import make_system
from tests.support.epias import PASSWORD, USERNAME
from tests.support.market_prices import leave_out_prices
from tests.support.metering import shorten_meter_history
from tests.support.morning_history import (
    AFTER,
    DAY,
    REFERENCE,
    TODAY,
    TOMORROW,
    _solar_point,
    make_tracker_site,
    seed_meter_days,
    solar_transport,
)
from tests.support.plan_link import PLANT_CODE, FrozenMarketDateTime, MarketServer
from tests.support.prepared_rows import prepared
from tests.support.rabbitmq import install_fake_rabbitmq
from tests.support.satellite import satellite_provider

pytestmark = pytest.mark.django_db(transaction=True)

ISTANBUL = ZoneInfo("Europe/Istanbul")
MINUTE = timedelta(minutes=1)
HOUR = 60 * MINUTE
RECORD_DAYS = 20
FIRST = TODAY - RECORD_DAYS * DAY
FORECAST_ALARMS = {
    "first_forecast_missing",
    "tomorrow_missing",
    "forecasts_stopped",
    "failed_method_jobs",
    "overdue_method_jobs",
}


def at(hour: int, minute: int = 0, day: date = TODAY) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=ISTANBUL).astimezone(UTC)


@dataclass
class FirstDay:
    """The dispatcher's cycles, one a minute, and the workers that run what it sends."""

    now: datetime = REFERENCE
    working: bool = True
    broker: StubBroker = field(default_factory=StubBroker)
    actors: dict[str, Actor[[int], None]] = field(init=False)

    def __post_init__(self) -> None:
        self.actors = register_actors(self.broker)

    def cycle(self) -> None:
        for name, operation in phases(self.actors, self.now):
            outcome = operation()
            assert not outcome.error, (name, outcome.error)
        for queue in self.broker.queues.values():
            for _ in range(queue.qsize()):
                message = Message.decode(queue.get_nowait())
                if self.working:
                    self.actors[message.actor_name].fn(*message.args)

    def run(self, minutes: int) -> None:
        for _ in range(minutes):
            self.now += MINUTE
            self.cycle()

    def run_until(self, reached: Callable[[], bool], step: timedelta = MINUTE) -> None:
        for _ in range(100):
            if reached():
                return
            self.now += step
            self.cycle()
        raise AssertionError

    def approve(self, label: str, moment: datetime, **site: Any) -> tuple[User, User, Plant]:
        self.now = moment
        member, admin, _, _, plant = make_tracker_site(
            label=label, first_day=FIRST, approved_at=moment, enroll_person=False, **site
        )
        return member, admin, plant

    def with_weather(self) -> tuple[User, User, Plant]:
        """A plant approved at 14:50, at 14:56: the weather of its past is there, no reading is."""

        def build() -> tuple[User, User, Plant]:
            people = self.approve("new", at(14, 50))
            self.run(6)
            return people

        people = prepared("first day with weather", build)
        self.now = at(14, 56)
        return people

    def alarms(self) -> set[str]:
        return FORECAST_ALARMS & delivery_health(self.now).alarms.keys()


@pytest.fixture
def first_day(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> FirstDay:
    solar_transport(monkeypatch, settings)
    install_fake_rabbitmq(monkeypatch)
    for module in (weather_feeds, weather_history_eligibility, readiness, operator):
        monkeypatch.setattr(module, "ANNUAL_WINDOW", (RECORD_DAYS + 1) * DAY)
    day = FirstDay()
    monkeypatch.setattr(timezone, "now", lambda: day.now)
    light = satellite_provider(lambda _name, end: _light(end - HOUR), [])
    monkeypatch.setattr(stop_light, "fetch_light", partial(fetch_outage_light, transport=light))
    return day


def _light(hour: datetime) -> float:
    return _solar_point(hour, "icon_global")[0]


def page(member: User, plant: Plant, day: date) -> dict[str, Any]:
    client = Client()
    client.force_login(member)
    answer = client.get(
        f"/api/tenants/{plant.region.tenant_id}/regions/{plant.region_id}"
        f"/plants/{plant.pk}/forecast/",
        {"date": day.isoformat()},
    )
    assert answer.status_code == 200, answer.content
    body: dict[str, Any] = answer.json()
    return body


def forecast_days(member: User, plant: Plant) -> set[date]:
    return {day for day in (TODAY, TOMORROW, AFTER) if page(member, plant, day)["result"]}


def issued(plant: Plant) -> list[MethodIssue]:
    rows = MethodIssue.objects.filter(plant=plant, status=MethodIssueStatus.ISSUED)
    return list(rows.order_by("target_date", "issued_at"))


@pytest.mark.parametrize(
    ("approved", "days", "stands_for_tomorrow"),
    [
        (at(10), {TODAY, TOMORROW}, True),
        (at(14, 50), {TODAY, TOMORROW, AFTER}, True),
        (at(20), {TOMORROW, AFTER}, False),
        (at(23, 50), {TOMORROW, AFTER}, False),
    ],
)
def test_a_new_plant_has_its_forecast_minutes_after_its_approval(
    first_day: FirstDay, approved: datetime, days: set[date], stands_for_tomorrow: bool
) -> None:
    member, _, plant = first_day.approve("new", approved)
    seed_meter_days(plant, member, FIRST, TODAY - DAY)
    first_day.run(9)

    assert forecast_days(member, plant) == days
    rows = issued(plant)
    assert {row.target_date for row in rows} == days
    assert all(approved < row.reference_at == row.slot_at <= row.issued_at for row in rows)
    assert not MethodIssue.objects.filter(of_the_morning(), plant=plant).exists()
    # A round of the day never stands at a gate that had passed when it was issued.
    stood = {
        row.target_date
        for row in rows
        if any(rounds_before((row,), plan_submission_deadline(row.target_date)))
    }
    assert stood & {TODAY, TOMORROW} == ({TOMORROW} if stands_for_tomorrow else set())

    jobs = MethodSlotJob.objects.filter(plant=plant)
    assert [job.status for job in jobs] == [SlotStatus.SUCCEEDED]
    first_day.run(4)
    assert jobs.count() == 1
    assert issued(plant) == rows
    assert first_day.alarms() == set()


def test_the_day_after_tomorrow_follows_with_todays_weather(first_day: FirstDay) -> None:
    member, _, plant = first_day.approve("new", at(11, 55))
    seed_meter_days(plant, member, FIRST, TODAY - DAY)
    first_day.run(9)
    assert forecast_days(member, plant) == {TODAY, TOMORROW}

    first_day.now = at(12, 24)
    first_day.run(8)
    assert forecast_days(member, plant) == {TODAY, TOMORROW, AFTER}


def test_readings_that_reach_the_needed_days_bring_the_forecast(first_day: FirstDay) -> None:
    member, _, plant = first_day.with_weather()
    seed_meter_days(plant, member, TODAY - 4 * DAY, TODAY - 2 * DAY)
    first_day.run(2)
    (reason,) = page(member, plant, TOMORROW)["forecast_reasons"]
    assert (reason["code"], reason["progress"]) == ("gathering_history", None)
    assert not MethodSlotJob.objects.filter(plant=plant).exists()
    first_day.now += 3 * HOUR
    assert first_day.alarms() == set()

    seed_meter_days(plant, member, FIRST, TODAY - 5 * DAY)
    first_day.run(2)
    assert TOMORROW in forecast_days(member, plant)
    assert first_day.alarms() == set()


def test_readings_that_an_outage_takes_away_are_refused_once(first_day: FirstDay) -> None:
    member, _, plant = first_day.with_weather()
    seed_meter_days(plant, member, TODAY - 9 * DAY, TODAY - DAY)

    def stopped(first: date, last: date) -> None:
        save_incident(
            Member(member),
            plant.region.tenant_id,
            plant.region_id,
            plant.pk,
            kind="inverter",
            title="All inverters",
            notes="",
            starts_at=at(0, day=first),
            ends_at=at(0, day=last + DAY),
            effect="plant_stopped",
            stations_out=[],
            available_dc_mw=None,
        )

    def told() -> tuple[str, str, int, int]:
        (reason,) = page(member, plant, TOMORROW)["forecast_reasons"]
        progress = reason["progress"]
        return (
            reason["code"],
            reason["remedy"],
            progress["meter_days"],
            progress["required_meter_days"],
        )

    stopped(TODAY - 4 * DAY, TODAY - 2 * DAY)
    first_day.run(2)
    assert told() == ("gathering_history", "production_file", 6, 7)
    jobs = MethodSlotJob.objects.filter(plant=plant)
    refused = MethodIssue.objects.filter(plant=plant, target_date=TOMORROW)
    assert (jobs.count(), refused.count()) == (1, 1)

    # Nothing new is known, so nothing is calculated again; a reading of today changes no count.
    first_day.run(3)
    assert jobs.count() == 1
    seed_meter_days(plant, member, TODAY, TODAY)
    first_day.run(2)
    assert (jobs.count(), refused.count()) == (2, 1)
    stopped(TODAY - 6 * DAY, TODAY - 6 * DAY)
    first_day.run(2)
    assert told() == ("gathering_history", "production_file", 5, 7)
    first_day.now += 3 * HOUR
    assert first_day.alarms() == set()


def test_a_plant_short_of_readings_raises_no_alarm_on_its_next_morning(
    first_day: FirstDay,
) -> None:
    member, _, plant = first_day.with_weather()
    seed_meter_days(plant, member, TODAY - 4 * DAY, TODAY - 2 * DAY)
    first_day.run(2)
    first_day.now = at(8, 40, TOMORROW)
    while first_day.now < at(12, 30, TOMORROW):
        first_day.cycle()
        first_day.now += 10 * MINUTE
    assert MethodSlotJob.objects.filter(plant=plant, slot_at=at(8, 40, TOMORROW)).exists()
    assert page(member, plant, AFTER)["forecast_reasons"][0]["code"] == "gathering_history"
    assert first_day.alarms() == set()


def test_a_moved_plant_has_its_forecast_after_the_new_approval(first_day: FirstDay) -> None:
    member, admin, plant = first_day.with_weather()
    seed_meter_days(plant, member, FIRST, TODAY - DAY)
    first_day.run(2)
    before = issued(plant)
    assert before

    region = plant.region
    change = request_location_change(
        Member(member),
        region.pk,
        region.tenant_id,
        expected_revision=region.revision,
        latitude=38.5,
        longitude=34.5,
    )
    approve_location_change(admin, change.pk, expected_revision=region.revision)
    first_day.run(2)
    assert not forecast_days(member, plant)

    approve_region(admin, region.pk, first_day.now, verified_market_code=False)
    plant = Plant.objects.select_related("region").get(pk=plant.pk)
    approved = first_day.now
    first_day.run(9)
    assert forecast_days(member, plant) == {TODAY, TOMORROW, AFTER}
    new = [row for row in issued(plant) if row not in before]
    assert all(row.reference_at > approved for row in new)
    assert {row.configuration and row.configuration.latitude for row in new} == {38.5}
    assert first_day.alarms() == set()


@pytest.mark.parametrize(
    ("way", "back"),
    [
        ("trash", at(14, 50, TODAY + 5 * DAY)),
        ("pause", at(1, 0, TODAY + 5 * DAY)),
        ("pause", at(14, 50, TODAY + DAY)),
    ],
)
def test_a_plant_that_comes_back_has_its_forecast(
    first_day: FirstDay, way: str, back: datetime
) -> None:
    member, admin, plant = first_day.with_weather()
    seed_meter_days(plant, member, FIRST, TODAY - DAY)
    first_day.run(2)
    region = plant.region
    owner = Member(member)
    if way == "trash":
        trash_region(owner, region.tenant_id, region.pk)
    else:
        decide_review(admin, region.pk, "suspend", reason="Paused")
    first_day.run(1)

    first_day.now = back
    if way == "trash":
        restore_region(owner, region.tenant_id, region.pk)
    else:
        approve_region(admin, region.pk, back, verified_market_code=False)
    first_day.run(9)
    today = back.astimezone(ISTANBUL).date()
    for day in (today, today + DAY):
        assert page(member, plant, day)["result"], day
    new = [row for row in issued(plant) if row.issued_at > back]
    assert {row.target_date for row in new} >= {today, today + DAY}
    # None is dated back to the morning at which the plant was away.
    assert all(row.reference_at > back for row in new)
    assert first_day.alarms() == set()


def away(first_day: FirstDay, admin: User, plant: Plant, back: datetime) -> None:
    decide_review(admin, plant.region_id, "suspend", reason="Paused")
    first_day.now = back
    approve_region(admin, plant.region_id, back, verified_market_code=False)


def test_a_forecast_from_before_a_pause_stays_until_the_new_one_and_counts_for_nothing(
    first_day: FirstDay,
) -> None:
    member, admin, plant = first_day.with_weather()
    seed_meter_days(plant, member, FIRST, TODAY - DAY)
    first_day.run(2)
    ahead = {TODAY, TOMORROW, AFTER}
    before = issued(plant)
    assert {row.target_date for row in before} == ahead

    back = at(15, 4)
    away(first_day, admin, plant, back)
    assert forecast_days(member, plant) == ahead
    first_day.working = False
    first_day.now = at(17, 3)
    assert first_day.alarms() == set()
    first_day.now = at(17, 4)
    assert first_day.alarms() == {"first_forecast_missing"}

    first_day.working = True
    first_day.run(2)
    new = [row for row in issued(plant) if row not in before]
    assert {row.target_date for row in new} == {TOMORROW, AFTER}
    assert all(row.reference_at > back for row in new)
    assert first_day.alarms() == set()


@pytest.mark.parametrize("queued", [at(14, 57), at(8, 40, TOMORROW)])
def test_a_job_from_before_a_pause_is_void_when_a_worker_takes_it(
    first_day: FirstDay, queued: datetime
) -> None:
    member, admin, plant = first_day.with_weather()
    seed_meter_days(plant, member, FIRST, TODAY - DAY)
    first_day.working = False
    first_day.now = queued
    first_day.cycle()
    old = MethodSlotJob.objects.get(plant=plant)
    assert (old.slot_at, old.status) == (queued, SlotStatus.PENDING)

    first_day.now += MINUTE
    back = first_day.now + 6 * MINUTE
    away(first_day, admin, plant, back)
    first_day.working = True
    first_day.run(1)
    old.refresh_from_db()
    assert (old.status, old.last_error) == (SlotStatus.STALE, "region_changed")

    first_day.now = max(first_day.now, at(9, 20, queued.astimezone(ISTANBUL).date()))
    first_day.run(2)
    rows = issued(plant)
    assert {row.target_date for row in rows} == {
        day for day in (TODAY, TOMORROW, AFTER, AFTER + DAY) if queued.date() <= day
    } - {AFTER + DAY if queued.date() == TODAY else TODAY}
    assert all(row.reference_at > back for row in rows)


def test_a_pause_during_the_calculation_voids_it(first_day: FirstDay) -> None:
    member, admin, plant = first_day.with_weather()
    seed_meter_days(plant, member, FIRST, TODAY - DAY)
    compute = runtime._compute_refresh
    back = at(14, 59)

    def interrupted(*args: Any, **kwargs: Any) -> object:
        result = compute(*args, **kwargs)
        if first_day.now < back:
            away(first_day, admin, plant, back)
        return result

    with patch.object(runtime, "_compute_refresh", side_effect=interrupted):
        first_day.run(1)
    old = MethodSlotJob.objects.get(plant=plant)
    assert (old.status, old.last_error) == (SlotStatus.STALE, "region_changed")
    assert not issued(plant)

    first_day.run(2)
    assert forecast_days(member, plant) == {TODAY, TOMORROW, AFTER}
    assert all(row.reference_at > back for row in issued(plant))


def test_a_first_round_after_midnight_reads_the_day_that_has_just_ended(
    first_day: FirstDay,
) -> None:
    member, _, plant = first_day.approve("night", at(1, 40, TOMORROW))
    seed_meter_days(plant, member, TODAY - 6 * DAY, TODAY)
    compute = runtime._compute_refresh
    read: list[object] = []

    def computed(*args: Any, **kwargs: Any) -> Any:
        result = compute(*args, **kwargs)
        read.extend(row.inputs["meter_sha256"] for row in result.rows if row.target_date == AFTER)
        return result

    with patch.object(runtime, "_compute_refresh", side_effect=computed):
        with (
            patch.object(runtime, "_publish", side_effect=SystemExit),
            pytest.raises(SystemExit),
        ):
            first_day.run(9)
        assert not issued(plant)
        first_day.now += LEASE
        first_day.run(2)
    assert MethodSlotJob.objects.filter(plant=plant).count() == 1
    assert read[0] == read[-1]

    # Today would need the readings of one day more.
    (row,) = issued(plant)
    assert row.target_date == AFTER
    assert row.diagnostics["method"]["record_days"] == 7
    assert recorded_inputs_match(row, recorded_call(row).prepare())
    first_day.now = at(3, 50, TOMORROW)
    assert first_day.alarms() == set()


def test_a_worker_lost_in_its_first_round_leaves_no_day_out_and_none_twice(
    first_day: FirstDay,
) -> None:
    member, _, plant = first_day.with_weather()
    seed_meter_days(plant, member, FIRST, TODAY - DAY)
    refresh_day = runtime._refresh_day
    done: list[date] = []

    def killed(*args: Any, **kwargs: Any) -> object:
        if done:
            raise SystemExit
        done.append(args[4])
        return refresh_day(*args, **kwargs)

    with patch.object(runtime, "_refresh_day", side_effect=killed), pytest.raises(SystemExit):
        first_day.run(2)
    assert forecast_days(member, plant) == {TOMORROW}

    first_day.now += LEASE
    first_day.run(2)
    assert forecast_days(member, plant) == {TODAY, TOMORROW, AFTER}
    assert len(issued(plant)) == 3
    assert MethodSlotJob.objects.filter(plant=plant).count() == 1


def test_two_dispatchers_open_one_first_round(first_day: FirstDay) -> None:
    member, _, plant = first_day.with_weather()
    seed_meter_days(plant, member, FIRST, TODAY - DAY)
    first_day.now += MINUTE
    both = Barrier(2)

    def together(*args: Any, **kwargs: Any) -> object:
        due = due_refreshes(*args, **kwargs)
        both.wait(timeout=20)
        return due

    def dispatch() -> str:
        try:
            return dict(phases(first_day.actors, first_day.now))["method"]().error
        finally:
            connections.close_all()

    with (
        patch.object(scheduler, "due_refreshes", side_effect=together),
        ThreadPoolExecutor(2) as pool,
    ):
        errors = [run.result(timeout=30) for run in [pool.submit(dispatch) for _ in range(2)]]
    assert errors == ["", ""]
    assert MethodSlotJob.objects.filter(plant=plant).count() == 1


def test_a_day_whose_last_light_passes_meanwhile_gets_no_first_forecast(
    first_day: FirstDay,
) -> None:
    member, _, plant = first_day.with_weather()
    seed_meter_days(plant, member, FIRST, TODAY - DAY)
    # The last hour of light begins at 17:00, and a round reaches hours half an hour ahead.
    first_day.now = at(16, 27)
    compute = runtime._compute_refresh
    calculated: list[date] = []

    def slow(*args: Any, **kwargs: Any) -> object:
        result = compute(*args, **kwargs)
        calculated.append(args[4])
        if args[4] == TODAY:
            first_day.now = at(16, 31)
        return result

    with patch.object(runtime, "_compute_refresh", side_effect=slow):
        first_day.run(1)
    assert TODAY in calculated
    assert forecast_days(member, plant) == {TOMORROW, AFTER}


def _transport(
    answer: Callable[[], httpx.Response | None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The weather source as it is, but for the requests that `answer` answers."""
    ask = vars(fetch)["open_client"]

    def open_answered(transport: httpx.BaseTransport | None, **hooks: Any) -> httpx.Client:
        client = ask(transport, **hooks)

        def handle(request: httpx.Request) -> httpx.Response:
            if (given := answer()) is not None:
                return given
            passed_on: httpx.Response = client._transport.handle_request(request)
            return passed_on

        return open_client(httpx.MockTransport(handle), **hooks)

    monkeypatch.setattr(fetch, "open_client", open_answered)


def test_a_weather_source_that_fails_midway_holds_the_forecast_for_an_hour_at_most(
    first_day: FirstDay, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = 0

    def answer() -> httpx.Response | None:
        nonlocal asked
        asked += 1
        return httpx.Response(503) if asked > 110 else None

    _transport(answer, monkeypatch)
    member, _, plant = first_day.approve("cut", at(14, 50))
    seed_meter_days(plant, member, FIRST, TODAY - DAY)
    first_day.run(10)
    assert WeatherFeed.objects.get().entry_complete_at is None
    assert not MethodSlotJob.objects.filter(plant=plant).exists()

    first_day.now = at(15, 49)
    first_day.run(3)
    assert TOMORROW in forecast_days(member, plant)


def test_a_ready_plant_without_a_forecast_raises_one_alarm_until_it_has_one(
    first_day: FirstDay,
) -> None:
    member, _, plant = first_day.with_weather()
    owner, _, waiting = first_day.approve("no-readings", first_day.now)
    first_day.run(1)
    seed_meter_days(plant, member, FIRST, TODAY - DAY)
    first_day.working = False
    first_day.now = at(16, 50)
    assert first_day.alarms() == set()

    first_day.now = at(17)
    assert first_day.alarms() == {"first_forecast_missing"}

    def listing(issue: str = "first_forecast_missing") -> str:
        console, _ = verified_admin()
        return console.get("/admin/plants/", {"issue": issue}).content.decode()

    assert "No forecast has been tried yet." in listing()
    assert waiting.name not in listing()
    assert waiting.name in listing("plants_not_forecast_yet")
    (reason,) = page(owner, waiting, TOMORROW)["forecast_reasons"]
    assert reason["code"] == "no_production_data"

    # A round that fails takes nothing away from the alarm.
    first_day.working = True
    with patch.object(runtime, "_compute_refresh", side_effect=ValueError):
        first_day.run_until(MethodSlotJob.objects.filter(status=SlotStatus.FAILED).exists, LEASE)
    assert first_day.alarms() == {"first_forecast_missing"}
    assert "the forecast could not be calculated." in listing()

    seed_meter_days(plant, member, TODAY, TODAY)
    first_day.run(2)
    assert TOMORROW in forecast_days(member, plant)
    assert first_day.alarms() == set()


def test_weather_that_never_comes_to_a_ready_plant_raises_the_alarm(
    first_day: FirstDay, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = True
    _transport(lambda: httpx.Response(503) if out else None, monkeypatch)
    member, _, plant = first_day.approve("dry", at(14, 50))
    seed_meter_days(plant, member, FIRST, TODAY - DAY)
    owner, _, short = first_day.approve("dry-short", at(14, 50))
    seed_meter_days(short, owner, TODAY - 3 * DAY, TODAY - DAY)
    owner, _, hourly = first_day.approve("dry-hourly", at(14, 50))
    seed_meter_days(hourly, owner, TODAY - 7 * DAY, TODAY - DAY)
    noon = {at(12, day=TODAY - ago * DAY) for ago in range(1, 8)}
    ProductionObservation.objects.filter(plant=hourly).exclude(starts_at__in=noon).delete()
    first_day.run(3)
    assert first_day.alarms() == set()
    first_day.now = at(16, 51)
    assert first_day.alarms() == {"first_forecast_missing"}
    assert regions_without_their_first_forecast(first_day.now) == (plant.region_id,)

    # The weather that comes at last ends nothing yet, only the forecast does.
    out = False
    first_day.run_until(PlantMethodFacts.objects.filter(plant=plant).exists)
    assert not issued(plant)
    assert first_day.alarms() == {"first_forecast_missing"}
    first_day.run_until(lambda: bool(issued(plant)))
    assert first_day.alarms() == set()


def test_a_pause_begins_the_two_hours_of_the_alarm_again(
    first_day: FirstDay, monkeypatch: pytest.MonkeyPatch
) -> None:
    _transport(lambda: httpx.Response(503), monkeypatch)
    member, admin, plant = first_day.approve("dry", at(15, 7))
    seed_meter_days(plant, member, FIRST, TODAY - DAY)
    first_day.now = at(15, 8)
    away(first_day, admin, plant, at(17, 19))
    first_day.now = at(19, 18)
    assert first_day.alarms() == set()
    first_day.now = at(19, 19)
    assert first_day.alarms() == {"first_forecast_missing"}


def test_a_forecast_of_today_alone_ends_no_alarm(first_day: FirstDay) -> None:
    member, _, plant = first_day.with_weather()
    seed_meter_days(plant, member, FIRST, TODAY - DAY)
    compute = runtime._compute_refresh

    def only_today(*args: Any, **kwargs: Any) -> object:
        if args[4] != TODAY:
            raise ValueError
        return compute(*args, **kwargs)

    with patch.object(runtime, "_compute_refresh", side_effect=only_today):
        first_day.run_until(MethodSlotJob.objects.filter(status=SlotStatus.FAILED).exists, LEASE)
    assert forecast_days(member, plant) == {TODAY}
    first_day.now = at(17)
    assert first_day.alarms() == {"first_forecast_missing"}
    first_day.now = at(9, 1, TOMORROW)
    assert first_day.alarms() == {"tomorrow_missing"}

    first_day.now = at(17)
    seed_meter_days(plant, member, TODAY, TODAY)
    first_day.run(2)
    assert TOMORROW in forecast_days(member, plant)
    assert first_day.alarms() == set()


def test_plants_short_of_readings_are_counted_together(first_day: FirstDay) -> None:
    def short(label: str) -> None:
        member, _, plant = first_day.approve(label, first_day.now)
        seed_meter_days(plant, member, TODAY - 3 * DAY, TODAY - DAY)

    def queries(of: Callable[[], object]) -> int:
        reset_queries()
        with CaptureQueriesContext(connection) as captured:
            of()
        return len(captured)

    first_day.with_weather()
    later = at(18)
    read = (
        lambda: delivery_health(later),
        lambda: due_refreshes(morning_of(later), later),
    )
    short("one")
    for_one = [queries(of) for of in read]
    for label in ("two", "three", "four"):
        short(label)
    assert [queries(of) for of in read] == for_one


class SunnyMarket(MarketServer):
    """A market platform that has the hourly readings of every day it is asked for."""

    def respond(self, request: httpx.Request) -> httpx.Response:
        endpoint = str(request.url).rsplit("/", 1)[-1]
        if endpoint != "realtime-generation":
            return super().respond(request)
        self.calls.append(endpoint)
        asked = json.loads(request.content)
        first, last = (datetime.fromisoformat(asked[end]) for end in ("startDate", "endDate"))
        hours = [first + hour * HOUR for hour in range((last - first) // HOUR + 1)]
        rows = [
            {
                "date": hour.isoformat(),
                "hour": f"{hour:%H:%M}",
                "total": (mwh := round(80 * _light(hour) / 1000, 3)),
                "sun": mwh,
            }
            for hour in hours
        ]
        page = {"number": 1, "size": asked["page"]["size"], "total": len(rows)}
        return httpx.Response(200, json={"items": rows, "page": page})


def _market(first_day: FirstDay, monkeypatch: pytest.MonkeyPatch) -> SunnyMarket:
    leave_out_prices(monkeypatch)
    shorten_meter_history(monkeypatch, days=12, months=1)
    monkeypatch.setattr(FrozenMarketDateTime, "clock", first_day, raising=False)
    monkeypatch.setattr(epias, "datetime", FrozenMarketDateTime)
    server = SunnyMarket()
    http = httpx.Client(transport=httpx.MockTransport(server.respond))
    provider = EpiasClient(http, username=USERNAME, password=PASSWORD)
    monkeypatch.setattr(market_client, "_cached_client", lambda: provider)
    return server


def test_a_registered_plant_goes_all_its_way_with_one_approval(
    first_day: FirstDay, monkeypatch: pytest.MonkeyPatch
) -> None:
    _market(first_day, monkeypatch)
    # The weather centres are silent here, and twelve days of readings stand for sixty.
    monkeypatch.setattr(renewal_inputs, "missing_history_points", lambda _now, _points: set())
    monkeypatch.setattr(retrospective, "PRODUCTION_DAYS_NEEDED", 8)
    first_day.now = at(14)
    system = make_system()
    client = Client()
    client.force_login(system.member)
    registered = client.post(
        f"/api/tenants/{system.tenant.pk}/sites/",
        {
            "name": "Whole way",
            "latitude": 39.0,
            "longitude": 35.0,
            "mount_card": "ground_fixed",
            "direction": "south",
            "dc_capacity_mw": 100,
            "permitted_power_mw": 80,
            "production_start": FIRST.isoformat(),
            "licence_choice": "licensed",
            "seller": "self",
            "site_equipment": "none",
            "eic": PLANT_CODE,
            "eic_registered_name": "Plant 788",
        },
        content_type="application/json",
    )
    assert registered.status_code == 201, registered.content
    plant = Plant.objects.select_related("region").get(pk=registered.json()["plant"]["id"])
    first_day.run(4)
    code = reviewed_market_code(plant)
    assert code is not None

    approve_region(system.admin, plant.region_id, first_day.now, verified_market_code=code)
    first_day.run(24)
    assert EpiasConnection.objects.get(plant=plant).enabled
    assert forecast_days(system.member, plant) == {TODAY, TOMORROW, AFTER}

    yesterday = TODAY - DAY
    for _ in range(6):
        if not recalculated_issues(plant.pk, yesterday, yesterday, TODAY, known_by=first_day.now):
            first_day.run(5)
    assert recalculated_issues(plant.pk, yesterday, yesterday, TODAY, known_by=first_day.now)
    plant.refresh_from_db()
    assert plant.stops_unjudged_since is None
    assert first_day.alarms() == set()


def _stop_days(member: User, plant: Plant, first: date, last: date) -> None:
    save_incident(
        Member(member),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        kind="inverter",
        title="All inverters",
        notes="",
        starts_at=at(0, day=first),
        ends_at=at(0, day=last + DAY),
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )


def _set_storage(member: User, plant: Plant, *, present: bool) -> None:
    revision, rows = plant_capacity(plant)
    save_capacity(
        Member(member),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        revision,
        Correct(replace(rows[0], storage=StorageSpec(present=present))),
    )


def test_a_plant_approved_before_midnight_is_judged_by_the_next_days_tomorrow(
    first_day: FirstDay,
) -> None:
    member, _, plant = first_day.approve("six-then-seven", at(23, 50))
    seed_meter_days(plant, member, TODAY - 6 * DAY, TODAY)
    first_day.run(18)
    assert {row.target_date for row in issued(plant)} == {AFTER}

    first_day.now = at(1, 55, TOMORROW)
    assert first_day.alarms() == set()
    first_day.now = at(2, 10, TOMORROW)
    assert first_day.alarms() == set()

    # Conversely, issuing today after midnight while real tomorrow fails must still ring.
    other_member, _, other = first_day.approve("tomorrow-fails", at(23, 50))
    first_day.run(2)
    first_day.now = at(0, 1, TOMORROW)
    seed_meter_days(other, other_member, TODAY - 9 * DAY, TODAY)
    compute = runtime._compute_refresh

    def fail_after(*args: Any, **kwargs: Any) -> object:
        if args[4] == AFTER:
            raise ValueError
        return compute(*args, **kwargs)

    with patch.object(runtime, "_compute_refresh", side_effect=fail_after):
        first_day.run_until(
            lambda: MethodSlotJob.objects.filter(plant=other, status=SlotStatus.FAILED).exists(),
            LEASE,
        )
    assert {row.target_date for row in issued(other)} == {TOMORROW}
    first_day.now = at(2, 10, TOMORROW)
    assert regions_without_their_first_forecast(first_day.now) == (other.region_id,)
    assert first_day.alarms() == {"first_forecast_missing"}


def test_an_outage_short_plant_is_silent_before_facts_are_two_hours_old(
    first_day: FirstDay,
) -> None:
    member, _, plant = first_day.approve("outage-short", at(10, 0))
    seed_meter_days(plant, member, TODAY - 9 * DAY, TODAY - DAY)
    _stop_days(member, plant, TODAY - 4 * DAY, TODAY - 2 * DAY)
    first_day.now = at(10, 2)
    first_day.run(8)
    facts = PlantMethodFacts.objects.get(plant=plant)
    assert facts.recorded_at > at(10, 1)
    assert MethodIssue.objects.filter(
        plant=plant, target_date=TOMORROW, status=MethodIssueStatus.SHORT_METER_HISTORY
    ).exists()

    first_day.now = at(12, 1)
    assert first_day.alarms() == set()
    first_day.now = at(15, 0)
    assert first_day.alarms() == set()


def test_fixing_an_uncomputable_layout_starts_the_two_hour_grace(
    first_day: FirstDay,
) -> None:
    member, _, plant = first_day.approve("uncomputable", at(10, 0))
    _set_storage(member, plant, present=True)
    seed_meter_days(plant, member, FIRST, TODAY - DAY)
    first_day.now = at(12, 30)
    assert first_day.alarms() == set()

    first_day.now = at(13, 0)
    _set_storage(member, plant, present=False)
    first_day.working = False
    first_day.now = at(13, 1)
    assert first_day.alarms() == set()

    first_day.now = at(15, 0)
    assert not MethodSlotJob.objects.filter(plant=plant).exists()
    assert first_day.alarms() == {"first_forecast_missing"}


def test_five_hundred_plants_check_without_slow_queries(first_day: FirstDay) -> None:
    approved = at(10, 0)
    first_day.now = approved
    member, admin, overdue = first_day.approve("overdue", approved)
    seed_meter_days(overdue, member, FIRST, TODAY - DAY)
    tenant = overdue.region.tenant

    regions = Region.objects.bulk_create(
        Region(
            tenant=tenant,
            name=f"Scale {i}",
            latitude=39.0 + (i % 20) * 0.01,
            longitude=35.0 + (i // 20) * 0.01,
            timezone=ISTANBUL.key,
            status=RegionStatus.APPROVED,
            approved_revision=1,
            approved_at=approved,
        )
        for i in range(1, 500)
    )
    AuditEvent.objects.bulk_create(
        AuditEvent(region=region, actor=admin, action=AuditAction.REGION_APPROVED, revision=1)
        for region in regions
    )
    plants = Plant.objects.bulk_create(
        Plant(region=region, name=f"Scale plant {i}") for i, region in enumerate(regions)
    )
    configs = PlantConfiguration.objects.bulk_create(
        PlantConfiguration(
            plant=plant,
            region=plant.region,
            revision=1,
            region_revision=1,
            latitude=plant.region.latitude,
            longitude=plant.region.longitude,
            timezone=ISTANBUL.key,
            production_start=FIRST,
            measurement_basis=MeasurementBasis.NET_EXPORT,
            created_by=member,
        )
        for plant in plants
    )
    for plant, config in zip(plants, configs, strict=True):
        plant.current_configuration = config
    Plant.objects.bulk_update(plants, ["current_configuration"])
    capacities = PlantCapacity.objects.bulk_create(
        PlantCapacity(
            plant=plant,
            revision=1,
            recorded_at=approved,
            actor=member,
            origin=CapacityOrigin.WORKSPACE,
        )
        for plant in plants
    )
    with transaction.atomic():
        rows = PlantCapacityRow.objects.bulk_create(
            PlantCapacityRow(
                capacity=capacity,
                entry=1,
                first_day=FIRST,
                export_limit_mw=80.0,
                dc_capacity_mw=100.0,
            )
            for capacity in capacities
        )
        PlantCapacityArray.objects.bulk_create(
            PlantCapacityArray(
                row=row,
                position=1,
                dc_share=Decimal("1"),
                placement=ArrayPlacement.GROUND,
                mount=MountKind.SINGLE_AXIS,
                axis_azimuth=180.0,
                gcr=0.45,
                max_angle=55.0,
                backtrack=True,
                gamma_pdc=-0.0035,
                thermal_class=ThermalClass.FREESTANDING,
            )
            for row in rows
        )
    facts = PlantMethodFacts.objects.bulk_create(
        PlantMethodFacts(
            plant=plant,
            revision=1,
            altitude_m=1000.0,
            latitude=plant.region.latitude,
            longitude=plant.region.longitude,
            history_from=FIRST,
            recorded_at=approved,
            actor=admin,
            reason="Scale seed",
        )
        for plant in plants
    )
    # 450 already have tomorrow's forecast; 49 are short of readings (3 days).
    MethodIssue.objects.bulk_create(
        MethodIssue(
            plant=plant,
            capacity=capacity,
            configuration=config,
            facts=fact,
            version="v1",
            slot_at=at(10, 5),
            reference_at=at(10, 5),
            target_date=TOMORROW,
            cutoff_at=at(10, 5),
            issued_at=at(10, 5),
            mode="paid",
            origin=MethodIssueOrigin.LIVE,
            status=MethodIssueStatus.ISSUED,
            payloads={},
            outage_scenarios={},
            steps=[],
        )
        for plant, capacity, config, fact in zip(
            plants[:450], capacities[:450], configs[:450], facts[:450], strict=True
        )
    )
    ProductionObservation.objects.bulk_create(
        ProductionObservation(
            plant=plant,
            configuration=config,
            measurement_basis=MeasurementBasis.NET_EXPORT,
            starts_at=at(hour, day=TODAY - ago * DAY),
            ends_at=at(hour, day=TODAY - ago * DAY) + HOUR,
            energy_mwh=Decimal("10"),
            source="scale",
            recorded_by=member,
        )
        for plant, config in zip(plants[450:], configs[450:], strict=True)
        for ago in range(1, 4)
        for hour in range(8, 16)
    )

    first_day.now = at(12, 1)
    reset_queries()
    started = perf_counter()
    with CaptureQueriesContext(connection) as captured:
        found = regions_without_their_first_forecast(first_day.now)
    elapsed = perf_counter() - started
    assert found == (overdue.region_id,)
    assert len(captured) <= 25, len(captured)
    assert max(float(query["time"]) for query in captured) < SLOW_SECONDS
    assert elapsed < 2.0, f"{elapsed:.3f}s ({len(captured)} queries)"
