from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from threading import Barrier, Event
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.db import connections, transaction
from django.test import Client
from django.utils import timezone
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member
from pyracast.background.failures import ItemsFailedError
from pyracast.incidents.evidence import select_incidents
from pyracast.incidents.models import IncidentRevision, OpenLossAnswer, PlantIncident
from pyracast.incidents.open_losses import open_loss_states_for_incidents
from pyracast.incidents.operations import finish_incident, record_open_loss_answer, save_incident
from pyracast.irradiance import local_day_bounds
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
from pyracast.trash import trash_region
from tests.support.domain import make_system
from tests.support.method_issues import enrol_capacity
from tests.support.outage_scan import record_outage
from tests.support.production_changes import edit, revert_token, write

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

    site.check()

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


def test_a_plant_that_stopped_again_still_stands_still(site: Site) -> None:
    row = site.stop(site.at(MONDAY, 10))
    site.clock(site.at(WEDNESDAY, 9))
    site.measure(MONDAY, day_hours(10, 16, IDLE_MWH))
    site.measure(TUESDAY, day_hours(9, 12, PRODUCING_MWH) | day_hours(12, 16, IDLE_MWH))
    site.check()
    assert_open(row)
    assert site.question(row) is None


def test_readings_that_show_the_standstill_rest_the_question(site: Site) -> None:
    row = site.stop(site.at(MONDAY, 10))
    assert site.question(row) == "still_so"
    site.clock(site.at(TUESDAY, 9))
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
def test_only_a_full_stop_is_compared_with_the_readings(site: Site, effect: str) -> None:
    midnight = local_day_bounds(MONDAY, site.zone)[0]
    site.clock(site.at(MONDAY, 9))
    panels = 60 if effect == "reduced_capacity" else None
    row = record_outage(site.system, site.plant, midnight, None, effect, panels_mw=panels)
    site.clock(site.at(WEDNESDAY, 9))
    site.measure(TUESDAY, day_hours(9, 16, PRODUCING_MWH))
    assert site.next_check() is None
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
            finish_incident(
                Member(site.system.member),
                site.system.tenant.pk,
                site.system.region.pk,
                site.plant.pk,
                incident_id=row.pk,
                expected_revision=1,
                ends_at=site.at(TUESDAY, 15),
            )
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
    saved = write(site.system, site.plant, [edit(first, PRODUCING_MWH), edit(second, 20.0)])
    token = revert_token(site.plant, second)
    write(
        site.system,
        site.plant,
        [
            edit(
                second,
                revision_id=saved["ids"][1],
                action="revert",
                expected_revert_token=token,
            )
        ],
    )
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
