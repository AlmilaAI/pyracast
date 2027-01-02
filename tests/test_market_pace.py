import json
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from threading import Timer
from unittest.mock import MagicMock
from uuid import uuid4

import httpx
import pytest
from django.contrib.auth.models import User
from django.utils import timezone

from pyracast.background.clock import Clock
from pyracast.epias import AUTH_URL, TIMEZONE, EpiasClient, EpiasError
from pyracast.metering import acquisition, market_admission
from pyracast.metering.collection_models import CheckReason, EpiasSourceKind
from pyracast.metering.market_admission import (
    account_free,
    grant,
    manual_request,
    request_scope,
    reserve,
)
from pyracast.metering.market_priority import METER, PLAN
from pyracast.metering.models import (
    MarketAccount,
    MeterCollection,
    MeterIncident,
    MeterPeriod,
    MeterReceipt,
    MeterRequirement,
    MeterSend,
)
from pyracast.orchestration import dispatcher
from pyracast.orchestration.dispatcher import (
    MarketTurns,
    _publish_between_cycles,
    _publish_market_turn,
)
from tests.support.account_sessions import elsewhere
from tests.support.budgets import captured_statements
from tests.support.epias import PASSWORD, TICKET, USERNAME
from tests.support.meter_acquisition import install_store

pytestmark = pytest.mark.django_db(transaction=True)

AT = datetime(2026, 11, 10, 12, tzinfo=UTC)
MINUTE = timedelta(minutes=1)
HOUR = timedelta(hours=1)
type Answer = Callable[[httpx.Request], httpx.Response]


def reading(
    first: date,
    last: date | None = None,
    *,
    kind: str = EpiasSourceKind.REALTIME_GENERATION,
    background: bool = True,
    reason: str = CheckReason.INITIAL,
    at: datetime = AT,
) -> MeterRequirement:
    feed, _ = MeterCollection.objects.get_or_create(
        source_kind=kind,
        eic="40W000000000001A",
        provider_plant_id=1,
        defaults={"opened_at": AT - 90 * 24 * HOUR},
    )
    return MeterRequirement.objects.create(
        period=MeterPeriod.objects.create(
            collection=feed, period_start=first, period_end=last or first
        ),
        check_key="initial",
        reason=reason,
        background=background,
        scheduled_for=at,
        available_at=at,
    )


def account(**values: object) -> None:
    MarketAccount.objects.update_or_create(pk=1, defaults=values)


def days(count: int) -> list[MeterRequirement]:
    return [reading(AT.date() - timedelta(days=9 + age)) for age in range(count)]


def hours_of(body: dict[str, str]) -> list[dict[str, object]]:
    start = datetime.fromisoformat(body["startDate"])
    count = (datetime.fromisoformat(body["endDate"]) - start) // HOUR + 1
    settlement = "powerplantId" in body
    stamps = [(start + n * HOUR).astimezone(TIMEZONE) for n in range(count)]
    return [
        {
            "date": stamp.isoformat(),
            "hour": stamp.hour if settlement else f"{stamp.hour:02}:00",
            "total": 1.5,
        }
        for stamp in stamps
    ]


def page_of(
    rows: list[dict[str, object]], number: int, size: int, *, echo: int | None = None
) -> httpx.Response:
    shown = echo or size
    return httpx.Response(
        200,
        json={
            "items": rows[(number - 1) * shown : number * shown],
            "page": {"number": number, "size": shown, "total": len(rows)},
        },
    )


def published(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    return page_of(hours_of(body), body["page"]["number"], body["page"]["size"])


class Source:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, answer: Answer = published) -> None:
        install_store(monkeypatch)
        self.answer = answer
        self.sizes: list[int] = []
        client = EpiasClient(
            httpx.Client(transport=httpx.MockTransport(self._respond)),
            username=USERNAME,
            password=PASSWORD,
        )
        monkeypatch.setattr(acquisition, "get_epias_client", lambda: client)

    def _respond(self, request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        self.sizes.append(json.loads(request.content)["page"]["size"])
        return self.answer(request)

    def ask(self, piece: MeterRequirement, now: datetime = AT) -> MeterRequirement:
        acquisition.acquire_meter_period(piece.pk, now=now)
        piece.refresh_from_db()
        return piece


def timed_out(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("slow", request=request)


def html(status: int) -> Answer:
    return lambda _: httpx.Response(status, text="<html>Request rejected</html>")


def allowance(remaining: int, reset: int, *, limit: str = "60;w=60") -> dict[str, str]:
    return {
        "RateLimit-Limit": limit,
        "RateLimit-Remaining": str(remaining),
        "RateLimit-Reset": str(reset),
    }


def published_with(headers: dict[str, str]) -> Answer:
    def answer(request: httpx.Request) -> httpx.Response:
        response = published(request)
        response.headers.update(headers)
        return response

    return answer


REFUSALS = [
    pytest.param(lambda _: httpx.Response(429, headers={"Retry-After": "120"}), 2, 0, id="429"),
    pytest.param(lambda _: httpx.Response(429), 15, 0, id="429-without-a-time"),
    pytest.param(
        lambda _: httpx.Response(429, headers=allowance(0, 600, limit="3600;w=3600")),
        10,
        0,
        id="429-with-the-end-of-its-window",
    ),
    pytest.param(html(403), 15, 1, id="403"),
    pytest.param(html(200), 15, 1, id="html"),
    pytest.param(html(302), 15, 1, id="redirect"),
    pytest.param(lambda _: httpx.Response(500), 1, 1, id="500"),
    pytest.param(
        lambda _: httpx.Response(503, headers={"Retry-After": "300"}), 5, 1, id="503-with-a-time"
    ),
    pytest.param(
        lambda _: httpx.Response(502, headers={"Retry-After": "600"}), 10, 1, id="502-with-a-time"
    ),
    pytest.param(timed_out, 1, 1, id="timeout"),
]


def pause() -> datetime:
    paused = MarketAccount.objects.get().provider_pause_until
    assert paused is not None
    return paused


@pytest.mark.parametrize(("answer", "minutes", "tries"), REFUSALS)
def test_a_refusal_stops_every_request_and_loses_no_piece(
    monkeypatch: pytest.MonkeyPatch, answer: Answer, minutes: int, tries: int
) -> None:
    source = Source(monkeypatch, answer)
    refused, waiting = days(2)

    source.ask(refused)

    assert (refused.status, refused.attempts) == ("pending", tries)
    assert timedelta(0) <= pause() - AT - minutes * MINUTE < MINUTE / 2
    assert MarketAccount.objects.get().last_call_status
    source.answer = published
    assert source.ask(waiting, pause() - timedelta(seconds=1)).attempts == 0
    assert len(source.sizes) == 1
    assert source.ask(waiting, pause()).status == "completed"
    assert not MarketAccount.objects.get().last_call_status
    assert source.ask(refused, AT + HOUR).status == "completed"


def history_pause() -> datetime | None:
    return MarketAccount.objects.get().history_paused_until


def test_the_last_calls_of_the_minute_are_left_to_console_work(
    operator: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = Source(monkeypatch, published_with(allowance(9, 40)))
    first, past = days(2)

    assert source.ask(first).status == "completed"

    nightly = reading(AT.date() - timedelta(days=1), background=False)
    paused = history_pause()
    assert paused is not None
    assert timedelta(seconds=41) <= paused - AT < timedelta(seconds=45)
    assert MarketAccount.objects.get().provider_pause_until is None
    within = paused - timedelta(seconds=1)
    assert reserve(within, METER) is None
    assert source.ask(past, within).attempts == 0
    assert source.ask(nightly, within).attempts == 0
    monkeypatch.setattr(timezone, "now", lambda: within)
    with manual_request(operator.pk) as (token, _):
        assert MarketAccount.objects.get().lease_token == token
    assert reserve(paused, METER) == (METER, nightly.pk)
    assert source.ask(nightly, paused).status == "completed"
    resumed = history_pause()
    assert resumed is not None
    assert reserve(resumed, METER) == (METER, past.pk)


def test_a_spent_minute_costs_only_its_own_rest_however_often_it_comes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = Source(monkeypatch, published_with(allowance(0, 20)))
    for minute, piece in enumerate(days(6)):
        asked = AT + minute * MINUTE
        assert source.ask(piece, asked).status == "completed"
        paused = history_pause()
        assert paused is not None
        assert paused - asked < timedelta(seconds=25)


@pytest.mark.parametrize(
    ("headers", "seconds"),
    [
        pytest.param({}, None, id="nothing-stated"),
        pytest.param(allowance(10, 40), None, id="enough-left"),
        pytest.param(allowance(1, 40, limit="6;w=60"), None, id="small-limit-enough-left"),
        pytest.param(allowance(0, 40, limit="6;w=60"), 41, id="small-limit-spent"),
        pytest.param(allowance(0, 0), 1, id="window-ends-now"),
        pytest.param(allowance(0, 61), None, id="longer-than-the-window"),
        pytest.param(allowance(-1, 40), None, id="unreadable"),
        pytest.param(allowance(0, 40, limit="60"), None, id="no-window"),
        pytest.param({"RateLimit-Remaining": "0"}, None, id="incomplete"),
    ],
)
def test_only_a_stated_and_nearly_spent_allowance_pauses_history(
    monkeypatch: pytest.MonkeyPatch, headers: dict[str, str], seconds: int | None
) -> None:
    source = Source(monkeypatch, published_with(headers))

    assert source.ask(days(1)[0]).status == "completed"

    paused = history_pause()
    if seconds is None:
        assert paused is None
    else:
        assert paused is not None
        assert timedelta(0) <= paused - AT - timedelta(seconds=seconds) < timedelta(seconds=4)


def test_a_refusal_holds_although_the_worker_dies_right_after_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = Source(monkeypatch, html(403))
    refused, waiting = days(2)

    def dies(*_: object) -> None:
        raise SystemExit

    monkeypatch.setattr(acquisition, "store_answer", dies)
    with pytest.raises(SystemExit):
        source.ask(refused)

    lease = MarketAccount.objects.get().lease_expires_at
    assert lease is not None
    assert lease < pause()
    assert not account_free(lease)
    assert source.ask(waiting, lease).attempts == 0
    assert len(source.sizes) == 1


def test_an_hour_behind_a_block_leaves_the_queue_whole(monkeypatch: pytest.MonkeyPatch) -> None:
    source = Source(monkeypatch, html(403))
    pieces = days(8)

    def turn(now: datetime) -> None:
        if chosen := reserve(now, METER):
            source.ask(MeterRequirement.objects.get(pk=chosen[1]), now)

    for minute in range(60):
        turn(AT + minute * MINUTE)
    assert len(source.sizes) == 4
    assert set(MeterRequirement.objects.values_list("status", flat=True)) == {"pending"}

    source.answer = published
    for minute in range(75, 75 + len(pieces)):
        turn(AT + minute * MINUTE)
    assert set(MeterRequirement.objects.values_list("status", flat=True)) == {"completed"}


def test_a_refusal_that_arrives_late_stops_the_request_that_runs_meanwhile() -> None:
    account()
    token = uuid4()
    grant(METER, 1, token, AT + 5 * MINUTE)
    with request_scope(token, Clock(AT), lambda: True):
        MarketAccount.objects.update(provider_pause_until=AT + MINUTE)
        with (
            pytest.raises(EpiasError, match="market_account_unavailable") as stopped,
            request_scope(token, Clock(AT), lambda: True),
        ):
            pytest.fail("A paused account sends nothing.")
    assert stopped.value.retryable


@pytest.mark.parametrize(
    ("first", "last", "hours"),
    [(date(2026, 10, 1), date(2026, 10, 31), 744), (date(2028, 2, 1), date(2028, 2, 29), 696)],
)
def test_a_settled_month_comes_in_one_answer(
    monkeypatch: pytest.MonkeyPatch, first: date, last: date, hours: int
) -> None:
    source = Source(monkeypatch)
    at = datetime(last.year, last.month, last.day, 12, tzinfo=UTC) + timedelta(days=20)
    month = reading(first, last, kind=EpiasSourceKind.SETTLEMENT_INJECTION, at=at)

    assert source.ask(month, at).status == "completed"

    assert source.sizes == [1000]
    receipt = MeterReceipt.objects.get()
    assert receipt.edition is not None
    assert receipt.edition.reported_hours == hours
    assert MeterSend.objects.get(page_number=1).page_size == 1000


def october(**values: str) -> MeterRequirement:
    return reading(
        date(2026, 10, 1),
        date(2026, 10, 31),
        kind=EpiasSourceKind.SETTLEMENT_INJECTION,
        **values,  # type: ignore[arg-type]
    )


def test_a_month_that_began_late_is_stored_as_it_is(monkeypatch: pytest.MonkeyPatch) -> None:
    def from_the_17th(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        return page_of(hours_of(body)[16 * 24 :], 1, body["page"]["size"])

    source = Source(monkeypatch, from_the_17th)

    assert source.ask(october()).status == "completed_partial"
    assert source.sizes == [1000]


def test_a_repair_asks_a_month_in_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    source = Source(monkeypatch)

    assert source.ask(october(reason=CheckReason.REPAIR)).status == "completed"
    assert source.sizes == [100] * 8


def capped_quietly(request: httpx.Request) -> httpx.Response:
    return page_of(hours_of(json.loads(request.content))[:100], 1, 1000)


def cut_short(request: httpx.Request) -> httpx.Response:
    rows = hours_of(json.loads(request.content))
    page = {"number": 1, "size": 1000, "total": len(rows)}
    return httpx.Response(200, json={"items": rows[:100], "page": page})


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(lambda _: httpx.Response(400), id="400"),
        pytest.param(lambda _: httpx.Response(500), id="500"),
        pytest.param(
            lambda request: page_of(hours_of(json.loads(request.content)), 1, 1000, echo=100),
            id="its-own-size",
        ),
        pytest.param(
            lambda request: httpx.Response(
                200, json={"items": hours_of(json.loads(request.content))}
            ),
            id="no-page",
        ),
        pytest.param(cut_short, id="cut"),
        pytest.param(capped_quietly, id="capped-quietly"),
    ],
)
def test_a_month_refused_in_one_answer_comes_in_pages_from_then_on(
    monkeypatch: pytest.MonkeyPatch, answer: Answer
) -> None:
    def pages_only(request: httpx.Request) -> httpx.Response:
        size = json.loads(request.content)["page"]["size"]
        return answer(request) if size > 100 else published(request)

    source = Source(monkeypatch, pages_only)
    month = october()
    earlier = reading(
        date(2026, 9, 1), date(2026, 9, 30), kind=EpiasSourceKind.SETTLEMENT_INJECTION
    )

    assert source.ask(month).status == "pending"
    assert not MeterIncident.objects.exists()
    assert source.ask(month, AT + 5 * MINUTE).status == "completed"
    assert source.ask(earlier, AT + 6 * MINUTE).status == "completed"
    assert source.sizes == [1000] + [100] * 16


def test_an_outage_does_not_give_up_whole_months(monkeypatch: pytest.MonkeyPatch) -> None:
    source = Source(monkeypatch, timed_out)
    month = october()
    earlier = reading(
        date(2026, 9, 1), date(2026, 9, 30), kind=EpiasSourceKind.SETTLEMENT_INJECTION
    )

    source.ask(month)
    source.answer = published

    assert source.ask(earlier, AT + 5 * MINUTE).status == "completed"
    assert source.sizes == [1000, 1000]


def test_a_full_queue_gets_no_market_work(monkeypatch: pytest.MonkeyPatch) -> None:
    live = reading(AT.date() - timedelta(days=1), background=False)
    monkeypatch.setattr(dispatcher, "queue_full", lambda *_: True)

    _publish_market_turn({"collect_epias": MagicMock()})

    assert reserve(AT) == (METER, live.pk)


def test_work_that_ended_before_its_message_came_gives_the_account_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = Source(monkeypatch)
    ended = reading(AT.date() - timedelta(days=1), background=False)
    assert reserve(AT) == (METER, ended.pk)
    MeterRequirement.objects.filter(pk=ended.pk).update(status="superseded")
    tonight = reading(AT.date() - timedelta(days=2), background=False)

    source.ask(ended)

    assert source.sizes == []
    assert reserve(AT) == (METER, tonight.pk)


def test_live_work_takes_the_place_between_cycles_before_a_past_reading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_store(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: AT)
    days(1)
    live = reading(AT.date() - timedelta(days=1), background=False)
    actors = {
        name: MagicMock()
        for name in (
            "send_outbound_mail",
            "send_outreach_mail",
            "update_forecast_forward",
            "collect_epias",
            METER,
        )
    }

    _publish_between_cycles(actors, MagicMock(), MarketTurns(actors, failed=False))

    actors[METER].send.assert_called_once_with(live.pk)


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
def test_the_dispatcher_leaves_a_waiting_reservation_unlocked() -> None:
    account(kind=METER, work_id=1, reserved_until=AT + MINUTE)

    with captured_statements() as asked:
        assert reserve(AT) is None

    assert not any("advisory" in statement for statement in asked)


@pytest.fixture
def operator() -> User:
    return User.objects.create(username="operator", is_staff=True, is_superuser=True)


@pytest.mark.parametrize("held", ["lease_expires_at", "reserved_until"])
def test_a_person_waits_for_the_request_that_is_running(operator: User, held: str) -> None:
    values: dict[str, object] = {held: timezone.now() + 5 * MINUTE}
    if held == "lease_expires_at":
        values["lease_token"] = uuid4()
    account(kind=PLAN, work_id=7, **values)
    freed = Timer(
        0.5,
        lambda: elsewhere(
            lambda: MarketAccount.objects.update(
                kind="", work_id=None, lease_token=None, lease_expires_at=None, reserved_until=None
            )
        ),
    )
    freed.start()
    with manual_request(operator.pk) as (token, _):
        assert MarketAccount.objects.get().lease_token == token
    freed.join()
    assert account_free(timezone.now())


def test_a_person_is_refused_after_the_wait_and_at_once_in_a_pause(
    operator: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits: list[float] = []
    monkeypatch.setattr("pyracast.metering.market_admission.time.sleep", waits.append)
    monkeypatch.setattr(market_admission, "PERSON_WAIT_SECONDS", 0.05)
    account(kind=PLAN, work_id=7, reserved_until=timezone.now() + 5 * MINUTE)
    with (
        pytest.raises(EpiasError, match="market_account_unavailable"),
        manual_request(operator.pk),
    ):
        pytest.fail("The account is taken.")
    assert waits

    waits.clear()
    account(
        kind="",
        work_id=None,
        reserved_until=None,
        provider_pause_until=timezone.now() + 5 * MINUTE,
    )
    with (
        pytest.raises(EpiasError, match="market_account_unavailable"),
        manual_request(operator.pk),
    ):
        pytest.fail("The source refused.")
    assert waits == []
