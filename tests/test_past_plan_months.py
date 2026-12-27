import json
from collections import Counter
from collections.abc import Callable, Iterator
from datetime import date, datetime, timedelta
from decimal import Decimal

import httpx
import pytest

from pyracast.background.clock import Clock
from pyracast.background.deadlines import LEASE
from pyracast.epias import AUTH_URL, TIMEZONE, EpiasClient
from pyracast.metering import official_schedule_runtime
from pyracast.metering.market_priority import past_plan_turn
from pyracast.metering.models import (
    EpiasJobError,
    MarketAccount,
    OfficialEdition,
    OfficialIncident,
    OfficialReceipt,
    OfficialRequest,
    OfficialScheduleHour,
    OfficialScheduleJob,
    OfficialScheduleMapping,
    ScheduleReceipt,
)
from pyracast.metering.official_schedule_runtime import deliver_official_schedule
from pyracast.metering.official_schedule_scheduler import enqueue_official_schedule_jobs
from pyracast.plants.models import Plant
from pyracast.regions.customer_order import CustomerRank
from tests.support.domain import NOW, System
from tests.support.epias import PASSWORD, TICKET, USERNAME
from tests.support.official_schedule import automatic_mapping
from tests.support.plant_operations import make_plant
from tests.support.trash_operations import sibling_plant

pytestmark = pytest.mark.django_db(transaction=True)
DAY = timedelta(days=1)
TODAY = NOW.astimezone(TIMEZONE).date()
YESTERDAY = TODAY - DAY
FIRST = TODAY.replace(day=1)
MONTH = [FIRST + offset * DAY for offset in range((TODAY - FIRST).days)]
PLANT_CODE, UNIT_CODE = "40W000000000788C", "40W000000000843U"
MARKET_PLANT, UNIT, ORGANIZATION, SUCCESSOR = 788, 843, 31, 32


class WorkerLost(BaseException):
    """Ends a run where a stopped process would, past every handler of errors."""


def energy(day: date, hour: int) -> float:
    """MWh, different on every day."""
    return round(0.03 + day.day / 1000, 6) if 8 <= hour < 17 else 0


class Source:
    """The market's answers at the wire: one plant with one unit, asked by day or by range."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, date, date]] = []
        self.missing: set[date] = set()
        self.cut: set[date] = set()
        self.changed: dict[date, float] = {}
        self.successor_days: set[date] = set()
        self.alter_range: Callable[[list[dict[str, object]]], object] = lambda rows: rows
        self.range_status = 200
        self.headers: dict[str, str] = {}
        self.before: Callable[[str, date], None] = lambda _route, _day: None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        route = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content)
        first = datetime.fromisoformat(body["startDate"]).date()
        last = datetime.fromisoformat(body.get("endDate", body["startDate"])).date()
        self.before(route, first)
        self.asked.append((route, first, last))
        unit = {"id": UNIT, "eic": UNIT_CODE, "name": "Unit"}
        owner = SUCCESSOR if first in self.successor_days else ORGANIZATION
        if route == "power-plant-list-by-organization-id":
            return self._list([{"id": MARKET_PLANT, "eic": PLANT_CODE}])
        if route == "uevcb-list-by-power-plant-id":
            return self._list([unit])
        if route == "organization-list":
            return self._list([{"organizationId": ORGANIZATION}, {"organizationId": SUCCESSOR}])
        if route == "uevcb-list-bulk":
            return self._list([unit | {"orgId": owner}])
        assert route == "dpp-first-version"
        assert body["uevcbId"] == UNIT
        return self._plan(body, first, last)

    def _list(self, items: list[dict[str, object]]) -> httpx.Response:
        return httpx.Response(200, json={"items": items}, headers=self.headers)

    def _plan(self, body: dict[str, object], first: date, last: date) -> httpx.Response:
        rows = [
            {
                "date": f"{day}T{hour:02}:00:00+03:00",
                "time": f"{hour:02}:00",
                "toplam": self.changed.get(day, energy(day, hour)),
                "gunes": self.changed.get(day, energy(day, hour)),
            }
            for day in (first + offset * DAY for offset in range((last - first).days + 1))
            if day not in self.missing
            and (day in self.successor_days) == (body["organizationId"] == SUCCESSOR)
            for hour in range(23 if day in self.cut else 24)
        ]
        if page := body.get("page"):
            assert first == last
            assert isinstance(page, dict)
            return httpx.Response(200, json={"items": rows, "page": page | {"total": len(rows)}})
        if self.range_status != 200:
            return httpx.Response(self.range_status)
        return httpx.Response(200, json={"items": self.alter_range(rows), "page": None})

    @property
    def plans(self) -> list[tuple[date, date]]:
        return [(first, last) for route, first, last in self.asked if route == "dpp-first-version"]

    @property
    def ranges(self) -> list[tuple[date, date]]:
        return [span for span in self.plans if span[0] != span[1]]


@pytest.fixture
def source(monkeypatch: pytest.MonkeyPatch) -> Iterator[Source]:
    answers = Source()
    monkeypatch.setattr(Clock, "elapsed", lambda _clock: 0.0)
    with httpx.Client(transport=httpx.MockTransport(answers)) as transport:
        client = EpiasClient(transport, username=USERNAME, password=PASSWORD)
        monkeypatch.setattr("pyracast.metering.official_schedules.get_epias_client", lambda: client)
        yield answers


def _waiting(
    system: System, plant: Plant, first: date = FIRST, now: datetime = NOW
) -> OfficialScheduleMapping:
    """A plant whose past plans wait; today's plan is another matter and is out of the way."""
    mapping = automatic_mapping(system, plant, first, now)
    enqueue_official_schedule_jobs(now)
    OfficialScheduleJob.objects.filter(
        mapping=mapping, target_date=now.astimezone(TIMEZONE).date()
    ).update(available_at=now + DAY)
    OfficialRequest.objects.all().delete()
    return mapping


@pytest.fixture
def mapping(source: Source, monkeypatch: pytest.MonkeyPatch) -> OfficialScheduleMapping:
    return _waiting(*make_plant(monkeypatch))


def _collect(mapping: OfficialScheduleMapping, now: datetime = NOW) -> None:
    turn = past_plan_turn(OfficialScheduleJob.objects.filter(status="pending"), now, False)
    assert turn is not None
    deliver_official_schedule(turn.work_id, now=now)


def _stored(mapping: OfficialScheduleMapping) -> dict[date, list[Decimal]]:
    stored: dict[date, list[Decimal]] = {}
    for receipt in ScheduleReceipt.objects.filter(mapping=mapping).order_by("pk"):
        hours = OfficialScheduleHour.objects.filter(snapshot_id=receipt.snapshot_id)
        stored[receipt.target_date] = list(
            hours.order_by("interval_start").values_list("planned_mwh", flat=True)
        )
    return stored


def _published(*days: date) -> dict[date, list[Decimal]]:
    return {day: [Decimal(str(energy(day, hour))) for hour in range(24)] for day in days}


def _states(mapping: OfficialScheduleMapping) -> dict[date, str]:
    return dict(
        mapping.collection_jobs.filter(target_date__lt=TODAY).values_list("target_date", "status")
    )


def test_a_month_is_read_in_one_answer_and_each_day_proves_its_own_unit(
    source: Source, mapping: OfficialScheduleMapping
) -> None:
    _collect(mapping)
    assert source.plans == [(YESTERDAY, YESTERDAY), (FIRST, YESTERDAY)]
    assert _stored(mapping) == _published(*MONTH)
    assert set(_states(mapping).values()) == {"succeeded"}
    proofs = Counter(route for route, *_ in source.asked)
    del proofs["dpp-first-version"]
    assert proofs == dict.fromkeys(
        (
            "power-plant-list-by-organization-id",
            "uevcb-list-by-power-plant-id",
            "organization-list",
            "uevcb-list-bulk",
        ),
        len(MONTH),
    )
    # Every day keeps an edition and a receipt of its own; the month's days share its digest.
    editions = OfficialEdition.objects.filter(product="plan").order_by("-target_date")
    digests = [edition.page_digests[0] for edition in editions]
    assert len(digests) == len(MONTH)
    assert len(set(digests[1:])) == 1 != digests[0]
    assert OfficialReceipt.objects.filter(edition__in=editions).count() == len(MONTH)


def test_days_the_month_lacks_are_asked_alone_and_stay_open(
    source: Source, mapping: OfficialScheduleMapping
) -> None:
    missing, cut = MONTH[2], MONTH[4]
    source.missing, source.cut = {missing}, {cut}
    _collect(mapping)
    assert (missing, missing) in source.plans
    assert (cut, cut) in source.plans
    assert len(source.ranges) == 1
    assert _stored(mapping) == _published(*(day for day in MONTH if day not in (missing, cut)))
    states = _states(mapping)
    assert {states[missing], states[cut]} <= {"pending", "awaiting_publication"}


def _another_unit(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    return [row | {"uevcbId": UNIT + 1} for row in rows]


def _first_page(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    return rows[:100]


def _plausible_but_wrong(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    return [row | {"toplam": 0.02, "gunes": 0.02} for row in rows]


def _twice(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    return rows + rows


def _repeated_hour(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    return [rows[1], *rows[1:]]


def _empty_repeat_for_a_lost_hour(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    return [rows[-30] | {"toplam": None, "gunes": None}, *rows[1:]]


def _another_unit_behind_other_power(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    return [rows[0] | {"ruzgar": 1}, rows[1] | {"uevcbId": UNIT + 1}, *rows[2:]]


def _no_list(_rows: object) -> None:
    return None


@pytest.mark.parametrize(
    "answer",
    [
        _another_unit,
        _another_unit_behind_other_power,
        _first_page,
        _plausible_but_wrong,
        _twice,
        _repeated_hour,
        _empty_repeat_for_a_lost_hour,
        _no_list,
    ],
)
def test_a_month_that_does_not_repeat_the_held_day_stores_nothing(
    source: Source,
    mapping: OfficialScheduleMapping,
    answer: Callable[[list[dict[str, object]]], object],
) -> None:
    source.alter_range = answer
    _collect(mapping)
    assert len(source.ranges) == 1
    assert Counter(source.plans) == Counter([(FIRST, YESTERDAY), *((day, day) for day in MONTH)])
    assert _stored(mapping) == _published(*MONTH)
    assert not OfficialIncident.objects.exists()


def test_a_refused_range_falls_back_to_single_days(
    source: Source, mapping: OfficialScheduleMapping
) -> None:
    source.range_status = 400
    _collect(mapping)
    assert len(source.ranges) == 1
    assert _stored(mapping) == _published(*MONTH)


def test_a_held_day_that_changed_since_keeps_the_month_out(
    source: Source, mapping: OfficialScheduleMapping
) -> None:
    OfficialScheduleJob.objects.filter(target_date__lt=YESTERDAY).update(available_at=NOW + LEASE)
    _collect(mapping)
    source.changed = {YESTERDAY: 0.01}
    _collect(mapping, NOW + LEASE)
    assert len(source.ranges) == 1
    assert Counter(source.plans)[MONTH[0], MONTH[0]] == 1
    assert _stored(mapping) == _published(*MONTH)


def test_a_day_without_production_cannot_vouch_for_a_month(
    source: Source, mapping: OfficialScheduleMapping
) -> None:
    source.changed = {YESTERDAY: 0, MONTH[-2]: 0}
    _collect(mapping)
    assert source.plans == [
        *((day, day) for day in (YESTERDAY, MONTH[-2], MONTH[-3])),
        (FIRST, YESTERDAY),
    ]


def test_a_unit_that_changes_owner_within_the_month_is_never_read_from_the_wrong_owner(
    source: Source, mapping: OfficialScheduleMapping
) -> None:
    source.successor_days = {MONTH[3], MONTH[4]}
    _collect(mapping)
    assert _stored(mapping) == _published(*MONTH)
    owners = dict(
        OfficialEdition.objects.filter(product="plan").values_list("target_date", "organization_id")
    )
    assert owners == {
        day: SUCCESSOR if day in source.successor_days else ORGANIZATION for day in MONTH
    }
    assert source.ranges == [(FIRST, YESTERDAY)] * 2


@pytest.mark.parametrize("status", [429, 503])
def test_a_refusal_ends_the_piece_and_loses_no_day(
    source: Source, mapping: OfficialScheduleMapping, status: int
) -> None:
    source.range_status = status
    _collect(mapping)
    assert source.plans == [(YESTERDAY, YESTERDAY), (FIRST, YESTERDAY)]
    states = Counter(_states(mapping).values())
    assert states == {"succeeded": 1, "pending": len(MONTH) - 1}
    source.range_status = 200
    later = NOW + timedelta(hours=2)
    MarketAccount.objects.update(provider_pause_until=None)
    _collect(mapping, later)
    _collect(mapping, later)
    assert _stored(mapping) == _published(*MONTH)


def test_a_lost_worker_leaves_the_rest_of_the_month_to_the_next_piece(
    source: Source, mapping: OfficialScheduleMapping
) -> None:
    lost = MONTH[3]

    def die(_route: str, day: date) -> None:
        if day == lost:
            raise WorkerLost

    source.before = die
    with pytest.raises(WorkerLost):
        _collect(mapping)
    held = [day for day in MONTH if day > lost]
    assert _stored(mapping) == _published(*held)
    source.before = lambda _route, _day: None
    source.asked.clear()
    later = NOW + 2 * LEASE
    deliver_official_schedule(
        OfficialScheduleJob.objects.get(mapping=mapping, target_date=lost).pk, now=later
    )
    assert _stored(mapping) == _published(*MONTH)
    assert not {day for day, last in source.plans if day == last} & set(held)


def test_live_work_goes_between_two_days(source: Source, mapping: OfficialScheduleMapping) -> None:
    today = OfficialScheduleJob.objects.filter(mapping=mapping, target_date=TODAY)

    def plan_of_today_due(route: str, day: date) -> None:
        if (route, day) == ("organization-list", MONTH[5]):
            today.update(available_at=NOW)

    source.before = plan_of_today_due
    _collect(mapping)
    assert _stored(mapping) == _published(*MONTH[5:])
    deliver_official_schedule(today.get().pk, now=NOW)
    assert _stored(mapping) == _published(*MONTH[5:], TODAY)


def test_a_nearly_spent_minute_ends_the_piece_between_two_days(
    source: Source, mapping: OfficialScheduleMapping
) -> None:
    def few_calls_left(route: str, day: date) -> None:
        if (route, day) == ("uevcb-list-by-power-plant-id", MONTH[5]):
            source.headers = {
                "RateLimit-Limit": "60;w=60",
                "RateLimit-Remaining": "9",
                "RateLimit-Reset": "30",
            }

    source.before = few_calls_left
    _collect(mapping)
    assert _stored(mapping) == _published(*MONTH[5:])
    left = mapping.collection_jobs.filter(target_date__in=MONTH[:5])
    assert set(left.values_list("status", "attempts")) == {("pending", 0)}

    source.headers = {}
    source.before = lambda _route, _day: None
    _collect(mapping, NOW + timedelta(minutes=1))
    assert _stored(mapping) == _published(*MONTH)


def test_the_plans_of_a_plant_a_customer_sees_interrupt_a_silent_one(
    source: Source, monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant = make_plant(monkeypatch)
    silent = _waiting(system, plant)
    seen = automatic_mapping(system, sibling_plant(system), FIRST, NOW, provider_plant_id=789)
    ranks = {silent.plant_id: CustomerRank.SILENT, seen.plant_id: CustomerRank.VISIBLE}
    from django.db.models import Case, Value, When

    def rank(path: str) -> Case:
        return Case(
            *(When(**{f"{path}_id": key}, then=Value(value)) for key, value in ranks.items())
        )

    monkeypatch.setattr("pyracast.metering.market_priority.plant_rank", rank)
    monkeypatch.setattr(official_schedule_runtime, "plant_rank", rank)

    def customer_arrives(route: str, day: date) -> None:
        if (route, day) == ("organization-list", MONTH[-2]):
            OfficialScheduleJob.objects.create(
                mapping=seen, target_date=YESTERDAY, available_at=NOW
            )

    source.before = customer_arrives
    _collect(silent)
    assert set(_stored(silent)) == {YESTERDAY, MONTH[-2]}


def test_a_long_piece_hands_the_worker_back(
    source: Source, mapping: OfficialScheduleMapping, monkeypatch: pytest.MonkeyPatch
) -> None:
    spent = 0.0
    monkeypatch.setattr(Clock, "elapsed", lambda _clock: spent)

    def slow(route: str, _day: date) -> None:
        nonlocal spent
        spent += 2 if route == "organization-list" else 0

    source.before = slow
    _collect(mapping)
    assert set(_stored(mapping)) == set(MONTH[-3:])


def test_a_day_that_failed_before_is_asked_alone_in_a_piece_of_its_own(
    source: Source, mapping: OfficialScheduleMapping
) -> None:
    failed = OfficialScheduleJob.objects.get(target_date=MONTH[-2])
    OfficialScheduleJob.objects.filter(pk=failed.pk).update(attempts=1)
    _collect(mapping)
    assert _stored(mapping) == _published(*(day for day in MONTH if day != failed.target_date))
    source.asked.clear()
    deliver_official_schedule(failed.pk, now=NOW)
    assert source.plans == [(failed.target_date, failed.target_date)]


def test_a_day_that_contradicts_the_month_meanwhile_ends_its_use(
    source: Source, mapping: OfficialScheduleMapping
) -> None:
    def corrected(route: str, day: date) -> None:
        if (route, day) == ("organization-list", MONTH[3]):
            edition = OfficialEdition.objects.get(product="plan", target_date=MONTH[5])
            edition.pk, edition.edition_number, edition.payload = (
                None,
                2,
                [[stamp, "0.010000"] for stamp, _ in edition.payload],
            )
            edition.save(force_insert=True)

    source.before = corrected
    _collect(mapping)
    alone = [first for first, last in source.plans if first == last]
    assert alone == [YESTERDAY, *reversed(MONTH[:4])]
    assert len(source.ranges) == 1


def test_a_day_corrected_to_another_owner_does_not_vouch_for_the_first_one(
    source: Source, mapping: OfficialScheduleMapping
) -> None:
    OfficialScheduleJob.objects.filter(target_date__lt=YESTERDAY).update(available_at=NOW + LEASE)
    _collect(mapping)
    edition = OfficialEdition.objects.get(product="plan")
    edition.pk, edition.edition_number, edition.organization_id = None, 2, SUCCESSOR
    edition.save(force_insert=True)
    source.asked.clear()
    _collect(mapping, NOW + LEASE)
    assert source.plans[:2] == [(MONTH[-2], MONTH[-2]), (FIRST, YESTERDAY)]


def test_an_answer_that_changed_ends_the_piece_after_one_day(
    source: Source, mapping: OfficialScheduleMapping, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(source, "_plan", lambda *_: httpx.Response(200, json={"items": "?"}))
    _collect(mapping)
    assert {day for _route, day, _last in source.asked} == {YESTERDAY}
    assert list(
        mapping.collection_jobs.exclude(last_error="").values_list("target_date", "last_error")
    ) == [(YESTERDAY, EpiasJobError.RESPONSE_CHANGED)]


def test_a_new_plant_gets_its_whole_past_year_of_days_at_once(
    source: Source, monkeypatch: pytest.MonkeyPatch
) -> None:
    mapping = _waiting(*make_plant(monkeypatch), first=date(2025, 10, 23))
    days = mapping.collection_jobs.order_by("pk").values_list("target_date", flat=True)
    assert len(days) == 366
    assert days[1] == YESTERDAY
    assert days[365] == TODAY - 365 * DAY


def test_the_last_month_of_a_year_is_read_on_new_years_day(
    source: Source, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2027, 1, 1, 13, tzinfo=TIMEZONE)
    system, plant = make_plant(monkeypatch)
    mapping = _waiting(system, plant, date(2026, 12, 28), now)
    _collect(mapping, now)
    december = [date(2026, 12, day) for day in range(28, 32)]
    assert source.plans == [(december[-1], december[-1]), (date(2026, 12, 1), december[-1])]
    assert _stored(mapping) == _published(*december)
