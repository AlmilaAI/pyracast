from collections.abc import Callable
from datetime import datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from django.db import transaction
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.background.clock import Clock
from pyracast.background.deadlines import DISPATCH_RESERVATION
from pyracast.epias import AUTH_URL, TIMEZONE, EpiasClient, EpiasError, EpiasPlant
from pyracast.metering import market_admission, official_schedules
from pyracast.metering.code_state import workspace_code_state
from pyracast.metering.directory_reconcile import reconcile_market_directory
from pyracast.metering.market_admission import (
    finish_permit,
    flush_reservation_cleanups,
    grant,
    may_claim,
    next_unit_turn,
    reserve,
)
from pyracast.metering.market_directory import run_market_directory_refresh
from pyracast.metering.market_priority import DISCOVERY, METER, PLAN, PUBLICATION, leading
from pyracast.metering.models import (
    DirectoryRefresh,
    EpiasCollectionJob,
    MarketAccount,
    MarketDispatchCleanup,
    MarketDispatchKind,
    MeterRequirement,
    OfficialEdition,
    OfficialRequest,
    OfficialResource,
    OfficialScheduleJob,
    OfficialScheduleMapping,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_acquisition import Scope, demand
from pyracast.metering.official_publication_runtime import run_official_publication
from pyracast.metering.official_schedule_discovery import (
    enqueue_discovery,
    run_official_schedule_discovery,
)
from pyracast.metering.official_schedule_runtime import (
    claim_official_schedule,
    run_official_schedule_job,
)
from pyracast.metering.official_schedules import (
    OfficialScheduleUnitInput,
    configure_official_schedule,
)
from pyracast.metering.plant_codes import propose_code
from pyracast.trash import RETENTION, purge_expired, trash_region
from tests.support.concurrency import behind_open_transaction, paused_in, row_locked_elsewhere
from tests.support.domain import NOW
from tests.support.epias import PASSWORD, TICKET, USERNAME
from tests.support.job_states import complete_meter_requirements, succeed_official_schedule_job
from tests.support.meter_acquisition import claim_market_job as claim_epias_job
from tests.support.meter_acquisition import run_meter_job as run_epias_job
from tests.support.metering import FixtureClient, connect
from tests.support.official_schedule import stored_snapshot
from tests.support.official_schedule_jobs import MIDNIGHT, TODAY, UNIT, JobProvider, manual_mapping
from tests.support.plant_operations import make_plant
from tests.support.trash_operations import sibling_plant


@pytest.mark.django_db(transaction=True)
def test_purging_a_selected_plan_job_leaves_the_market_account_unreserved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    monkeypatch.setattr(official_schedules, "get_epias_client", JobProvider)
    mapping = manual_mapping(system, plant)
    job = OfficialScheduleJob.objects.create(mapping=mapping, target_date=TODAY, available_at=NOW)
    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    purge_at = NOW + RETENTION

    reservation, purged = paused_in(
        monkeypatch,
        market_admission,
        "_set_dispatch_time",
        lambda: reserve(purge_at, PLAN),
        lambda: purge_expired(purge_at),
    )
    assert purged == {"regions": 1, "plants": 1}
    assert not OfficialScheduleJob.objects.filter(pk=job.pk).exists()
    assert reservation is None
    account = MarketAccount.objects.get()
    assert (account.kind, account.work_id, account.reserved_until) == ("", None, None)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("kind", [PLAN, DISCOVERY])
def test_a_schedule_job_observes_its_own_pause_on_dispatch_and_worker_delivery(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    system, plant = make_plant(monkeypatch)
    provider = JobProvider()
    monkeypatch.setattr(official_schedules, "get_epias_client", lambda: provider)
    deadline = NOW + timedelta(minutes=2)
    job: OfficialScheduleJob | ScheduleDiscoveryJob
    run: Callable[..., bool]
    if kind == PLAN:
        mapping = manual_mapping(system, plant)
        job = OfficialScheduleJob.objects.create(
            mapping=mapping, target_date=TODAY, available_at=NOW
        )
        run = run_official_schedule_job
    else:
        meter = connect(plant, system.admin)
        EpiasCollectionJob.objects.filter(connection=meter).update(
            available_at=deadline + timedelta(days=1)
        )
        MeterRequirement.objects.filter(
            period__collection__metersubscription__connection=meter
        ).update(available_at=deadline + timedelta(days=1))
        enqueue_discovery(NOW)
        job = ScheduleDiscoveryJob.objects.get(connection_revision__connection=meter)
        run = run_official_schedule_discovery
    job.provider_pause_until = deadline
    job.save(update_fields=("provider_pause_until",))
    calls = list(provider.calls)
    assert reserve(NOW) is None
    assert not run(job.pk, now=NOW)
    job.refresh_from_db()
    assert (job.attempts, job.dispatched_at, job.lease_token) == (0, None, None)
    assert provider.calls == calls
    assert MarketAccount.objects.get().provider_pause_until is None
    assert reserve(deadline) == (kind, job.pk)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("header", "seconds"),
    [("0", 30), ("1", 30), ("-1", 900), (None, 900), ("invalid", 900), ("75", 75)],
)
def test_repeated_throttling_bounds_all_market_requests(
    monkeypatch: pytest.MonkeyPatch,
    retry_jitter: Callable[[int], None],
    header: str | None,
    seconds: int,
) -> None:
    system, plant = make_plant(monkeypatch)
    connected_plant = EpiasPlant(22, "40W0000000008310", "Throttled solar plant", "Solar")

    class PlantDirectory(FixtureClient):
        def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
            return (connected_plant,)

    connect(plant, system.admin, PlantDirectory(), identity=connected_plant)
    propose_code(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        code="40W0000000000014",
        expected_version=workspace_code_state(plant).version,
    )
    monkeypatch.setattr(official_schedules, "get_epias_client", JobProvider)
    mapping = manual_mapping(system, plant)
    current = MIDNIGHT + timedelta(hours=1)
    plan = OfficialScheduleJob.objects.create(
        mapping=mapping,
        target_date=TODAY,
        available_at=current,
        retry_until=current + timedelta(days=1),
    )
    monkeypatch.setattr(timezone, "now", lambda: current)
    monkeypatch.setattr(Clock, "elapsed", lambda _clock: 0.0)
    retry_jitter(30)
    requests: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        if len(requests) == 2:
            assert request.url.path.endswith("/power-plant-list-by-organization-id")
            return httpx.Response(200, json={"items": [{"id": 22, "eic": "40W0000000008310"}]})
        if len(requests) == 3:
            assert request.url.path.endswith("/uevcb-list-by-power-plant-id")
            return httpx.Response(
                200, json={"items": [{"id": UNIT.uevcb_id, "eic": UNIT.uevcb_eic}]}
            )
        if len(requests) == 4:
            assert request.url.path.endswith("/uevcb-list")
            return httpx.Response(
                200, json={"items": [{"id": UNIT.uevcb_id, "eic": UNIT.uevcb_eic}]}
            )
        return httpx.Response(429, headers={"Retry-After": header} if header is not None else {})

    def verify() -> None:
        configure_official_schedule(
            plant.pk,
            actor=system.admin,
            starts_on=TODAY - timedelta(days=1),
            ends_before=None,
            units=(UNIT,),
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as transport:
        client = EpiasClient(transport, username=USERNAME, password=PASSWORD)
        monkeypatch.setattr(official_schedules, "get_epias_client", lambda: client)
        assert not run_official_schedule_job(plan.pk, now=current)
        assert len(requests) == 5
        assert requests[-1].endswith("/dpp-first-version")
        plan.refresh_from_db()
        assert plan.attempts == 0
        other_plan = OfficialScheduleJob.objects.create(
            mapping=mapping, target_date=TODAY - timedelta(days=1), available_at=NOW
        )
        feed = connect(sibling_plant(system), system.admin)
        reading = EpiasCollectionJob.objects.get(
            connection=feed, target_date=TODAY, background=False
        )
        enqueue_discovery(current)
        discovery = ScheduleDiscoveryJob.objects.get(connection_revision__connection=feed)
        reconcile_market_directory(current)
        lookup = DirectoryRefresh.objects.get(scope="realtime")

        for _ in range(2):
            deadline = current + timedelta(seconds=seconds)
            assert MarketAccount.objects.get().provider_pause_until == deadline
            count = len(requests)
            current = deadline - timedelta(microseconds=1)
            assert reserve(current) is None
            assert not run_official_schedule_job(other_plan.pk, now=current)
            assert not run_epias_job(reading.pk, now=current, fetch=client.fetch_day)
            assert not run_official_schedule_discovery(discovery.pk, now=current)
            assert not run_market_directory_refresh(lookup.pk, now=current, client=client)
            with pytest.raises(EpiasError, match="market_account_unavailable"):
                verify()
            assert len(requests) == count
            current = deadline
            with transaction.atomic():
                assert claim_epias_job(reading.pk, current) is not None
                transaction.set_rollback(True)
            with pytest.raises(EpiasError) as refusal:
                verify()
            assert refusal.value.http_status == 429
            assert len(requests) == count + 1
            assert requests[-1].endswith("/uevcb-list")
            assert OfficialScheduleMapping.objects.get().pk == mapping.pk
            mapping.refresh_from_db()
            assert mapping.ends_before is None
        assert MarketAccount.objects.get().provider_pause_until == current + timedelta(
            seconds=seconds
        )


@pytest.mark.django_db(transaction=True)
def test_a_missing_publication_request_has_lowest_priority_and_cannot_claim_ahead_of_work() -> None:
    due = OfficialRequest.objects.create(
        product="plant_list",
        purpose="catalogue",
        scope_key="b" * 64,
        target_date=TODAY,
        available_at=NOW,
    )
    missing_id = due.pk + 10_000
    with transaction.atomic():
        assert not may_claim(PUBLICATION, missing_id, NOW)
    assert not run_official_publication(missing_id, now=NOW)
    assert MarketAccount.objects.get(pk=1).lease_token is None
    due.delete()
    assert not run_official_publication(missing_id, now=NOW)
    assert MarketAccount.objects.get(pk=1).lease_token is None


@pytest.mark.django_db(transaction=True)
def test_next_unit_turn_refuses_expired_or_replaced_permit_without_touching_successor() -> None:
    first, successor = uuid4(), uuid4()
    expiry = NOW + DISPATCH_RESERVATION
    with transaction.atomic():
        assert may_claim(PLAN, 1, NOW)
        grant(PLAN, 1, first, expiry)
    with pytest.raises(EpiasError, match="market_request_cancelled") as expired:
        next_unit_turn(first, expiry)
    assert not expired.value.retryable
    with transaction.atomic():
        assert may_claim(PLAN, 2, expiry)
        grant(PLAN, 2, successor, expiry + DISPATCH_RESERVATION)
    with pytest.raises(EpiasError, match="market_request_cancelled") as replaced:
        next_unit_turn(first, expiry)
    assert not replaced.value.retryable
    account = MarketAccount.objects.get(pk=1)
    assert (account.work_id, account.lease_token) == (2, successor)


@pytest.mark.django_db(transaction=True)
def test_a_reserved_plan_claims_when_five_leading_plans_are_locked_elsewhere(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    monkeypatch.setattr(official_schedules, "get_epias_client", JobProvider)
    mapping = manual_mapping(system, plant)
    reserved = OfficialScheduleJob.objects.create(
        mapping=mapping,
        target_date=TODAY - timedelta(days=5),
        available_at=NOW,
        retry_until=NOW + timedelta(minutes=25),
    )
    assert reserve(NOW, PLAN) == (PLAN, reserved.pk)
    ahead = [
        OfficialScheduleJob.objects.create(
            mapping=mapping,
            target_date=TODAY - timedelta(days=i),
            available_at=NOW,
            retry_until=NOW + timedelta(minutes=10),
        )
        for i in range(5)
    ]
    ahead_ids = [job.pk for job in ahead]
    _, lease = behind_open_transaction(
        lambda: list(OfficialScheduleJob.objects.filter(pk__in=ahead_ids).select_for_update()),
        lambda: claim_official_schedule(reserved.pk, NOW),
        expect_waiter="returns",
    )
    assert lease is not None
    assert lease.job.pk == reserved.pk
    assert finish_permit(lease.token, NOW)
    account = MarketAccount.objects.get(pk=1)
    assert (account.kind, account.work_id, account.lease_token, account.reserved_until) == (
        "",
        None,
        None,
        None,
    )


@pytest.mark.django_db(transaction=True)
def test_a_reserved_publication_skips_locked_leaders_and_runs_after_probe_budget() -> None:
    provider = JobProvider()
    target = demand(Scope("plant_list", TODAY, {}), NOW, "catalogue")
    assert reserve(NOW, PUBLICATION) == (PUBLICATION, target.pk)
    ahead = [
        demand(
            Scope("plant_list", TODAY - timedelta(days=i + 1), {}),
            NOW - timedelta(minutes=5 - i),
            "catalogue",
        )
        for i in range(5)
    ]
    ahead_ids = [row.pk for row in ahead]
    _, collected = behind_open_transaction(
        lambda: list(OfficialRequest.objects.filter(pk__in=ahead_ids).select_for_update()),
        lambda: run_official_publication(target.pk, now=NOW, client=provider),
        expect_waiter="returns",
    )
    assert collected is True
    target.refresh_from_db()
    assert target.status == "succeeded"
    assert (
        list(OfficialRequest.objects.filter(pk__in=ahead_ids).values_list("status", flat=True))
        == ["pending"] * 5
    )

    with row_locked_elsewhere(OfficialRequest, ahead[0].pk):
        assert reserve(NOW, PUBLICATION) == (PUBLICATION, ahead[1].pk)
        assert run_official_publication(ahead[1].pk, now=NOW, client=provider)
    ahead[1].refresh_from_db()
    assert ahead[1].status == "succeeded"
    assert OfficialRequest.objects.get(pk=ahead[0].pk).status == "pending"
    assert provider.calls == [("plant_list", TODAY), ("plant_list", TODAY - timedelta(days=2))]
    assert OfficialEdition.objects.count() == 2
    account = MarketAccount.objects.get(pk=1)
    assert (account.kind, account.work_id, account.lease_token, account.reserved_until) == (
        "",
        None,
        None,
        None,
    )


@pytest.mark.django_db(transaction=True)
def test_a_refused_daily_publication_recovers_after_a_locked_cleanup_skip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    provider = JobProvider()
    monkeypatch.setattr(official_schedules, "get_epias_client", lambda: provider)
    mapping = manual_mapping(system, plant)
    resource = OfficialResource.objects.get(uevcb_eic=UNIT.uevcb_eic)
    at = MIDNIGHT + timedelta(hours=8, minutes=59)
    deadline = MIDNIGHT + timedelta(hours=9)
    publication = demand(Scope.plan(resource, TODAY - timedelta(days=1)), at, "daily")
    OfficialRequest.objects.filter(pk=publication.pk).update(retry_until=deadline)
    assert reserve(at) == (PUBLICATION, publication.pk)
    publication.refresh_from_db()
    assert publication.dispatched_at == at

    plan = OfficialScheduleJob.objects.create(
        mapping=mapping,
        target_date=TODAY,
        available_at=at,
        retry_until=deadline,
    )
    with row_locked_elsewhere(OfficialRequest, publication.pk):
        assert not run_official_publication(publication.pk, now=at, client=provider)
    assert MarketAccount.objects.get(pk=1).reserved_until is None

    assert reserve(at) == (PLAN, plan.pk)
    assert run_official_schedule_job(plan.pk, now=at)

    retry_at = at + timedelta(seconds=10)
    assert retry_at < deadline
    assert reserve(retry_at) == (PUBLICATION, publication.pk)
    assert run_official_publication(publication.pk, now=retry_at, client=provider)
    publication.refresh_from_db()
    assert publication.status == "succeeded"


@pytest.mark.django_db(transaction=True)
def test_probe_exhaustion_still_defers_a_reserved_catalogue_to_a_sixth_urgent_publication() -> None:
    provider = JobProvider()
    provider.known_units = tuple(
        OfficialScheduleUnitInput(
            UNIT.organization_id, UNIT.uevcb_id + i + 1, f"40W00000000084{i}C"
        )
        for i in range(6)
    )
    target = demand(Scope("plant_list", TODAY, {}), NOW, "catalogue")
    assert reserve(NOW, PUBLICATION) == (PUBLICATION, target.pk)
    resources = [
        OfficialResource.objects.create(
            uevcb_eic=unit.uevcb_eic,
            opened_at=NOW - timedelta(days=1),
            last_org_id=UNIT.organization_id,
            last_uevcb_id=unit.uevcb_id,
            last_identity_date=TODAY,
        )
        for unit in provider.known_units
    ]
    urgent = [
        demand(Scope.plan(resource, TODAY), NOW - timedelta(minutes=6 - i), "daily")
        for i, resource in enumerate(resources)
    ]
    for row in urgent:
        OfficialRequest.objects.filter(pk=row.pk).update(retry_until=NOW + timedelta(minutes=15))
    locked_ids = [row.pk for row in urgent[:5]]

    _, collected = behind_open_transaction(
        lambda: list(OfficialRequest.objects.filter(pk__in=locked_ids).select_for_update()),
        lambda: run_official_publication(target.pk, now=NOW, client=provider),
        expect_waiter="returns",
    )
    assert collected is False
    target.refresh_from_db()
    assert (target.status, target.attempts) == ("pending", 0)
    assert provider.calls == []

    # Direct reserved may_claim must also recompute the leader with exclusions after exhaustion.
    MarketAccount.objects.filter(pk=1).update(
        kind=PUBLICATION, work_id=target.pk, reserved_until=NOW + DISPATCH_RESERVATION
    )
    _, allowed = behind_open_transaction(
        lambda: list(OfficialRequest.objects.filter(pk__in=locked_ids).select_for_update()),
        lambda: _direct_reserved_claim(PUBLICATION, target.pk, NOW),
        expect_waiter="returns",
    )
    assert allowed is False
    # While the first five remain locked, the sixth unlocked urgent publication runs immediately.
    _, ran_sixth = behind_open_transaction(
        lambda: list(OfficialRequest.objects.filter(pk__in=locked_ids).select_for_update()),
        lambda: run_official_publication(urgent[5].pk, now=NOW, client=provider),
        expect_waiter="returns",
    )
    assert ran_sixth is True
    urgent[5].refresh_from_db()
    assert urgent[5].status == "succeeded"


def _direct_reserved_claim(kind: str, work_id: int, at: datetime) -> bool:
    with transaction.atomic():
        return may_claim(kind, work_id, at, require_reservation=True)


@pytest.mark.django_db(transaction=True)
def test_unreserved_daily_publication_respects_dispatch_turn_order_and_preserves_continuation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    provider = JobProvider()
    monkeypatch.setattr(official_schedules, "get_epias_client", lambda: provider)
    mapping = manual_mapping(system, plant)
    resource = OfficialResource.objects.get(uevcb_eic=UNIT.uevcb_eic)
    at = MIDNIGHT + timedelta(hours=1)
    closing_today = MIDNIGHT + timedelta(hours=9)
    closing_tomorrow = closing_today + timedelta(days=1)

    publication = demand(Scope.plan(resource, TODAY - timedelta(days=1)), at, "daily")
    OfficialRequest.objects.filter(pk=publication.pk).update(retry_until=closing_today)
    plan = OfficialScheduleJob.objects.create(
        mapping=mapping,
        target_date=TODAY,
        available_at=at,
        retry_until=closing_tomorrow,
    )
    choice = leading(at)
    assert choice is not None
    assert (choice.kind, choice.work_id) == (PLAN, plan.pk)
    before_calls = list(provider.calls)

    # A delayed, unreserved publication must not win against the plan dispatch chose.
    assert not run_official_publication(publication.pk, now=at, client=provider)
    assert provider.calls == before_calls
    publication.refresh_from_db()
    assert publication.status == "pending"

    # An explicit continuation from an already-claimed plan keeps its turn against a non-closing
    # peer plan or daily publication, and yields once a publication enters the 30m closing span.
    peer_system, peer_plant = make_plant(monkeypatch, label="peer")
    peer_mapping = manual_mapping(peer_system, peer_plant)
    peer_plan = OfficialScheduleJob.objects.create(
        mapping=peer_mapping,
        target_date=TODAY,
        available_at=at,
        retry_until=closing_tomorrow,
    )
    lease = claim_official_schedule(plan.pk, at)
    assert lease is not None
    next_unit_turn(lease.token, at)
    assert finish_permit(lease.token, at)
    OfficialScheduleJob.objects.filter(pk=plan.pk).update(
        status="pending", lease_token=None, lease_expires_at=None
    )
    # Now peer_plan leads via workspace turn; a delayed unreserved delivery of plan yields to it.
    peer_choice = leading(at)
    assert peer_choice is not None
    assert (peer_choice.kind, peer_choice.work_id) == (PLAN, peer_plan.pk)
    assert claim_official_schedule(plan.pk, at) is None

    # Within 30 minutes of the 09:00 deadline, dispatch and claim choose the closing publication.
    closing_at = closing_today - timedelta(minutes=20)
    assert closing_at.astimezone(TIMEZONE).hour == 8
    lease_closing = claim_official_schedule(peer_plan.pk, at)
    assert lease_closing is not None
    MarketAccount.objects.filter(pk=1).update(lease_expires_at=closing_at + timedelta(minutes=5))
    with pytest.raises(EpiasError, match="market_account_unavailable"):
        next_unit_turn(lease_closing.token, closing_at)
    assert finish_permit(lease_closing.token, closing_at)

    closing_choice = leading(closing_at)
    assert closing_choice is not None
    assert (closing_choice.kind, closing_choice.work_id) == (PUBLICATION, publication.pk)
    assert run_official_publication(publication.pk, now=closing_at, client=provider)
    publication.refresh_from_db()
    assert publication.status == "succeeded"

    # Among two non-closing daily publications, unreserved claim also follows newer-day ordering.
    stored_snapshot(mapping, TODAY, closing_at)
    stored_snapshot(peer_mapping, TODAY, closing_at)
    succeed_official_schedule_job(
        plan,
        now=closing_at,
        provider=provider,
        competing=[(PLAN, peer_plan.pk)],
        expect_next=(PLAN, peer_plan.pk),
    )
    succeed_official_schedule_job(
        peer_plan,
        now=closing_at,
        provider=provider,
        competing=(),
        expect_next=None,
    )
    older_pub = demand(Scope.plan(resource, TODAY - timedelta(days=2)), at, "daily")
    newer_pub = demand(Scope.plan(resource, TODAY), at, "daily")
    OfficialRequest.objects.filter(pk=older_pub.pk).update(retry_until=closing_today)
    OfficialRequest.objects.filter(pk=newer_pub.pk).update(retry_until=closing_tomorrow)
    pub_choice = leading(at)
    assert pub_choice is not None
    assert (pub_choice.kind, pub_choice.work_id) == (PUBLICATION, newer_pub.pk)
    assert not run_official_publication(older_pub.pk, now=at, client=provider)
    assert run_official_publication(newer_pub.pk, now=at, client=provider)
    newer_pub.refresh_from_db()
    assert newer_pub.status == "succeeded"


@pytest.mark.django_db(transaction=True)
def test_reservation_cleanup_is_conditional_on_original_stamp_and_drops_deleted_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    provider = JobProvider()
    monkeypatch.setattr(official_schedules, "get_epias_client", lambda: provider)
    mapping = manual_mapping(system, plant)
    resource = OfficialResource.objects.get(uevcb_eic=UNIT.uevcb_eic)

    # Conditional cleanup must preserve a newer dispatch stamp and remove the obsolete record.
    request = demand(Scope.plan(resource, TODAY - timedelta(days=2)), NOW, "daily")
    old_stamp = NOW - timedelta(minutes=1)
    newer_stamp = NOW
    OfficialRequest.objects.filter(pk=request.pk).update(dispatched_at=newer_stamp)
    MarketDispatchCleanup.objects.create(
        kind=MarketDispatchKind.PUBLICATION, work_id=request.pk, dispatched_at=old_stamp
    )
    # Deleted target rows drop their pending cleanup without failing recovery.
    MarketDispatchCleanup.objects.create(
        kind=MarketDispatchKind.PUBLICATION, work_id=request.pk + 10_000, dispatched_at=old_stamp
    )
    # Inside an open transaction, flush_reservation_cleanups defers to avoid mixing locks.
    with transaction.atomic():
        flush_reservation_cleanups()
        assert MarketDispatchCleanup.objects.count() == 2
    flush_reservation_cleanups()
    assert not MarketDispatchCleanup.objects.exists()
    request.refresh_from_db()
    assert request.dispatched_at == newer_stamp

    # If a worker clears the account reservation before _confirm_reservation stamps the job,
    # _confirm_reservation cleans up the stale stamp and leaves the account free.
    OfficialRequest.objects.filter(pk=request.pk).update(dispatched_at=None)
    plan = OfficialScheduleJob.objects.create(
        mapping=mapping,
        target_date=TODAY,
        available_at=NOW,
        retry_until=NOW + timedelta(hours=1),
    )

    def clear_account_during_confirm() -> None:
        MarketAccount.objects.filter(pk=1).update(kind="", work_id=None, reserved_until=None)

    with monkeypatch.context() as patch:
        reservation, _ = paused_in(
            patch,
            market_admission,
            "_set_dispatch_time",
            lambda: reserve(NOW, PLAN),
            clear_account_during_confirm,
            after=True,
        )
    assert reservation is None
    plan.refresh_from_db()
    assert plan.dispatched_at is None
    assert not MarketDispatchCleanup.objects.exists()

    # Exercise direct unreserved ranking across recheck, history, discovery and missing meter rows.
    recheck = OfficialScheduleJob.objects.create(
        mapping=mapping,
        target_date=TODAY - timedelta(days=3),
        available_at=NOW,
        recheck_requested_at=NOW,
    )
    history = OfficialScheduleJob.objects.create(
        mapping=mapping,
        target_date=TODAY - timedelta(days=4),
        available_at=NOW,
    )
    peer_history = OfficialScheduleJob.objects.create(
        mapping=mapping,
        target_date=TODAY - timedelta(days=5),
        available_at=NOW - timedelta(minutes=1),
    )
    OfficialRequest.objects.filter(pk=request.pk).update(status="succeeded")
    succeed_official_schedule_job(
        plan,
        now=NOW,
        provider=provider,
        competing=[(PLAN, recheck.pk), (PLAN, history.pk), (PLAN, peer_history.pk)],
        expect_next=(PLAN, recheck.pk),
    )
    with transaction.atomic():
        assert not may_claim(PLAN, history.pk, NOW)
        assert not may_claim(METER, 999_999, NOW)
        assert may_claim(PLAN, recheck.pk, NOW)
    succeed_official_schedule_job(
        recheck,
        now=NOW,
        provider=provider,
        competing=[(PLAN, history.pk), (PLAN, peer_history.pk)],
        expect_next=(PLAN, peer_history.pk),
    )
    with transaction.atomic():
        assert may_claim(PLAN, history.pk, NOW, continuation=True)
    succeed_official_schedule_job(
        peer_history,
        now=NOW,
        provider=provider,
        competing=[(PLAN, history.pk)],
        expect_next=(PLAN, history.pk),
    )
    succeed_official_schedule_job(
        history,
        now=NOW,
        provider=provider,
        competing=(),
        expect_next=None,
    )
    meter = connect(sibling_plant(system), system.admin)
    enqueue_discovery(NOW)
    discovery = ScheduleDiscoveryJob.objects.get(connection_revision__connection=meter)
    catalogue = demand(Scope("plant_list", TODAY, {}), NOW, "catalogue")
    MarketAccount.objects.filter(pk=1).update(
        kind=PUBLICATION, work_id=catalogue.pk, reserved_until=NOW + DISPATCH_RESERVATION
    )
    with transaction.atomic():
        assert not may_claim(PUBLICATION, catalogue.pk, NOW, require_reservation=True)
    with transaction.atomic():
        assert may_claim(DISCOVERY, discovery.pk, NOW)


@pytest.mark.django_db(transaction=True)
def test_reserve_dispatches_sixth_urgent_publication_while_first_five_are_locked() -> None:
    resources = [
        OfficialResource.objects.create(
            uevcb_eic=f"40W00000000070{i}A",
            opened_at=NOW - timedelta(days=1),
            last_org_id=UNIT.organization_id,
            last_uevcb_id=9100 + i,
            last_identity_date=TODAY,
        )
        for i in range(6)
    ]
    urgent = [
        demand(Scope.plan(resource, TODAY), NOW - timedelta(minutes=6 - i), "daily")
        for i, resource in enumerate(resources)
    ]
    for row in urgent:
        OfficialRequest.objects.filter(pk=row.pk).update(retry_until=NOW + timedelta(minutes=15))
    locked_ids = [row.pk for row in urgent[:5]]

    _, chosen = behind_open_transaction(
        lambda: list(OfficialRequest.objects.filter(pk__in=locked_ids).select_for_update()),
        lambda: reserve(NOW),
        expect_waiter="returns",
    )
    assert chosen == (PUBLICATION, urgent[5].pk)
    urgent[5].refresh_from_db()
    assert urgent[5].dispatched_at == NOW

    # When all six urgent requests are locked, reserve() exhausts its six attempts and returns None.
    OfficialRequest.objects.filter(pk=urgent[5].pk).update(dispatched_at=None)
    MarketAccount.objects.filter(pk=1).update(kind="", work_id=None, reserved_until=None)
    all_six = [row.pk for row in urgent]
    _, exhausted = behind_open_transaction(
        lambda: list(OfficialRequest.objects.filter(pk__in=all_six).select_for_update()),
        lambda: reserve(NOW),
        expect_waiter="returns",
    )
    assert exhausted is None


@pytest.mark.django_db(transaction=True)
def test_standalone_acquisition_priority_refusal_commits_reservation_cleanup() -> None:
    from pyracast.background.clock import Clock
    from pyracast.epias import EpiasError
    from pyracast.metering.official_acquisition import Acquisition

    target = demand(Scope("plant_list", TODAY, {}), NOW, "catalogue")
    assert reserve(NOW, PUBLICATION) == (PUBLICATION, target.pk)
    target.refresh_from_db()
    assert target.dispatched_at == NOW

    resource = OfficialResource.objects.create(
        uevcb_eic=UNIT.uevcb_eic,
        opened_at=NOW - timedelta(days=1),
        last_org_id=UNIT.organization_id,
        last_uevcb_id=UNIT.uevcb_id,
        last_identity_date=TODAY,
    )
    urgent = demand(Scope.plan(resource, TODAY), NOW, "daily")
    OfficialRequest.objects.filter(pk=urgent.pk).update(retry_until=NOW + timedelta(minutes=15))

    called = False

    def fail_if_called() -> None:
        nonlocal called
        called = True
        return None

    with pytest.raises(EpiasError, match="market_account_unavailable"):
        Acquisition(Clock(NOW)).acquire(Scope("plant_list", TODAY, {}), "catalogue", fail_if_called)

    assert not called
    account = MarketAccount.objects.get(pk=1)
    assert (account.kind, account.work_id, account.reserved_until) == ("", None, None)
    refreshed_target = OfficialRequest.objects.get(pk=target.pk)
    assert refreshed_target.dispatched_at is None
    assert not MarketDispatchCleanup.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_dispatcher_serves_pending_discovery_after_foreground_meter_work_finishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dramatiq import Message
    from dramatiq.brokers.stub import StubBroker

    from pyracast.metering import acquisition, period_store
    from pyracast.metering.collection_models import MeterRequirement
    from pyracast.metering.directory_models import DirectoryRefresh
    from pyracast.metering.models import OfficialScheduleMapping
    from pyracast.metering.requirements import schedule_night
    from pyracast.orchestration.dispatcher import dispatch_epias
    from pyracast.orchestration.kinds import MARKET_KINDS, register_actors
    from tests.support.meter_acquisition import FixtureMeter
    from tests.support.metering import NEXT_NIGHT, day_data

    monkeypatch.setattr(period_store, "store", period_store.PlatformMeterStore())
    system, plant = make_plant(monkeypatch)
    meter = connect(plant, system.admin)
    provider = JobProvider()
    monkeypatch.setattr(official_schedules, "get_epias_client", lambda: provider)
    monkeypatch.setattr(acquisition, "get_epias_client", lambda: FixtureMeter(day_data))

    at = NEXT_NIGHT
    monkeypatch.setattr(timezone, "now", lambda: at)
    # Complete the higher-priority nightly requirements so only one foreground requirement remains.
    feed_id = meter.metersubscription_set.get(source_kind="realtime_generation").collection_id
    night_ids = schedule_night(feed_id, at)
    assert len(night_ids) >= 7
    fg_req = MeterRequirement.objects.get(pk=night_ids[-1])
    complete_meter_requirements(
        MeterRequirement.objects.filter(pk__in=night_ids[:-1]),
        now=at,
        extra_live_due=lambda *_: False,
        competing=[(METER, fg_req.pk)],
        expect_next=(METER, fg_req.pk),
    )
    enqueue_discovery(at)
    discovery = ScheduleDiscoveryJob.objects.get(connection_revision__connection=meter)
    from pyracast.epias import TIMEZONE
    from pyracast.metering.market_price_models import MarketPrice, PriceSeries

    MarketPrice.objects.create(
        series=PriceSeries.DAY_AHEAD,
        starts_at=at.astimezone(TIMEZONE).replace(hour=0, minute=0, second=0, microsecond=0),
        publication=1,
        price=0,
        first_seen_at=at - timedelta(hours=11),
    )
    DirectoryRefresh.objects.all().delete()

    broker = StubBroker()
    actors = register_actors(broker, extra_live_due=lambda *_: False)
    market_actors = {kind.actor: actors[kind.actor] for kind in MARKET_KINDS}

    # Cycle 1: foreground meter work wins dispatch; direct discovery delivery refuses cleanly.
    dispatch_epias(market_actors, now=at, extra_live_due=lambda *_: False)
    first_messages = []
    while not broker.queues["epias"].empty():
        msg = Message.decode(broker.queues["epias"].get_nowait())
        broker.queues["epias"].task_done()
        first_messages.append((msg.actor_name, msg.args[0]))
    assert ("acquire_meter_period", fg_req.pk) in first_messages
    assert (DISCOVERY, discovery.pk) not in first_messages

    # A refused discovery attempt spends zero attempts and stays pending for a later cycle.
    actors[DISCOVERY](discovery.pk)
    discovery.refresh_from_db()
    assert (discovery.status, discovery.attempts, discovery.dispatched_at) == ("pending", 0, None)

    # Complete the foreground meter work, then run a later dispatcher cycle.
    actors["acquire_meter_period"](fg_req.pk)
    fg_req.refresh_from_db()
    assert fg_req.status == "completed"
    DirectoryRefresh.objects.all().delete()

    later = at + timedelta(minutes=2)
    monkeypatch.setattr(timezone, "now", lambda: later)
    dispatch_epias(market_actors, now=later, extra_live_due=lambda *_: False)
    second_messages = []
    while not broker.queues["epias"].empty():
        msg = Message.decode(broker.queues["epias"].get_nowait())
        broker.queues["epias"].task_done()
        second_messages.append((msg.actor_name, msg.args[0]))
    assert (DISCOVERY, discovery.pk) in second_messages

    actors[DISCOVERY](discovery.pk)
    discovery.refresh_from_db()
    assert discovery.status == "succeeded"
    assert OfficialScheduleMapping.objects.filter(plant=plant, revoked_at__isnull=True).exists()
