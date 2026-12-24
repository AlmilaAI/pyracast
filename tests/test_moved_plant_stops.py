from collections.abc import Collection
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.utils import timezone

from pyracast.accounts.authorization import Member, Platform
from pyracast.epias import TIMEZONE, EpiasDay, EpiasPlant, EpiasReading
from pyracast.incidents.candidates import ConfirmCandidate
from pyracast.incidents.models import StopDecision
from pyracast.incidents.stop_decisions import proven_stops
from pyracast.metering.code_state import reviewed_market_code
from pyracast.metering.collection_models import Fault, MeterCollection
from pyracast.metering.directory_reconcile import block_feed_for_directory
from pyracast.metering.models import EpiasCollectionJob
from pyracast.metering.scheduler import enqueue_due_epias_jobs
from pyracast.plants.models import Plant
from pyracast.plants.operations import revise_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.regions.operations import correct_location
from pyracast.trash import trash_region
from tests.support.approvals import approve_region
from tests.support.meter_acquisition import MemoryPeriods, install_store
from tests.support.metering import (
    PROVIDER_PLANT,
    FixtureClient,
    connect,
    disconnect,
    run_admitted_epias_job,
)
from tests.support.production_changes import edit, revert_token, write
from tests.support.stop_questions import (
    DAY,
    HOUR,
    ISTANBUL,
    LIT,
    PRODUCING_MW,
    RUNNING,
    StandingPlant,
)

pytestmark = pytest.mark.django_db(transaction=True)

MONDAY = date(2026, 11, 2)
TUESDAY = MONDAY + DAY
STANDING = range(10, 13)


def move(site: StandingPlant) -> None:
    region = site.system.region
    region.refresh_from_db()
    correct_location(
        Platform(site.system.admin),
        region.pk,
        expected_revision=region.revision,
        latitude=37.0,
        longitude=35.0,
        reason="Wrong pin",
    )
    approve_region(
        site.system.admin,
        region.pk,
        None,
        timezone.now(),
        verified_market_code=reviewed_market_code(site.plant) or False,
    )
    site.plant = Plant.objects.get(pk=site.plant.pk)


@pytest.mark.parametrize("clear_at_the_true_place", [False, True])
def test_a_corrected_location_judges_earlier_stops_by_its_own_light(
    monkeypatch: pytest.MonkeyPatch, settings: Any, clear_at_the_true_place: bool
) -> None:
    site = StandingPlant(monkeypatch, settings)

    def dark_monday(model: str, start: datetime) -> float | None:
        if start.astimezone(ZoneInfo(ISTANBUL)).date() == MONDAY:
            return 0.0
        return site.clear_sky(model, start)

    wrong, true = (
        (dark_monday, site.clear_sky) if clear_at_the_true_place else (site.clear_sky, dark_monday)
    )
    # Light is held by weather point, so the sky set after the move is that of the new point.
    site.sky(wrong)
    for offset in range(3):
        site.clock(site.at(MONDAY + (offset + 1) * DAY, 3))
        site.measure(MONDAY + offset * DAY, range(10, 13) if offset == 0 else ())
        site.judge()
    assert site.verdicts() == ([] if clear_at_the_true_place else ["asked"])

    site.clock(site.at(MONDAY + 3 * DAY, 10))
    move(site)
    site.sky(true)
    site.requests.clear()
    site.judge()
    for offset in range(3, 5):
        site.clock(site.at(MONDAY + (offset + 1) * DAY, 3))
        site.measure(MONDAY + offset * DAY)
        site.judge()

    left_out = [
        stop.span
        for stop in proven_stops(site.plant.pk, site.at(MONDAY, 0), timezone.now(), timezone.now())
    ]
    questions = [(card.starts_at, card.ends_at) for card in site.questions()]
    expected = [(site.at(MONDAY, 10), site.at(MONDAY, 13))] if clear_at_the_true_place else []
    assert (questions, left_out) == (expected, expected)


@pytest.mark.parametrize("stood", [True, False])
def test_a_moved_plant_is_not_asked_again_about_an_answered_stop(
    monkeypatch: pytest.MonkeyPatch, settings: Any, stood: bool
) -> None:
    site = StandingPlant(monkeypatch, settings)
    site.clock(site.at(MONDAY + DAY, 3))
    site.measure(MONDAY, range(10, 13))
    site.judge()
    [card] = site.questions()
    values = {
        "kind": "other",
        "title": "Stop",
        "notes": "",
        "starts_at": card.starts_at,
        "ends_at": card.ends_at,
        "effect": "plant_stopped",
        "stations_out": [],
        "available_dc_mw": None,
    }
    site.review(card, ConfirmCandidate(values) if stood else RUNNING)
    site.clock(site.at(MONDAY + DAY, 10))
    move(site)
    site.judge()
    assert [card.pk for card in site.questions()] == [card.pk]
    card.refresh_from_db()
    assert (card.starts_at, card.ends_at) == (site.at(MONDAY, 10), site.at(MONDAY, 13))
    assert card.review_status != "pending"


def test_only_a_move_with_readings_judges_the_stops_again(
    monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    site = StandingPlant(monkeypatch, settings)
    move(site)
    assert site.marks() == (None, None)

    site.clock(site.at(MONDAY + DAY, 3))
    site.measure(MONDAY)
    site.judge()
    unjudged = site.marks()
    revise_plant(
        Platform(site.system.admin),
        site.system.tenant.pk,
        site.system.region.pk,
        site.plant.pk,
        PlantParameters(production_start=date(2026, 2, 1), name="Plant"),
    )
    assert site.marks() == unjudged


class MarketFedPlant(StandingPlant):
    """A plant whose market meter wrote zeros in the `STANDING` hours of Monday and Tuesday."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, settings: Any) -> None:
        super().__init__(monkeypatch, settings)
        self.store: MemoryPeriods = install_store(monkeypatch)
        self.clock(self.at(MONDAY + 6 * DAY, 10))
        connect(self.plant, self.system.admin)
        self.deliver(self.waiting(MONDAY - DAY))
        self.judge()

    def waiting(self, since: date = MONDAY - DAY) -> list[EpiasCollectionJob]:
        """Market days, newest first, that the plant's configuration does not hold yet."""
        self.plant.refresh_from_db()
        return list(
            EpiasCollectionJob.objects.filter(
                configuration=self.plant.current_configuration,
                status="pending",
                target_date__gte=since,
            ).order_by("-target_date")
        )

    def deliver(self, jobs: Collection[EpiasCollectionJob]) -> None:
        for job in jobs:
            run_admitted_epias_job(job.pk, fetch=self._market_day, now=timezone.now())

    def _market_day(self, plant: EpiasPlant, day: date) -> EpiasDay:
        midnight = datetime.combine(day, datetime.min.time(), tzinfo=TIMEZONE)
        standing = STANDING if day in (MONDAY, TUESDAY) else ()
        readings = tuple(
            EpiasReading(
                midnight + hour * HOUR,
                f"{hour:02}:00",
                Decimal(PRODUCING_MW if hour in LIT and hour not in standing else 0),
                None,
            )
            for hour in range(24)
        )
        return EpiasDay(plant, day, readings, timezone.now(), '{"items": []}')

    def spans(self) -> list[tuple[int, datetime, datetime]]:
        return list(
            StopDecision.objects.filter(plant=self.plant, withdrawn_at=None)
            .order_by("starts_at")
            .values_list("candidate_id", "starts_at", "ends_at")
        )


@pytest.fixture
def fed(monkeypatch: pytest.MonkeyPatch, settings: Any) -> MarketFedPlant:
    """One stop that nobody answered yet, and one that was answered: the plant was running."""
    site = MarketFedPlant(monkeypatch, settings)
    _, answered = site.questions()
    site.review(answered, RUNNING)
    site.judge()
    return site


def test_a_moved_plant_is_judged_once_its_market_readings_are_back(fed: MarketFedPlant) -> None:
    before = fed.spans()
    assert [(start, end) for _, start, end in before] == [
        (fed.at(day, 10), fed.at(day, 13)) for day in (MONDAY, TUESDAY)
    ]
    move(fed)
    since, _ = fed.marks()
    assert since is not None

    newest, *others = fed.waiting()
    unqueued = others.pop()
    EpiasCollectionJob.objects.filter(pk=unqueued.pk).delete()
    for returned in ([], [newest], others):
        fed.deliver(returned)
        fed.judge()
        assert fed.spans() == before
        assert fed.marks()[0] == since

    enqueue_due_epias_jobs(now=timezone.now())
    [last] = fed.waiting()
    assert last.target_date == unqueued.target_date
    fed.deliver([last])
    fed.judge()
    assert fed.spans() == before
    assert fed.marks() == (None, None)
    assert [card.pk for card in fed.questions()] == [card for card, _, _ in before]


def test_a_market_day_that_never_returns_leaves_the_answered_stop_as_it_was(
    fed: MarketFedPlant,
) -> None:
    before = fed.spans()
    move(fed)
    fed.store.receipts = {
        key: receipt for key, receipt in fed.store.receipts.items() if receipt.data.day != TUESDAY
    }
    fed.deliver(fed.waiting())
    assert [job.target_date for job in fed.waiting()] == [TUESDAY]
    fed.judge()
    assert fed.marks() == (None, None)
    assert fed.spans() == before


def test_a_feed_paused_by_the_market_list_is_waited_for_no_longer_than_it_copies(
    fed: MarketFedPlant,
) -> None:
    before = fed.spans()
    move(fed)
    # The queue holds a limited number of days.
    *_, never_queued = fed.waiting(MONDAY)
    EpiasCollectionJob.objects.filter(pk=never_queued.pk).delete()
    block_feed_for_directory(MeterCollection.objects.get(), Fault.OMITTED, timezone.now())

    fed.judge()
    assert fed.marks()[0] is not None
    fed.deliver(fed.waiting())
    fed.judge()
    assert fed.marks() == (None, None)
    assert fed.spans() == before


@pytest.mark.parametrize("paused", ["before the move", "first day back", "all days back"])
def test_a_market_paused_around_a_move_keeps_every_stop_on_its_card(
    fed: MarketFedPlant, paused: str
) -> None:
    before = fed.spans()
    if paused == "before the move":
        disconnect(fed.plant, fed.system.admin)
    move(fed)
    if paused != "before the move":
        returned = fed.waiting()
        fed.deliver(returned[:1] if paused == "first day back" else returned)
        disconnect(fed.plant, fed.system.admin)
    fed.judge()
    assert fed.marks() == (None, None)
    assert fed.spans() == before

    connect(fed.plant, fed.system.admin)
    assert fed.marks()[0] is not None
    fed.deliver(fed.waiting())
    fed.judge()
    assert fed.marks() == (None, None)
    assert fed.spans() == before
    assert [card.pk for card in fed.questions()] == [card for card, _, _ in before]


def test_readings_in_force_again_after_a_pause_are_judged_by_the_light_of_the_new_place(
    fed: MarketFedPlant,
) -> None:
    opened, answered = fed.spans()
    move(fed)
    fed.sky(lambda _model, _start: 0.0)
    fed.deliver(fed.waiting())
    disconnect(fed.plant, fed.system.admin)
    fed.judge()
    assert fed.spans() == [opened, answered]

    connect(fed.plant, fed.system.admin)
    assert fed.waiting() == []
    fed.judge()
    assert fed.spans() == [answered]


def test_another_code_says_nothing_about_the_stops_before_it(fed: MarketFedPlant) -> None:
    before = fed.spans()
    other = EpiasPlant(8, "40X000000000002P", "Other plant", "Other")

    class OtherMeter(FixtureClient):
        def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
            return PROVIDER_PLANT, other

    connect(fed.plant, fed.system.admin, OtherMeter(), identity=other)
    move(fed)
    fed.judge()
    assert fed.marks() == (None, None)
    assert fed.spans() == before


def test_a_plant_in_the_bin_is_not_judged(fed: MarketFedPlant) -> None:
    before = fed.spans()
    move(fed)
    marks = fed.marks()
    trash_region(Member(fed.system.member), fed.system.tenant.pk, fed.system.region.pk)
    fed.judge()
    assert fed.marks() == marks
    assert fed.spans() == before


@pytest.mark.parametrize("code_connected_since", [False, True])
def test_zeros_that_a_person_takes_back_withdraw_their_question(
    monkeypatch: pytest.MonkeyPatch, settings: Any, code_connected_since: bool
) -> None:
    site = StandingPlant(monkeypatch, settings)
    site.clock(site.at(TUESDAY, 3))
    site.measure(MONDAY, STANDING)
    site.judge()
    assert len(site.questions()) == 1
    if code_connected_since:
        connect(site.plant, site.system.admin)
        site.plant.refresh_from_db()

    entered = site.plant.productionobservation_set.filter(starts_at__gte=site.at(MONDAY, 0))
    write(
        site.system,
        site.plant,
        [
            edit(
                row.starts_at,
                revision_id=row.pk,
                action="revert",
                expected_revert_token=revert_token(site.plant, row.starts_at),
            )
            for row in entered
        ],
    )
    site.judge()
    assert site.questions() == []
