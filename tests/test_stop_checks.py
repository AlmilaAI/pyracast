from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from threading import Barrier, Event
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import User
from django.db import connections, transaction
from django.test import Client
from django.utils import timezone
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership
from pyracast.background.failures import ItemsFailedError
from pyracast.change_requests.operations import approve_request, submit_incident
from pyracast.change_requests.queries import request_detail
from pyracast.errors import ConflictError, ErrorCode
from pyracast.incidents.evidence import select_incidents
from pyracast.incidents.models import IncidentRevision, OpenLossAnswer, PlantIncident
from pyracast.incidents.open_losses import (
    open_loss_prompts_known_at,
    open_loss_states_for_incidents,
)
from pyracast.incidents.operations import (
    INCIDENT_VALUES,
    StaleIncidentError,
    finish_incident,
    record_open_loss_answer,
    save_incident,
)
from pyracast.incidents.stop_readings import (
    AfterEnd,
    DaylightHour,
    Output,
    read_after_end,
    read_stop,
)
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts import open_stop_runtime
from pyracast.method_forecasts.open_stop_runtime import check_open_stops
from pyracast.orchestration import dispatcher
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import register_actors
from pyracast.plants.capacity import (
    OtherGenerationSpec,
    StorageSpec,
    Values,
    capacity_rows,
    current_capacity,
)
from pyracast.plants.models import Plant
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.production_changes import ProductionChange
from pyracast.plants.stop_checks import open_stop_check_due, readings_arrived
from pyracast.trash import trash_region
from tests.support.domain import make_system
from tests.support.meter_periods import job_for, snapshot_of
from tests.support.method_issues import enrol_capacity
from tests.support.outage_records import record_outage
from tests.support.production_changes import edit, provider, revert_token, write
from tests.support.provisional_measurements import hourly_readings

pytestmark = pytest.mark.django_db(transaction=True)

ISTANBUL = "Europe/Istanbul"
MONDAY, TUESDAY, WEDNESDAY = date(2026, 11, 2), date(2026, 11, 3), date(2026, 11, 4)
PRODUCING_MWH, IDLE_MWH = 20.0, 0.0


class Site:
    """An approved plant whose clock the test moves."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, zone: str = ISTANBUL) -> None:
        self._monkeypatch = monkeypatch
        self.zone = zone
        self.clock(self.at(date(2026, 10, 1), 12))
        self.system = make_system(approved=True)
        region = self.system.region
        region.timezone = zone
        region.save(update_fields=["timezone"])
        self.plant = create_plant(
            Member(self.system.member),
            self.system.tenant.pk,
            region.pk,
            PlantParameters(production_start=date(2026, 10, 1), name="Plant"),
            Values(100, 130),
        )

    def clock(self, moment: datetime) -> None:
        self._monkeypatch.setattr(timezone, "now", lambda: moment)

    def at(self, day: date, hour: int, minute: int = 0) -> datetime:
        return datetime(day.year, day.month, day.day, hour, minute, tzinfo=ZoneInfo(self.zone))

    def stop(self, starts_at: datetime, recorded_at: datetime | None = None) -> PlantIncident:
        self.clock(recorded_at or starts_at + timedelta(minutes=5))
        return record_outage(self.system, self.plant, starts_at, None, "plant_stopped")

    def plan(self, starts_at: datetime, ends_at: datetime) -> PlantIncident:
        return record_outage(self.system, self.plant, starts_at, ends_at, "plant_stopped")

    def readings(
        self, day: date, hours: dict[int, float], *, minutes: int = 60, quality: str = "valid"
    ) -> list[ProductionChange]:
        midnight = local_day_bounds(day, self.zone)[0]
        step = timedelta(minutes=minutes)
        return [
            edit(
                midnight + timedelta(hours=hour) + index * step,
                energy * minutes / 60,
                minutes=minutes,
                quality=quality,
            )
            for hour, energy in hours.items()
            for index in range(60 // minutes)
        ]

    def measure(self, day: date, hours: dict[int, float], **options: Any) -> None:
        write(self.system, self.plant, self.readings(day, hours, **options))

    def next_check(self) -> datetime | None:
        return Plant.objects.get(pk=self.plant.pk).next_stop_check_at

    def check(self) -> None:
        check_open_stops(timezone.now())

    def edit(self, row: PlantIncident, **values: Any) -> PlantIncident:
        row.refresh_from_db()
        current = {
            name: getattr(row, name)
            for name in (
                "kind",
                "title",
                "notes",
                "starts_at",
                "ends_at",
                "effect",
                "stations_out",
                "available_dc_mw",
            )
        }
        return save_incident(
            Member(self.system.member),
            self.system.tenant.pk,
            self.system.region.pk,
            self.plant.pk,
            incident_id=row.pk,
            expected_revision=values.pop("expected_revision", row.revision),
            **(current | values),
        )

    def url(self) -> str:
        return (
            f"/api/tenants/{self.system.tenant.pk}/regions/{self.system.region.pk}"
            f"/plants/{self.plant.pk}/outages/"
        )

    def client(self) -> Client:
        client = Client()
        client.force_login(self.system.member)
        return client

    def question(self, row: PlantIncident) -> str | None:
        row.refresh_from_db()
        state = open_loss_states_for_incidents(self.plant, [row], timezone.now())[row.pk]
        return None if state.kind is None else state.kind.value


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> Site:
    return Site(monkeypatch)


@contextmanager
def only_later_checks() -> Iterator[None]:
    """The check after a write is lost, as when its process ends or its locks are taken."""
    receivers, open_stop_check_due.receivers = open_stop_check_due.receivers, []
    try:
        yield
    finally:
        open_stop_check_due.receivers = receivers


def day_hours(first: int, last: int, energy: float) -> dict[int, float]:
    return dict.fromkeys(range(first, last), energy)


def assert_open(row: PlantIncident) -> None:
    row.refresh_from_db()
    assert row.ends_at is None


def test_resumed_production_ends_the_stop_at_its_first_hour(site: Site) -> None:
    row = site.stop(site.at(MONDAY, 10))
    site.clock(site.at(WEDNESDAY, 9))
    site.measure(MONDAY, day_hours(8, 10, PRODUCING_MWH) | day_hours(10, 16, IDLE_MWH))
    site.measure(TUESDAY, day_hours(8, 11, IDLE_MWH) | day_hours(11, 16, PRODUCING_MWH))
    before = timezone.now() - timedelta(seconds=1)

    row.refresh_from_db()
    assert row.ends_at == site.at(TUESDAY, 11)
    assert (row.ended_from_production, row.updated_by, row.revision) == (True, None, 2)
    revisions = list(IncidentRevision.objects.filter(incident=row).order_by("revision"))
    assert [revision.actor for revision in revisions] == [site.system.member, None]
    assert revisions[1].snapshot["ended_from_production"] is True
    window = (site.at(WEDNESDAY, 0), site.at(WEDNESDAY, 23))
    assert [r.ends_at for r in select_incidents(site.plant.pk, *window, before)] == [None]
    assert select_incidents(site.plant.pk, *window, timezone.now()) == ()
    plant = Plant.objects.get(pk=site.plant.pk)
    assert plant.forecast_incident_revision_id == revisions[1].pk
    assert plant.forecast_updates_dirty_since is not None
    listed = site.client().get(site.url()).json()["results"][0]
    assert (listed["status"], listed["ended_from_production"]) == ("resolved", True)

    site.check()
    assert site.next_check() is None
    site.measure(WEDNESDAY, {8: PRODUCING_MWH})
    assert site.next_check() is None


@pytest.mark.parametrize(
    "tuesday",
    [
        pytest.param({9: PRODUCING_MWH}, id="one hour"),
        pytest.param({9: PRODUCING_MWH, 11: PRODUCING_MWH}, id="hours apart"),
        pytest.param(day_hours(9, 12, 2.6), id="two percent of the AC capacity"),
        pytest.param({5: PRODUCING_MWH, 6: PRODUCING_MWH, 7: PRODUCING_MWH}, id="dawn"),
        pytest.param({16: PRODUCING_MWH, 17: PRODUCING_MWH, 18: PRODUCING_MWH}, id="dusk"),
        pytest.param({22: PRODUCING_MWH, 23: PRODUCING_MWH}, id="night"),
        pytest.param({}, id="no reading"),
    ],
)
def test_anything_less_than_two_daylight_hours_keeps_the_stop(
    site: Site, tuesday: dict[int, float]
) -> None:
    row = site.stop(site.at(MONDAY, 10))
    site.clock(site.at(WEDNESDAY, 9))
    site.measure(MONDAY, day_hours(10, 16, IDLE_MWH))
    if tuesday:
        site.measure(TUESDAY, tuesday)

    site.check()

    assert_open(row)
    assert site.next_check() == site.at(WEDNESDAY + timedelta(days=1), 9)


def test_production_just_above_two_percent_ends_the_stop(site: Site) -> None:
    row = site.stop(site.at(MONDAY, 10))
    site.clock(site.at(WEDNESDAY, 9))
    site.measure(TUESDAY, day_hours(9, 11, 2.61))
    site.check()
    row.refresh_from_db()
    assert row.ends_at == site.at(TUESDAY, 9)


def test_invalid_and_corrected_values_never_end_a_stop(site: Site) -> None:
    row = site.stop(site.at(MONDAY, 10))
    site.clock(site.at(WEDNESDAY, 9))
    site.measure(TUESDAY, day_hours(9, 11, PRODUCING_MWH), quality="invalid")
    site.measure(TUESDAY, day_hours(12, 14, IDLE_MWH))
    heads = {
        observation.starts_at: observation.pk
        for observation in site.plant.productionobservation_set.filter(is_current=True)
    }
    write(
        site.system,
        site.plant,
        [
            edit(start, PRODUCING_MWH, revision_id=heads[start])
            for start in (site.at(TUESDAY, 12), site.at(TUESDAY, 13))
        ],
    )

    site.check()

    assert_open(row)


def remove(site: Site, observations: dict[datetime, int]) -> None:
    write(
        site.system,
        site.plant,
        [
            edit(
                start,
                revision_id=pk,
                action="revert",
                expected_revert_token=revert_token(site.plant, start),
            )
            for start, pk in observations.items()
        ],
    )


def test_quarter_hours_that_replaced_a_measured_standstill_end_nothing(site: Site) -> None:
    row = site.stop(site.at(MONDAY, 10))
    site.clock(site.at(WEDNESDAY, 9))
    hours = [site.at(TUESDAY, 9), site.at(TUESDAY, 10)]
    saved = write(site.system, site.plant, [edit(start, IDLE_MWH) for start in hours])
    remove(site, dict(zip(hours, saved["ids"], strict=True)))
    site.measure(TUESDAY, day_hours(9, 11, PRODUCING_MWH), minutes=15)
    assert_open(row)
    site.measure(TUESDAY, day_hours(11, 13, PRODUCING_MWH), minutes=15)
    row.refresh_from_db()
    assert row.ends_at == site.at(TUESDAY, 11)


@pytest.mark.parametrize(("first", "ends"), [("0", False), ("20", True)])
def test_a_standstill_the_meter_republished_as_production_ends_nothing(
    site: Site, first: str, ends: bool
) -> None:
    row = site.stop(site.at(MONDAY, 10))
    now = site.at(WEDNESDAY, 9)
    site.clock(now)
    connection = provider(site.system, site.plant)
    configuration = site.plant.current_configuration
    assert configuration is not None
    for energy, at in ((first, now - timedelta(hours=1)), ("21", now)):
        job = job_for(connection, configuration, "realtime_generation", TUESDAY, at)
        values: list[str | None] = [energy if 9 <= hour < 16 else "0" for hour in range(24)]
        snapshot_of(job, TUESDAY, at, readings=hourly_readings(values, TUESDAY))
    readings_arrived(site.plant.pk, site.at(TUESDAY, 0), timezone.now())
    row.refresh_from_db()
    assert row.ends_at == (site.at(TUESDAY, 9) if ends else None)


@pytest.mark.parametrize(
    ("dc_mw", "ac_mw", "energy", "ends"),
    [(80, 100, 1.8, False), (80, 100, 2.1, True), (130, None, 2.5, False), (130, None, 2.7, True)],
)
def test_the_threshold_follows_the_ac_capacity_or_else_the_panels(
    site: Site, dc_mw: float, ac_mw: float | None, energy: float, ends: bool
) -> None:
    row = site.stop(site.at(MONDAY, 10))
    installed = capacity_rows(current_capacity(site.plant.pk))[0]
    changed = replace(installed, dc_capacity_mw=dc_mw, inverter_capacity_mw=ac_mw)
    enrol_capacity(site.plant, site.system.admin, timezone.now(), (changed,))
    site.clock(site.at(WEDNESDAY, 9))
    site.measure(TUESDAY, day_hours(9, 11, energy))
    row.refresh_from_db()
    assert (row.ends_at is not None) is ends


def test_quarter_hours_count_as_whole_hours_only(site: Site) -> None:
    row = site.stop(site.at(MONDAY, 10))
    site.clock(site.at(WEDNESDAY, 9))
    quarters = site.readings(TUESDAY, day_hours(9, 13, PRODUCING_MWH), minutes=15)
    # The hour from 10:00 misses its second quarter, so the first whole pair starts at 11:00.
    write(site.system, site.plant, quarters[:5] + quarters[6:])
    site.check()
    row.refresh_from_db()
    assert row.ends_at == site.at(TUESDAY, 11)


@pytest.mark.parametrize(
    ("change_day", "offset"),
    [(date(2026, 10, 25), 25), (date(2027, 3, 28), 23)],
    ids=["clocks back", "clocks forward"],
)
def test_a_clock_change_abroad_keeps_the_hours_whole(
    monkeypatch: pytest.MonkeyPatch, change_day: date, offset: int
) -> None:
    site = Site(monkeypatch, "Europe/Berlin")
    start, end = local_day_bounds(change_day, site.zone)
    assert end - start == timedelta(hours=offset)
    row = site.stop(start - timedelta(hours=12))
    site.clock(end + timedelta(hours=9))
    resumed_at = datetime(change_day.year, change_day.month, change_day.day, 8, tzinfo=UTC)
    write(
        site.system,
        site.plant,
        [
            edit(resumed_at + timedelta(hours=index), energy)
            for index, energy in ((-2, IDLE_MWH), (-1, IDLE_MWH), (0, 20.0), (1, 20.0))
        ],
    )
    site.check()
    row.refresh_from_db()
    assert row.ends_at == resumed_at


@pytest.mark.parametrize("files", [1, 2])
def test_a_later_standstill_does_not_take_the_end_back_however_the_readings_arrive(
    site: Site, files: int
) -> None:
    row = site.stop(site.at(MONDAY, 10))
    site.clock(site.at(WEDNESDAY, 9))
    produced, stood = day_hours(9, 12, PRODUCING_MWH), day_hours(12, 16, IDLE_MWH)
    for hours in [produced | stood] if files == 1 else [produced, stood]:
        site.measure(TUESDAY, hours)
    row.refresh_from_db()
    assert row.ends_at == site.at(TUESDAY, 9)


def test_readings_that_show_the_standstill_rest_the_question(site: Site) -> None:
    row = site.stop(site.at(MONDAY, 10))
    assert site.question(row) is None
    site.clock(site.at(TUESDAY, 9))
    assert site.question(row) == "still_so"
    site.measure(MONDAY, day_hours(10, 16, IDLE_MWH))
    site.check()
    assert site.question(row) is None
    answer = OpenLossAnswer.objects.get()
    assert (answer.actor, answer.answered_on) == (None, MONDAY)

    site.measure(MONDAY, day_hours(8, 10, PRODUCING_MWH))
    site.check()
    assert OpenLossAnswer.objects.count() == 1
    site.clock(site.at(MONDAY + timedelta(days=7), 9))
    assert site.question(row) == "still_so"


@pytest.mark.parametrize("minutes", [15, 60])
def test_a_small_constant_reading_shows_the_standstill(site: Site, minutes: int) -> None:
    row = site.stop(site.at(MONDAY, 12))
    site.clock(site.at(WEDNESDAY, 9))
    site.measure(MONDAY, day_hours(9, 16, 0.4), minutes=minutes)
    site.check()
    assert_open(row)
    assert site.question(row) is None

    site.measure(TUESDAY, day_hours(9, 11, 0.4) | day_hours(11, 16, PRODUCING_MWH), minutes=minutes)
    site.check()
    row.refresh_from_db()
    assert row.ends_at == site.at(TUESDAY, 11)


@pytest.mark.parametrize(
    "monday",
    [
        pytest.param(day_hours(10, 16, 0.65), id="half a percent of the AC capacity"),
        pytest.param({10: 0.1, 11: 0.2, 12: 0.3, 13: 0.2}, id="small but changing"),
        pytest.param({9: 0.4, 10: 0.4, 11: 0.3}, id="constant until the stop began"),
        pytest.param({6: 0.4, 7: 0.4, 17: 0.4, 18: 0.4}, id="dawn and dusk"),
    ],
)
def test_other_low_readings_show_no_standstill(site: Site, monday: dict[int, float]) -> None:
    row = site.stop(site.at(MONDAY, 10))
    site.clock(site.at(TUESDAY, 9))
    site.measure(MONDAY, monday)
    site.check()
    assert_open(row)
    assert site.question(row) == "still_so"


def test_hours_with_equal_sums_of_changing_quarters_show_no_standstill(site: Site) -> None:
    row = site.stop(site.at(MONDAY, 10))
    site.clock(site.at(TUESDAY, 9))
    quarters = [0.0, 0.05, 0.1, 0.15, 0.15, 0.1, 0.05, 0.0]
    readings = [
        edit(site.at(MONDAY, 11) + index * timedelta(minutes=15), energy, minutes=15)
        for index, energy in enumerate(quarters)
    ]
    write(site.system, site.plant, readings)
    site.check()
    assert_open(row)
    assert site.question(row) == "still_so"


def test_without_readings_the_plant_is_asked_and_its_answer_rests_the_question(
    site: Site,
) -> None:
    row = site.stop(site.at(MONDAY, 10))
    site.clock(site.at(TUESDAY, 9))
    site.check()
    client = site.client()
    listed = client.get(site.url(), {"scope": "open_loss"}).json()["results"]
    assert [(item["id"], item["open_loss_question"]) for item in listed] == [(row.pk, "still_so")]
    answered = client.post(
        f"{site.url()}{row.pk}/still-open/",
        {"expected_revision": 1, "question": "still_so"},
        content_type="application/json",
    )
    assert answered.status_code == 200, answered.content
    assert answered.json()["open_loss_question"] is None
    assert answered.json()["open_loss_next_ask_on"] == "2026-11-10"


def test_a_stop_recorded_late_ends_where_the_readings_show_the_return(site: Site) -> None:
    site.clock(site.at(WEDNESDAY, 8))
    site.measure(MONDAY, day_hours(8, 10, PRODUCING_MWH) | day_hours(10, 16, IDLE_MWH))
    site.measure(TUESDAY, day_hours(9, 16, PRODUCING_MWH))
    row = site.stop(site.at(MONDAY, 10), recorded_at=site.at(WEDNESDAY, 9))
    site.check()
    row.refresh_from_db()
    assert row.ends_at == site.at(TUESDAY, 9)


def test_a_stop_recorded_late_needs_no_measured_standstill(site: Site) -> None:
    site.clock(site.at(WEDNESDAY, 8))
    site.measure(TUESDAY, day_hours(9, 16, PRODUCING_MWH))
    row = site.stop(site.at(MONDAY, 10), recorded_at=site.at(WEDNESDAY, 9))
    row.refresh_from_db()
    assert row.ends_at == site.at(TUESDAY, 9)


def test_production_that_never_paused_since_the_start_ends_nothing(site: Site) -> None:
    site.clock(site.at(WEDNESDAY, 6))
    for day in (MONDAY, TUESDAY):
        site.measure(day, day_hours(5, 20, PRODUCING_MWH))
    row = site.stop(site.at(MONDAY, 10), recorded_at=site.at(WEDNESDAY, 7))
    assert_open(row)
    assert site.question(row) is None
    site.clock(site.at(WEDNESDAY + timedelta(days=1), 9))
    assert site.question(row) == "still_so"


def test_a_start_entered_too_early_does_not_end_a_real_stop(site: Site) -> None:
    row = site.stop(site.at(MONDAY, 9), recorded_at=site.at(TUESDAY, 7))
    site.clock(site.at(TUESDAY, 9))
    site.measure(MONDAY, day_hours(8, 14, PRODUCING_MWH))
    site.check()
    assert_open(row)

    site.clock(site.at(WEDNESDAY, 9))
    site.measure(TUESDAY, day_hours(9, 12, IDLE_MWH) | day_hours(12, 16, PRODUCING_MWH))
    site.check()
    row.refresh_from_db()
    assert row.ends_at == site.at(TUESDAY, 12)


def test_a_person_who_opens_the_stop_again_is_believed(site: Site) -> None:
    row = site.stop(site.at(MONDAY, 10))
    site.clock(site.at(WEDNESDAY, 9, 30))
    site.measure(MONDAY, day_hours(10, 16, IDLE_MWH))
    site.measure(TUESDAY, day_hours(9, 16, PRODUCING_MWH))
    site.check()
    row = site.edit(row, ends_at=None)
    assert (row.ends_at, row.ended_from_production) == (None, False)
    assert row.updated_by == site.system.member

    site.check()
    site.edit(row, title="Transformer")
    site.check()
    assert_open(row)

    site.clock(site.at(WEDNESDAY + timedelta(days=1), 9))
    site.measure(WEDNESDAY, day_hours(8, 16, PRODUCING_MWH))
    site.check()
    row.refresh_from_db()
    assert (row.ends_at, row.ended_from_production) == (site.at(WEDNESDAY, 10), True)


def test_a_reopened_stop_stays_believed_through_a_change_of_its_effect(site: Site) -> None:
    row = site.stop(site.at(MONDAY, 10))
    site.clock(site.at(WEDNESDAY, 9))
    site.measure(TUESDAY, day_hours(9, 11, IDLE_MWH) | day_hours(11, 16, PRODUCING_MWH))
    for change in ({"ends_at": None}, {"effect": "unknown"}, {"effect": "plant_stopped"}):
        site.clock(timezone.now() + timedelta(minutes=5))
        site.edit(row, **change)
    site.check()
    assert_open(row)


def test_a_changed_end_is_no_longer_the_readings_but_other_edits_keep_the_note(
    site: Site,
) -> None:
    row = site.stop(site.at(MONDAY, 10))
    site.clock(site.at(WEDNESDAY, 9))
    site.measure(TUESDAY, day_hours(9, 16, PRODUCING_MWH))
    site.check()
    assert site.edit(row, title="Transformer").ended_from_production
    assert not site.edit(row, ends_at=site.at(TUESDAY, 10)).ended_from_production


def test_evidence_arriving_while_the_form_is_open_shows_the_person_the_end(site: Site) -> None:
    row = site.stop(site.at(MONDAY, 10))
    site.clock(site.at(WEDNESDAY, 9))
    site.measure(TUESDAY, day_hours(9, 16, PRODUCING_MWH))
    site.check()
    body = {
        "kind": "grid",
        "title": "Transformer",
        "starts_at": site.at(MONDAY, 10).isoformat(),
        "ends_at": None,
        "effect": "plant_stopped",
    }

    def save(revision: int) -> Any:
        return site.client().put(
            f"{site.url()}{row.pk}/",
            body | {"expected_revision": revision},
            content_type="application/json",
        )

    stale = save(1)
    assert stale.status_code == 409
    assert stale.json()["current"]["ended_from_production"] is True
    assert save(stale.json()["current"]["revision"]).json()["status"] == "active"
    site.check()
    assert_open(row)


def test_a_loss_of_some_units_stays_open_beside_the_ended_stop(site: Site) -> None:
    site.clock(site.at(MONDAY, 9))
    partial = record_outage(
        site.system,
        site.plant,
        local_day_bounds(MONDAY, site.zone)[0],
        None,
        "reduced_capacity",
        panels_mw=60,
    )
    row = site.stop(site.at(MONDAY, 10))
    site.clock(site.at(WEDNESDAY, 9))
    site.measure(TUESDAY, day_hours(9, 16, PRODUCING_MWH))
    site.check()
    row.refresh_from_db()
    assert row.ends_at == site.at(TUESDAY, 9)
    assert_open(partial)
    assert site.question(partial) == "still_so"


@pytest.mark.parametrize("effect", ["reduced_capacity", "unknown"])
def test_only_a_full_stop_is_ended_by_the_readings(site: Site, effect: str) -> None:
    midnight = local_day_bounds(MONDAY, site.zone)[0]
    site.clock(site.at(MONDAY, 9))
    panels = 60 if effect == "reduced_capacity" else None
    row = record_outage(site.system, site.plant, midnight, None, effect, panels_mw=panels)
    site.clock(site.at(WEDNESDAY, 9))
    site.measure(TUESDAY, day_hours(9, 16, PRODUCING_MWH))
    if effect == "unknown":
        assert site.next_check() is None
    else:
        assert site.next_check() is not None
    site.check()
    assert_open(row)


@pytest.mark.parametrize(
    "other_source",
    [
        {"storage": StorageSpec(present=True)},
        {"other_generation": OtherGenerationSpec(present=True)},
    ],
    ids=["battery", "another source"],
)
def test_a_meter_fed_by_more_than_the_panels_ends_nothing(
    site: Site, other_source: dict[str, Any]
) -> None:
    row = site.stop(site.at(MONDAY, 10))
    installed = capacity_rows(current_capacity(site.plant.pk))[0]
    enrol_capacity(
        site.plant, site.system.admin, timezone.now(), (replace(installed, **other_source),)
    )
    site.clock(site.at(WEDNESDAY, 9))
    site.measure(TUESDAY, day_hours(9, 16, PRODUCING_MWH))
    site.check()
    assert_open(row)
    assert site.question(row) == "still_so"


def in_threads(*steps: Callable[[], object]) -> list[object]:
    def run(step: Callable[[], object]) -> object:
        try:
            return step()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(len(steps)) as pool:
        return [future.result(timeout=30) for future in [pool.submit(run, s) for s in steps]]


def resumed_stop(site: Site) -> PlantIncident:
    row = site.stop(site.at(MONDAY, 10))
    site.clock(site.at(WEDNESDAY, 9))
    with only_later_checks():
        site.measure(TUESDAY, day_hours(9, 16, PRODUCING_MWH))
    return row


def test_two_workers_end_the_stop_once(site: Site) -> None:
    row = resumed_stop(site)
    start = Barrier(2)

    def check() -> None:
        start.wait(timeout=10)
        site.check()

    in_threads(check, check)
    site.check()
    row.refresh_from_db()
    assert (row.revision, row.ended_from_production) == (2, True)
    assert IncidentRevision.objects.filter(incident=row).count() == 2


def test_a_persons_edit_in_progress_wins_and_holds_nothing_up(site: Site) -> None:
    row = resumed_stop(site)
    edited, checked = Event(), Event()

    def person() -> None:
        with transaction.atomic():
            finish(site, row, 1, ends_at=site.at(TUESDAY, 15))
            edited.set()
            assert checked.wait(timeout=20)

    def worker() -> None:
        assert edited.wait(timeout=20)
        try:
            site.check()
        finally:
            checked.set()

    in_threads(person, worker)
    site.check()
    row.refresh_from_db()
    assert (row.ends_at, row.revision) == (site.at(TUESDAY, 15), 2)
    assert not row.ended_from_production


def check_interrupted_by(
    site: Site, monkeypatch: pytest.MonkeyPatch, change: Callable[[], object]
) -> None:
    waiting = [change]

    def interrupted(read: Callable[..., Any]) -> Callable[..., Any]:
        def reads(*args: Any) -> Any:
            reading = read(*args)
            while waiting:
                site.clock(timezone.now() + timedelta(seconds=1))
                with only_later_checks():
                    in_threads(waiting.pop())
            return reading

        return reads

    with monkeypatch.context() as patched:
        patched.setattr(open_stop_runtime, "read_stop", interrupted(read_stop))
        patched.setattr(open_stop_runtime, "read_after_end", interrupted(read_after_end))
        site.check()


@pytest.mark.parametrize("change", ["edit", "readings"])
def test_what_changes_while_the_readings_are_compared_is_compared_again(
    site: Site, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    row = resumed_stop(site)
    check_interrupted_by(
        site,
        monkeypatch,
        lambda: (
            site.edit(row, title="Transformer")
            if change == "edit"
            else site.measure(TUESDAY, {8: PRODUCING_MWH})
        ),
    )
    assert_open(row)
    assert site.next_check() == timezone.now()
    site.check()
    row.refresh_from_db()
    assert row.ends_at == site.at(TUESDAY, 9 if change == "edit" else 8)


def test_a_stop_a_person_ends_while_the_readings_are_compared_keeps_that_end(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = resumed_stop(site)
    check_interrupted_by(
        site, monkeypatch, lambda: finish(site, row, 1, ends_at=site.at(TUESDAY, 15))
    )
    assert site.next_check() is not None
    site.check()
    row.refresh_from_db()
    assert (row.ends_at, row.revision) == (site.at(TUESDAY, 15), 2)
    assert not row.ended_from_production
    assert site.next_check() is None


def finish(site: Site, row: PlantIncident, expected_revision: int, **values: Any) -> PlantIncident:
    return finish_incident(
        Member(site.system.member),
        site.system.tenant.pk,
        site.system.region.pk,
        site.plant.pk,
        incident_id=row.pk,
        expected_revision=expected_revision,
        **values,
    )


def test_the_end_a_person_was_entering_outweighs_the_end_from_the_readings(site: Site) -> None:
    row = resumed_stop(site)
    site.check()
    ended = finish(site, row, 1, ends_at=site.at(TUESDAY, 12))
    assert (ended.ends_at, ended.revision) == (site.at(TUESDAY, 12), 3)
    assert (ended.ended_from_production, ended.updated_by) == (False, site.system.member)
    for unseen in (1, 2):
        with pytest.raises(StaleIncidentError):
            finish(site, row, unseen, ends_at=site.at(TUESDAY, 13))


def test_a_persons_end_cannot_reach_over_a_stop_recorded_since(site: Site) -> None:
    row = resumed_stop(site)
    proposer = User.objects.create_user("proposer")
    Membership.objects.create(user=proposer, tenant=site.system.tenant)
    scope = site.system.tenant.pk, site.system.region.pk, site.plant.pk
    request = submit_incident(
        Member(proposer),
        *scope,
        action="resolve",
        idempotency_key=uuid4(),
        incident_id=row.pk,
        expected_revision=1,
        ends_at=site.at(TUESDAY, 17),
    )
    site.check()
    site.plan(site.at(TUESDAY, 13), site.at(TUESDAY, 14))

    response = site.client().post(
        f"{site.url()}{row.pk}/resolve/",
        {"expected_revision": 1, "ends_at": site.at(TUESDAY, 17).isoformat()},
        content_type="application/json",
    )
    assert (response.status_code, response.json()["code"]) == (400, "incident_overlap")

    administrator = Member(site.system.member)
    detail = request_detail(administrator, site.system.tenant.pk, request.pk)
    assert detail["conflict"]["code"] == ErrorCode.REQUEST_CONFLICT
    with pytest.raises(ConflictError) as refused:
        approve_request(
            administrator,
            site.system.tenant.pk,
            request.pk,
            review_fingerprint=detail["review_fingerprint"],
        )
    assert refused.value.code == ErrorCode.REQUEST_CONFLICT
    row.refresh_from_db()
    assert (row.ends_at, row.revision) == (site.at(TUESDAY, 9), 2)


def test_a_person_can_cancel_a_stop_the_readings_ended_meanwhile(site: Site) -> None:
    row = resumed_stop(site)
    site.check()
    assert finish(site, row, 1, cancel=True).cancelled_at is not None


def test_a_failed_check_waits_and_leaves_the_other_plants(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = resumed_stop(site)
    with monkeypatch.context() as broken:

        def fail(*_args: object) -> None:
            raise ValueError("damaged")

        broken.setattr(open_stop_runtime, "read_stop", fail)
        with pytest.raises(ItemsFailedError):
            site.check()
    site.check()
    assert_open(row)
    site.clock(timezone.now() + timedelta(minutes=15))
    site.check()
    row.refresh_from_db()
    assert row.ends_at == site.at(TUESDAY, 9)


def test_a_trashed_plant_waits_for_its_restoration(site: Site) -> None:
    row = resumed_stop(site)
    trash_region(Member(site.system.member), site.system.tenant.pk, site.system.region.pk)
    site.check()
    open_stop_runtime._check(site.plant.pk)
    assert_open(row)
    assert site.next_check() == timezone.now()


def test_a_plant_without_technical_details_is_not_compared(site: Site) -> None:
    row = resumed_stop(site)
    Plant.objects.filter(pk=site.plant.pk).update(current_configuration=None)
    site.check()
    assert_open(row)


def test_a_persons_answer_does_not_outweigh_later_readings(site: Site) -> None:
    row = site.stop(site.at(MONDAY, 10))
    site.clock(site.at(WEDNESDAY, 8))
    record_open_loss_answer(
        Member(site.system.member),
        site.system.tenant.pk,
        site.system.region.pk,
        site.plant.pk,
        incident_id=row.pk,
        expected_revision=1,
        question="still_so",
    )
    site.clock(site.at(WEDNESDAY, 9))
    site.measure(MONDAY, day_hours(10, 16, IDLE_MWH))
    site.measure(TUESDAY, day_hours(9, 16, PRODUCING_MWH))
    site.check()
    row.refresh_from_db()
    assert row.ends_at == site.at(TUESDAY, 9)


def test_a_reverted_correction_counts_as_the_reading_it_restores(site: Site) -> None:
    row = site.stop(site.at(MONDAY, 10))
    site.clock(site.at(WEDNESDAY, 9))
    first, second = site.at(TUESDAY, 9), site.at(TUESDAY, 10)
    with only_later_checks():
        saved = write(site.system, site.plant, [edit(first, PRODUCING_MWH), edit(second, 20.0)])
    remove(site, {second: saved["ids"][1]})
    site.check()
    assert_open(row)


def test_a_failing_check_neither_stops_the_cycle_nor_goes_unseen(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    resumed_stop(site)

    def fail(_now: datetime) -> None:
        raise ValueError("damaged")

    monkeypatch.setattr(dispatcher, "check_open_stops", fail)
    broker = StubBroker()
    outcomes = {
        name: operation() for name, operation in phases(register_actors(broker), timezone.now())
    }
    broker.close()
    assert outcomes["outage_detection"].error == "ValueError"
    assert not outcomes["notifications"].error
    assert list(outcomes).index("notifications") < list(outcomes).index("outage_detection")


def test_the_dispatcher_ends_the_stop_in_its_own_cycle(site: Site) -> None:
    row = resumed_stop(site)
    broker = StubBroker()
    for _name, operation in phases(register_actors(broker), timezone.now()):
        operation()
    broker.close()
    row.refresh_from_db()
    assert row.ends_at == site.at(TUESDAY, 9)


def test_a_loss_of_some_units_that_became_a_full_stop_counts_from_that_statement(
    site: Site,
) -> None:
    midnight = local_day_bounds(MONDAY, site.zone)[0]
    site.clock(site.at(MONDAY, 9))
    row = record_outage(site.system, site.plant, midnight, None, "reduced_capacity", panels_mw=60)
    site.clock(site.at(TUESDAY, 9))
    site.measure(MONDAY, day_hours(8, 16, PRODUCING_MWH))
    site.edit(row, effect="plant_stopped", available_dc_mw=None)
    site.check()
    assert_open(row)
    site.clock(site.at(WEDNESDAY, 9))
    site.measure(TUESDAY, day_hours(9, 12, PRODUCING_MWH))
    site.check()
    row.refresh_from_db()
    assert row.ends_at == site.at(TUESDAY, 10)


def test_a_stop_yet_to_begin_is_neither_asked_about_nor_ended(site: Site) -> None:
    row = site.stop(site.at(MONDAY, 10))
    starts_at = site.at(WEDNESDAY, 10)
    PlantIncident.objects.filter(pk=row.pk).update(starts_at=starts_at)
    site.clock(site.at(TUESDAY, 9))
    site.check()
    row.refresh_from_db()
    assert row.ends_at is None
    states = open_loss_states_for_incidents(site.plant, [row], timezone.now())
    assert states == {}


def test_a_stop_still_standing_after_its_stated_end_goes_on_without_one(site: Site) -> None:
    site.clock(site.at(MONDAY, 9))
    row = site.plan(site.at(MONDAY, 10), site.at(MONDAY, 12))
    site.clock(site.at(MONDAY, 14, 30))
    site.measure(MONDAY, day_hours(10, 14, IDLE_MWH))

    assert_open(row)
    assert (row.planned, row.revision, row.updated_by) == (False, 2, None)
    state = open_loss_states_for_incidents(site.plant, [row], timezone.now())[row.pk]
    assert (state.kind, state.reopened_from) == ("reopened", site.at(MONDAY, 12))
    [prompt] = open_loss_prompts_known_at(site.plant.pk, timezone.now(), ISTANBUL)
    assert (prompt.question, prompt.stated_end) == ("reopened", site.at(MONDAY, 12))

    site.clock(site.at(MONDAY, 16, 30))
    site.measure(MONDAY, day_hours(14, 16, PRODUCING_MWH))
    row.refresh_from_db()
    assert (row.ends_at, row.ended_from_production) == (site.at(MONDAY, 14), True)
    assert open_loss_states_for_incidents(site.plant, [row], timezone.now()) == {}


@pytest.mark.parametrize("answer", ["edit", "still stopped"])
def test_a_reopened_stop_is_asked_about_until_a_person_speaks(site: Site, answer: str) -> None:
    site.clock(site.at(MONDAY, 10, 5))
    row = site.plan(site.at(MONDAY, 10), site.at(MONDAY, 12))
    site.clock(site.at(MONDAY, 14, 30))
    site.measure(MONDAY, day_hours(10, 14, IDLE_MWH))
    site.clock(site.at(TUESDAY, 9))
    assert site.question(row) == "reopened"

    sites = f"/api/tenants/{site.system.tenant.pk}/sites/"
    client = site.client()
    assert client.get(sites).json()["results"][0]["open_question"] == {
        "kind": "reopened",
        "id": row.pk,
        "effect": "plant_stopped",
    }

    if answer == "edit":
        site.edit(row, ends_at=site.at(TUESDAY, 15))
    else:
        record_open_loss_answer(
            Member(site.system.member),
            site.system.tenant.pk,
            site.system.region.pk,
            site.plant.pk,
            incident_id=row.pk,
            expected_revision=2,
            question="reopened",
            previous_answer_id=OpenLossAnswer.objects.get().pk,
        )
    assert client.get(sites).json()["results"][0]["open_question"] is None
    assert site.question(row) is None


def test_a_standstill_known_only_later_moves_the_end_to_the_first_production(site: Site) -> None:
    site.clock(site.at(MONDAY, 9))
    row = site.plan(site.at(MONDAY, 10), site.at(MONDAY, 12))
    site.clock(site.at(TUESDAY, 9))
    site.measure(MONDAY, day_hours(10, 14, IDLE_MWH) | day_hours(14, 16, PRODUCING_MWH))

    row.refresh_from_db()
    assert (row.ends_at, row.planned, row.revision) == (site.at(MONDAY, 14), True, 2)
    assert row.ended_from_production
    assert site.next_check() is None


def test_production_after_the_stated_end_confirms_it(site: Site) -> None:
    site.clock(site.at(MONDAY, 10, 5))
    row = site.plan(site.at(MONDAY, 10), site.at(MONDAY, 12))
    site.clock(site.at(MONDAY, 12, 30))
    assert site.question(row) == "ran_over"

    site.clock(site.at(MONDAY, 14, 30))
    site.measure(MONDAY, day_hours(10, 12, IDLE_MWH) | day_hours(12, 14, PRODUCING_MWH))
    assert open_loss_states_for_incidents(site.plant, [row], timezone.now()) == {}
    assert site.next_check() is None

    # The end is settled: a later standstill is another outage.
    site.clock(site.at(TUESDAY, 9))
    site.measure(MONDAY, day_hours(14, 16, IDLE_MWH))
    row.refresh_from_db()
    assert (row.ends_at, row.revision) == (site.at(MONDAY, 12), 1)


@pytest.mark.parametrize(
    "after",
    [
        pytest.param({}, id="nothing"),
        pytest.param(day_hours(13, 16, IDLE_MWH), id="gap then zeros"),
        pytest.param(day_hours(12, 13, IDLE_MWH), id="one hour"),
        pytest.param({12: IDLE_MWH, 14: IDLE_MWH, 15: IDLE_MWH}, id="gap between"),
    ],
)
def test_a_gap_after_the_stated_end_leaves_the_plant_running_and_asks(
    site: Site, after: dict[int, float]
) -> None:
    site.clock(site.at(MONDAY, 10, 5))
    row = site.plan(site.at(MONDAY, 10), site.at(MONDAY, 12))
    site.clock(site.at(TUESDAY, 9))
    site.measure(MONDAY, day_hours(10, 12, IDLE_MWH) | after)

    row.refresh_from_db()
    assert (row.ends_at, row.revision) == (site.at(MONDAY, 12), 1)
    assert site.question(row) == "ran_over"
    assert site.next_check() is not None

    site.clock(site.at(MONDAY, 12) + timedelta(days=8))
    site.check()
    assert site.next_check() is None


def test_single_producing_hours_after_the_end_decide_nothing(site: Site) -> None:
    producing = [
        DaylightHour(site.at(day, hour), Output.PRODUCING)
        for day, hour in ((MONDAY, 16), (TUESDAY, 9))
    ]
    assert read_after_end(producing) is None
    standing = [
        DaylightHour(site.at(TUESDAY, hour), Output.LITTLE, held_mwh=0.0) for hour in (10, 11)
    ]
    assert read_after_end([*producing, *standing]) == AfterEnd(stood=True)


def test_a_stop_for_the_price_ends_with_its_hours_whatever_the_meter_shows(site: Site) -> None:
    site.clock(site.at(MONDAY, 9))
    row = site.plan(site.at(MONDAY, 10), site.at(MONDAY, 12))
    site.edit(row, kind="price")
    site.clock(site.at(TUESDAY, 9))
    site.measure(MONDAY, day_hours(10, 16, IDLE_MWH))
    row.refresh_from_db()
    assert (row.ends_at, row.revision) == (site.at(MONDAY, 12), 2)


def test_zeros_after_the_end_belong_to_the_stop_that_covers_them(site: Site) -> None:
    site.clock(site.at(MONDAY, 9))
    first = site.plan(site.at(MONDAY, 10), site.at(MONDAY, 12))
    second = site.plan(site.at(MONDAY, 12), site.at(MONDAY, 14))
    site.clock(site.at(TUESDAY, 9))
    site.measure(MONDAY, day_hours(10, 14, IDLE_MWH) | day_hours(14, 16, PRODUCING_MWH))
    for row in (first, second):
        row.refresh_from_db()
    assert [first.ends_at, second.ends_at] == [site.at(MONDAY, 12), site.at(MONDAY, 14)]
    assert (first.revision, second.revision) == (1, 1)


def test_production_ends_a_running_stop_before_its_estimated_end(site: Site) -> None:
    site.clock(site.at(MONDAY, 10, 5))
    row = site.plan(site.at(MONDAY, 10), site.at(WEDNESDAY, 12))
    site.clock(site.at(TUESDAY, 13))
    site.measure(MONDAY, day_hours(10, 16, IDLE_MWH))
    site.measure(TUESDAY, day_hours(9, 11, IDLE_MWH) | day_hours(11, 13, PRODUCING_MWH))
    row.refresh_from_db()
    assert (row.ends_at, row.ended_from_production) == (site.at(TUESDAY, 11), True)


def test_production_during_a_job_entered_ahead_leaves_its_hours(site: Site) -> None:
    site.clock(site.at(MONDAY, 9))
    row = site.plan(site.at(MONDAY, 10), site.at(MONDAY, 15))
    site.clock(site.at(MONDAY, 13))
    site.measure(MONDAY, day_hours(10, 13, PRODUCING_MWH))
    row.refresh_from_db()
    assert (row.ends_at, row.revision) == (site.at(MONDAY, 15), 1)


def test_readings_that_arrive_together_end_an_estimated_stop_like_those_that_arrive_apart(
    site: Site,
) -> None:
    site.clock(site.at(MONDAY, 10, 5))
    row = site.plan(site.at(MONDAY, 10), site.at(MONDAY, 13))
    site.clock(site.at(TUESDAY, 9))
    site.measure(
        MONDAY, {10: IDLE_MWH} | day_hours(11, 13, PRODUCING_MWH) | day_hours(13, 15, IDLE_MWH)
    )
    row.refresh_from_db()
    assert (row.ends_at, row.ended_from_production) == (site.at(MONDAY, 11), True)


@pytest.mark.parametrize("together", [True, False])
def test_a_plan_that_ran_over_stays_a_plan_however_the_readings_arrive(
    site: Site, together: bool
) -> None:
    site.clock(site.at(MONDAY, 9))
    row = site.plan(site.at(MONDAY, 10), site.at(MONDAY, 12))
    standing = {10: PRODUCING_MWH} | day_hours(11, 14, IDLE_MWH)
    running = day_hours(14, 16, PRODUCING_MWH)
    site.clock(site.at(TUESDAY, 9))
    for hours in [standing | running] if together else [standing, running]:
        site.measure(MONDAY, hours)
    row.refresh_from_db()
    assert (row.planned, row.ends_at) == (True, site.at(MONDAY, 14))


def test_a_later_plan_does_not_explain_the_zeros_before_it(site: Site) -> None:
    site.clock(site.at(MONDAY, 9))
    first = site.plan(site.at(MONDAY, 9), site.at(MONDAY, 11))
    second = site.plan(site.at(MONDAY, 13), site.at(MONDAY, 14))
    site.clock(site.at(TUESDAY, 9))
    site.measure(MONDAY, day_hours(9, 13, IDLE_MWH) | day_hours(13, 16, IDLE_MWH))
    assert_open(first)
    second.refresh_from_db()
    assert (second.ends_at, second.revision) == (site.at(MONDAY, 14), 1)
    site.check()

    site.clock(site.at(WEDNESDAY, 9))
    site.measure(TUESDAY, day_hours(10, 12, PRODUCING_MWH))
    first.refresh_from_db()
    assert (first.planned, first.ends_at) == (False, site.at(TUESDAY, 10))


def test_a_plan_is_not_opened_again_beside_the_stop_recorded_for_its_hours(site: Site) -> None:
    site.clock(site.at(MONDAY, 9))
    plan = site.plan(site.at(MONDAY, 10), site.at(MONDAY, 12))
    site.clock(site.at(MONDAY, 12, 30))
    site.plan(site.at(MONDAY, 10), site.at(MONDAY, 12))
    site.clock(site.at(MONDAY, 14, 30))
    site.measure(MONDAY, day_hours(10, 14, IDLE_MWH))
    site.check()
    plan.refresh_from_db()
    assert (plan.ends_at, plan.revision) == (site.at(MONDAY, 12), 1)
    assert site.next_check() is None


def test_zeros_under_a_low_sun_do_not_open_a_stop_again(site: Site) -> None:
    site.clock(site.at(MONDAY, 10, 5))
    row = site.plan(site.at(MONDAY, 10), site.at(TUESDAY, 8))
    site.clock(site.at(TUESDAY, 10, 30))
    site.measure(TUESDAY, day_hours(8, 10, IDLE_MWH))
    row.refresh_from_db()
    assert (row.ends_at, row.revision) == (site.at(TUESDAY, 8), 1)

    site.clock(site.at(TUESDAY, 11, 30))
    site.measure(TUESDAY, {10: IDLE_MWH})
    assert_open(row)


def test_a_return_confirmed_while_the_readings_are_compared_stands(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    site.clock(site.at(MONDAY, 10, 5))
    row = site.plan(site.at(MONDAY, 10), site.at(MONDAY, 12))
    site.clock(site.at(MONDAY, 14, 30))
    with only_later_checks():
        site.measure(MONDAY, day_hours(10, 14, IDLE_MWH))
    check_interrupted_by(
        site, monkeypatch, lambda: finish(site, row, 1, ends_at=site.at(MONDAY, 12))
    )
    site.check()
    row.refresh_from_db()
    assert (row.ends_at, row.revision) == (site.at(MONDAY, 12), 1)
    assert open_loss_states_for_incidents(site.plant, [row], timezone.now()) == {}


def test_a_return_confirmed_since_the_review_holds_an_approval_back(site: Site) -> None:
    site.clock(site.at(MONDAY, 10, 5))
    row = site.plan(site.at(MONDAY, 10), site.at(MONDAY, 12))
    member = User.objects.create_user("proposer")
    Membership.objects.create(tenant=site.system.tenant, user=member, role="viewer")
    site.clock(site.at(MONDAY, 13))
    values = {name: getattr(row, name) for name in INCIDENT_VALUES}
    tenant_id = site.system.tenant.pk
    request = submit_incident(
        Member(member),
        tenant_id,
        site.system.region.pk,
        site.plant.pk,
        action="update",
        idempotency_key=uuid4(),
        incident_id=row.pk,
        expected_revision=1,
        values={**values, "ends_at": None},
    )
    administrator = Member(site.system.member)
    reviewed = request_detail(administrator, tenant_id, request.pk)["review_fingerprint"]
    finish(site, row, 1, ends_at=site.at(MONDAY, 12))

    with pytest.raises(ConflictError) as refused:
        approve_request(administrator, tenant_id, request.pk, review_fingerprint=reviewed)
    assert refused.value.code == ErrorCode.REVIEW_CONTEXT_CHANGED
    row.refresh_from_db()
    assert row.ends_at == site.at(MONDAY, 12)


def test_the_new_end_of_a_person_outweighs_the_standstill_found_meanwhile(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    site.clock(site.at(MONDAY, 10, 5))
    row = site.plan(site.at(MONDAY, 10), site.at(MONDAY, 12))
    site.clock(site.at(MONDAY, 14, 30))
    with only_later_checks():
        site.measure(MONDAY, day_hours(10, 14, IDLE_MWH))
    new_end = site.at(TUESDAY, 11)
    check_interrupted_by(site, monkeypatch, lambda: site.edit(row, ends_at=new_end))
    site.check()
    row.refresh_from_db()
    assert (row.ends_at, row.revision, row.updated_by) == (new_end, 2, site.system.member)


def test_the_return_a_person_was_entering_outweighs_the_reopening(site: Site) -> None:
    site.clock(site.at(MONDAY, 10, 5))
    row = site.plan(site.at(MONDAY, 10), site.at(MONDAY, 12))
    site.clock(site.at(MONDAY, 14, 30))
    site.measure(MONDAY, day_hours(10, 14, IDLE_MWH))
    assert_open(row)
    finish_incident(
        Member(site.system.member),
        site.system.tenant.pk,
        site.system.region.pk,
        site.plant.pk,
        incident_id=row.pk,
        expected_revision=1,
        ends_at=site.at(MONDAY, 14),
    )
    site.check()
    row.refresh_from_db()
    assert (row.ends_at, row.updated_by) == (site.at(MONDAY, 14), site.system.member)


def test_a_plan_opened_because_the_plant_still_stands_ends_with_later_production(
    site: Site,
) -> None:
    site.clock(site.at(MONDAY, 9))
    row = site.plan(site.at(MONDAY, 10), site.at(MONDAY, 14))
    site.clock(site.at(TUESDAY, 9))
    site.measure(MONDAY, day_hours(10, 12, PRODUCING_MWH) | day_hours(12, 16, IDLE_MWH))
    assert not site.edit(row, ends_at=None).planned
    assert_open(row)
    assert site.question(row) is None

    site.clock(site.at(WEDNESDAY, 9))
    assert site.question(row) is None
    site.measure(TUESDAY, day_hours(9, 12, IDLE_MWH) | day_hours(12, 16, PRODUCING_MWH))
    row.refresh_from_db()
    assert (row.ends_at, row.ended_from_production) == (site.at(TUESDAY, 12), True)


def test_an_open_stop_ends_inside_a_plan_that_stays_as_stated(site: Site) -> None:
    row = site.stop(site.at(MONDAY, 10))
    plan = site.plan(site.at(TUESDAY, 9), site.at(TUESDAY, 14))
    site.clock(site.at(WEDNESDAY, 9))
    site.measure(TUESDAY, day_hours(9, 11, IDLE_MWH) | day_hours(11, 16, PRODUCING_MWH))

    row.refresh_from_db()
    plan.refresh_from_db()
    assert (row.ends_at, row.ended_from_production) == (site.at(TUESDAY, 11), True)
    assert (plan.ends_at, plan.revision) == (site.at(TUESDAY, 14), 1)


def test_an_end_a_person_plans_while_the_readings_are_compared_stays(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = resumed_stop(site)
    planned_end = site.at(WEDNESDAY, 15)
    check_interrupted_by(site, monkeypatch, lambda: site.edit(row, ends_at=planned_end))
    site.check()
    row.refresh_from_db()
    assert (row.planned, row.ends_at, row.revision) == (True, planned_end, 2)


@pytest.mark.parametrize(("mw", "ongoing"), [(0, False), (25, True)])
def test_only_zero_export_explains_zeros_after_a_repair(site: Site, mw: int, ongoing: bool) -> None:
    site.clock(site.at(MONDAY, 9))
    first = site.plan(site.at(MONDAY, 10), site.at(MONDAY, 12))
    second = site.plan(site.at(MONDAY, 12), site.at(MONDAY, 14))
    limit = site.edit(second, kind="grid", effect="grid_limit", grid_limit_mw=mw)
    site.clock(site.at(TUESDAY, 9))
    site.measure(MONDAY, day_hours(10, 14, IDLE_MWH))
    first.refresh_from_db()
    assert (first.ends_at is None) == ongoing
    limit.refresh_from_db()
    assert limit.ends_at == site.at(MONDAY, 14)


def test_zero_export_keeps_production_quality(site: Site) -> None:
    from pyracast.plants.production import production_history

    site.clock(site.at(MONDAY, 9))
    limit = site.plan(site.at(MONDAY, 10), site.at(MONDAY, 12))
    site.edit(limit, kind="grid", effect="grid_limit", grid_limit_mw=0)
    site.clock(site.at(TUESDAY, 9))
    site.measure(MONDAY, day_hours(10, 12, IDLE_MWH))
    data = production_history(site.plant, start_date=MONDAY, end_date=MONDAY)
    assert data["intervals"][10]["effective"]["quality"] == "valid"


def test_zero_export_cannot_explain_missing_generation_after_a_repair(site: Site) -> None:
    from pyracast.incidents.stop_decisions import _recorded_spans
    from pyracast.plants.operations import revise_plant

    site.clock(site.at(MONDAY, 9))
    first = site.plan(site.at(MONDAY, 10), site.at(MONDAY, 12))
    second = site.plan(site.at(MONDAY, 12), site.at(MONDAY, 14))
    site.edit(second, kind="grid", effect="grid_limit", grid_limit_mw=0)
    start, end = site.at(MONDAY, 12), site.at(MONDAY, 14)
    assert _recorded_spans(site.plant.pk, start, end, end) == [(start, end)]
    revise_plant(
        Member(site.system.member),
        site.system.tenant.pk,
        site.system.region.pk,
        site.plant.pk,
        PlantParameters(
            production_start=date(2026, 10, 1), name="Plant", measurement_basis="ac_generation"
        ),
    )
    site.plant.refresh_from_db()
    assert _recorded_spans(site.plant.pk, start, end, end) == []
    site.clock(site.at(TUESDAY, 9))
    site.measure(MONDAY, day_hours(10, 14, IDLE_MWH))
    first.refresh_from_db()
    assert first.ends_at is None
