from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from django.db import connection, transaction
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from dramatiq import Message
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member, Platform
from pyracast.epias import AUTH_URL, EpiasClient, EpiasError
from pyracast.errors import DomainError, ErrorCode
from pyracast.metering.code_state import plant_code_state, workspace_code_state
from pyracast.metering.market_admission import may_claim, reserve
from pyracast.metering.market_priority import history_allowed, leading
from pyracast.metering.models import (
    EicVerification,
    EpiasCollectionJob,
    EpiasConnection,
    EpiasConnectionRevision,
    MarketAccount,
    PlantCodeProposal,
)
from pyracast.metering.operations import connect_epias, reconnect_epias, retry_eic_lookup
from pyracast.metering.plant_codes import connect_accepted_proposal, connect_proposal, propose_code
from pyracast.orchestration import dispatcher
from pyracast.orchestration.kinds import register_actors
from pyracast.plants.capacity import Values
from pyracast.plants.models import Plant, PlantEvent
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.regions.models import Region
from pyracast.trash import purge_expired, trash_region
from tests.support.api import verified_admin
from tests.support.concurrency import behind_open_transaction
from tests.support.delivery_health import health_count
from tests.support.domain import NOW, System, make_system
from tests.support.epias import PASSWORD, TICKET, USERNAME
from tests.support.meter_periods import Meter, attach
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)

RT = "powerplant-list"
ST = "injection-quantity-powerplant-list"
CODE = "40W0000000000014"
SECOND = "40W0000000000022"
THIRD = "40X000000000001R"
LIFETIME = timedelta(hours=6)
RECHECK = timedelta(minutes=5)


def row(key: int, code: str | None, name: str = "Solar") -> dict[str, object]:
    return {"id": key, "eic": code, "name": name, "shortName": "S"}


class Market:
    def __init__(self, patch: pytest.MonkeyPatch) -> None:
        self.patch = patch
        self.now = NOW
        self.broker = StubBroker()
        self.actors = register_actors(self.broker)
        self.calls: list[str] = []
        self.realtime = [row(71, CODE), row(72, SECOND)]
        self.settlement = [row(91, CODE), row(92, SECOND)]
        self.answer: Callable[[], httpx.Response] | None = None
        self.during: Callable[[], None] | None = None
        patch.setattr(timezone, "now", lambda: self.now)

    def respond(self, request: httpx.Request) -> httpx.Response:
        assert not connection.in_atomic_block
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        endpoint = request.url.path.split("/")[-1]
        if endpoint not in (RT, ST):
            return httpx.Response(200, json={"items": []})
        self.calls.append(endpoint)
        if self.during:
            action, self.during = self.during, None
            action()
        if self.answer:
            return self.answer()
        return httpx.Response(
            200, json={"items": self.realtime if endpoint == RT else self.settlement}
        )

    def site(self, label: str) -> tuple[System, Plant]:
        with self.patch.context() as patch:
            return make_plant(patch, label=label)

    def propose(self, label: str, code: str = CODE) -> PlantCodeProposal:
        system, plant = self.site(label)
        propose_code(
            Member(system.member),
            system.tenant.pk,
            plant.region_id,
            plant.pk,
            code,
            expected_version=workspace_code_state(plant).version,
        )
        return PlantCodeProposal.objects.open().get(plant=plant)

    def dispatch(self) -> int:
        return dispatcher.dispatch_epias(self.actors, now=self.now)

    def deliver(self) -> str:
        queue = self.broker.queues["epias"]
        message = Message.decode(queue.get_nowait())
        self.actors[message.actor_name](*message.args)
        queue.task_done()
        return str(message.actor_name)

    def cycle(self, ticks: int = 5) -> None:
        for _ in range(ticks):
            if self.dispatch():
                self.deliver()


@pytest.fixture
def market(monkeypatch: pytest.MonkeyPatch) -> Iterator[Market]:
    provider = Market(monkeypatch)
    with httpx.Client(transport=httpx.MockTransport(provider.respond)) as http:
        client = EpiasClient(http, username=USERNAME, password=PASSWORD)
        monkeypatch.setattr("pyracast.metering.client._cached_client", lambda: client)
        yield provider


def accept(proposal: PlantCodeProposal) -> str:
    plant = proposal.plant
    member = proposal.proposed_by
    assert member is not None
    version = workspace_code_state(plant).version
    state = connect_proposal(
        Member(member), plant.region.tenant_id, plant.region_id, plant.pk, proposal.pk, version
    )
    assert state.proposal.state == "accepted"
    return version


def verify(proposal: PlantCodeProposal, access: Platform) -> None:
    assert connect_epias(
        proposal.plant_id,
        access=access,
        proposal_id=proposal.pk,
        provider_plant_id=71,
        expected_version=plant_code_state(proposal.plant).version,
    )


def confirmed_choice(market: Market) -> PlantCodeProposal:
    market.realtime.append(row(73, CODE))
    proposal = market.propose("review")
    market.cycle()
    _, operator = verified_admin()
    verify(proposal, Platform(operator))
    market.cycle()
    proposal.refresh_from_db()
    assert proposal.operator_verified
    return proposal


def test_directory_reader_rejects_unproven_single_page_answers() -> None:
    invalid: list[Mapping[str, object]] = [
        {"errors": ["partial"]},
        {"error": "partial"},
        *[
            {"page": {key: value}}
            for key, value in (
                ("total", 2),
                ("totalElements", 3),
                ("totalPages", 2),
                ("number", 2),
                ("pageNumber", 1),
                ("size", 0),
                ("hasNext", True),
                ("next", "page2"),
            )
        ],
        {"items": [row(2**63, SECOND)]},
    ]
    accepted: list[object] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        return httpx.Response(200, json={"items": [row(71, CODE)], **payload})

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        client = EpiasClient(http, username=USERNAME, password=PASSWORD)
        for read in (client.list_plants, client.list_settlement_plants):
            for payload in invalid:
                try:
                    read()
                except EpiasError:
                    continue
                accepted.append(payload)
            payload = {"items": []}
            assert read() == ()
            payload = {"items": [row(71, None)]}
            assert read()[0].eic is None
    assert accepted == []


@pytest.mark.parametrize(
    "bad",
    [
        {"items": []},
        {"items": [row(9, None)]},
        {"items": [row(9, SECOND)], "page": {"total": 2}},
        {"items": [row(9, SECOND)], "error": "partial"},
        {"items": [row(2**63, SECOND)]},
        {"items": [row(9, CODE), row(9, SECOND)]},
        None,
    ],
    ids=["empty", "unkeyed", "page", "error", "overflow", "duplicate", "truncated"],
)
def test_incomplete_directories_never_decide_absence(
    market: Market, bad: dict[str, object] | None
) -> None:
    proposal = market.propose("check")
    market.cycle()
    version = accept(proposal)
    _, operator = verified_admin()
    assert retry_eic_lookup(
        proposal.plant_id,
        access=Platform(operator),
        proposal_id=proposal.pk,
        expected_version=plant_code_state(proposal.plant).version,
    )
    market.now += LIFETIME
    market.answer = lambda: (
        httpx.Response(200, json=bad) if bad else httpx.Response(200, content=b'{"items": [')
    )
    for _ in range(6):
        market.cycle(2)
        market.now += timedelta(hours=2)
    proposal.refresh_from_db()
    assert (proposal.outcome, proposal.accepted_version) == ("pending", version)
    assert workspace_code_state(proposal.plant).proposal.state == "checking"


@pytest.mark.parametrize("scope_name", ["realtime", "settlement"])
def test_a_directory_with_under_half_the_keyed_plants_retries(
    market: Market, scope_name: str
) -> None:
    from pyracast.metering.directory_models import (
        DirectoryContent,
        DirectoryHead,
        DirectoryRefresh,
        DirectoryScope,
    )
    from pyracast.metering.market_directory import request_directory_refresh

    scope = DirectoryScope(scope_name)
    plants = [row(100 + n, f"40W{n:013d}") for n in range(44)]
    answer = plants
    market.answer = lambda: httpx.Response(200, json={"items": answer})
    request_directory_refresh([scope], market.now)
    market.cycle(1)
    first = DirectoryRefresh.objects.get(scope=scope)
    assert first.status == "succeeded"

    market.now += LIFETIME
    answer = [*plants[:21], *(row(100 + n, None) for n in range(21, 44))]
    request_directory_refresh([scope], market.now)
    market.cycle(1)
    refresh = DirectoryRefresh.objects.exclude(pk=first.pk).get(scope=scope)
    assert (refresh.status, refresh.last_error) == ("pending", "partial_data")
    assert refresh.available_at >= market.now + RECHECK
    assert DirectoryHead.objects.get(scope=scope).current_edition_id == first.published_edition_id
    assert DirectoryContent.objects.filter(scope=scope).count() == 1

    market.now = refresh.available_at
    answer = plants[:22]
    market.cycle(1)
    refresh.refresh_from_db()
    assert (refresh.status, refresh.attempts) == ("succeeded", 2)
    assert DirectoryHead.objects.get(scope=scope).current_edition_id == refresh.published_edition_id


@pytest.mark.parametrize("lost", [False, True])
def test_two_workspaces_share_one_download_even_if_the_first_leaves(
    market: Market, lost: bool
) -> None:
    def submit(label: str, code: str) -> tuple[System, Plant, Client, str]:
        system, plant = market.site(label)
        client = Client()
        client.force_login(system.member)
        path = f"/api/tenants/{system.tenant.pk}/regions/{plant.region_id}/plants/{plant.pk}/code/"
        reply = client.post(
            path,
            {
                "operation": "propose",
                "code": code,
                "expected_version": client.get(path).json()["version"],
            },
            content_type="application/json",
        )
        assert reply.status_code == 200, reply.content
        return system, plant, client, path

    system, plant, first, path = submit("east", CODE)
    assert market.dispatch() == 1
    if lost:
        state = first.get(path).json()
        assert (
            first.post(
                path,
                {
                    "operation": "withdraw",
                    "proposal_id": state["proposal"]["id"],
                    "expected_version": state["version"],
                },
                content_type="application/json",
            ).status_code
            == 200
        )
        trash_region(Member(system.member), system.tenant.pk, plant.region_id)
        assert purge_expired(NOW + timedelta(days=31))["plants"] == 1
    _, _, second, other = submit("west", SECOND)
    market.deliver()
    assert market.calls
    market.cycle()
    if not lost:
        assert first.get(path).json()["proposal"]["state"] == "found"
    assert second.get(other).json()["proposal"]["state"] == "found"
    assert market.calls == [RT, ST]


def test_positive_hits_expire_at_six_hours(market: Market) -> None:
    market.propose("first")
    market.cycle()
    assert market.calls == [RT, ST]
    market.now += LIFETIME - timedelta(seconds=1)
    warm = market.propose("warm", SECOND)
    market.cycle()
    assert workspace_code_state(warm.plant).proposal.state == "found"
    assert market.calls == [RT, ST]
    market.now += timedelta(seconds=1)
    cold = market.propose("cold")
    market.cycle()
    assert workspace_code_state(cold.plant).proposal.state == "found"
    assert market.calls == [RT, ST] * 2


def test_misses_during_and_after_download_share_the_five_minute_recheck(market: Market) -> None:
    market.propose("first")
    market.realtime.pop()
    missing: list[PlantCodeProposal] = []

    def during() -> None:
        market.now += timedelta(seconds=3)
        missing.append(market.propose("during", SECOND))
        market.now = NOW + timedelta(seconds=10)

    market.during = during
    market.cycle()
    market.now = NOW + timedelta(minutes=1)
    missing.extend(market.propose(f"late{i}", THIRD) for i in range(9))
    market.now = NOW + RECHECK - timedelta(seconds=1)
    market.cycle()
    assert [workspace_code_state(p.plant).proposal.state for p in missing] == ["checking"] * 10
    assert market.calls == [RT, ST]
    market.now += timedelta(seconds=1)
    market.realtime.append(row(72, SECOND))
    market.cycle()
    assert [workspace_code_state(p.plant).proposal.state for p in missing] == ["found"] + [
        "not_found"
    ] * 9
    for _ in range(2):
        market.now += RECHECK
        market.cycle()
    assert market.calls == [RT, ST, RT]


def writes() -> tuple[int, ...]:
    return (
        EpiasConnection.objects.count(),
        EpiasConnectionRevision.objects.count(),
        EpiasCollectionJob.objects.count(),
        PlantEvent.objects.count(),
    )


def test_accepted_proposal_waits_for_equivalent_fresh_evidence(market: Market) -> None:
    proposal = market.propose("ready")
    market.cycle()
    version = accept(proposal)
    market.now += LIFETIME
    before = writes()
    assert not connect_accepted_proposal(proposal.pk)
    assert writes() == before
    proposal.refresh_from_db()
    assert proposal.accepted_version == version
    market.cycle()
    assert market.calls == [RT, ST] * 2
    assert EpiasConnection.objects.get(plant=proposal.plant).provider_plant_id == 71


def test_conflicting_publication_blocks_activation_before_local_application(market: Market) -> None:
    proposal = market.propose("accepted")
    market.cycle()
    market.now += RECHECK
    market.propose("miss", THIRD)
    assert market.dispatch() == 1
    version = accept(proposal)
    market.realtime[0] = row(71, CODE, "Renamed")
    market.deliver()
    before = writes()
    assert not connect_accepted_proposal(proposal.pk)
    assert writes() == before
    proposal.refresh_from_db()
    assert proposal.accepted_version == version
    market.cycle()
    proposal.refresh_from_db()
    assert proposal.resolution == "replaced"
    current = PlantCodeProposal.objects.open().get(plant=proposal.plant)
    assert current.accepted_at is None
    assert current.epias_name == "Renamed"


def test_console_refreshes_expired_verified_choices_in_both_languages(market: Market) -> None:
    proposal = confirmed_choice(market)
    market.now += LIFETIME

    def submit(language: str) -> tuple[int, str]:
        client, _ = verified_admin()
        response = client.post(
            reverse("admin:workspace_plant", args=(proposal.plant.region_id,)),
            {
                "action": "epias_connect_proposal",
                "epias-proposal_id": proposal.pk,
                "epias-expected_version": plant_code_state(proposal.plant).version,
            },
            HTTP_ACCEPT_LANGUAGE=language,
        )
        return response.status_code, response.content.decode()

    before = writes()
    for language, text in (
        ("en", "Market directory evidence is being refreshed. Try again shortly."),
        ("tr", "Piyasa dizini kan\u0131t\u0131 yenileniyor. K\u0131sa süre sonra tekrar deneyin."),
    ):
        status, page = submit(language)
        assert status == 200
        assert text in page
        assert writes() == before
    market.cycle()
    assert submit("en")[0] == 302
    assert EpiasConnection.objects.get(plant=proposal.plant).provider_plant_id == 71


def test_local_application_continues_during_cooldown_and_broker_saturation(market: Market) -> None:
    market.realtime.extend([row(73, CODE), row(7, THIRD)])
    market.settlement.append(row(97, THIRD))
    choice = market.propose("manual")
    accepted = market.propose("ready", SECOND)
    market.cycle()
    accept(accepted)
    market.now += timedelta(minutes=1)
    system, plant = market.site("service")
    linked = attach(market.patch, plant, system.admin, market.now, Meter(7, None, THIRD))
    reconnect_epias(
        plant.pk, access=Platform(system.admin), expected_version=plant_code_state(plant).version
    )
    verify(choice, Platform(system.admin))
    pending = market.propose("new", SECOND)
    MarketAccount.objects.filter(pk=1).update(provider_pause_until=NOW + timedelta(hours=1))
    market.patch.setattr(dispatcher, "queue_full", lambda *_: True)
    calls = list(market.calls)
    assert market.dispatch() == 0
    assert workspace_code_state(pending.plant).proposal.state == "found"
    assert not EicVerification.objects.exists()
    choice.refresh_from_db()
    assert choice.operator_verified
    linked.refresh_from_db()
    assert linked.settlement_plant_id == 97
    assert EpiasConnection.objects.filter(plant=accepted.plant).exists()
    assert market.calls == calls
    assert MarketAccount.objects.get(pk=1).work_id is None


def flood(sizes: tuple[int, ...]) -> list[PlantCodeProposal]:
    proposals: list[PlantCodeProposal] = []
    for index, size in enumerate(sizes):
        system = make_system(label=f"group{index}")
        regions = Region.objects.bulk_create(
            [
                Region(
                    tenant=system.tenant,
                    name=f"site{i}",
                    latitude=34 + i / 100,
                    longitude=32,
                    timezone="Europe/Istanbul",
                )
                for i in range(size)
            ]
        )
        plants = Plant.objects.bulk_create([Plant(region=r, name=r.name) for r in regions])
        for i, plant in enumerate(plants):
            propose_code(
                Member(system.member),
                system.tenant.pk,
                plant.region_id,
                plant.pk,
                (CODE, SECOND, THIRD)[i % 3],
                from_creation=True,
            )
        proposals.extend(
            PlantCodeProposal.objects.open()
            .filter(plant__region__tenant=system.tenant)
            .order_by("pk")
        )
    return proposals


def test_three_hundred_proposals_share_fair_batches_and_follow_changes(market: Market) -> None:
    proposals = flood((250, 25, 25))
    market.realtime.append(row(74, SECOND))
    market.settlement.append(row(93, THIRD))
    market.cycle(3)
    assert market.calls == [RT, ST]
    for index in (0, 250, 275):
        assert workspace_code_state(proposals[index].plant).proposal.state == "found"
    market.cycle(6)
    assert not PlantCodeProposal.objects.filter(outcome="pending").exists()
    assert PlantCodeProposal.objects.filter(outcome="ambiguous").count() == 99
    assert PlantCodeProposal.objects.filter(outcome="not_found").count() == 99
    for name in ("South", "Solar"):
        market.now += RECHECK
        market.propose(name, THIRD if name == "South" else SECOND)
        market.realtime = [row(71, CODE, name), row(7, THIRD)]
        market.cycle(9)
        assert set(
            PlantCodeProposal.objects.open().filter(eic=CODE).values_list("epias_name", flat=True)
        ) == {name}
        assert (
            not PlantCodeProposal.objects.open()
            .filter(eic=THIRD)
            .exclude(outcome="matched")
            .exists()
        )
        assert (
            not PlantCodeProposal.objects.open()
            .filter(eic=SECOND)
            .exclude(outcome="not_found")
            .exists()
        )
    assert market.calls == [RT, ST, RT, RT]


def test_live_scheduling_precedes_local_matching_and_activation(market: Market) -> None:
    order: list[str] = []

    def record(name: str, fn: Callable[..., object]) -> Callable[..., object]:
        def scheduled(*args: object, **kwargs: object) -> object:
            order.append(name)
            return fn(*args, **kwargs)

        return scheduled

    for name in (
        "enqueue_due_epias_jobs",
        "enqueue_official_schedule_jobs",
        "enqueue_discovery",
        "expire_meter_jobs",
        "reconcile_market_directory",
        "reconcile_production",
    ):
        if hasattr(dispatcher, name):
            market.patch.setattr(dispatcher, name, record(name, getattr(dispatcher, name)))
    market.dispatch()
    assert order == [
        "enqueue_due_epias_jobs",
        "enqueue_official_schedule_jobs",
        "enqueue_discovery",
        "expire_meter_jobs",
        "reconcile_market_directory",
        "reconcile_production",
    ]


def test_morning_opportunity_blocks_reservation_and_claim(market: Market) -> None:
    def morning(now: datetime, through: datetime) -> bool:
        assert through > now
        return True

    market.propose("queued")
    market.patch.setattr(dispatcher, "queue_full", lambda *_: True)
    market.dispatch()
    assert not history_allowed(NOW, extra_live_due=morning)
    assert leading(NOW, extra_live_due=morning) is None
    assert reserve(NOW, extra_live_due=morning) is None
    work = reserve(NOW)
    assert work
    assert work[0] == "refresh_market_directory"
    with transaction.atomic():
        assert not may_claim(*work, NOW, require_reservation=True, extra_live_due=morning)
    assert reserve(NOW) == work


def test_verified_choices_survive_unrelated_changes_until_the_chosen_row_changes(
    market: Market,
) -> None:
    proposal = confirmed_choice(market)
    original = plant_code_state(proposal.plant)
    for i in range(2):
        market.now += RECHECK
        market.propose(f"miss{i}", THIRD)
        if i:
            market.realtime[0] = row(71, CODE, "Changed")
        else:
            market.realtime[1] = row(72, SECOND, "Unrelated")
        market.cycle()
        proposal.refresh_from_db()
        if not i:
            assert proposal.operator_verified
            assert plant_code_state(proposal.plant) == original
    proposal.refresh_from_db()
    assert proposal.resolution == "replaced"
    current = PlantCodeProposal.objects.open().get(plant=proposal.plant)
    assert not current.operator_verified
    assert current.outcome == "ambiguous"


def test_revoked_operator_cannot_verify_or_enrich(market: Market) -> None:
    proposal = market.propose("review")
    market.realtime.append(row(73, CODE))
    market.cycle()
    system, plant = market.site("live")
    linked = attach(market.patch, plant, system.admin, NOW, Meter(7, None, THIRD))
    before = writes()
    verify(proposal, Platform(system.admin))
    assert reconnect_epias(
        plant.pk, access=Platform(system.admin), expected_version=plant_code_state(plant).version
    )
    system.admin.is_active = False
    system.admin.save(update_fields=["is_active"])
    market.cycle()
    assert not EicVerification.objects.exists()
    proposal.refresh_from_db()
    assert not proposal.operator_verified
    linked.refresh_from_db()
    assert linked.settlement_plant_id is None
    assert writes() == before


def test_known_settlement_identity_changes_require_private_review(market: Market) -> None:
    from pyracast.metering.models import EpiasMeterEvidence

    system, plant = market.site("live")
    linked = attach(market.patch, plant, system.admin, NOW, Meter(71, 90, CODE))
    before_version = workspace_code_state(plant).version
    system2, moved = market.site("moved")
    old = attach(market.patch, moved, system2.admin, NOW, Meter(72, 92, SECOND))

    def persisted() -> tuple[object, ...]:
        return (
            EpiasConnection.objects.values().get(pk=old.pk),
            list(EpiasConnectionRevision.objects.filter(connection=old).order_by("pk").values()),
            list(PlantCodeProposal.objects.open().filter(plant=moved).values()),
            list(EpiasCollectionJob.objects.filter(connection=old).order_by("pk").values()),
        )

    EpiasCollectionJob.objects.filter(connection=old).delete()
    snapshot = persisted()
    market.now += timedelta(minutes=1)
    market.realtime = [row(71, CODE, "Solar plant"), row(72, SECOND, "Solar plant")]
    Region.objects.filter(pk=moved.region_id).update(revision=2)
    market.propose("request")
    market.cycle()
    linked.refresh_from_db()
    old.refresh_from_db()
    assert (linked.provider_plant_id, linked.settlement_plant_id, linked.revision) == (71, 90, 1)
    assert RT in market.calls
    assert ST in market.calls
    assert persisted() == snapshot
    assert workspace_code_state(plant).proposal.state == "none"
    assert workspace_code_state(plant).version == before_version
    assert plant_code_state(plant).proposal.state == "needs_review"
    assert linked.settlement_candidates == []
    hold = EpiasMeterEvidence.objects.get(connection=linked, outcome="contradicted")
    assert hold.settlement_plant_id == 90
    assert [item["id"] for item in hold.settlement_candidates] == [91]
    assert (
        not EpiasCollectionJob.objects.filter(connection=linked, source_kind="settlement_injection")
        .exclude(status="superseded")
        .exists()
    )


def test_unapproved_plants_share_onboarding_checks_without_activation(market: Market) -> None:
    for state in ("pending", "rejected", "suspended"):
        proposal = market.propose(state)
        Region.objects.filter(pk=proposal.plant.region_id).update(status=state)
    market.cycle()
    assert PlantCodeProposal.objects.filter(outcome="matched").count() == 3
    assert not EpiasConnection.objects.exists()
    assert not EpiasCollectionJob.objects.exists()
    assert market.calls == [RT, ST]


@pytest.mark.parametrize(
    "failure", ["503", "timeout", "schema", "429", "credentials", "directory401"]
)
def test_failed_acquisition_preserves_consent_and_pending_checks(
    market: Market, failure: str
) -> None:
    market.realtime.append(row(73, CODE))
    review = market.propose("review")
    system = make_system(approved=False, label="awaiting")
    start = date(2025, 10, 23)
    member = Member(system.member)
    plant = create_plant(
        member,
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=start, name="Awaiting"),
        Values(100, 130, start),
    )
    propose_code(
        member,
        system.tenant.pk,
        plant.region_id,
        plant.pk,
        SECOND,
        expected_version=workspace_code_state(plant).version,
    )
    ready = PlantCodeProposal.objects.open().get(plant=plant)
    market.cycle()
    version = accept(ready)

    def consent() -> tuple[object, ...]:
        ready.refresh_from_db()
        return (
            ready.accepted_by_id,
            ready.accepted_at,
            ready.accepted_origin,
            ready.accepted_version,
        )

    original = consent()
    assert original == (system.member.pk, NOW, "workspace", version)
    market.now += LIFETIME
    operator = Platform(system.admin)
    assert retry_eic_lookup(
        plant.pk,
        access=operator,
        proposal_id=ready.pk,
        expected_version=plant_code_state(plant).version,
    )
    assert consent() == original
    assert ready.outcome == "pending"
    verify(review, operator)
    intent = EicVerification.objects.get(lookup=review)
    pending = market.propose("pending")
    assert pending.outcome == "pending"
    requests: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL and failure != "credentials":
            return httpx.Response(201, text=TICKET)
        requests.append(str(request.url))
        if failure == "timeout":
            raise httpx.ReadTimeout("timeout")
        if failure == "schema":
            return httpx.Response(200, json={"items": [None]})
        return httpx.Response(401 if failure in ("credentials", "directory401") else int(failure))

    paused = failure in ("credentials", "429")
    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        client = EpiasClient(http, username=USERNAME, password=PASSWORD)
        market.patch.setattr("pyracast.metering.client._cached_client", lambda: client)
        for _ in range(6):
            market.cycle(3)
            if paused:
                pause = MarketAccount.objects.get(pk=1).provider_pause_until
                assert pause is not None
                assert pause > market.now
                assert market.dispatch() == 0
            market.now += timedelta(minutes=61)
    assert requests
    assert all((url == AUTH_URL) == (failure == "credentials") for url in requests)
    pending.refresh_from_db()
    review.refresh_from_db()
    assert (
        consent(),
        ready.retired_at,
        ready.outcome,
        pending.outcome,
        review.manual_error,
        EicVerification.objects.filter(pk=intent.pk).exists(),
    ) == (original, None, "pending", "pending", "", True)


@pytest.mark.parametrize("value", ["  40w0000000000014  ", "40w0000000000014"])
def test_external_codes_only_allow_ascii_case_and_edge_spaces(market: Market, value: str) -> None:
    market.realtime = [
        row(71, value),
        row(72, "40W 0000000000014"),
        row(73, "40W\u200b0000000000014"),
        row(74, "40W000000000001İ"),
    ]
    proposal = market.propose("irregular")
    market.cycle()
    proposal.refresh_from_db()
    assert (proposal.outcome, proposal.provider_plant_id) == ("matched", 71)


def test_publication_waits_for_an_activation_using_the_current_directory(market: Market) -> None:
    proposal = market.propose("accepted")
    market.cycle()
    market.now += RECHECK
    market.propose("miss", THIRD)
    assert market.dispatch() == 1
    accept(proposal)
    market.realtime[0] = row(78, CODE)
    activated, _ = behind_open_transaction(
        lambda: connect_accepted_proposal(proposal.pk), market.deliver, expect_waiter="blocks"
    )
    assert activated
    assert EpiasConnection.objects.get(plant=proposal.plant).provider_plant_id == 71


def test_unrelated_activations_can_share_the_same_directory(market: Market) -> None:
    first, second = market.propose("one"), market.propose("two", SECOND)
    market.cycle()
    accept(first)
    accept(second)
    assert behind_open_transaction(
        lambda: connect_accepted_proposal(first.pk),
        lambda: connect_accepted_proposal(second.pk),
        expect_waiter="returns",
    ) == (True, True)


@pytest.mark.parametrize("held", [False, True])
def test_console_distinguishes_conflicting_evidence_from_an_exclusive_hold(
    market: Market, held: bool
) -> None:
    choice = confirmed_choice(market)
    market.now += RECHECK
    market.propose("missing", THIRD)
    assert market.dispatch() == 1
    market.realtime[0] = row(71, CODE, "Renamed")
    market.deliver()
    if held:
        system, plant = market.site("holder")
        attach(market.patch, plant, system.admin, market.now, Meter(71, 91, CODE))
    _, actor = verified_admin()
    before = writes()
    with pytest.raises(DomainError) as caught:
        connect_proposal(
            Platform(actor),
            choice.plant.region.tenant_id,
            choice.plant.region_id,
            choice.plant_id,
            choice.pk,
            plant_code_state(choice.plant).version,
        )
    assert caught.value.code == ErrorCode.PLANT_CODE_CHANGED
    assert writes() == before


def test_directory_name_notices_follow_editions_once_for_every_reader(market: Market) -> None:
    from django.db import IntegrityError

    from pyracast.metering.directory_models import (
        DirectoryContent,
        DirectoryEdition,
        DirectoryNameNotice,
        DirectoryScope,
    )
    from pyracast.metering.market_directory import request_directory_refresh

    flood((90, 15, 15))
    market.cycle(9)
    assert not DirectoryNameNotice.objects.exists()
    for name, count in (("Solar", 0), ("Changed", 1), ("Solar", 2)):
        market.now += RECHECK
        market.realtime = [row(72, SECOND), row(71, CODE, name)]
        request_directory_refresh([DirectoryScope.REALTIME], market.now)
        request_directory_refresh([DirectoryScope.REALTIME], market.now)
        market.cycle(9)
        assert DirectoryNameNotice.objects.count() == count
        assert set(
            PlantCodeProposal.objects.open().filter(eic=CODE).values_list("epias_name", flat=True)
        ) == {name}
    assert DirectoryContent.objects.filter(scope="realtime").count() == 2
    assert DirectoryEdition.objects.filter(scope="realtime").count() == 4
    assert list(
        DirectoryNameNotice.objects.order_by("pk").values_list("previous_name", "new_name")
    ) == [("Solar", "Changed"), ("Changed", "Solar")]
    first = DirectoryNameNotice.objects.earliest("pk")
    first.pk = None
    with (
        pytest.raises(IntegrityError, match="directorynamenotice_ed_plant_uniq"),
        transaction.atomic(),
    ):
        first.save(force_insert=True)


def test_reserved_refresh_yields_at_delivery_and_late_completion_cannot_publish(
    market: Market,
) -> None:
    from pyracast.background.deadlines import ACTORS
    from pyracast.metering.directory_models import DirectoryEdition, DirectoryRefresh
    from pyracast.metering.market_priority import DIRECTORY

    market.propose("late")
    morning = True
    market.broker = StubBroker()
    market.actors = register_actors(
        market.broker, extra_live_due=lambda start, end: morning and end > start
    )
    assert market.dispatch() == 1
    market.deliver()
    assert market.calls == []
    assert DirectoryRefresh.objects.get().attempts == 0
    morning = False

    def expire() -> None:
        market.now += ACTORS[DIRECTORY].lease

    market.during = expire
    market.cycle(1)
    assert market.calls == [RT]
    assert not DirectoryEdition.objects.exists()
    assert DirectoryRefresh.objects.get().status == "running"
    market.cycle()
    assert market.calls == [RT, RT, ST]
    assert DirectoryRefresh.objects.get(scope="realtime").attempts == 2
    assert PlantCodeProposal.objects.get().outcome == "matched"


@pytest.mark.parametrize("value", ["a" * 301, "a\x00b"])
def test_invalid_directory_text_cannot_replace_a_known_answer(market: Market, value: str) -> None:
    from pyracast.metering.directory_models import DirectoryHead, DirectoryRefresh, DirectoryScope
    from pyracast.metering.market_directory import request_directory_refresh

    item = market.propose("retained")
    market.cycle()
    version = accept(item)
    before = list(DirectoryHead.objects.order_by("pk").values())
    market.now += LIFETIME
    market.realtime = [row(71, CODE, value)]
    request_directory_refresh([DirectoryScope.REALTIME], market.now)
    market.cycle(1)
    assert (
        DirectoryRefresh.objects.filter(scope=DirectoryScope.REALTIME).latest("pk").status
        == "failed"
    )
    assert list(DirectoryHead.objects.order_by("pk").values()) == before
    item.refresh_from_db()
    assert item.accepted_version == version
    assert not EpiasConnection.objects.exists()


def test_settlement_misses_wait_for_their_own_refresh(market: Market) -> None:
    from pyracast.metering import directory_reconcile

    market.settlement = [row(91, CODE)]
    market.propose("first")
    market.cycle()
    market.now += timedelta(seconds=1)
    request = market.propose("later", SECOND)
    directory_reconcile._apply_proposal(request)
    market.now = NOW + RECHECK - timedelta(microseconds=1)
    market.cycle()
    request.refresh_from_db()
    assert request.outcome == "pending"
    assert request.realtime_edition_id is None
    assert market.calls == [RT, ST]
    market.now = NOW + RECHECK
    market.settlement.append(row(92, SECOND))
    market.cycle()
    request.refresh_from_db()
    assert (request.outcome, request.settlement_plant_id) == ("matched", 92)
    assert market.calls == [RT, ST, ST]


def test_local_selection_rechecks_the_request_and_both_clocks_under_lock(market: Market) -> None:
    from pyracast.metering import directory_reconcile

    request = market.propose("pending")
    market.cycle(1)
    directory_reconcile._apply_proposal(request)
    request.refresh_from_db()
    assert request.outcome == "pending"
    market.now += timedelta(seconds=1)
    missing = market.propose("missing", THIRD)
    directory_reconcile._apply_proposal(missing)
    market.now = NOW + LIFETIME
    directory_reconcile._apply_proposal(request)
    assert not PlantCodeProposal.objects.exclude(outcome="pending").exists()
    assert not PlantCodeProposal.objects.exclude(looked_up_at=None).exists()
    assert market.calls == [RT]
    member = request.proposed_by
    assert member is not None
    plant = request.plant
    propose_code(
        Member(member),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        SECOND,
        expected_version=workspace_code_state(plant).version,
    )
    directory_reconcile._apply_proposal(request)
    assert PlantCodeProposal.objects.open().get(plant=plant).eic == SECOND
    trash_region(Member(member), plant.region.tenant_id, plant.region_id)
    directory_reconcile._apply_proposal(request)
    assert not PlantCodeProposal.objects.open().filter(plant=plant).exists()


def test_verification_applies_only_the_selected_request(market: Market) -> None:
    from pyracast.metering import directory_reconcile

    market.realtime.append(row(73, CODE))
    item = market.propose("manual")
    market.cycle()
    _, admin = verified_admin()
    verify(item, Platform(admin))
    old = PlantCodeProposal.objects.select_related("verification").get(pk=item.pk)
    admin.is_active = False
    admin.save(update_fields=("is_active",))
    directory_reconcile.reconcile_market_directory(market.now)
    assert not EicVerification.objects.filter(lookup=item).exists()
    _, admin = verified_admin()
    assert connect_epias(
        item.plant_id,
        access=Platform(admin),
        provider_plant_id=73,
        proposal_id=item.pk,
        expected_version=plant_code_state(item.plant).version,
    )
    directory_reconcile._apply_proposal(old)
    assert EicVerification.objects.get(lookup=item).provider_plant_id == 73
    assert not PlantCodeProposal.objects.get(pk=item.pk).operator_verified
    market.cycle()
    item.refresh_from_db()
    assert item.operator_verified
    assert item.provider_plant_id == 73


def test_an_operator_recheck_keeps_existing_service_when_the_row_changes(market: Market) -> None:
    from pyracast.metering.directory_models import DirectoryScope
    from pyracast.metering.market_directory import request_directory_refresh

    system, plant = market.site("manual")
    linked = attach(market.patch, plant, system.admin, NOW, Meter(71, 91, CODE))
    assert connect_epias(
        plant.pk,
        access=Platform(system.admin),
        provider_plant_id=71,
        expected_version=plant_code_state(plant).version,
    )
    market.cycle()
    choice = PlantCodeProposal.objects.open().get(plant=plant)
    assert choice.operator_verified
    assert choice.manual_only
    market.now += RECHECK
    market.realtime[0] = row(71, CODE, "Renamed")
    request_directory_refresh([DirectoryScope.REALTIME], market.now)
    market.cycle()
    choice = PlantCodeProposal.objects.get(pk=choice.pk)
    linked.refresh_from_db()
    assert not choice.operator_verified
    assert choice.manual_error == ErrorCode.EPIAS_PLANT_IDENTITY_MISMATCH
    assert (linked.enabled, linked.revision, linked.provider_plant_id) == (True, 1, 71)
    assert workspace_code_state(plant).proposal.state == "none"


def test_reconnect_offers_a_choice_if_settlement_becomes_ambiguous(market: Market) -> None:
    from pyracast.metering.directory_models import DirectoryScope
    from pyracast.metering.market_directory import request_directory_refresh

    system, plant = market.site("reconnect")
    linked = attach(market.patch, plant, system.admin, NOW, Meter(70, 91, CODE))
    access = Platform(system.admin)
    assert reconnect_epias(
        plant.pk, access=access, expected_version=plant_code_state(plant).version
    )
    market.cycle()
    choice = PlantCodeProposal.objects.open().get(plant=plant)
    assert (choice.provider_plant_id, choice.settlement_plant_id) == (71, 91)
    assert not choice.operator_verified
    assert not choice.manual_error

    market.now += RECHECK
    market.settlement.append(row(93, CODE))
    request_directory_refresh([DirectoryScope.SETTLEMENT], market.now)
    market.cycle()
    choice = PlantCodeProposal.objects.open().get(pk=choice.pk)
    assert choice.manual_error == ErrorCode.EPIAS_PLANT_IDENTITY_MISMATCH
    assert [entry["id"] for entry in choice.manual_candidates] == [71, 91, 93]
    assert workspace_code_state(plant).proposal.state == "none"
    assert connect_epias(
        plant.pk,
        access=access,
        proposal_id=choice.pk,
        provider_plant_id=71,
        settlement_plant_id=93,
        expected_version=plant_code_state(plant).version,
    )
    market.cycle()
    verified = PlantCodeProposal.objects.open().get(plant=plant)
    connect_proposal(
        access,
        system.tenant.pk,
        plant.region_id,
        plant.pk,
        verified.pk,
        plant_code_state(plant).version,
    )
    linked.refresh_from_db()
    assert (linked.provider_plant_id, linked.settlement_plant_id) == (71, 93)


@pytest.mark.parametrize("absent", [False, True])
def test_withdrawn_manual_choice_is_rechecked_once_per_change(market: Market, absent: bool) -> None:
    from pyracast.metering.directory_models import DirectoryScope
    from pyracast.metering.directory_reconcile import reconcile_market_directory
    from pyracast.metering.market_directory import request_directory_refresh

    system, plant = market.site("manual")
    attach(market.patch, plant, system.admin, NOW, Meter(71, 91, CODE))
    market.realtime.append(row(73, CODE))
    assert connect_epias(
        plant.pk,
        access=Platform(system.admin),
        provider_plant_id=71,
        expected_version=plant_code_state(plant).version,
    )
    market.cycle()
    choice = PlantCodeProposal.objects.open().get(plant=plant)
    assert choice.operator_verified
    market.now += RECHECK
    market.realtime[0] = row(71, CODE, "Renamed")
    request_directory_refresh([DirectoryScope.REALTIME], market.now)
    market.cycle()
    choice = PlantCodeProposal.objects.open().get(pk=choice.pk)
    assert choice.manual_error == ErrorCode.EPIAS_PLANT_IDENTITY_MISMATCH
    assert not choice.operator_verified

    market.now += LIFETIME
    market.realtime[1] = row(72, SECOND, "Unrelated")
    if absent:
        market.realtime = [market.realtime[1]]
    request_directory_refresh([DirectoryScope.REALTIME], market.now)
    market.cycle(1)
    reconcile_market_directory(market.now)
    choice.refresh_from_db()
    assert choice.looked_up_at == NOW + RECHECK
    market.cycle()
    choice.refresh_from_db()
    assert choice.looked_up_at == market.now
    assert [entry["id"] for entry in choice.manual_candidates] == ([91] if absent else [71, 73, 91])
    market.now += timedelta(seconds=30)
    reconcile_market_directory(market.now)
    choice.refresh_from_db()
    assert choice.looked_up_at == market.now - timedelta(seconds=30)
    assert market.calls == [RT, ST, RT, RT, ST]


def test_publication_before_enqueue_satisfies_outstanding_demand(market: Market) -> None:
    from pyracast.metering import directory_reconcile
    from pyracast.metering.directory_models import DirectoryRefresh
    from tests.support.concurrency import paused_in

    proposal = market.propose("waiting")
    assert market.dispatch() == 1
    paused_in(
        market.patch,
        directory_reconcile,
        "request_directory_refresh",
        lambda: directory_reconcile.reconcile_market_directory(market.now),
        market.deliver,
    )
    assert list(DirectoryRefresh.objects.values_list("scope", "status")) == [
        ("realtime", "succeeded")
    ]
    market.cycle()
    proposal.refresh_from_db()
    assert proposal.outcome == "matched"
    assert market.calls == [RT, ST]


def test_publication_before_console_commit_callback_satisfies_stale_scope(market: Market) -> None:
    from pyracast.metering import plant_codes
    from pyracast.metering.directory_models import DirectoryRefresh
    from tests.support.concurrency import paused_in

    choice = confirmed_choice(market)
    plant = choice.plant
    _, operator = verified_admin()
    market.now += LIFETIME
    assert market.dispatch() == 1

    def activate() -> None:
        with pytest.raises(DomainError) as refused:
            connect_proposal(
                Platform(operator),
                plant.region.tenant_id,
                plant.region_id,
                plant.pk,
                choice.pk,
                plant_code_state(plant).version,
            )
        assert refused.value.code == ErrorCode.MARKET_EVIDENCE_STALE

    paused_in(market.patch, plant_codes, "request_directory_refresh", activate, market.deliver)
    assert market.calls == [RT, ST, RT]
    assert list(
        DirectoryRefresh.objects.filter(status="pending").values_list("scope", flat=True)
    ) == ["settlement"]


def test_identity_review_closes_only_when_the_known_identity_returns(market: Market) -> None:
    from pyracast.metering import directory_reconcile
    from pyracast.metering.directory_models import DirectoryScope
    from pyracast.metering.market_directory import request_directory_refresh
    from pyracast.metering.meter_periods import settlement_collection_eligible

    system, plant = market.site("held")
    linked = attach(market.patch, plant, system.admin, NOW, Meter(71, 90, CODE))
    market.propose("request", SECOND)
    market.cycle()
    review = PlantCodeProposal.objects.open().get(plant=plant)
    for plant_id in (93, 90):
        market.now += RECHECK
        market.settlement[0] = row(plant_id, CODE)
        request_directory_refresh([DirectoryScope.SETTLEMENT], market.now)
        market.cycle()
        linked.refresh_from_db()
        review.refresh_from_db()
        assert linked.settlement_plant_id == 90
        assert linked.revision == 1
        if plant_id == 93:
            assert review.retired_at is None
            assert review.settlement_plant_id == 93
    assert review.resolution == "superseded"
    assert linked.settlement_candidates == []
    assert plant_code_state(plant).contradiction is not None
    assert not settlement_collection_eligible(linked)
    assert (
        not EpiasCollectionJob.objects.filter(connection=linked, source_kind="settlement_injection")
        .exclude(status="superseded")
        .exists()
    )
    stamp = linked.settlement_checked_at
    market.now += LIFETIME
    directory_reconcile._apply_connection(linked)
    linked.refresh_from_db()
    assert linked.settlement_checked_at == stamp
    trash_region(Member(system.member), plant.region.tenant_id, plant.region_id)
    directory_reconcile._apply_connection(linked)
    linked.refresh_from_db()
    assert not linked.enabled


def test_loss_of_permit_during_storage_rolls_back_the_entire_edition(market: Market) -> None:
    from django.db.models.signals import post_save

    from pyracast.background.deadlines import ACTORS
    from pyracast.metering.directory_models import (
        DirectoryContent,
        DirectoryEdition,
        DirectoryEntry,
        DirectoryHead,
    )
    from pyracast.metering.market_priority import DIRECTORY

    def expire(**kwargs: object) -> None:
        market.now += ACTORS[DIRECTORY].lease

    market.propose("late")
    post_save.connect(expire, sender=DirectoryEdition)
    try:
        market.cycle(1)
    finally:
        post_save.disconnect(expire, sender=DirectoryEdition)
    assert market.calls == [RT]
    assert not DirectoryContent.objects.exists()
    assert not DirectoryEntry.objects.exists()
    assert not DirectoryEdition.objects.exists()
    assert not DirectoryHead.objects.exclude(current_edition=None).exists()


def test_a_second_match_interrupts_an_accepted_choice_until_reconciliation(market: Market) -> None:
    from pyracast.metering.directory_models import DirectoryScope
    from pyracast.metering.market_directory import request_directory_refresh

    proposal = market.propose("first")
    market.cycle()
    version = accept(proposal)
    market.realtime.append(row(73, CODE))
    request_directory_refresh([DirectoryScope.REALTIME], market.now)
    work = reserve(market.now)
    assert work
    market.actors[work[0]](work[1])
    assert not connect_accepted_proposal(proposal.pk)
    proposal.refresh_from_db()
    assert proposal.accepted_version == version
    assert not EpiasConnection.objects.exists()
    market.cycle()
    proposal.refresh_from_db()
    assert proposal.resolution == "replaced"
    current = PlantCodeProposal.objects.open().get(plant=proposal.plant)
    assert current.outcome == "ambiguous"
    assert current.accepted_version == ""


def test_indexed_matches_preserve_external_values_and_exact_ascii_comparisons(
    market: Market,
) -> None:
    from pyracast.epias import EpiasPlant
    from pyracast.metering.directory_models import DirectoryEdition
    from pyracast.metering.eic_directory import matching_plants
    from pyracast.metering.market_directory import entries

    codes = ("  " + CODE.lower(), CODE, None, CODE[:3] + " " + CODE[3:], CODE + "\u200b")
    market.realtime = [row(index, value) for index, value in enumerate(codes, 1)]
    market.propose("index")
    market.cycle()
    edition = DirectoryEdition.objects.get(scope="realtime")
    raw = tuple(EpiasPlant(i, code, "Solar", "S") for i, code in enumerate(codes, 1))
    assert entries(edition, CODE) == matching_plants(raw, CODE) == raw[:2]


@pytest.mark.parametrize("kept", [True, False])
def test_a_verified_private_review_stays_bound_to_the_chosen_identity(
    market: Market, kept: bool
) -> None:
    from pyracast.metering.directory_models import DirectoryScope
    from pyracast.metering.market_directory import request_directory_refresh

    system, plant = market.site("linked")
    linked = attach(market.patch, plant, system.admin, NOW, Meter(70, 91, CODE))
    market.realtime.append(row(73, CODE))
    market.propose("request", SECOND)
    market.cycle()
    review = PlantCodeProposal.objects.open().get(plant=plant)
    assert review.manual_error == ErrorCode.EPIAS_PLANT_IDENTITY_MISMATCH
    verify(review, Platform(system.admin))
    market.cycle()
    review.refresh_from_db()
    assert review.operator_verified
    assert review.provider_plant_id == 71
    checked = review.looked_up_at
    original = plant_code_state(plant)

    market.now += RECHECK
    market.realtime = [row(71 if kept else 73, CODE), row(72, SECOND)]
    request_directory_refresh([DirectoryScope.REALTIME], market.now)
    market.cycle()
    review = PlantCodeProposal.objects.open().get(pk=review.pk)
    assert review.operator_verified is kept
    if kept:
        assert review.looked_up_at == checked
        assert plant_code_state(plant) == original
    else:
        assert review.manual_error == ErrorCode.EPIAS_PLANT_IDENTITY_MISMATCH
        assert [entry["id"] for entry in review.manual_candidates] == [73, 91]
    linked.refresh_from_db()
    assert (linked.provider_plant_id, linked.settlement_plant_id, linked.revision) == (70, 91, 1)
    assert workspace_code_state(plant).proposal.state == "none"


def test_a_previously_absent_code_can_complete_its_first_settlement_check(market: Market) -> None:
    from pyracast.metering.directory_models import DirectoryScope
    from pyracast.metering.market_directory import request_directory_refresh

    market.propose("first")
    market.cycle()
    market.now += timedelta(minutes=1)
    absent = market.propose("absent", THIRD)
    market.now = NOW + RECHECK
    market.cycle()
    assert workspace_code_state(absent.plant).proposal.state == "not_found"
    assert market.calls == [RT, ST, RT]

    market.now += RECHECK
    market.realtime.append(row(73, THIRD))
    request_directory_refresh([DirectoryScope.REALTIME], market.now)
    market.cycle()
    assert market.calls == [RT, ST, RT, RT, ST]
    assert workspace_code_state(absent.plant).proposal.state == "found"
    absent.refresh_from_db()
    assert absent.settlement_plant_id is None
    assert absent.settlement_edition is not None
    assert absent.settlement_edition.acquired_at == market.now


def test_morning_work_can_preempt_a_reserved_background_reading(market: Market) -> None:
    from pyracast.background.clock import Clock
    from pyracast.metering.market_admission import reserve
    from pyracast.metering.market_priority import METER
    from pyracast.metering.models import MeterRequirement
    from tests.support.metering import FixtureClient

    market.patch.setattr(Clock, "elapsed", lambda _: 0.0)
    system, plant = market.site("history")
    linked = attach(market.patch, plant, system.admin, NOW)
    chosen = reserve(NOW, METER, extra_live_due=lambda *_: False)
    assert chosen is not None
    req = MeterRequirement.objects.get(pk=chosen[1], background=True)
    MarketAccount.objects.filter(pk=1).update(kind="", work_id=None, reserved_until=None)
    assert EpiasCollectionJob.objects.filter(
        requirement=req, connection=linked, background=True
    ).exists()
    market.patch.setattr("pyracast.metering.acquisition.get_epias_client", FixtureClient)
    morning = True

    def opportunity(start: datetime, through: datetime) -> bool:
        assert start == NOW
        assert through > start
        return morning

    actors = register_actors(StubBroker(), extra_live_due=opportunity)
    assert reserve(NOW, METER, extra_live_due=opportunity) is None
    morning = False
    assert reserve(NOW, METER, extra_live_due=opportunity) == (METER, req.pk)
    morning = True
    actors[METER](req.pk)
    req.refresh_from_db()
    assert (req.status, req.attempts, req.dispatched_at) == ("pending", 0, None)
    assert MarketAccount.objects.get().work_id is None
    morning = False
    assert reserve(NOW, METER, extra_live_due=opportunity) == (METER, req.pk)
    actors[METER](req.pk)
    req.refresh_from_db()
    assert (req.status, req.attempts) == ("completed", 1)


def test_daily_readings_and_plans_win_admission_during_a_directory_backlog(market: Market) -> None:
    from pyracast.background.clock import Clock
    from pyracast.metering.market_priority import METER, PLAN
    from pyracast.metering.models import DirectoryRefresh, OfficialScheduleJob
    from tests.support.metering import FixtureClient
    from tests.support.official_schedule_jobs import MIDNIGHT, TODAY, JobProvider, manual_mapping

    market.patch.setattr(Clock, "elapsed", lambda _: 0.0)
    system, plant = market.site("live")
    provider = JobProvider()
    market.patch.setattr("pyracast.metering.official_schedules.get_epias_client", lambda: provider)
    market.patch.setattr("pyracast.metering.acquisition.get_epias_client", FixtureClient)
    mapping = manual_mapping(system, plant)
    linked = attach(market.patch, plant, system.admin, NOW)
    flood((250, 25, 25))
    market.now = MIDNIGHT + timedelta(minutes=5)
    provider.retrieved_at = market.now
    market.broker = StubBroker()
    market.actors = register_actors(market.broker, extra_live_due=lambda start, end: True)
    delivered: list[str] = []
    for _ in range(3):
        published = market.dispatch()
        assert published >= 1
        assert DirectoryRefresh.objects.filter(scope="realtime", status="pending").exists()
        for _ in range(published):
            delivered.append(market.deliver())
        if {METER, PLAN} <= set(delivered) and "collect_epias" in delivered:
            break
    assert {METER, PLAN} <= set(delivered)
    assert market.calls == []
    assert EpiasCollectionJob.objects.filter(
        connection=linked, target_date=TODAY, status="succeeded"
    ).exists()
    assert OfficialScheduleJob.objects.filter(
        mapping=mapping, target_date=market.now.date(), status="succeeded"
    ).exists()


def test_consistent_single_page_metadata_allows_both_directories_to_publish(market: Market) -> None:
    def response() -> httpx.Response:
        items = market.realtime if market.calls[-1] == RT else market.settlement
        page = {
            "number": 1,
            "pageNumber": 0,
            "size": 100,
            "total": len(items),
            "totalElements": len(items),
            "totalPages": 1,
            "hasNext": False,
            "next": None,
        }
        return httpx.Response(200, json={"items": items, "page": page})

    market.answer = response
    proposal = market.propose("complete")
    market.cycle()
    proposal.refresh_from_db()
    assert market.calls == [RT, ST]
    assert (proposal.provider_plant_id, proposal.settlement_plant_id) == (71, 91)
    assert workspace_code_state(proposal.plant).proposal.state == "found"


@pytest.mark.parametrize("same_eic", [False, True])
def test_settlement_edition_change_holds_without_clearing_accepted_consent(
    market: Market, same_eic: bool
) -> None:
    from pyracast.metering.directory_models import DirectoryScope
    from pyracast.metering.directory_reconcile import _apply_connection, reconcile_market_directory
    from pyracast.metering.market_directory import (
        request_directory_refresh,
        run_market_directory_refresh,
    )
    from pyracast.metering.market_priority import DIRECTORY
    from pyracast.metering.meter_periods import settlement_collection_eligible
    from pyracast.metering.models import EpiasMeterEvidence, EpiasSnapshot
    from pyracast.metering.operations import resolve_settlement_contradiction
    from tests.support.metering import day_data, run_admitted_epias_job

    def publish_scope(scope: DirectoryScope) -> None:
        request_directory_refresh([scope], market.now)
        work = reserve(market.now, DIRECTORY)
        assert work is not None
        assert run_market_directory_refresh(work[1], now=market.now, require_reservation=True)

    system, plant = market.site("held-consent")
    linked = attach(market.patch, plant, system.admin, NOW, Meter(71, 90, CODE))
    market.realtime = [row(71, CODE, "Solar plant"), row(72, SECOND, "Beta Solar")]
    market.settlement = [row(93, CODE, "Solar plant"), row(92, SECOND, "Beta Solar")]
    proposal_eic = CODE if same_eic else SECOND
    proposal_rt = 71 if same_eic else 72
    proposal_st = 90 if same_eic else 92
    proposal_name = "Solar plant" if same_eic else "Beta Solar"
    proposal = PlantCodeProposal.objects.create(
        plant=plant,
        eic=proposal_eic,
        origin="workspace",
        proposed_by=system.member,
        proposed_at=NOW,
        outcome="matched",
        provider_plant_id=proposal_rt,
        settlement_plant_id=proposal_st,
        epias_name=proposal_name,
        offer_realtime_id=proposal_rt,
        offer_settlement_id=proposal_st,
        offer_registered_name=proposal_name,
        available_at=NOW,
        requested_at=NOW,
        looked_up_at=NOW,
    )
    version = accept(proposal)
    proposal.refresh_from_db()
    accepted_before = (
        proposal.accepted_by_id,
        proposal.accepted_at,
        proposal.accepted_origin,
        proposal.accepted_eic,
        proposal.accepted_realtime_id,
        proposal.accepted_settlement_id,
        proposal.accepted_registered_name,
        proposal.accepted_version,
    )
    workspace_before = workspace_code_state(plant).version

    market.now += timedelta(minutes=1)
    publish_scope(DirectoryScope.REALTIME)
    publish_scope(DirectoryScope.SETTLEMENT)
    if same_eic:
        _apply_connection(linked)
    else:
        reconcile_market_directory(market.now)

    linked.refresh_from_db()
    proposal.refresh_from_db()
    hold = EpiasMeterEvidence.objects.get(connection=linked, outcome="contradicted")
    assert hold.settlement_plant_id == 90
    assert hold.settlement_candidates == [
        {"directory": "settlement", "id": 93, "name": "Solar plant"}
    ]
    assert health_count("meter_identity_contradictions", market.now) == 1
    assert linked.settlement_plant_id == 90
    assert linked.settlement_candidates == []
    assert linked.revision == 1
    assert not settlement_collection_eligible(linked)
    assert (
        proposal.accepted_by_id,
        proposal.accepted_at,
        proposal.accepted_origin,
        proposal.accepted_eic,
        proposal.accepted_realtime_id,
        proposal.accepted_settlement_id,
        proposal.accepted_registered_name,
        proposal.accepted_version,
    ) == accepted_before
    assert workspace_code_state(plant).version == workspace_before
    assert (
        not EpiasCollectionJob.objects.filter(connection=linked, source_kind="settlement_injection")
        .exclude(status="superseded")
        .exists()
    )
    realtime_job = EpiasCollectionJob.objects.filter(
        connection=linked, source_kind="realtime_generation", status="pending"
    ).earliest("target_date")
    assert run_admitted_epias_job(
        realtime_job.pk,
        fetch=lambda identity, day: day_data(identity, day),
        now=market.now,
    )
    assert EpiasSnapshot.objects.filter(job=realtime_job).exists()

    # Returning the directory to the old settlement ID leaves the hold standing and paused.
    market.now += RECHECK
    market.settlement = [row(90, CODE, "Solar plant"), row(92, SECOND, "Beta Solar")]
    publish_scope(DirectoryScope.SETTLEMENT)
    if same_eic:
        _apply_connection(linked)
    else:
        reconcile_market_directory(market.now)
    linked.refresh_from_db()
    assert health_count("meter_identity_contradictions", market.now) == 1
    assert not settlement_collection_eligible(linked)
    assert not EpiasCollectionJob.objects.filter(
        connection=linked, source_kind="settlement_injection", status="pending"
    ).exists()

    # Retiring the unrelated open proposal lets an operator resolve the hold only once both
    # directories have fresh editions confirming the chosen pair.
    proposal.retired_at = market.now
    proposal.resolution = "withdrawn"
    proposal.save(update_fields=("retired_at", "resolution"))
    market.now += LIFETIME
    market.settlement = [row(93, CODE, "Solar plant"), row(92, SECOND, "Beta Solar")]
    assert resolve_settlement_contradiction(
        plant.pk,
        access=Platform(system.admin),
        expected_version=plant_code_state(plant).version,
        contradiction_id=hold.pk,
        provider_plant_id=71,
        settlement_plant_id=93,
    )
    intent = EicVerification.objects.get(lookup__plant=plant)
    assert intent.requested_at == market.now
    publish_scope(DirectoryScope.REALTIME)
    reconcile_market_directory(market.now)
    assert EicVerification.objects.filter(pk=intent.pk).exists()
    assert health_count("meter_identity_contradictions", market.now) == 1
    assert not EpiasMeterEvidence.objects.filter(resolves=hold).exists()

    publish_scope(DirectoryScope.SETTLEMENT)
    reconcile_market_directory(market.now)
    reconcile_market_directory(market.now)
    linked.refresh_from_db()
    assert EpiasMeterEvidence.objects.filter(resolves=hold).count() == 1
    assert health_count("meter_identity_contradictions", market.now) == 0
    assert (linked.revision, linked.provider_plant_id, linked.settlement_plant_id) == (2, 71, 93)
    assert version


def test_contradiction_resolution_requires_fresh_editions_of_both_directories(
    market: Market,
) -> None:
    from pyracast.metering.directory_models import DirectoryRefresh, DirectoryScope
    from pyracast.metering.directory_reconcile import reconcile_market_directory
    from pyracast.metering.market_directory import (
        request_directory_refresh,
        run_market_directory_refresh,
    )
    from pyracast.metering.market_priority import DIRECTORY
    from pyracast.metering.models import EpiasMeterEvidence
    from pyracast.metering.operations import resolve_settlement_contradiction

    def publish_scope(scope: DirectoryScope) -> None:
        request_directory_refresh([scope], market.now)
        work = reserve(market.now, DIRECTORY)
        assert work is not None
        assert run_market_directory_refresh(work[1], now=market.now, require_reservation=True)

    system, plant = market.site("both-fresh")
    linked = attach(market.patch, plant, system.admin, NOW, Meter(71, 90, CODE))
    market.realtime = [row(71, CODE, "Solar plant")]
    market.settlement = [row(93, CODE, "Solar plant")]
    market.now += timedelta(minutes=1)
    publish_scope(DirectoryScope.REALTIME)
    publish_scope(DirectoryScope.SETTLEMENT)
    reconcile_market_directory(market.now)
    hold = EpiasMeterEvidence.objects.get(connection=linked, outcome="contradicted")

    # Queue resolution for (71, 94) while current editions still hold (71, 93) from earlier:
    # absence of 94 must not be decided from an edition older than intent.requested_at.
    market.now += timedelta(minutes=1)
    assert resolve_settlement_contradiction(
        plant.pk,
        access=Platform(system.admin),
        expected_version=plant_code_state(plant).version,
        contradiction_id=hold.pk,
        provider_plant_id=71,
        settlement_plant_id=94,
    )
    intent = EicVerification.objects.get(lookup__plant=plant)
    assert intent.requested_at == market.now
    reconcile_market_directory(market.now)
    assert EicVerification.objects.filter(pk=intent.pk).exists()
    assert health_count("meter_identity_contradictions", market.now) == 1

    # Fresh realtime alone (with settlement expired) demands settlement and resolves nothing.
    market.now += LIFETIME
    publish_scope(DirectoryScope.REALTIME)
    reconcile_market_directory(market.now)
    assert EicVerification.objects.filter(pk=intent.pk).exists()
    assert DirectoryRefresh.objects.filter(
        scope=DirectoryScope.SETTLEMENT, status="pending"
    ).exists()

    # Once settlement publishes with 94, resolution commits once and repeats are no-ops.
    market.settlement = [row(94, CODE, "Solar plant")]
    publish_scope(DirectoryScope.SETTLEMENT)
    reconcile_market_directory(market.now)
    reconcile_market_directory(market.now)
    linked.refresh_from_db()
    assert not EicVerification.objects.filter(pk=intent.pk).exists()
    assert EpiasMeterEvidence.objects.filter(resolves=hold).count() == 1
    assert health_count("meter_identity_contradictions", market.now) == 0
    assert (linked.revision, linked.provider_plant_id, linked.settlement_plant_id) == (2, 71, 94)


def test_edition_acquired_before_latest_evidence_row_clamps_effective_time(
    market: Market,
) -> None:
    from pyracast.metering.directory_models import DirectoryScope
    from pyracast.metering.directory_reconcile import reconcile_market_directory
    from pyracast.metering.market_directory import (
        request_directory_refresh,
        run_market_directory_refresh,
    )
    from pyracast.metering.market_priority import DIRECTORY
    from pyracast.metering.models import EpiasMeterEvidence

    system, plant = market.site("monotonic-clamp")
    linked = attach(market.patch, plant, system.admin, NOW, Meter(71, None, CODE))
    revision = EpiasConnectionRevision.objects.get(connection=linked, revision=1)

    t1 = NOW + timedelta(minutes=10)
    t_mid = NOW + timedelta(minutes=15)
    t2 = NOW + timedelta(minutes=20)
    t3 = NOW + timedelta(minutes=25)

    # Publish an edition acquired at t_mid containing settlement 93 for CODE,
    # before reconciling linked.
    market.now = t_mid
    market.realtime = [row(71, CODE, "Solar plant")]
    market.settlement = [row(93, CODE, "Solar plant")]
    request_directory_refresh([DirectoryScope.REALTIME, DirectoryScope.SETTLEMENT], t_mid)
    for _ in range(2):
        work = reserve(t_mid, DIRECTORY)
        assert work is not None
        assert run_market_directory_refresh(work[1], now=t_mid, require_reservation=True)

    # Commit an operator-established evidence update at t2 > t_mid (observed earlier at t1),
    # leaving linked's editions unstamped so the t_mid edition is still due at t3.
    EpiasMeterEvidence.objects.create(
        connection=linked,
        connection_revision=revision,
        entry_kind="update",
        source="activation",
        outcome="established",
        settlement_plant_id=91,
        observed_at=t1,
        effective_at=t2,
        known_at=t2,
        operator=system.admin,
    )
    EpiasConnection.objects.filter(pk=linked.pk).update(settlement_plant_id=91)

    market.now = t3
    reconcile_market_directory(t3)

    hold = EpiasMeterEvidence.objects.get(connection=linked, outcome="contradicted")
    assert hold.observed_at == t_mid
    assert hold.effective_at == t2
    assert hold.known_at == t3
    assert hold.settlement_plant_id == 91
    assert hold.settlement_candidates == [
        {"directory": "settlement", "id": 93, "name": "Solar plant"}
    ]


def test_first_reconcile_after_release_preserves_established_connections_and_boundaries(
    market: Market,
) -> None:
    from django.contrib.auth.models import User

    from pyracast.metering.directory_models import DirectoryScope
    from pyracast.metering.directory_reconcile import reconcile_market_directory
    from pyracast.metering.market_directory import (
        request_directory_refresh,
        run_market_directory_refresh,
    )
    from pyracast.metering.market_priority import DIRECTORY
    from pyracast.metering.meter_periods import settlement_collection_eligible
    from pyracast.metering.models import EpiasMeterEvidence
    from pyracast.metering.operations import resolve_settlement_contradiction
    from pyracast.metering.plant_codes import withdraw_proposal
    from tests.support.metering import PROVIDER_PLANT

    def publish_scopes(*scopes: DirectoryScope) -> None:
        request_directory_refresh(scopes, market.now)
        ran = False
        while (work := reserve(market.now, DIRECTORY)) is not None:
            ran = True
            assert run_market_directory_refresh(work[1], now=market.now, require_reservation=True)
        assert ran
        reconcile_market_directory(market.now)

    fourth = "40W0000000000030"
    fifth = "40W0000000000048"
    sixth = "40W0000000000056"

    sys_a, plant_a = market.site("release-same")
    conn_a = attach(market.patch, plant_a, sys_a.admin, NOW, Meter(71, 90, CODE))
    sys_b, plant_b = market.site("release-changed")
    conn_b = attach(market.patch, plant_b, sys_b.admin, NOW, Meter(72, 92, SECOND))
    sys_c, plant_c = market.site("release-rt-changed")
    conn_c = attach(market.patch, plant_c, sys_c.admin, NOW, Meter(73, None, THIRD))
    EpiasConnection.objects.filter(pk__in=(conn_a.pk, conn_b.pk, conn_c.pk)).update(
        realtime_edition=None, settlement_edition=None
    )
    market.now += timedelta(minutes=5)
    market.realtime = [
        row(71, CODE, "Solar plant"),
        row(72, SECOND, "Solar plant"),
        row(74, THIRD, "Solar plant"),
        row(75, fourth, "Solar plant"),
        row(76, fifth, "Solar plant"),
        row(77, sixth, "Solar plant"),
    ]
    market.settlement = [
        row(90, CODE, "Solar plant"),
        row(99, SECOND, "Solar plant"),
        row(95, THIRD, "Solar plant"),
        row(96, fourth, "Solar plant"),
    ]
    publish_scopes(DirectoryScope.REALTIME, DirectoryScope.SETTLEMENT)
    reconcile_market_directory(market.now)

    conn_a.refresh_from_db()
    conn_b.refresh_from_db()
    conn_c.refresh_from_db()
    assert (conn_a.revision, conn_a.settlement_plant_id) == (1, 90)
    assert EpiasMeterEvidence.objects.filter(connection=conn_a).count() == 1
    assert (conn_b.revision, conn_b.settlement_plant_id, conn_b.settlement_candidates) == (
        1,
        92,
        [],
    )
    assert EpiasMeterEvidence.objects.filter(connection=conn_b, outcome="contradicted").count() == 1
    assert health_count("meter_identity_contradictions", market.now) == 1
    assert (conn_c.revision, conn_c.provider_plant_id, conn_c.settlement_plant_id) == (1, 73, None)
    assert EpiasMeterEvidence.objects.filter(connection=conn_c).count() == 1

    # Changed realtime with absent settlement never inherits the old settlement ID.
    market.now += RECHECK
    market.realtime = [
        row(78, CODE, "Solar plant"),
        row(72, SECOND, "Solar plant"),
        row(75, fourth, "Solar plant"),
        row(76, fifth, "Solar plant"),
        row(77, sixth, "Solar plant"),
    ]
    market.settlement = [row(99, SECOND, "Solar plant"), row(96, fourth, "Solar plant")]
    publish_scopes(DirectoryScope.REALTIME, DirectoryScope.SETTLEMENT)
    review_a = PlantCodeProposal.objects.open().get(plant=plant_a)
    assert (review_a.provider_plant_id, review_a.settlement_plant_id) == (78, None)
    assert connect_epias(
        plant_a.pk,
        access=Platform(sys_a.admin),
        proposal_id=review_a.pk,
        provider_plant_id=78,
        expected_version=plant_code_state(plant_a).version,
    )
    reconcile_market_directory(market.now)
    connect_proposal(
        Platform(sys_a.admin),
        sys_a.tenant.pk,
        plant_a.region_id,
        plant_a.pk,
        review_a.pk,
        plant_code_state(plant_a).version,
    )
    conn_a.refresh_from_db()
    assert (conn_a.revision, conn_a.provider_plant_id, conn_a.settlement_plant_id) == (2, 78, None)
    assert not EpiasCollectionJob.objects.filter(
        connection=conn_a, connection_revision=2, source_kind="settlement_injection"
    ).exists()

    # Omission pauses settlement and recovery resumes on the same revision without switching.
    sys_d, plant_d = market.site("omission-recovery")
    conn_d = attach(market.patch, plant_d, sys_d.admin, market.now, Meter(75, 96, fourth))
    version_d = workspace_code_state(plant_d).version
    market.now += RECHECK
    market.settlement = [row(99, SECOND, "Solar plant")]
    publish_scopes(DirectoryScope.SETTLEMENT)
    conn_d.refresh_from_db()
    assert (conn_d.revision, conn_d.settlement_plant_id) == (1, 96)
    assert not settlement_collection_eligible(conn_d)
    assert workspace_code_state(plant_d).version == version_d

    market.now += RECHECK
    market.settlement = [row(99, SECOND, "Solar plant"), row(96, fourth, "Solar plant")]
    publish_scopes(DirectoryScope.SETTLEMENT)
    conn_d.refresh_from_db()
    assert (conn_d.revision, conn_d.settlement_plant_id) == (1, 96)
    assert settlement_collection_eligible(conn_d)
    assert workspace_code_state(plant_d).version == version_d

    # Mid-acquisition races: withdrawn proposal, revoked operator on contradiction resolution,
    # suspended connection, and one unaffected eligible connection share the same download.
    sys_w, plant_w = market.site("withdrawn")
    assert PROVIDER_PLANT.eic is not None
    prop_w = PlantCodeProposal.objects.create(
        plant=plant_w,
        eic=PROVIDER_PLANT.eic,
        origin="workspace",
        proposed_by=sys_w.member,
        proposed_at=market.now,
        available_at=market.now,
        requested_at=market.now,
    )
    sys_s, plant_s = market.site("suspended")
    conn_s = attach(market.patch, plant_s, sys_s.admin, market.now, Meter(76, None, fifth))
    sys_ok, plant_ok = market.site("eligible")
    conn_ok = attach(market.patch, plant_ok, sys_ok.admin, market.now, Meter(77, None, sixth))
    _, revoked_operator = verified_admin()
    hold_b = EpiasMeterEvidence.objects.get(connection=conn_b, outcome="contradicted")
    assert resolve_settlement_contradiction(
        plant_b.pk,
        access=Platform(revoked_operator),
        expected_version=plant_code_state(plant_b).version,
        contradiction_id=hold_b.pk,
        provider_plant_id=72,
        settlement_plant_id=99,
    )

    def mutate_during_download() -> None:
        withdraw_proposal(
            Member(sys_w.member),
            sys_w.tenant.pk,
            plant_w.region_id,
            plant_w.pk,
            prop_w.pk,
            workspace_code_state(plant_w).version,
        )
        User.objects.filter(pk=revoked_operator.pk).update(is_superuser=False)
        Region.objects.filter(pk=plant_s.region_id).update(status="suspended")

    market.now += LIFETIME
    market.settlement = [
        row(99, SECOND, "Solar plant"),
        row(96, fourth, "Solar plant"),
        row(97, fifth, "Solar plant"),
        row(98, sixth, "Solar plant"),
    ]
    market.during = mutate_during_download
    publish_scopes(DirectoryScope.REALTIME, DirectoryScope.SETTLEMENT)

    prop_w.refresh_from_db()
    conn_b.refresh_from_db()
    conn_s.refresh_from_db()
    conn_ok.refresh_from_db()
    assert prop_w.resolution == "withdrawn"
    assert not EicVerification.objects.filter(lookup__plant=plant_b).exists()
    assert (conn_b.revision, conn_b.settlement_plant_id) == (1, 92)
    assert health_count("meter_identity_contradictions", market.now) == 1
    assert conn_s.settlement_plant_id is None
    assert conn_ok.settlement_plant_id == 98


def test_renumbered_realtime_and_settlement_resolve_through_contradiction_hold(
    market: Market,
) -> None:
    from pyracast.metering.directory_models import DirectoryScope
    from pyracast.metering.directory_reconcile import reconcile_market_directory
    from pyracast.metering.market_directory import (
        request_directory_refresh,
        run_market_directory_refresh,
    )
    from pyracast.metering.market_priority import DIRECTORY
    from pyracast.metering.meter_periods import (
        settlement_collection_eligible,
        unresolved_contradictions,
    )
    from pyracast.metering.models import EpiasMeterEvidence, EpiasSnapshot
    from pyracast.metering.operations import resolve_settlement_contradiction
    from tests.support.metering import day_data, run_admitted_epias_job

    def publish_scope(scope: DirectoryScope) -> None:
        request_directory_refresh([scope], market.now)
        work = reserve(market.now, DIRECTORY)
        assert work is not None
        assert run_market_directory_refresh(work[1], now=market.now, require_reservation=True)

    system, plant = market.site("both-renumbered")
    linked = attach(market.patch, plant, system.admin, NOW, Meter(70, 90, CODE))
    workspace_before = workspace_code_state(plant).version

    market.now += timedelta(minutes=1)
    market.realtime = [row(71, CODE, "Solar plant")]
    market.settlement = [row(91, CODE, "Solar plant")]
    publish_scope(DirectoryScope.REALTIME)
    publish_scope(DirectoryScope.SETTLEMENT)
    reconcile_market_directory(market.now)

    linked.refresh_from_db()
    assert (linked.revision, linked.provider_plant_id, linked.settlement_plant_id) == (1, 70, 90)
    assert linked.settlement_candidates == []
    assert workspace_code_state(plant).version == workspace_before
    holds = list(EpiasMeterEvidence.objects.filter(connection=linked, outcome="contradicted"))
    assert len(holds) == 1
    hold = holds[0]
    assert hold.settlement_plant_id == 90
    assert hold.settlement_candidates == [
        {"directory": "settlement", "id": 91, "name": "Solar plant"}
    ]
    assert unresolved_contradictions().filter(connection=linked).count() == 1
    assert health_count("meter_identity_contradictions", market.now) == 1
    review = PlantCodeProposal.objects.open().get(plant=plant)
    assert (
        review.manual_only,
        review.proposed_by_id,
        review.outcome,
        review.provider_plant_id,
        review.settlement_plant_id,
    ) == (True, None, "matched", 71, 91)
    assert not settlement_collection_eligible(linked)
    assert (
        not EpiasCollectionJob.objects.filter(connection=linked, source_kind="settlement_injection")
        .exclude(status="superseded")
        .exists()
    )
    from pyracast.metering.collection_models import MeterCollection, MeterIncident

    old_realtime_feed = MeterCollection.objects.get(
        source_kind="realtime_generation", eic=CODE, provider_plant_id=70
    )
    assert (old_realtime_feed.status, old_realtime_feed.block_reason) == (
        "blocked_directory",
        "directory_contradiction",
    )
    assert MeterIncident.objects.filter(
        collection=old_realtime_feed,
        period__isnull=True,
        fault_kind="directory_contradiction",
        resolved_at__isnull=True,
    ).exists()
    realtime_job = EpiasCollectionJob.objects.filter(
        connection=linked, source_kind="realtime_generation", status="pending"
    ).earliest("target_date")
    assert not run_admitted_epias_job(
        realtime_job.pk,
        fetch=lambda identity, day: pytest.fail("Contradicted realtime feed must not fetch."),
        now=market.now,
    )
    assert not EpiasSnapshot.objects.filter(job=realtime_job).exists()

    access = Platform(system.admin)
    with pytest.raises(DomainError) as refused:
        reconnect_epias(plant.pk, access=access, expected_version=plant_code_state(plant).version)
    assert refused.value.code == ErrorCode.CONFIGURATION_UNAVAILABLE

    market.now += LIFETIME
    assert resolve_settlement_contradiction(
        plant.pk,
        access=access,
        expected_version=plant_code_state(plant).version,
        contradiction_id=hold.pk,
        provider_plant_id=71,
        settlement_plant_id=91,
    )
    review.refresh_from_db()
    assert review.resolution == "replaced"
    assert review.retired_at == market.now

    publish_scope(DirectoryScope.REALTIME)
    publish_scope(DirectoryScope.SETTLEMENT)
    reconcile_market_directory(market.now)
    reconcile_market_directory(market.now)

    linked.refresh_from_db()
    assert (linked.revision, linked.provider_plant_id, linked.settlement_plant_id) == (2, 71, 91)
    assert EpiasMeterEvidence.objects.filter(resolves=hold).count() == 1
    resolved = EpiasMeterEvidence.objects.get(resolves=hold)
    assert (
        resolved.entry_kind,
        resolved.source,
        resolved.outcome,
        resolved.local_replacement_reason,
        resolved.settlement_plant_id,
    ) == ("opening", "contradiction_resolution", "established", "realtime_changed", 91)
    assert unresolved_contradictions().filter(connection=linked).count() == 0
    assert health_count("meter_identity_contradictions", market.now) == 0
    assert settlement_collection_eligible(linked)
    new_realtime_job = EpiasCollectionJob.objects.filter(
        connection=linked, source_kind="realtime_generation", status="pending"
    ).earliest("target_date")
    assert run_admitted_epias_job(
        new_realtime_job.pk,
        fetch=lambda identity, day: day_data(identity, day),
        now=market.now,
    )
    assert EpiasSnapshot.objects.filter(job=new_realtime_job).exists()


def test_blank_names_publish_without_name_notice_and_a_blank_realtime_name_retires_the_offer(
    market: Market,
) -> None:
    from django.db import IntegrityError

    from pyracast.metering.code_state import NeedsReviewProposal
    from pyracast.metering.directory_models import (
        DirectoryEdition,
        DirectoryEntry,
        DirectoryNameNotice,
        DirectoryRefresh,
        DirectoryScope,
    )
    from pyracast.metering.directory_reconcile import reconcile_market_directory
    from pyracast.metering.market_directory import (
        request_directory_refresh,
        run_market_directory_refresh,
    )
    from pyracast.metering.market_priority import DIRECTORY

    def publish_scope(
        scope: DirectoryScope,
    ) -> tuple[bool, DirectoryRefresh]:
        request_directory_refresh([scope], market.now)
        work = reserve(market.now, DIRECTORY)
        assert work is not None
        ok = run_market_directory_refresh(work[1], now=market.now, require_reservation=True)
        return ok, DirectoryRefresh.objects.get(pk=work[1])

    first = market.propose("target", CODE)
    other = market.propose("neighbor", SECOND)
    market.realtime = [row(71, CODE, "Solar"), row(72, SECOND, "Second")]
    market.settlement = [row(91, CODE, "Solar"), row(92, SECOND, "Second")]
    assert publish_scope(DirectoryScope.REALTIME)[0]
    assert publish_scope(DirectoryScope.SETTLEMENT)[0]
    reconcile_market_directory(market.now)
    first.refresh_from_db()
    assert (first.outcome, first.epias_name, first.offer_realtime_id) == ("matched", "Solar", 71)
    assert workspace_code_state(other.plant).proposal.state == "found"

    # Blank realtime name publishes cleanly, records no name notice, retires the offer and leaves
    # other workspaces operational.
    market.now += RECHECK
    market.realtime = [row(71, CODE, ""), row(72, SECOND, "Second")]
    ok, refresh = publish_scope(DirectoryScope.REALTIME)
    assert ok
    assert refresh.status == "succeeded"
    assert refresh.published_edition is not None
    entry = DirectoryEntry.objects.get(
        content=refresh.published_edition.content, provider_plant_id=71
    )
    assert (entry.scope, entry.name) == (DirectoryScope.REALTIME, "")
    assert not DirectoryNameNotice.objects.exists()
    reconcile_market_directory(market.now)
    first.refresh_from_db()
    assert first.resolution == "replaced"
    replaced = PlantCodeProposal.objects.open().get(plant=first.plant)
    assert (
        replaced.outcome,
        replaced.epias_name,
        replaced.offer_realtime_id,
        replaced.offer_registered_name,
    ) == ("matched", "", None, "")
    assert workspace_code_state(first.plant).proposal.state == "needs_review"
    review = plant_code_state(first.plant).proposal
    assert isinstance(review, NeedsReviewProposal)
    assert review.review_reason == "unnamed"
    assert workspace_code_state(other.plant).proposal.state == "found"

    # Whitespace-only realtime name also publishes with no name notice and stays unnamed.
    market.now += RECHECK
    market.realtime = [row(71, CODE, "   "), row(72, SECOND, "Second")]
    assert publish_scope(DirectoryScope.REALTIME)[0]
    assert not DirectoryNameNotice.objects.exists()
    reconcile_market_directory(market.now)
    replaced.refresh_from_db()
    assert (replaced.epias_name, replaced.offer_realtime_id) == ("   ", None)
    assert workspace_code_state(first.plant).proposal.state == "needs_review"

    # Returning from blank to a non-blank name creates no notice; non-blank to non-blank creates 1.
    market.now += RECHECK
    market.realtime = [row(71, CODE, "Solar"), row(72, SECOND, "Second")]
    assert publish_scope(DirectoryScope.REALTIME)[0]
    assert not DirectoryNameNotice.objects.exists()
    reconcile_market_directory(market.now)
    assert workspace_code_state(first.plant).proposal.state == "found"

    market.now += RECHECK
    market.realtime = [row(71, CODE, "Renamed"), row(72, SECOND, "Second")]
    assert publish_scope(DirectoryScope.REALTIME)[0]
    assert list(DirectoryNameNotice.objects.values_list("previous_name", "new_name")) == [
        ("Solar", "Renamed")
    ]

    # A settlement plant without a name is stored under its short name, then its number.
    for short, stored in (("S", "S"), ("  ", "91")):
        market.now += RECHECK
        market.settlement = [row(91, CODE, "") | {"shortName": short}, row(92, SECOND, "Second")]
        ok, refresh = publish_scope(DirectoryScope.SETTLEMENT)
        assert ok
        assert refresh.published_edition is not None
        entry = DirectoryEntry.objects.get(
            content=refresh.published_edition.content, provider_plant_id=91
        )
        assert (entry.name, entry.short_name) == (stored, stored)
        market.now += RECHECK
        market.settlement = [row(91, CODE, "Solar") | {"shortName": "S"}, row(92, SECOND, "Second")]
        assert publish_scope(DirectoryScope.SETTLEMENT)[0]
    assert DirectoryNameNotice.objects.count() == 1

    # PostgreSQL enforces non-blank settlement names, non-blank short_name and content scope match.
    rt_edition = DirectoryEdition.objects.filter(scope=DirectoryScope.REALTIME).latest("pk")
    st_edition = DirectoryEdition.objects.filter(scope=DirectoryScope.SETTLEMENT).latest("pk")
    with (
        pytest.raises(IntegrityError, match="directoryentry_names_chk"),
        transaction.atomic(),
    ):
        DirectoryEntry.objects.create(
            scope=DirectoryScope.SETTLEMENT,
            content=st_edition.content,
            provider_plant_id=999,
            name="",
            short_name="S",
        )
    with (
        pytest.raises(IntegrityError, match="directoryentry_names_chk"),
        transaction.atomic(),
    ):
        DirectoryEntry.objects.create(
            scope=DirectoryScope.REALTIME,
            content=rt_edition.content,
            provider_plant_id=999,
            name="Solar",
            short_name="   ",
        )
    with (
        pytest.raises(IntegrityError, match="directoryentry_content_scope_fk"),
        transaction.atomic(),
    ):
        DirectoryEntry.objects.create(
            scope=DirectoryScope.REALTIME,
            content=st_edition.content,
            provider_plant_id=999,
            name="",
            short_name="S",
        )


@pytest.mark.parametrize(
    "instant",
    [
        pytest.param(datetime(2026, 11, 9, 5, 28, 18, tzinfo=UTC), id="before-window"),
        pytest.param(datetime(2026, 11, 9, 5, 45, 0, tzinfo=UTC), id="in-window"),
    ],
)
def test_directory_helper_publishes_during_morning_update_span(
    monkeypatch: pytest.MonkeyPatch,
    instant: datetime,
) -> None:
    from typing import cast

    from pyracast.epias import EpiasPlant
    from pyracast.metering.directory_models import DirectoryNameNotice, DirectoryScope
    from tests.support.market_directory import check_proposal, publish
    from tests.support.metering import PROVIDER_PLANT, FixtureClient

    assert PROVIDER_PLANT.eic is not None
    system, plant = make_plant(monkeypatch)
    current = instant
    monkeypatch.setattr(timezone, "now", lambda: current)
    assert not history_allowed(current)

    class Directory(FixtureClient):
        name = "Public"

        def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
            return (EpiasPlant(PROVIDER_PLANT.id, PROVIDER_PLANT.eic, self.name, "Solar"),)

    directory = Directory()
    first = publish(DirectoryScope.REALTIME, cast(EpiasClient, directory), timezone.now())
    assert first.status == "succeeded"
    assert first.published_edition is not None
    assert (
        first.requested_at,
        first.available_at,
        first.finished_at,
        first.published_edition.acquired_at,
        first.published_edition.published_at,
    ) == (instant, instant, instant, instant, instant)

    current = instant + timedelta(seconds=1)
    directory.name = "Renamed"
    second = publish(DirectoryScope.REALTIME, cast(EpiasClient, directory), timezone.now())
    assert second.status == "succeeded"
    assert second.published_edition is not None
    assert second.published_edition.acquired_at == current > first.published_edition.acquired_at
    assert second.published_edition.published_at == current
    assert list(
        DirectoryNameNotice.objects.values_list("previous_name", "new_name", "recorded_at")
    ) == [("Public", "Renamed", current)]
    assert MarketAccount.objects.values_list(
        "kind", "work_id", "lease_token", "lease_expires_at", "reserved_until"
    ).get() == ("", None, None, None, None)

    propose_code(
        Member(system.member),
        system.tenant.pk,
        plant.region_id,
        plant.pk,
        PROVIDER_PLANT.eic,
        workspace_code_state(plant).version,
    )
    proposal = PlantCodeProposal.objects.open().get(plant=plant)
    assert proposal.requested_at == current
    check_proposal(proposal.pk, client=cast(EpiasClient, FixtureClient()))
    proposal.refresh_from_db()
    assert (
        proposal.outcome,
        proposal.provider_plant_id,
        proposal.settlement_plant_id,
        proposal.looked_up_at,
    ) == ("matched", PROVIDER_PLANT.id, None, current)
    assert proposal.realtime_edition is not None
    assert proposal.settlement_edition is not None
    assert (
        proposal.realtime_edition.acquired_at,
        proposal.settlement_edition.acquired_at,
    ) == (current, current)

    admitted = datetime(2026, 11, 9, 7, 30, 0, tzinfo=UTC)
    current = admitted
    assert history_allowed(admitted)
    explicit = publish(DirectoryScope.REALTIME, cast(EpiasClient, FixtureClient()), admitted)
    assert explicit.status == "succeeded"
    assert explicit.published_edition is not None
    assert (
        explicit.requested_at,
        explicit.available_at,
        explicit.finished_at,
        explicit.published_edition.acquired_at,
    ) == (admitted, admitted, admitted, admitted)


@pytest.mark.parametrize(
    ("listing", "changes"),
    [
        ("realtime", {}),
        ("realtime", {"shortName": ""}),
        ("realtime", {"eic": ""}),
        ("settlement", {"name": ""}),
        ("settlement", {"shortName": ""}),
        ("settlement", {"name": None, "shortName": " ", "eic": " "}),
    ],
)
def test_an_incomplete_foreign_row_leaves_other_codes_connectable(
    market: Market, listing: str, changes: dict[str, object]
) -> None:
    proposal = market.propose("first")
    market.cycle()
    accept(proposal)
    market.now += LIFETIME
    getattr(market, listing).append(row(500, None, "Unrelated") | changes)
    second = market.propose("second", CODE)
    market.cycle()
    assert workspace_code_state(second.plant).proposal.state == "found"
    assert EpiasConnection.objects.filter(plant=proposal.plant).exists()


def test_busy_region_does_not_block_peers_and_only_full_passes_raise_the_alarm(
    market: Market,
) -> None:
    from pyracast.metering import directory_reconcile as directory
    from pyracast.orchestration.delivery_health import delivery_health
    from tests.support.concurrency import row_locked_elsewhere, short_lock_timeout

    market.propose("First")
    market.cycle(4)
    busy = market.propose("Busy")
    stale = PlantCodeProposal.objects.select_related("verification").get(pk=busy.pk)
    peer = market.propose("Ready")
    market.patch.setattr(directory, "LOCAL_PROPOSAL_BATCH", 1)

    def alarm() -> bool:
        dispatcher.record_dispatch_phase("metering", market.now)
        return "metering" in delivery_health(market.now, timedelta(minutes=5)).unhealthy_phases

    with row_locked_elsewhere(Region, busy.plant.region_id), short_lock_timeout():
        directory.reconcile_market_directory(market.now)
        peer.refresh_from_db()
        assert peer.outcome == "matched"
        assert not alarm()
        for tick in (2, 4, 6):
            directory.reconcile_pending_proposals(market.now + timedelta(seconds=tick))
        assert not alarm()
        connection.close()
        directory.reconcile_market_directory(market.now + timedelta(seconds=30))
        assert alarm()
        directory.reconcile_market_directory(market.now + timedelta(days=3))
        assert alarm()
    directory.reconcile_pending_proposals(market.now + timedelta(seconds=32))
    busy.refresh_from_db()
    assert busy.outcome == "matched"
    assert not alarm()
    directory._record_conflict(stale, full_pass=True)
    directory._record_conflict(stale, full_pass=True)
    assert not alarm()


def test_regular_meter_writes_still_wait_for_the_region(market: Market) -> None:
    from django.db import OperationalError

    from pyracast.metering.operations import locked_metering_plant
    from tests.support.concurrency import row_locked_elsewhere, short_lock_timeout

    plant = market.propose("Waiting").plant
    with transaction.atomic():
        assert locked_metering_plant(-1) is None
        assert locked_metering_plant(plant.pk, region_id=-1) is None
    with (
        row_locked_elsewhere(Region, plant.region_id),
        short_lock_timeout(),
        pytest.raises(OperationalError, match="lock timeout"),
        transaction.atomic(),
    ):
        locked_metering_plant(plant.pk)


@pytest.mark.parametrize("resolution", ["suspended", "connection", "proposal"])
def test_a_directory_conflict_ends_when_its_work_is_obsolete(
    market: Market, resolution: str
) -> None:
    from pyracast.metering import directory_reconcile as directory
    from pyracast.metering.client import get_epias_client
    from pyracast.metering.models import DirectoryConflict, DirectoryScope
    from tests.support.concurrency import row_locked_elsewhere, short_lock_timeout
    from tests.support.market_directory import publish

    proposal = market.propose("Reader")
    market.cycle()
    if resolution != "proposal":
        accept(proposal)
        assert connect_accepted_proposal(proposal.pk)
    region = proposal.plant.region_id

    def refresh(name: str) -> None:
        market.now += RECHECK
        market.realtime[0] = row(71, CODE, name)
        assert (
            publish(DirectoryScope.REALTIME, get_epias_client(), market.now).status == "succeeded"
        )

    refresh("Changed")
    with row_locked_elsewhere(Region, region), short_lock_timeout():
        for _ in range(2):
            directory.reconcile_market_directory(market.now)
        assert DirectoryConflict.objects.filter(passes=2).exists()
    if resolution == "suspended":
        Region.objects.filter(pk=region).update(status="suspended")
    else:
        refresh("Solar")
        directory.reconcile_market_directory(market.now + 2 * LIFETIME)
        assert DirectoryConflict.objects.filter(passes=2).exists()
    directory.reconcile_market_directory(market.now)
    assert not DirectoryConflict.objects.exists()
