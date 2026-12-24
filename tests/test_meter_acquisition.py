from datetime import date, datetime, time, timedelta
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from django.db import IntegrityError, connection, transaction

from pyracast.background.clock import Clock
from pyracast.background.deadlines import LEASE
from pyracast.epias import (
    AUTH_URL,
    TIMEZONE,
    EpiasCall,
    EpiasClient,
    EpiasDay,
    EpiasPlant,
    EpiasReading,
)
from pyracast.metering import acquisition, period_store
from pyracast.metering.collection_models import (
    MeterCollection,
    MeterIncident,
    MeterPeriod,
    MeterRequirement,
    MeterSubscription,
    MeterTransmission,
)
from pyracast.metering.jobs import run_epias_job
from pyracast.metering.market_calendar import entry_floor
from pyracast.metering.market_priority import METER
from pyracast.metering.models import EpiasCollectionJob, EpiasSnapshot, MarketAccount
from pyracast.metering.period_store import Receipt
from pyracast.metering.requirements import schedule_night, seed_collection
from pyracast.metering.subscriptions import expected_meter_delivery_days
from tests.support.concurrency import behind_open_transaction
from tests.support.domain import NOW
from tests.support.epias import PASSWORD, TICKET, USERNAME
from tests.support.job_states import (
    complete_meter_requirement,
    fail_meter_requirement,
    fail_meter_requirements,
    seed_completed_meter_history,
)
from tests.support.meter_acquisition import FixtureMeter, install_store
from tests.support.metering import (
    NEXT_NIGHT,
    PROVIDER_PLANT,
    connect,
    day_data,
    disconnect,
    unconnected,
)
from tests.support.metering_settlement import SettlementClient

pytestmark = pytest.mark.django_db(transaction=True)
DAY = timedelta(days=1)
TARGET = NOW.date() - DAY


def feed_of(kind: str = "realtime_generation") -> MeterCollection:
    assert PROVIDER_PLANT.eic
    return MeterCollection.objects.create(
        provider_plant_id=PROVIDER_PLANT.id, eic=PROVIDER_PLANT.eic, source_kind=kind, opened_at=NOW
    )


def check_of(period: MeterPeriod, at: datetime = NOW, reason: str = "nightly") -> MeterRequirement:
    return MeterRequirement.objects.create(
        period=period,
        check_key=f"{reason}:{at.isoformat()}",
        reason=reason,
        scheduled_for=at,
        available_at=at,
    )


def pending() -> MeterRequirement:
    return check_of(
        MeterPeriod.objects.create(collection=feed_of(), period_start=TARGET, period_end=TARGET)
    )


def acquire(req: MeterRequirement, now: datetime = NOW) -> None:
    acquisition.acquire_meter_period(req.pk, now=now, admit=lambda *_: True)
    req.refresh_from_db()


def test_calendar_continues_after_the_final_consumer_and_clips_delivery_to_its_own_floor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = unconnected(monkeypatch)
    link = connect(plant, system.admin, SettlementClient())
    assert MeterCollection.objects.count() == 2
    assert MeterPeriod.objects.count() == MeterRequirement.objects.count() == 102
    assert MeterSubscription.objects.filter(connection=link, active=True).count() == 2
    sub = MeterSubscription.objects.get(connection=link, source_kind="settlement_injection")
    config = link.plant.current_configuration
    assert config is not None
    freeze = sub.entry_floor_day
    assert freeze == NOW.date() - 366 * DAY
    expected = expected_meter_delivery_days(link, config, freeze - 31 * DAY, TARGET, NOW)
    assert min(expected) == max(freeze, config.production_start)
    assert max(expected) == TARGET
    assert disconnect(plant, system.admin)
    assert not MeterSubscription.objects.filter(active=True).exists()
    assert not expected_meter_delivery_days(link, config, freeze, TARGET, NOW)
    for feed in MeterCollection.objects.all():
        ids = schedule_night(feed.pk, NEXT_NIGHT)
        assert len(ids) == (7 if feed.source_kind == "realtime_generation" else 2)
        assert schedule_night(feed.pk, NEXT_NIGHT) == ids
    assert MeterRequirement.objects.count() == 111


def test_cold_and_reopened_feeds_never_schedule_a_second_initial_purchase() -> None:
    feed = feed_of()
    seed_collection(feed, NOW)
    seed_collection(feed, NOW)
    assert MeterPeriod.objects.count() == 90
    assert MeterRequirement.objects.count() == 90
    assert schedule_night(feed.pk, NOW) == []
    fail_meter_requirements(
        MeterRequirement.objects.filter(status="pending"),
        now=NOW,
        mode="sent_failure",
        extra_live_due=lambda *_: False,
        competing=(),
        expect_next=None,
    )
    ids = schedule_night(feed.pk, NEXT_NIGHT)
    repair = MeterRequirement.objects.filter(pk__in=ids, reason="repair")
    assert list(repair.order_by("pk").values_list("period__period_start", flat=True)) == [
        NEXT_NIGHT.date() - n * DAY for n in range(8, 39)
    ]
    assert schedule_night(feed.pk, NEXT_NIGHT) == ids


def test_settlement_rolling_window_includes_third_month_on_monday_only() -> None:
    feed = feed_of("settlement_injection")
    seed_collection(feed, NOW)
    monday = NEXT_NIGHT + 6 * DAY
    assert monday.astimezone(TIMEZONE).weekday() == 0
    assert len(schedule_night(feed.pk, monday)) == 3
    assert len(schedule_night(feed.pk, monday + DAY)) == 2
    assert entry_floor(date(2025, 3, 1), settlement=True) == date(2024, 3, 1)
    assert entry_floor(date(2024, 2, 29), settlement=True) == date(2023, 2, 28)


def items(day: date, hours: int) -> list[dict[str, object]]:
    return [
        {
            "date": datetime.combine(day, datetime.min.time(), TIMEZONE)
            .replace(hour=i)
            .isoformat(),
            "hour": f"{i:02}:00",
            "total": 1.5,
        }
        for i in range(hours)
    ]


def respond(monkeypatch: pytest.MonkeyPatch, *responses: httpx.Response) -> list[str]:
    queue = list(responses)
    calls: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        assert not connection.in_atomic_block
        account = MarketAccount.objects.get()
        assert account.lease_token
        tx = MeterTransmission.objects.get(status="armed", token=account.lease_token)
        calls.append(tx.call_kind)
        if str(request.url) == AUTH_URL:
            assert tx.call_kind == "sign_in"
            return httpx.Response(201, text=TICKET)
        assert tx.call_kind == "data_page"
        response = queue.pop(0)
        if response.status_code == 200:
            data = response.json()
            data["page"] = {"number": 1, "size": 100, "total": len(data["items"])}
            return httpx.Response(200, json=data)
        return response

    client = EpiasClient(
        httpx.Client(transport=httpx.MockTransport(handle)), username=USERNAME, password=PASSWORD
    )
    monkeypatch.setattr(acquisition, "get_epias_client", lambda: client)
    return calls


def test_only_the_public_actor_makes_requests_and_projections_follow_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = unconnected(monkeypatch)
    link = connect(plant, system.admin)
    job = EpiasCollectionJob.objects.get(connection=link, target_date=TARGET)
    req = job.requirement
    assert req
    assert not run_epias_job(job.pk, now=NOW)
    monkeypatch.setattr(period_store, "store", None)
    acquire(req)
    assert not MeterTransmission.objects.exists()
    store = install_store(monkeypatch)
    calls = respond(monkeypatch, httpx.Response(200, json={"items": items(TARGET, 24)}))
    acquire(req)
    assert calls == ["sign_in", "data_page"]
    assert req.status == "completed"
    assert store.held(req)
    assert not EpiasSnapshot.objects.exists()
    assert expected_meter_delivery_days(link, job.configuration, TARGET, TARGET, NOW) == {TARGET}
    assert run_epias_job(job.pk, now=NOW + timedelta(minutes=1))
    assert not expected_meter_delivery_days(link, job.configuration, TARGET, TARGET, NOW + DAY)
    snapshot = EpiasSnapshot.objects.get(job=job)
    assert snapshot.complete
    assert snapshot.available_at >= NOW + timedelta(minutes=1)
    assert not run_epias_job(job.pk, now=NOW + DAY)
    acquire(req)
    assert calls == ["sign_in", "data_page"]
    assert not MarketAccount.objects.get().lease_token


@pytest.mark.parametrize("hours", [0, 12])
def test_valid_incomplete_repair_nights_do_not_open_an_alarm(
    monkeypatch: pytest.MonkeyPatch, hours: int
) -> None:
    install_store(monkeypatch)
    req = pending()
    req.reason = "repair"
    req.save()
    calls = respond(
        monkeypatch, *(httpx.Response(200, json={"items": items(TARGET, hours)}) for _ in range(3))
    )
    for i in range(3):
        if i:
            req = check_of(req.period, NOW + i * DAY, "repair")
        acquire(req, NOW + i * DAY)
        assert req.status == ("completed_partial" if hours else "completed_empty")
        assert req.period.repair_nights_used == i + 1
    assert req.period.repair_exhausted_at
    assert req.period.missing_hours == 24 - hours
    assert calls.count("data_page") == 3
    assert not MeterIncident.objects.exists()


def test_publication_rechecks_are_distinct_and_valid_responses_resolve_only_their_period(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_store(monkeypatch)
    req = pending()
    calls = respond(
        monkeypatch,
        *(httpx.Response(200, json={"items": items(TARGET, n)}) for n in [12, 24, 0, 24]),
    )
    acquire(req)
    assert req.status == "completed_partial"
    later = MeterRequirement.objects.get(status="pending")
    assert later.check_key != req.check_key
    assert later.attempts == 0
    acquire(later, later.available_at)
    assert later.period.coverage_state == "complete"
    empty = check_of(req.period, NOW + DAY)
    acquire(empty, NOW + DAY)
    assert empty.period.coverage_state == "unresolved_conflict"
    incident = MeterIncident.objects.get()
    assert incident.fault_kind == "withdrawal_conflict"
    corrected = MeterRequirement.objects.get(status="pending")
    acquire(corrected, corrected.available_at)
    incident.refresh_from_db()
    assert incident.resolved_by_transmission_id
    assert corrected.period.coverage_state == "complete"
    assert calls.count("data_page") == 4


def test_rate_limit_returns_attempt_and_does_not_spend_the_repair_night(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_store(monkeypatch)
    monkeypatch.setattr("pyracast.background.clock.time.monotonic", lambda: 0.0)
    req = pending()
    req.reason = "repair"
    req.save()
    calls = respond(monkeypatch, httpx.Response(429, headers={"Retry-After": "900"}))
    acquire(req)
    assert calls == ["sign_in", "data_page"]
    assert req.attempts == 0
    assert req.last_error == "rate_limited"
    assert req.period.repair_nights_used == 0
    assert req.available_at == NOW + timedelta(minutes=15)
    assert MarketAccount.objects.get().provider_pause_until == req.provider_pause_until
    assert not MeterIncident.objects.exists()


def test_recovery_finishes_a_retained_generation_without_another_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = install_store(monkeypatch)
    req = pending()
    clock = Clock(NOW)
    claim = acquisition.claim_requirement(req.pk, clock)
    assert claim
    acquisition._arm(claim, clock, EpiasCall.REALTIME_GENERATION)
    receipt = Receipt(day_data(PROVIDER_PLANT, TARGET), clock.now())
    store.retain(claim.requirement, receipt)
    acquisition.expire_requirements(NOW + 2 * LEASE)
    req.refresh_from_db()
    assert req.status == "completed"
    assert req.generation == 1
    assert MeterTransmission.objects.get().outcome_code == "ok_complete"
    with pytest.raises(IntegrityError), transaction.atomic():
        MeterTransmission.objects.update(token=uuid4())
    with pytest.raises(IntegrityError), transaction.atomic():
        MeterTransmission.objects.all().delete()


def test_a_held_empty_reread_preserves_the_last_complete_check_without_inventing_a_cause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = install_store(monkeypatch)
    first = pending()
    calls = respond(monkeypatch, httpx.Response(200, json={"items": items(TARGET, 24)}))
    acquire(first)
    complete_at = first.period.latest_complete_at
    assert complete_at is not None
    reread = check_of(first.period, NEXT_NIGHT)
    empty = EpiasDay(PROVIDER_PLANT, TARGET, (), NEXT_NIGHT, '{"items":[]}')
    store.retain(reread, Receipt(empty, NEXT_NIGHT))

    acquire(reread, NEXT_NIGHT)

    assert reread.status == "completed_empty"
    assert reread.period.coverage_state == "unresolved_conflict"
    assert reread.period.latest_complete_at == complete_at
    assert reread.period.missing_hours == 24
    assert calls == ["sign_in", "data_page"]
    assert not MeterTransmission.objects.filter(requirement=reread).exists()
    assert not MeterIncident.objects.exists()


def test_only_one_claim_wins_and_a_late_answer_cannot_release_its_successor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.periods import store_answer

    install_store(monkeypatch)
    req = pending()
    clock = Clock(NOW)
    first, other = behind_open_transaction(
        lambda: acquisition.claim_requirement(req.pk, clock),
        lambda: acquisition.claim_requirement(req.pk, clock),
    )
    assert first
    assert other is None
    acquisition._arm(first, clock, EpiasCall.REALTIME_GENERATION)
    acquisition.expire_requirements(NOW + 2 * LEASE)
    later = Clock(NOW + timedelta(hours=1))
    second = acquisition.claim_requirement(req.pk, later)
    assert second
    assert second.requirement.generation > first.requirement.generation
    stored = store_answer(
        first.request.pk, first.token, later.now(), day_data(PROVIDER_PLANT, TARGET)
    )
    assert not acquisition._settle_stored(first, later, stored)
    req.refresh_from_db()
    assert req.lease_token == MarketAccount.objects.get().lease_token == second.token
    assert req.period.latest_complete_at is None
    assert MeterTransmission.objects.get(token=first.token).expired_at is not None


@pytest.mark.parametrize("blocked", [False, True])
def test_new_subscription_reopens_a_stopped_feed_but_never_a_directory_block(
    monkeypatch: pytest.MonkeyPatch, blocked: bool
) -> None:
    system, plant = unconnected(monkeypatch)
    feed = feed_of()
    if blocked:
        feed.status = "blocked_directory"
        feed.block_reason = "directory_omitted"
    else:
        feed.status = "stopped"
        feed.stopped_at = NOW - DAY
        feed.stopped_reason = "No subscribers"
    feed.save()
    link = connect(plant, system.admin)
    feed.refresh_from_db()
    assert MeterSubscription.objects.get(connection=link, active=True).collection == feed
    if blocked:
        from pyracast.errors import ConflictError
        from pyracast.metering.collection_controls import set_collection_active

        assert feed.status == "blocked_directory"
        with pytest.raises(ConflictError):
            set_collection_active(
                system.admin.pk, feed.pk, active=True, expected_version=1, reason="Resume"
            )
        assert schedule_night(feed.pk, NEXT_NIGHT) == []
        assert not MeterRequirement.objects.exists()
    else:
        assert feed.status == "active"
        assert feed.stopped_at is None
        assert MeterRequirement.objects.filter(reason="reopen").count() == 90


@pytest.mark.parametrize("withdrawn", [False, True])
def test_repair_transport_exhaustion_opens_a_durable_incident_until_a_valid_answer(
    monkeypatch: pytest.MonkeyPatch,
    withdrawn: bool,
) -> None:
    install_store(monkeypatch)
    period = MeterPeriod.objects.create(
        collection=feed_of(), period_start=TARGET, period_end=TARGET
    )
    if withdrawn:
        period.coverage_state = "withdrawn"
        period.latest_checked_at = NOW
        period.save()
    calls = respond(
        monkeypatch,
        *(httpx.Response(503) for _ in range(3)),
        httpx.Response(200, json={"items": items(TARGET, 24)}),
    )
    for night in range(3):
        now = NEXT_NIGHT + night * DAY
        req = check_of(period, now, "repair")
        req.retry_until = now + LEASE + timedelta(seconds=1)
        req.save()
        acquire(req, now)
        acquisition.expire_requirements(now + timedelta(hours=1))
        period.refresh_from_db()
        assert period.repair_nights_used == night + 1
        assert MeterIncident.objects.count() == int(night == 2)
    incident = MeterIncident.objects.get()
    assert incident.fault_kind == "repair_exhausted"
    assert incident.causal_transmission
    assert incident.causal_transmission.outcome_code == "http_5xx"
    now = NEXT_NIGHT + 4 * DAY
    req = check_of(period, now, "incident_recheck")
    incident.refresh_from_db()
    assert incident.resolved_at is None
    acquire(req, now)
    assert calls.count("data_page") == 4
    incident.refresh_from_db()
    assert incident.resolved_by_transmission
    assert incident.resolved_by_transmission.requirement == req
    assert req.period.repair_exhausted_at is None


def test_non_export_subscription_never_projects_or_waits_for_export_hours(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.plants.models import PlantConfiguration

    system, plant = unconnected(monkeypatch)
    assert plant.current_configuration_id
    PlantConfiguration.objects.filter(pk=plant.current_configuration_id).update(
        measurement_basis="ac_generation"
    )
    link = connect(plant, system.admin)
    config = link.plant.current_configuration
    assert config
    assert MeterSubscription.objects.get(connection=link).active
    assert MeterRequirement.objects.count() == 90
    assert not EpiasCollectionJob.objects.exists()
    assert not expected_meter_delivery_days(link, config, TARGET - 90 * DAY, TARGET, NOW)


def test_outlier_blocks_only_private_delivery(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = unconnected(monkeypatch)
    link = connect(plant, system.admin)
    job = EpiasCollectionJob.objects.get(connection=link, target_date=TARGET)
    req = job.requirement
    assert req
    rows = items(TARGET, 24)
    rows[0]["total"] = 100_000
    calls = respond(monkeypatch, httpx.Response(200, json={"items": rows}))
    acquire(req)
    assert req.status == "completed"
    assert req.period.coverage_state == "complete"
    assert not run_epias_job(job.pk, now=NOW + timedelta(minutes=1))
    job.refresh_from_db()
    assert job.status == "failed"
    assert not EpiasSnapshot.objects.filter(job=job).exists()
    assert calls == ["sign_in", "data_page"]
    assert not MeterIncident.objects.exists()


def test_three_year_archive_does_not_extend_either_entry_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.plants.models import PlantConfiguration

    system, plant = unconnected(monkeypatch)
    assert PROVIDER_PLANT.eic
    old = TARGET - 1095 * DAY
    assert plant.current_configuration_id
    PlantConfiguration.objects.filter(pk=plant.current_configuration_id).update(
        production_start=old
    )
    for product, number in [
        ("realtime_generation", PROVIDER_PLANT.id),
        ("settlement_injection", 7001),
    ]:
        feed = MeterCollection.objects.create(
            eic=PROVIDER_PLANT.eic,
            provider_plant_id=number,
            source_kind=product,
            opened_at=NOW - 1095 * DAY,
        )
        for at in (NOW - 1095 * DAY, NOW):
            seed_collection(feed, at)
            seed_completed_meter_history(
                MeterRequirement.objects.filter(period__collection=feed, status="pending"), now=at
            )
    assert MeterRequirement.objects.count() == 204
    before = list(MeterRequirement.objects.order_by("pk").values())
    baseline_tx_ids = set(MeterTransmission.objects.values_list("pk", flat=True))
    link = connect(plant, system.admin, SettlementClient())
    private = EpiasCollectionJob.objects.filter(connection=link)
    assert private.filter(source_kind="realtime_generation").count() == 90
    assert private.filter(source_kind="settlement_injection").count() == 12
    assert (
        private.filter(source_kind="realtime_generation").earliest("target_date").target_date
        == NOW.date() - 90 * DAY
    )
    assert private.filter(source_kind="settlement_injection").earliest(
        "target_date"
    ).target_date == date(2025, 11, 1)
    assert list(MeterRequirement.objects.order_by("pk").values()) == before
    assert set(MeterTransmission.objects.values_list("pk", flat=True)) == baseline_tx_ids


def test_late_retained_answer_resolves_its_own_incident_on_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.periods import store_answer

    install_store(monkeypatch)
    req = pending()
    incident = MeterIncident.objects.create(
        collection=req.period.collection,
        period=req.period,
        fault_kind="response_changed",
        opened_at=NOW,
    )
    clock = Clock(NOW)
    claim = acquisition.claim_requirement(req.pk, clock)
    assert claim
    acquisition._arm(claim, clock, EpiasCall.REALTIME_GENERATION)
    acquisition.expire_requirements(NOW + 2 * LEASE)
    late = Clock(NOW + 3 * LEASE)
    stored = store_answer(
        claim.request.pk, claim.token, late.now(), day_data(PROVIDER_PLANT, TARGET)
    )
    assert not acquisition._settle_stored(claim, late, stored)
    req.refresh_from_db()
    assert req.status == "pending"
    tx = MeterTransmission.objects.get(requirement=req)
    assert tx.status == "settled"
    assert tx.expired_at
    assert not acquisition.claim_requirement(req.pk, Clock(NOW + timedelta(hours=1)))
    req.refresh_from_db()
    assert req.status == "completed"
    assert MeterTransmission.objects.count() == 1
    incident.refresh_from_db()
    assert incident.resolved_by_transmission == tx


def test_stop_between_claim_and_send_blocks_the_call_without_repair_debit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.epias import EpiasError
    from pyracast.metering.collection_controls import set_collection_active
    from pyracast.metering.periods import store_answer

    system, _ = unconnected(monkeypatch)
    req = pending()
    req.reason = "repair"
    req.save()
    feed = req.period.collection
    clock = Clock(NOW)
    claim = acquisition.claim_requirement(req.pk, clock)
    assert claim
    set_collection_active(
        system.admin.pk,
        feed.pk,
        active=False,
        expected_version=feed.state_version,
        reason="Retire feed",
    )
    with pytest.raises(EpiasError) as refused:
        acquisition._arm(claim, clock, EpiasCall.REALTIME_GENERATION)
    stored = store_answer(claim.request.pk, claim.token, clock.now(), refused.value)
    assert not acquisition._settle_stored(claim, clock, stored)
    req.refresh_from_db()
    assert req.status == "superseded"
    assert req.attempts == req.period.repair_nights_used == 0
    assert MeterTransmission.objects.get().status == "cancelled_unsent"
    assert not MarketAccount.objects.get().lease_token


def test_a_feed_stopped_during_a_request_keeps_the_empty_answer_without_a_recheck(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.collection_controls import set_collection_active

    system, _ = unconnected(monkeypatch)
    req = pending()
    feed = req.period.collection

    def stop_during_request(plant: EpiasPlant, day: date) -> EpiasDay:
        set_collection_active(
            system.admin.pk,
            feed.pk,
            active=False,
            expected_version=feed.state_version,
            reason="Retire feed",
        )
        return EpiasDay(plant, day, (), NOW, '{"items":[]}')

    monkeypatch.setattr(acquisition, "get_epias_client", lambda: FixtureMeter(stop_during_request))
    acquire(req)

    assert req.period.collection.status == "stopped"
    assert req.status == "completed_empty"
    assert req.period.coverage_state == "empty"
    assert MeterTransmission.objects.get(requirement=req).outcome_code == "ok_empty"
    assert list(MeterRequirement.objects.filter(period=req.period)) == [req]


def test_admission_and_future_checks_cannot_claim_or_advance_the_feed() -> None:
    req = pending()
    req.background = True
    req.dispatched_at = NOW
    req.available_at = NOW + DAY
    req.save()
    assert acquisition.claim_requirement(req.pk, Clock(NOW)) is None
    assert acquisition.claim_requirement(req.pk, Clock(NOW + DAY), admit=lambda *_: False) is None
    req.refresh_from_db()
    assert not req.dispatched_at
    assert req.period.collection.last_served_at is None
    assert req.attempts == 0
    assert not MeterTransmission.objects.exists()


def test_missing_private_receipt_defers_delivery_without_market_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = unconnected(monkeypatch)
    link = connect(plant, system.admin)
    job = EpiasCollectionJob.objects.get(connection=link, target_date=TARGET)
    assert job.requirement
    req = job.requirement
    store = install_store(monkeypatch)
    req = complete_meter_requirement(
        req,
        now=NOW,
        fetch=lambda *_: day_data(PROVIDER_PLANT, TARGET),
        extra_live_due=lambda *_: False,
        competing=(),
        expect_next=None,
    )
    baseline_tx_ids = set(MeterTransmission.objects.values_list("pk", flat=True))
    assert len(baseline_tx_ids) == 1
    store.receipts.clear()
    assert not run_epias_job(job.pk, now=NOW)
    job.refresh_from_db()
    assert job.status == "pending"
    assert job.available_at > NOW
    assert not EpiasSnapshot.objects.exists()
    assert set(MeterTransmission.objects.values_list("pk", flat=True)) == baseline_tx_ids
    store.retain(req, Receipt(day_data(PROVIDER_PLANT, TARGET), NOW))
    assert run_epias_job(job.pk, now=job.available_at)
    assert set(MeterTransmission.objects.values_list("pk", flat=True)) == baseline_tx_ids
    assert EpiasSnapshot.objects.get(job=job).available_at >= job.available_at


def test_unbound_store_leaves_market_account_available(monkeypatch: pytest.MonkeyPatch) -> None:
    from pyracast.metering.market_admission import reserve

    monkeypatch.setattr(period_store, "store", None)
    req = pending()
    assert reserve(NOW) is None
    assert MarketAccount.objects.get().reserved_until is None
    acquire(req)
    assert (req.status, req.attempts) == ("pending", 0)
    assert not MeterTransmission.objects.exists()
    install_store(monkeypatch)
    assert reserve(NOW) == ("acquire_meter_period", req.pk)


def test_first_private_day_requires_an_hour_start_after_local_midnight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.scheduler import enqueue_due_epias_jobs
    from pyracast.plants.models import PlantConfiguration

    system, plant = unconnected(monkeypatch)
    assert plant.current_configuration_id is not None
    PlantConfiguration.objects.filter(pk=plant.current_configuration_id).update(
        production_start=TARGET, timezone="Asia/Tehran"
    )
    link = connect(plant, system.admin)
    config = link.plant.current_configuration
    assert config
    enqueue_due_epias_jobs(now=NOW)
    assert not expected_meter_delivery_days(link, config, TARGET - DAY, TARGET - DAY, NOW)
    assert expected_meter_delivery_days(link, config, TARGET - DAY, TARGET, NOW) == {TARGET}
    previous = MeterRequirement.objects.get(period__period_start=TARGET - DAY)
    respond(monkeypatch, httpx.Response(200, json={"items": items(TARGET - DAY, 24)}))
    acquire(previous)
    assert previous.status == "completed"
    assert list(EpiasCollectionJob.objects.values_list("target_date", flat=True)) == [TARGET]


def test_only_calendar_work_fills_the_rolling_slots() -> None:
    feed = feed_of()
    seed_collection(feed, NEXT_NIGHT)
    ids = schedule_night(feed.pk, NEXT_NIGHT)
    assert len(ids) == 7
    assert schedule_night(feed.pk, NEXT_NIGHT) == ids
    assert MeterRequirement.objects.filter(status="pending").count() == 90
    assert all(
        not req.background and req.retry_until == NEXT_NIGHT + timedelta(hours=6)
        for req in MeterRequirement.objects.filter(pk__in=ids)
    )


def test_incident_check_waits_in_place_then_leaves_the_calendar_slot_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.utils import timezone

    from pyracast.metering.collection_controls import recheck_incident

    system, _ = unconnected(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: NEXT_NIGHT)
    feed = feed_of()
    day = NEXT_NIGHT.date() - DAY
    period = MeterPeriod.objects.create(collection=feed, period_start=day, period_end=day)
    incident = MeterIncident.objects.create(
        collection=feed, period=period, opened_at=NOW, fault_kind="response_changed"
    )
    assert recheck_incident(system.admin.pk, incident.pk)
    schedule_night(feed.pk, NEXT_NIGHT)
    check = MeterRequirement.objects.get(period=period)
    assert (check.reason, check.status) == ("incident_recheck", "pending")
    other_fg = list(
        MeterRequirement.objects.filter(status="pending", background=False)
        .exclude(pk=check.pk)
        .order_by("available_at", "pk")
    )
    fail_meter_requirement(
        check,
        now=NEXT_NIGHT,
        mode="sent_failure",
        extra_live_due=lambda *_: False,
        competing=[(METER, item.pk) for item in other_fg],
        expect_next=(METER, other_fg[0].pk) if other_fg else None,
    )
    ids = schedule_night(feed.pk, NEXT_NIGHT)
    assert MeterRequirement.objects.get(pk__in=ids, period=period).reason == "nightly"


def test_a_bad_row_in_the_expiry_sweep_costs_only_itself(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.background.failures import ItemsFailedError
    from pyracast.metering.jobs import expire_meter_jobs

    system, plant = unconnected(monkeypatch)
    link = connect(plant, system.admin)
    jobs = EpiasCollectionJob.objects.filter(connection=link).order_by("requirement_id")
    bad, good = jobs[:2]
    assert bad.requirement_id
    assert good.requirement_id
    MeterRequirement.objects.filter(pk__in=(bad.requirement_id, good.requirement_id)).update(
        retry_until=NOW
    )
    locked = acquisition._locked

    def damaged(identifier: int) -> MeterRequirement:
        if identifier == bad.requirement_id:
            raise ValueError("a value nobody foresaw")
        return locked(identifier)

    monkeypatch.setattr(acquisition, "_locked", damaged)
    with pytest.raises(ItemsFailedError):
        expire_meter_jobs(NOW)

    for job in (bad, good):
        job.refresh_from_db()
    assert bad.requirement
    assert good.requirement
    assert (bad.requirement.status, bad.status) == ("pending", "pending")
    assert (good.requirement.status, good.status) == ("failed", "superseded")


def test_same_night_reopen_replaces_cancelled_checks_and_resumes_partial_yesterday(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.utils import timezone

    from pyracast.metering.collection_controls import set_collection_active

    system, _ = unconnected(monkeypatch)
    feed = feed_of()
    seed_collection(feed, NOW)
    ids = schedule_night(feed.pk, NEXT_NIGHT)
    yesterday = MeterRequirement.objects.get(pk=ids[0])
    respond(monkeypatch, httpx.Response(200, json={"items": []}))
    acquire(yesterday, NEXT_NIGHT)
    assert yesterday.status == "completed_empty"
    due = MeterRequirement.objects.get(period=yesterday.period, status="pending").available_at
    assert yesterday.attempt_ended_at is not None
    assert due == yesterday.attempt_ended_at + timedelta(minutes=30)
    monkeypatch.setattr(timezone, "now", lambda: NEXT_NIGHT + timedelta(minutes=5))
    set_collection_active(system.admin.pk, feed.pk, active=False, expected_version=1, reason="Stop")
    assert not MeterRequirement.objects.filter(status="pending").exists()
    set_collection_active(
        system.admin.pk, feed.pk, active=True, expected_version=2, reason="Resume"
    )
    pending_checks = MeterRequirement.objects.filter(status="pending", background=False)
    assert pending_checks.count() == 7
    resumed = pending_checks.get(period=yesterday.period)
    assert resumed.retry_until == NEXT_NIGHT + timedelta(hours=6)
    assert resumed.publication_checks == 1
    assert resumed.available_at == due
    schedule_night(feed.pk, timezone.now())
    assert pending_checks.count() == 7


def test_later_page_rate_limit_does_not_erase_an_earlier_sent_repair_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.epias import EpiasError
    from pyracast.metering.periods import store_answer

    install_store(monkeypatch)
    req = pending()
    req.reason = "repair"
    req.retry_until = NOW + LEASE
    req.save()
    clock = Clock(NOW)
    claim = acquisition.claim_requirement(req.pk, clock)
    assert claim
    acquisition._arm(claim, clock, EpiasCall.REALTIME_GENERATION)
    acquisition._arm(claim, clock, EpiasCall.REALTIME_GENERATION)
    stored = store_answer(
        claim.request.pk,
        claim.token,
        clock.now(),
        EpiasError("limited", http_status=429, retry_after_seconds=3600),
    )
    assert not acquisition._settle_stored(claim, clock, stored)
    req.refresh_from_db()
    assert req.status == "failed"
    assert list(
        MeterTransmission.objects.order_by("page_number").values_list("outcome_code", flat=True)
    ) == ["page_received", "rate_limited"]
    assert req.period.repair_nights_used == 1


def test_rejected_ticket_is_renewed_in_the_next_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_store(monkeypatch)
    req = pending()
    calls = respond(
        monkeypatch,
        httpx.Response(401),
        httpx.Response(200, json={"items": items(TARGET, 24)}),
    )
    acquire(req)
    assert req.status == "pending"
    assert calls == ["sign_in", "data_page"]
    acquire(req, req.available_at)
    assert req.status == "completed"
    assert calls == ["sign_in", "data_page"] * 2
    sign_ins = MeterTransmission.objects.filter(call_kind="sign_in").order_by("generation")
    assert list(sign_ins.values_list("generation", "page_number")) == [(1, 1), (2, 1)]


def test_a_stale_link_cannot_extend_private_history_or_retarget_the_subscription(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.subscriptions import (
        DeliveryWindow,
        batched_expected_meter_delivery_days,
        ensure_subscriptions,
        project_held,
    )

    system, plant = unconnected(monkeypatch)
    link = connect(plant, system.admin)
    sub = MeterSubscription.objects.get(connection=link)
    config = link.plant.current_configuration
    assert config
    window = DeliveryWindow(config.pk, TARGET, TARGET)
    assert batched_expected_meter_delivery_days({plant.pk: window}, {}, NOW) == {}
    link.provider_plant_id += 1
    assert not expected_meter_delivery_days(link, config, TARGET, TARGET, NOW)
    with pytest.raises(ValueError, match="replacement meter"):
        ensure_subscriptions([link], NOW)
    assert MeterCollection.objects.count() == 1
    assert disconnect(plant, system.admin)
    assert project_held(sub.pk, NOW) == []


def test_stopping_a_repair_between_retries_charges_the_sent_page_only_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.collection_controls import set_collection_active

    system, _ = unconnected(monkeypatch)
    req = pending()
    req.reason = "repair"
    req.save()
    respond(monkeypatch, httpx.Response(503))
    acquire(req)
    assert (req.status, req.period.repair_nights_used) == ("pending", 0)
    set_collection_active(
        system.admin.pk, req.period.collection_id, active=False, expected_version=1, reason="Stop"
    )
    req.refresh_from_db()
    assert req.status == "superseded"
    assert req.period.repair_nights_used == 1


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        ("unsafe_epias_response", "unsafe_response"),
        ("invalid_epias_pagination", "invalid_pagination"),
        ("invalid_epias_schema", "response_changed"),
        ("epias_response_too_large", "response_too_large"),
    ],
)
def test_refused_page_keeps_its_own_outcome_and_incident(
    monkeypatch: pytest.MonkeyPatch, error: str, expected: str
) -> None:
    from pyracast.epias import EpiasError
    from pyracast.metering.periods import store_answer

    install_store(monkeypatch)
    req = pending()
    clock = Clock(NOW)
    claim = acquisition.claim_requirement(req.pk, clock)
    assert claim
    acquisition._arm(claim, clock, EpiasCall.REALTIME_GENERATION)
    failure = EpiasError(
        error,
        retryable=False,
        call=EpiasCall.REALTIME_GENERATION,
        received=True,
        transport="too_large" if expected == "response_too_large" else None,
    )
    stored = store_answer(claim.request.pk, claim.token, clock.now(), failure)
    assert not acquisition._settle_stored(claim, clock, stored)
    req.refresh_from_db()
    assert (req.status, req.last_error) == ("failed", expected)
    incident = MeterIncident.objects.get(period=req.period, fault_kind=expected)
    assert incident.causal_transmission == MeterTransmission.objects.get(outcome_code=expected)


def test_expiry_waiting_for_settlement_cannot_reopen_a_completed_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from django.db import connections

    from pyracast.metering.periods import store_answer
    from tests.support.concurrency import _backend_pid, _waits_for

    install_store(monkeypatch)
    req = pending()
    clock = Clock(NOW)
    claim = acquisition.claim_requirement(req.pk, clock)
    assert claim
    acquisition._arm(claim, clock, EpiasCall.REALTIME_GENERATION)

    expiry_listed = Event()
    settle_holding = Event()
    release_settle = Event()
    pids: dict[str, int] = {}
    original_locked = acquisition._locked
    original_publish = acquisition._publish

    def ordered_locked(identifier: int) -> MeterRequirement:
        if _backend_pid() == pids.get("expiry"):
            expiry_listed.set()
            assert settle_holding.wait(timeout=10)
        return original_locked(identifier)

    def pause_publish(
        target: MeterRequirement,
        receipt: Receipt,
        now: datetime,
        tx: MeterTransmission | None,
    ) -> None:
        settle_holding.set()
        assert release_settle.wait(timeout=10)
        original_publish(target, receipt, now, tx)

    monkeypatch.setattr(acquisition, "_locked", ordered_locked)
    monkeypatch.setattr(acquisition, "_publish", pause_publish)

    def run_expiry() -> None:
        try:
            pids["expiry"] = _backend_pid()
            acquisition.expire_requirements(NOW + 2 * LEASE)
        finally:
            connections.close_all()

    def run_settle() -> bool:
        try:
            pids["settle"] = _backend_pid()
            assert expiry_listed.wait(timeout=10)
            stored = store_answer(
                claim.request.pk, claim.token, clock.now(), day_data(PROVIDER_PLANT, TARGET)
            )
            return acquisition._settle_stored(claim, clock, stored)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(2) as pool:
        expiry = pool.submit(run_expiry)
        settle = pool.submit(run_settle)
        try:
            assert settle_holding.wait(timeout=10), settle.exception(timeout=0)
            deadline = time.monotonic() + 10
            while not _waits_for(pids["settle"], pids["expiry"]):
                assert not expiry.done(), "Expected expiry to block on settlement's lock."
                assert time.monotonic() < deadline
                time.sleep(0.02)
        finally:
            release_settle.set()
        assert settle.result(timeout=20)
        expiry.result(timeout=20)

    req.refresh_from_db()
    assert (req.status, req.attempts) == ("completed", 1)
    assert MeterTransmission.objects.get().expired_at is None


def test_schedule_night_does_not_requeue_rolling_periods_already_answered_during_initial_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_store(monkeypatch)
    feed = feed_of()
    seed_collection(feed, NEXT_NIGHT)
    rolling = list(
        MeterRequirement.objects.filter(period__collection=feed).order_by("-period__period_start")[
            :7
        ]
    )
    assert len(rolling) == 7
    # Complete days 1..6 and return partial on day 7 during initial open inside the night window.
    respond(
        monkeypatch,
        *(
            httpx.Response(200, json={"items": items(r.period.period_start, 24)})
            for r in rolling[:6]
        ),
        httpx.Response(200, json={"items": items(rolling[6].period.period_start, 12)}),
    )
    for req in rolling:
        acquire(req, NEXT_NIGHT)
    recheck = MeterRequirement.objects.get(
        period=rolling[6].period, reason="publication_recheck", status="pending"
    )

    schedule_night(feed.pk, NEXT_NIGHT)

    assert not MeterRequirement.objects.filter(
        period__in=[r.period for r in rolling[1:6]], reason="nightly"
    ).exists()
    assert MeterRequirement.objects.filter(
        period=rolling[6].period, reason="nightly", status="pending", background=False
    ).exists()
    recheck.refresh_from_db()
    assert recheck.status == "superseded"


def test_held_receipt_projection_pins_receipt_skips_equal_snapshot_and_projects_corrections(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.jobs import pending_epias_ids
    from pyracast.metering.models import MeterReceipt
    from pyracast.metering.subscriptions import project_held

    system, plant = unconnected(monkeypatch)
    link = connect(plant, system.admin)
    config = link.plant.current_configuration
    assert config is not None
    sub = MeterSubscription.objects.get(connection=link, source_kind="realtime_generation")
    feed = sub.collection
    equal_day = TARGET - DAY
    corrected_day = TARGET - 2 * DAY
    mismatch_day = TARGET - 3 * DAY

    def acquire_day(day: date, value: float) -> MeterReceipt:
        req = MeterRequirement.objects.get(period__collection=feed, period__period_start=day)
        day_items = [
            {
                "date": datetime.combine(day, datetime.min.time(), TIMEZONE)
                .replace(hour=h)
                .isoformat(),
                "hour": f"{h:02}:00",
                "total": value,
            }
            for h in range(24)
        ]
        respond(monkeypatch, httpx.Response(200, json={"items": day_items}))
        acquire(req, NOW)
        assert req.receipt is not None
        return req.receipt

    equal_receipt = acquire_day(equal_day, 1.5)
    corrected_receipt = acquire_day(corrected_day, 2.5)
    mismatch_receipt = acquire_day(mismatch_day, 1.5)

    # Clear requirements on these three periods to simulate cutover-held periods with receipts only.
    EpiasCollectionJob.objects.filter(
        connection=link, target_date__in=(equal_day, corrected_day, mismatch_day)
    ).delete()
    MeterTransmission.objects.filter(
        requirement__period__period_start__in=(equal_day, corrected_day, mismatch_day)
    )
    MeterPeriod.objects.filter(
        collection=feed, period_start__in=(equal_day, corrected_day, mismatch_day)
    ).update(latest_checked_at=NOW)
    MeterRequirement.objects.filter(
        period__collection=feed, period__period_start__in=(equal_day, corrected_day, mismatch_day)
    ).update(status="superseded")

    # Seed pre-existing complete snapshots: legacy "1.50" equal, differing "1.5", empty identity.
    def legacy_snap(day: date, value: str, provider_plant: dict[str, object]) -> EpiasSnapshot:
        legacy_job = EpiasCollectionJob.objects.create(
            plant=plant,
            connection=link,
            configuration=config,
            connection_revision=link.revision,
            source_kind="realtime_generation",
            provider_plant=provider_plant,
            target_date=day,
            scheduled_for=NOW - DAY,
            available_at=NOW - DAY,
            status="succeeded",
            attempts=1,
        )
        start = datetime.combine(day, datetime.min.time(), TIMEZONE)
        readings = [
            {
                "provider_timestamp": (start + timedelta(hours=h)).isoformat(),
                "hour": f"{h:02}:00",
                "period_start": (start + timedelta(hours=h)).isoformat(),
                "period_end": (start + timedelta(hours=h + 1)).isoformat(),
                "total_mwh": value,
                "sun_mwh": None,
            }
            for h in range(24)
        ]
        return EpiasSnapshot.objects.create(
            job=legacy_job,
            attempt=1,
            connection=link,
            configuration=config,
            target_date=day,
            source_kind="realtime_generation",
            provider_plant=provider_plant,
            endpoint="https://seffaflik.epias.com.tr/electricity-service/v1/generation/data/realtime-generation",
            collected_at=NOW - DAY,
            available_at=NOW - DAY,
            raw_payload={"items": [], "extra": True},
            readings=readings,
            content_sha256="a" * 64,
            complete=True,
        )

    identity: dict[str, object] = {
        "id": PROVIDER_PLANT.id,
        "eic": PROVIDER_PLANT.eic,
        "name": link.name,
    }
    equal_snap = legacy_snap(equal_day, "1.50", identity)
    corrected_snap = legacy_snap(corrected_day, "1.5", identity)
    mismatch_snap = legacy_snap(mismatch_day, "1.5", {})

    projection_at = NOW + timedelta(minutes=10)
    queued = project_held(sub.pk, projection_at)
    held_jobs = EpiasCollectionJob.objects.filter(
        pk__in=queued, requirement__isnull=True, receipt__isnull=False
    )
    assert set(held_jobs.values_list("target_date", "receipt_id")) == {
        (equal_day, equal_receipt.pk),
        (corrected_day, corrected_receipt.pk),
        (mismatch_day, mismatch_receipt.pk),
    }
    assert set(held_jobs.values_list("pk", flat=True)) <= set(
        pending_epias_ids(projection_at, limit=100)
    )
    for job_id in list(held_jobs.order_by("pk").values_list("pk", flat=True)):
        assert run_epias_job(job_id, now=projection_at)

    assert list(
        EpiasSnapshot.objects.filter(connection=link, target_date=equal_day).values_list(
            "pk", flat=True
        )
    ) == [equal_snap.pk]
    corrected_snaps = list(
        EpiasSnapshot.objects.filter(connection=link, target_date=corrected_day).order_by("pk")
    )
    assert len(corrected_snaps) == 2
    assert corrected_snaps[0].pk == corrected_snap.pk
    assert corrected_snaps[1].available_at >= projection_at
    assert (
        corrected_snaps[1].available_at
        == EpiasCollectionJob.objects.get(pk=corrected_snaps[1].job_id).attempt_ended_at
    )
    assert corrected_snaps[1].readings[0]["total_mwh"] == "2.5"
    mismatch_snaps = list(
        EpiasSnapshot.objects.filter(connection=link, target_date=mismatch_day).order_by("pk")
    )
    assert len(mismatch_snaps) == 2
    assert mismatch_snaps[0].pk == mismatch_snap.pk
    assert mismatch_snaps[1].available_at >= projection_at
    assert (
        mismatch_snaps[1].available_at
        == EpiasCollectionJob.objects.get(pk=mismatch_snaps[1].job_id).attempt_ended_at
    )
    orphan = EpiasCollectionJob.objects.create(
        subscription=sub,
        requirement=None,
        receipt=None,
        plant=plant,
        connection=link,
        configuration=config,
        connection_revision=link.revision,
        source_kind="realtime_generation",
        provider_plant=identity,
        target_date=mismatch_day,
        scheduled_for=projection_at,
        available_at=projection_at,
    )
    assert not run_epias_job(orphan.pk, now=projection_at)
    orphan.refresh_from_db()
    assert orphan.status == "superseded"


def test_seed_collection_hydrates_promoted_non_withdrawn_publications_as_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC
    from uuid import uuid4

    from pyracast.epias import EpiasDay
    from pyracast.metering.models import MarketAccount, MeterEdition, MeterRequest, MeterWithdrawal
    from pyracast.metering.periods import publish_meter_edition, store_answer

    system, _ = unconnected(monkeypatch)
    MarketAccount.objects.get_or_create(pk=1)
    eic = "40X000000000099Z"
    provider_id = 777
    complete_day = TARGET - DAY
    partial_day = TARGET - 2 * DAY
    empty_day = TARGET - 3 * DAY
    withdrawn_day = TARGET - 4 * DAY
    other_eic_day = TARGET - 5 * DAY
    plant_id = EpiasPlant(provider_id, eic, "Hydrated", "")
    endpoint = (
        "https://seffaflik.epias.com.tr/electricity-service/v1/generation/data/realtime-generation"
    )

    def seed_pub(day: date, hours: int, *, req_eic: str = eic) -> MeterEdition:
        day_start = datetime.combine(day, datetime.min.time(), TIMEZONE)
        day_end = datetime.combine(day + DAY, datetime.min.time(), TIMEZONE)
        req = MeterRequest.objects.create(
            request_uuid=uuid4(),
            product="realtime_generation",
            market_zone=TIMEZONE.key,
            endpoint=endpoint,
            provider_identifier=provider_id,
            wire_start_day=day,
            wire_end_day=day,
            period_start=day_start.astimezone(UTC),
            period_end=day_end.astimezone(UTC),
            normalization_contract="hour-start-istanbul-v1",
            eic=req_eic,
            directory_matched_at=NOW - DAY,
            directory_edition_ref="edition:1",
            requested_at=NOW - DAY,
        )
        readings = tuple(
            EpiasReading(day_start + timedelta(hours=h), f"{h:02}:00", Decimal("1.5"), None)
            for h in range(hours)
        )
        answer = EpiasDay(
            plant_id,
            day,
            readings,
            NOW - DAY,
            '{"items": []}',
            endpoint,
            "realtime_generation",
        )
        receipt = store_answer(req.pk, uuid4(), NOW - DAY, answer)
        assert receipt.edition is not None
        publish_meter_edition(receipt.edition.pk, receipt.pk, NOW - DAY)
        return receipt.edition

    seed_pub(complete_day, 24)
    seed_pub(partial_day, 12)
    seed_pub(empty_day, 0)
    seed_pub(other_eic_day, 24, req_eic="40X000000000000X")
    withdrawn = seed_pub(withdrawn_day, 24)
    MeterWithdrawal.objects.create(
        edition=withdrawn,
        starts_at=withdrawn.period_start,
        ends_at=withdrawn.period_end,
        notice_reference="seed-withdrawn",
        notice_sha256="9" * 64,
        reason="Cancelled",
        effective_at=NOW - timedelta(hours=1),
        recorded_by=system.admin,
    )

    feed = MeterCollection.objects.create(
        source_kind="realtime_generation",
        eic=eic,
        provider_plant_id=provider_id,
        opened_at=NOW,
    )
    seed_collection(feed, NOW)

    assert MeterPeriod.objects.get(collection=feed, period_start=complete_day).coverage_state == (
        "complete"
    )
    assert MeterPeriod.objects.get(collection=feed, period_start=partial_day).coverage_state == (
        "partial"
    )
    assert MeterPeriod.objects.get(collection=feed, period_start=empty_day).coverage_state == (
        "empty"
    )
    assert MeterPeriod.objects.get(collection=feed, period_start=withdrawn_day).coverage_state == (
        "unknown"
    )
    assert MeterPeriod.objects.get(collection=feed, period_start=other_eic_day).coverage_state == (
        "unknown"
    )
    assert not MeterRequirement.objects.filter(
        period__collection=feed, period__period_start__in=(complete_day, partial_day, empty_day)
    ).exists()
    assert MeterRequirement.objects.filter(
        period__collection=feed, period__period_start=withdrawn_day, reason="initial"
    ).exists()
    assert MeterRequirement.objects.filter(
        period__collection=feed, period__period_start=other_eic_day, reason="initial"
    ).exists()

    # Also verify settlement feed hydration takes the settlement product branch cleanly.
    st_feed = MeterCollection.objects.create(
        source_kind="settlement_injection",
        eic=eic,
        provider_plant_id=90777,
        opened_at=NOW,
    )
    seed_collection(st_feed, NOW)
    assert MeterPeriod.objects.filter(collection=st_feed).count() == 12


def test_held_receipt_hydration_picks_latest_compatible_observation_and_reused_edition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC
    from uuid import uuid4

    from pyracast.epias import EpiasDay
    from pyracast.metering.models import (
        MarketAccount,
        MeterReceipt,
        MeterRequest,
        MeterWithdrawal,
    )
    from pyracast.metering.periods import (
        publish_meter_edition,
        store_answer,
        withdraw_meter_edition,
    )

    system, _ = unconnected(monkeypatch)
    MarketAccount.objects.get_or_create(pk=1)
    eic = "40X000000000088Z"
    provider_id = 778
    aba_day = TARGET - DAY
    attested_later_day = TARGET - 2 * DAY
    withdrawn_latest_day = TARGET - 3 * DAY
    plant_id = EpiasPlant(provider_id, eic, "Hydrated", "")
    endpoint = (
        "https://seffaflik.epias.com.tr/electricity-service/v1/generation/data/realtime-generation"
    )

    def admit(
        day: date, value: str, at: datetime, *, req_eic: str = eic, publish: bool = True
    ) -> MeterReceipt:
        day_start = datetime.combine(day, datetime.min.time(), TIMEZONE)
        day_end = datetime.combine(day + DAY, datetime.min.time(), TIMEZONE)
        req = MeterRequest.objects.create(
            request_uuid=uuid4(),
            product="realtime_generation",
            market_zone=TIMEZONE.key,
            endpoint=endpoint,
            provider_identifier=provider_id,
            wire_start_day=day,
            wire_end_day=day,
            period_start=day_start.astimezone(UTC),
            period_end=day_end.astimezone(UTC),
            normalization_contract="hour-start-istanbul-v1",
            eic=req_eic,
            directory_matched_at=at if req_eic else None,
            directory_edition_ref="edition:1" if req_eic else "",
            requested_at=at,
        )
        readings = tuple(
            EpiasReading(day_start + timedelta(hours=h), f"{h:02}:00", Decimal(value), None)
            for h in range(24)
        )
        answer = EpiasDay(
            plant_id, day, readings, at, '{"items": []}', endpoint, "realtime_generation"
        )
        receipt = store_answer(req.pk, uuid4(), at, answer)
        assert receipt.edition_id is not None
        if publish:
            publish_meter_edition(receipt.edition_id, receipt.pk, at)
        return receipt

    # A -> B -> A without supplied revisions: final A reuses edition A and must win over B.
    first_a = admit(aba_day, "1.5", NOW - 3 * DAY)
    admit(aba_day, "2.5", NOW - 2 * DAY)
    final_a = admit(aba_day, "1.5", NOW - DAY)
    assert final_a.edition_id == first_a.edition_id

    # Edition's first receipt lacked EIC attestation; a later matching receipt must count.
    unattested = admit(attested_later_day, "3.0", NOW - 2 * DAY, req_eic="")
    attested = admit(attested_later_day, "3.0", NOW - DAY, req_eic=eic)
    assert attested.edition_id == unattested.edition_id

    # Excluding fully withdrawn B before selecting the winner lets eligible A win (including
    # outside the horizon); a slot with only a fully withdrawn edition stays unheld, while an
    # interval withdrawal on B keeps B's unaffected hours.
    retracted_req_day = TARGET - 4 * DAY
    only_withdrawn_day = TARGET - 7 * DAY
    interval_withdrawn_day = TARGET - 8 * DAY
    outside_withdrawn_day = TARGET - 100 * DAY
    eligible_a = admit(withdrawn_latest_day, "4.0", NOW - 3 * DAY)
    latest_b = admit(withdrawn_latest_day, "5.0", NOW - 2 * DAY)
    assert latest_b.edition is not None
    MeterWithdrawal.objects.create(
        edition=latest_b.edition,
        starts_at=latest_b.edition.period_start,
        ends_at=latest_b.edition.period_end,
        notice_reference="latest-withdrawn",
        notice_sha256="8" * 64,
        reason="Cancelled",
        effective_at=NOW - timedelta(hours=1),
        recorded_by=system.admin,
    )
    only_b = admit(only_withdrawn_day, "6.0", NOW - 2 * DAY)
    assert only_b.edition is not None
    MeterWithdrawal.objects.create(
        edition=only_b.edition,
        starts_at=only_b.edition.period_start,
        ends_at=only_b.edition.period_end,
        notice_reference="only-withdrawn",
        notice_sha256="7" * 64,
        reason="Cancelled",
        effective_at=NOW - timedelta(hours=1),
        recorded_by=system.admin,
    )
    admit(interval_withdrawn_day, "7.0", NOW - 3 * DAY)
    interval_b = admit(interval_withdrawn_day, "8.0", NOW - 2 * DAY)
    assert interval_b.edition is not None
    MeterWithdrawal.objects.create(
        edition=interval_b.edition,
        starts_at=interval_b.edition.period_start + timedelta(hours=12),
        ends_at=interval_b.edition.period_start + timedelta(hours=13),
        notice_reference="one-hour-withdrawn",
        notice_sha256="6" * 64,
        reason="One hour corrected",
        effective_at=NOW - timedelta(hours=1),
        recorded_by=system.admin,
    )
    outside_a = admit(outside_withdrawn_day, "9.0", NOW - 3 * DAY)
    outside_b = admit(outside_withdrawn_day, "9.5", NOW - 2 * DAY)
    assert outside_b.edition is not None
    MeterWithdrawal.objects.create(
        edition=outside_b.edition,
        starts_at=outside_b.edition.period_start,
        ends_at=outside_b.edition.period_end,
        notice_reference="outside-withdrawn",
        notice_sha256="5" * 64,
        reason="Cancelled",
        effective_at=NOW - timedelta(hours=1),
        recorded_by=system.admin,
    )

    feed = MeterCollection.objects.create(
        source_kind="realtime_generation",
        eic=eic,
        provider_plant_id=provider_id,
        opened_at=NOW,
    )
    seed_collection(feed, NOW)

    assert MeterPeriod.objects.get(collection=feed, period_start=aba_day).latest_receipt_id == (
        final_a.pk
    )
    assert (
        MeterPeriod.objects.get(collection=feed, period_start=attested_later_day).latest_receipt_id
        == attested.pk
    )
    assert (
        MeterPeriod.objects.get(
            collection=feed, period_start=withdrawn_latest_day
        ).latest_receipt_id
        == eligible_a.pk
    )
    assert (
        MeterPeriod.objects.get(
            collection=feed, period_start=outside_withdrawn_day
        ).latest_receipt_id
        == outside_a.pk
    )
    assert (
        MeterPeriod.objects.get(
            collection=feed, period_start=interval_withdrawn_day
        ).latest_receipt_id
        == interval_b.pk
    )
    only_period = MeterPeriod.objects.get(collection=feed, period_start=only_withdrawn_day)
    assert (only_period.latest_receipt_id, only_period.coverage_state) == (None, "unknown")
    assert MeterRequirement.objects.filter(period=only_period, reason="initial").exists()

    # Hydrated eligible A (with no requirement) and an earlier admitted requirement whose later
    # replacement edition is withdrawn both remain dispatchable, survive expiry, and project "4".
    from typing import cast

    from django.utils import timezone

    from pyracast.metering.jobs import (
        expire_meter_jobs,
        pending_epias_ids,
        reserve_epias_dispatch,
    )
    from tests.support.metering import FixtureClient
    from tests.support.plant_operations import make_plant

    class HydratedClient(FixtureClient):
        def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
            return (plant_id,)

    monkeypatch.setattr(period_store, "store", period_store.PlatformMeterStore())
    retracted_period = MeterPeriod.objects.get(collection=feed, period_start=retracted_req_day)
    prior_req = MeterRequirement.objects.get(period=retracted_period, status="pending")
    prior_req = complete_meter_requirement(
        prior_req,
        now=NOW,
        fetch=lambda plant, day: EpiasDay(
            plant,
            day,
            tuple(
                EpiasReading(
                    datetime.combine(day, time.min, tzinfo=TIMEZONE) + timedelta(hours=h),
                    f"{h:02}:00",
                    Decimal("4.0"),
                    None,
                )
                for h in range(24)
            ),
            NOW,
            '{"items": []}',
            endpoint,
            "realtime_generation",
        ),
        extra_live_due=lambda *_: False,
        competing=(),
        expect_next=None,
    )
    later_at = NOW + timedelta(seconds=1)
    withdrawn_req = MeterRequirement.objects.create(
        period=retracted_period,
        check_key="nightly:withdrawn-latest-b",
        reason="nightly",
        scheduled_for=later_at,
        available_at=later_at,
    )
    withdrawn_req = complete_meter_requirement(
        withdrawn_req,
        now=later_at,
        fetch=lambda plant, day: EpiasDay(
            plant,
            day,
            tuple(
                EpiasReading(
                    datetime.combine(day, time.min, tzinfo=TIMEZONE) + timedelta(hours=h),
                    f"{h:02}:00",
                    Decimal("5.0"),
                    None,
                )
                for h in range(24)
            ),
            later_at,
            '{"items": []}',
            endpoint,
            "realtime_generation",
        ),
        extra_live_due=lambda *_: False,
        competing=(),
        expect_next=None,
    )
    assert withdrawn_req.receipt is not None
    assert withdrawn_req.receipt.edition is not None
    retracted_edition = withdrawn_req.receipt.edition
    retracted_period.refresh_from_db()
    assert retracted_period.latest_receipt_id == withdrawn_req.receipt_id
    withdrawn_at = NOW + timedelta(seconds=2)
    withdraw_meter_edition(
        system.admin.pk,
        edition_id=retracted_edition.pk,
        expected_content_sha256=retracted_edition.content_sha256,
        starts_at=retracted_edition.period_start,
        ends_at=retracted_edition.period_end,
        notice_reference="req-latest-withdrawn",
        notice_sha256="4" * 64,
        reason="Cancelled",
        now=withdrawn_at,
    )
    sub_at = NOW + timedelta(seconds=3)
    monkeypatch.setattr(timezone, "now", lambda: sub_at)
    _, subscriber = make_plant(monkeypatch, label="hydrated-sub")
    monkeypatch.setattr(timezone, "now", lambda: sub_at)
    link = connect(subscriber, system.admin, cast(EpiasClient, HydratedClient()), identity=plant_id)
    held_job = EpiasCollectionJob.objects.get(
        connection=link,
        target_date=withdrawn_latest_day,
        requirement__isnull=True,
        receipt=eligible_a,
    )
    fallback_job = EpiasCollectionJob.objects.get(
        connection=link,
        target_date=retracted_req_day,
        requirement=prior_req,
        receipt=prior_req.receipt,
    )
    expire_meter_jobs(sub_at)
    for job, expected_day in (
        (held_job, withdrawn_latest_day),
        (fallback_job, retracted_req_day),
    ):
        job.refresh_from_db()
        assert job.status == "pending"
        assert job.pk in pending_epias_ids(sub_at)
        assert reserve_epias_dispatch(job.pk, sub_at)
        assert run_epias_job(job.pk, now=sub_at)
        job.refresh_from_db()
        assert job.status == "succeeded"
        assert (
            EpiasSnapshot.objects.get(job=job, target_date=expected_day).readings[0]["total_mwh"]
            == "4"
        )


def test_projection_equality_guard_compares_against_readers_effective_winner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC
    from uuid import uuid4

    from pyracast.epias import EpiasDay
    from pyracast.local_time import local_day_bounds
    from pyracast.metering.models import MeterRequest
    from pyracast.metering.periods import publish_meter_edition, store_answer
    from pyracast.metering.subscriptions import project_held
    from pyracast.plants.measurements import select_plant_meter
    from tests.support.meter_periods import snapshot_of
    from tests.support.provisional_measurements import hourly_readings

    system, plant = unconnected(monkeypatch)
    MarketAccount.objects.get_or_create(pk=1)
    link = connect(plant, system.admin)
    config = plant.current_configuration
    assert config is not None
    sub = MeterSubscription.objects.get(connection=link, source_kind="realtime_generation")
    feed = sub.collection
    day = TARGET - 2 * DAY
    t1 = NOW - 3 * timedelta(hours=1)
    t2 = NOW - 2 * timedelta(hours=1)
    t3 = NOW - timedelta(hours=1)
    t4 = NOW

    # Snapshot A (collected at t2, available at t2) wins over stale B (collected at t1 < t2,
    # available at t3 > t2) under the reader's collected_at-first ordering.
    base_job = EpiasCollectionJob.objects.get(connection=link, target_date=day)
    snapshot_of(
        base_job,
        day,
        t2,
        readings=[
            {
                "period_start": (
                    datetime.combine(day, datetime.min.time(), TIMEZONE) + timedelta(hours=h)
                ).isoformat(),
                "period_end": (
                    datetime.combine(day, datetime.min.time(), TIMEZONE) + timedelta(hours=h + 1)
                ).isoformat(),
                "hour": f"{h:02}:00",
                "total_mwh": "2",
                "sun_mwh": None,
            }
            for h in range(24)
        ],
    )
    EpiasSnapshot.objects.create(
        job=base_job,
        attempt=2,
        connection_id=base_job.connection_id,
        configuration_id=base_job.configuration_id,
        target_date=day,
        source_kind=base_job.source_kind,
        provider_plant=base_job.provider_plant,
        collected_at=t1,
        available_at=t3,
        raw_payload={},
        readings=[
            {
                "period_start": (
                    datetime.combine(day, datetime.min.time(), TIMEZONE) + timedelta(hours=h)
                ).isoformat(),
                "period_end": (
                    datetime.combine(day, datetime.min.time(), TIMEZONE) + timedelta(hours=h + 1)
                ).isoformat(),
                "hour": f"{h:02}:00",
                "total_mwh": "1",
                "sun_mwh": None,
            }
            for h in range(24)
        ],
        content_sha256="1" * 64,
        complete=True,
    )
    start, end = local_day_bounds(day, config.timezone)
    before_rows, _ = select_plant_meter(plant, start, end, t4)
    assert [r.energy_mwh for r in before_rows] == [2.0] * 24

    # A genuine later B (collected at t4 > t2) arrives: equality guard must compare against A
    # (the reader's winner), not stale B, and must write the new snapshot so the reader sees 1.0.
    endpoint = (
        "https://seffaflik.epias.com.tr/electricity-service/v1/generation/data/realtime-generation"
    )
    day_start = datetime.combine(day, datetime.min.time(), TIMEZONE)
    day_end = datetime.combine(day + DAY, datetime.min.time(), TIMEZONE)
    req_row = MeterRequest.objects.create(
        request_uuid=uuid4(),
        product="realtime_generation",
        market_zone=TIMEZONE.key,
        endpoint=endpoint,
        provider_identifier=feed.provider_plant_id,
        wire_start_day=day,
        wire_end_day=day,
        period_start=day_start.astimezone(UTC),
        period_end=day_end.astimezone(UTC),
        normalization_contract="hour-start-istanbul-v1",
        eic=feed.eic,
        directory_matched_at=t4,
        directory_edition_ref="edition:1",
        requested_at=t4,
    )
    readings_b = tuple(
        EpiasReading(day_start + timedelta(hours=h), f"{h:02}:00", Decimal("1.0"), None)
        for h in range(24)
    )
    answer_b = EpiasDay(
        EpiasPlant(feed.provider_plant_id, feed.eic, "", ""),
        day,
        readings_b,
        t4,
        '{"items": []}',
        endpoint,
        "realtime_generation",
    )
    receipt = store_answer(req_row.pk, uuid4(), t4, answer_b)
    assert receipt.edition_id is not None
    publish_meter_edition(receipt.edition_id, receipt.pk, t4)
    period = MeterPeriod.objects.get(collection=feed, period_start=day)
    MeterRequirement.objects.filter(period=period).update(status="superseded")
    EpiasCollectionJob.objects.filter(pk=base_job.pk).update(status="superseded")
    period.coverage_state = "complete"
    period.latest_receipt = receipt
    period.latest_complete_at = t4
    period.latest_checked_at = t4
    period.save()
    proj_ids = project_held(sub.pk, t4)
    proj = EpiasCollectionJob.objects.get(pk__in=proj_ids, target_date=day)
    assert run_epias_job(proj.pk, now=t4)
    after_rows, _ = select_plant_meter(plant, start, end, t4 + timedelta(seconds=1))
    assert [r.energy_mwh for r in after_rows] == [1.0] * 24

    # Minimal snapshots without an explicit "hour" key must compare cleanly without KeyError.
    minimal_day = TARGET - 3 * DAY
    min_job = EpiasCollectionJob.objects.get(connection=link, target_date=minimal_day)
    snapshot_of(min_job, minimal_day, t2, readings=hourly_readings(["1.5"] * 24, minimal_day))
    min_start = datetime.combine(minimal_day, datetime.min.time(), TIMEZONE)
    min_end = datetime.combine(minimal_day + DAY, datetime.min.time(), TIMEZONE)
    min_req = MeterRequest.objects.create(
        request_uuid=uuid4(),
        product="realtime_generation",
        market_zone=TIMEZONE.key,
        endpoint=endpoint,
        provider_identifier=feed.provider_plant_id,
        wire_start_day=minimal_day,
        wire_end_day=minimal_day,
        period_start=min_start.astimezone(UTC),
        period_end=min_end.astimezone(UTC),
        normalization_contract="hour-start-istanbul-v1",
        eic=feed.eic,
        directory_matched_at=t4,
        directory_edition_ref="edition:1",
        requested_at=t4,
    )
    min_answer = EpiasDay(
        EpiasPlant(feed.provider_plant_id, feed.eic, "", ""),
        minimal_day,
        tuple(
            EpiasReading(min_start + timedelta(hours=h), f"{h:02}:00", Decimal("1.50"), None)
            for h in range(24)
        ),
        t4,
        '{"items": []}',
        endpoint,
        "realtime_generation",
    )
    min_receipt = store_answer(min_req.pk, uuid4(), t4, min_answer)
    assert min_receipt.edition_id is not None
    publish_meter_edition(min_receipt.edition_id, min_receipt.pk, t4)
    min_period = MeterPeriod.objects.get(collection=feed, period_start=minimal_day)
    MeterRequirement.objects.filter(period=min_period).update(status="superseded")
    EpiasCollectionJob.objects.filter(pk=min_job.pk).update(status="superseded")
    min_period.coverage_state = "complete"
    min_period.latest_receipt = min_receipt
    min_period.latest_complete_at = t4
    min_period.latest_checked_at = t4
    min_period.save()
    min_proj_ids = project_held(sub.pk, t4)
    min_proj = EpiasCollectionJob.objects.get(pk__in=min_proj_ids, target_date=minimal_day)
    assert run_epias_job(min_proj.pk, now=t4)
    assert EpiasSnapshot.objects.filter(connection=link, target_date=minimal_day).count() == 1


def test_dated_replacement_evidence_bounds_projection_and_expected_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, time
    from uuid import uuid4

    from pyracast.epias import EpiasDay
    from pyracast.metering.jobs import pending_epias_ids
    from pyracast.metering.models import MeterRequest
    from pyracast.metering.periods import publish_meter_edition, store_answer
    from pyracast.metering.subscriptions import private_start
    from tests.support.meter_periods import OTHER_CODE, Meter, attach

    system, plant = unconnected(monkeypatch)
    config = plant.current_configuration
    assert config is not None
    # Ordinary first entry keeps its full backfill back to max(production_start, entry_floor).
    first_at = NOW - 10 * DAY
    first_link = attach(monkeypatch, plant, system.admin, first_at, Meter(7))
    first_sub = MeterSubscription.objects.get(
        connection=first_link, source_kind="realtime_generation", active=True
    )
    first_expected = expected_meter_delivery_days(
        first_link, config, TARGET - 10 * DAY, TARGET, first_at
    )
    assert TARGET - 10 * DAY in first_expected
    assert private_start(first_sub, config) <= datetime.combine(
        TARGET - 10 * DAY, time.min, TIMEZONE
    ).astimezone(UTC)

    # Seed a warm archive on OTHER_CODE covering 10 days before the replacement.
    MarketAccount.objects.get_or_create(pk=1)
    endpoint = (
        "https://seffaflik.epias.com.tr/electricity-service/v1/generation/data/realtime-generation"
    )
    other_feed = MeterCollection.objects.create(
        source_kind="realtime_generation",
        eic=OTHER_CODE,
        provider_plant_id=88,
        opened_at=first_at,
    )
    for offset in range(10, -1, -1):
        day = TARGET - offset * DAY
        day_start = datetime.combine(day, time.min, TIMEZONE)
        day_end = datetime.combine(day + DAY, time.min, TIMEZONE)
        req_row = MeterRequest.objects.create(
            request_uuid=uuid4(),
            product="realtime_generation",
            market_zone=TIMEZONE.key,
            endpoint=endpoint,
            provider_identifier=88,
            wire_start_day=day,
            wire_end_day=day,
            period_start=day_start.astimezone(UTC),
            period_end=day_end.astimezone(UTC),
            normalization_contract="hour-start-istanbul-v1",
            eic=OTHER_CODE,
            directory_matched_at=first_at,
            directory_edition_ref="edition:1",
            requested_at=first_at,
        )
        readings = tuple(
            EpiasReading(day_start + timedelta(hours=h), f"{h:02}:00", Decimal("2.0"), None)
            for h in range(24)
        )
        receipt = store_answer(
            req_row.pk,
            uuid4(),
            first_at,
            EpiasDay(
                EpiasPlant(88, OTHER_CODE, "", ""),
                day,
                readings,
                first_at,
                '{"items": []}',
                endpoint,
                "realtime_generation",
            ),
        )
        assert receipt.edition_id is not None
        publish_meter_edition(receipt.edition_id, receipt.pk, first_at)
        MeterPeriod.objects.create(
            collection=other_feed,
            period_start=day,
            period_end=day,
            coverage_state="complete",
            missing_hours=0,
            latest_receipt=receipt,
            latest_complete_at=first_at,
            latest_checked_at=first_at,
        )

    # Genuine EIC replacement dated yesterday at 10:30 Istanbul on a plant with older start.
    replacement_day = TARGET - DAY
    replacement_at = datetime.combine(replacement_day, time(10, 30), TIMEZONE)
    replaced = attach(monkeypatch, plant, system.admin, replacement_at, Meter(88, code=OTHER_CODE))
    plant.refresh_from_db()
    replaced_config = plant.current_configuration
    assert replaced_config is not None
    new_sub = MeterSubscription.objects.get(
        connection=replaced,
        source_kind="realtime_generation",
        meter_period_start=replaced.revision,
        active=True,
    )
    expected_floor = datetime.combine(replacement_day, time(11, 0), TIMEZONE).astimezone(UTC)
    assert private_start(new_sub, replaced_config) == expected_floor

    expected_days = expected_meter_delivery_days(
        replaced, replaced_config, TARGET - 10 * DAY, TARGET, NOW
    )
    assert expected_days == {replacement_day, TARGET}

    for job_id in pending_epias_ids(NOW, limit=100):
        run_epias_job(job_id, now=NOW)
    projected_days = set(
        EpiasSnapshot.objects.filter(
            connection=replaced, job__connection_revision=replaced.revision
        ).values_list("target_date", flat=True)
    )
    assert projected_days == {replacement_day, TARGET}
    boundary_snap = EpiasSnapshot.objects.get(
        connection=replaced,
        job__connection_revision=replaced.revision,
        target_date=replacement_day,
    )
    assert boundary_snap.complete
    assert [row["hour"] for row in boundary_snap.readings] == [f"{h:02}:00" for h in range(11, 24)]


def test_directory_omission_ambiguity_and_contradiction_block_feed_until_newer_verified_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from typing import cast

    from django.utils import timezone

    from pyracast.epias import EpiasClient
    from pyracast.metering.directory_models import DirectoryScope
    from pyracast.metering.directory_reconcile import reconcile_market_directory
    from pyracast.metering.jobs import pending_epias_ids
    from tests.support.market_directory import UNRELATED, publish
    from tests.support.meter_periods import OTHER_CODE

    system, plant = unconnected(monkeypatch)
    link = connect(plant, system.admin)
    feed = MeterCollection.objects.get(source_kind="realtime_generation", eic=link.eic)
    held_day = TARGET - 2 * DAY
    held_req = MeterRequirement.objects.get(period__collection=feed, period__period_start=held_day)

    class Directory:
        def __init__(self, rows: tuple[EpiasPlant, ...]) -> None:
            self.rows = rows

        def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
            return self.rows

        def list_settlement_plants(
            self, *, deadline: float | None = None
        ) -> tuple[EpiasPlant, ...]:
            return (UNRELATED,)

    matched_row = EpiasPlant(feed.provider_plant_id, feed.eic, "Plant", "PLT")
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    assert (
        publish(
            DirectoryScope.REALTIME, cast(EpiasClient, Directory((matched_row, UNRELATED))), NOW
        ).status
        == "succeeded"
    )
    assert (
        publish(
            DirectoryScope.SETTLEMENT, cast(EpiasClient, Directory((matched_row, UNRELATED))), NOW
        ).status
        == "succeeded"
    )

    # Collect and project one historical day so we can verify held history stays intact.
    respond(monkeypatch, httpx.Response(200, json={"items": items(held_day, 24)}))
    acquire(held_req, NOW)
    proj_at = NOW + timedelta(seconds=1)
    for job_id in pending_epias_ids(proj_at, limit=10):
        run_epias_job(job_id, now=proj_at)
    assert EpiasSnapshot.objects.filter(connection=link, target_date=held_day).exists()

    # 1. Contradiction: numeric ID reassigned to another EIC -> blocks feed, keeps held history.
    t1 = NOW + timedelta(hours=1)
    monkeypatch.setattr(timezone, "now", lambda: t1)
    reassigned = EpiasPlant(feed.provider_plant_id, OTHER_CODE, "Other", "OTH")
    assert (
        publish(
            DirectoryScope.REALTIME, cast(EpiasClient, Directory((reassigned, UNRELATED))), t1
        ).status
        == "succeeded"
    )
    reconcile_market_directory(t1)
    feed.refresh_from_db()
    assert (feed.status, feed.block_reason) == ("blocked_directory", "directory_contradiction")
    incident = MeterIncident.objects.get(collection=feed, resolved_at__isnull=True)
    assert incident.fault_kind == "directory_contradiction"
    from pyracast.metering.market_priority import due_requirements

    assert MeterRequirement.objects.filter(period__collection=feed, status="pending").exists()
    assert not due_requirements(t1).filter(period__collection=feed).exists()
    assert schedule_night(feed.pk, NEXT_NIGHT) == []
    assert EpiasSnapshot.objects.filter(connection=link, target_date=held_day).exists()

    # Newer verified evidence resumes the feed and resolves the incident.
    t2 = t1 + timedelta(hours=1)
    monkeypatch.setattr(timezone, "now", lambda: t2)
    assert (
        publish(
            DirectoryScope.REALTIME, cast(EpiasClient, Directory((matched_row, UNRELATED))), t2
        ).status
        == "succeeded"
    )
    reconcile_market_directory(t2)
    feed.refresh_from_db()
    incident.refresh_from_db()
    assert (feed.status, feed.block_reason) == ("active", "")
    assert incident.resolved_at == t2
    assert MeterRequirement.objects.filter(period__collection=feed, status="pending").exists()

    # 2. Omission: numeric ID disappears and worker attempts claim before reconcile runs.
    t3 = t2 + timedelta(hours=1)
    monkeypatch.setattr(timezone, "now", lambda: t3)
    assert (
        publish(DirectoryScope.REALTIME, cast(EpiasClient, Directory((UNRELATED,))), t3).status
        == "succeeded"
    )
    next_req = (
        MeterRequirement.objects.filter(period__collection=feed, status="pending")
        .order_by("pk")
        .first()
    )
    assert next_req is not None
    sent_calls = respond(monkeypatch, httpx.Response(200, json={"items": items(TARGET, 24)}))
    acquire(next_req, t3)
    feed.refresh_from_db()
    assert sent_calls == []
    assert (feed.status, feed.block_reason) == ("blocked_directory", "directory_omitted")
    omit_incident = MeterIncident.objects.get(collection=feed, resolved_at__isnull=True)
    assert omit_incident.fault_kind == "directory_omitted"

    # An edition not strictly newer than the block incident cannot resume the feed.
    t4_equal = t3
    monkeypatch.setattr(timezone, "now", lambda: t4_equal)
    assert (
        publish(
            DirectoryScope.REALTIME,
            cast(EpiasClient, Directory((matched_row, UNRELATED))),
            t4_equal,
        ).status
        == "succeeded"
    )
    reconcile_market_directory(t4_equal)
    feed.refresh_from_db()
    assert (feed.status, feed.block_reason) == ("blocked_directory", "directory_omitted")

    # Resume from newer verified evidence.
    t4 = t3 + timedelta(hours=1)
    monkeypatch.setattr(timezone, "now", lambda: t4)
    assert (
        publish(
            DirectoryScope.REALTIME, cast(EpiasClient, Directory((matched_row, UNRELATED))), t4
        ).status
        == "succeeded"
    )
    reconcile_market_directory(t4)
    feed.refresh_from_db()
    omit_incident.refresh_from_db()
    assert (feed.status, feed.block_reason) == ("active", "")
    assert omit_incident.resolved_at == t4

    # 3. Ambiguity: multiple directory entries share the EIC -> blocks feed until unique again.
    t5 = t4 + timedelta(hours=1)
    monkeypatch.setattr(timezone, "now", lambda: t5)
    duplicate = EpiasPlant(feed.provider_plant_id + 99, feed.eic, "Duplicate", "DUP")
    assert (
        publish(
            DirectoryScope.REALTIME, cast(EpiasClient, Directory((matched_row, duplicate))), t5
        ).status
        == "succeeded"
    )
    reconcile_market_directory(t5)
    feed.refresh_from_db()
    assert (feed.status, feed.block_reason) == ("blocked_directory", "directory_ambiguous")
    ambig_incident = MeterIncident.objects.get(collection=feed, resolved_at__isnull=True)
    assert ambig_incident.fault_kind == "directory_ambiguous"

    t6 = t5 + timedelta(hours=1)
    monkeypatch.setattr(timezone, "now", lambda: t6)
    assert (
        publish(
            DirectoryScope.REALTIME, cast(EpiasClient, Directory((matched_row, UNRELATED))), t6
        ).status
        == "succeeded"
    )
    reconcile_market_directory(t6)
    feed.refresh_from_db()
    ambig_incident.refresh_from_db()
    assert (feed.status, feed.block_reason) == ("active", "")
    assert ambig_incident.resolved_at == t6

    # 4. Mid-flight contradiction between claim and _arm blocks and cancels before sending.
    t7 = t6 + timedelta(hours=1)
    monkeypatch.setattr(timezone, "now", lambda: t7)
    assert (
        publish(
            DirectoryScope.REALTIME, cast(EpiasClient, Directory((matched_row, UNRELATED))), t7
        ).status
        == "succeeded"
    )
    mid_req = (
        MeterRequirement.objects.filter(period__collection=feed, status="pending")
        .order_by("pk")
        .first()
    )
    assert mid_req is not None
    from pyracast.metering.directory_models import DirectoryHead
    from pyracast.metering.market_directory import _publish, _validated
    from pyracast.metering.market_priority import ExtraLiveDue

    original_claim = acquisition.claim_requirement

    def flip_after_claim(
        identifier: int,
        clock: Clock,
        *,
        admit: acquisition.Admission | None = None,
        extra_live_due: ExtraLiveDue | None = None,
    ) -> acquisition.Claim | None:
        claim = original_claim(identifier, clock, admit=admit, extra_live_due=extra_live_due)
        if claim is not None:
            head = DirectoryHead.objects.get(scope=DirectoryScope.REALTIME)
            _publish(head, _validated((reassigned,), t7))
        return claim

    with monkeypatch.context() as mid:
        mid.setattr(acquisition, "claim_requirement", flip_after_claim)
        mid_calls = respond(mid, httpx.Response(200, json={"items": items(TARGET, 24)}))
        acquire(mid_req, t7)
    feed.refresh_from_db()
    mid_req.refresh_from_db()
    assert mid_calls == []
    assert (feed.status, feed.block_reason) == ("blocked_directory", "directory_contradiction")
    assert (mid_req.status, mid_req.attempts) == ("pending", 0)

    # 5. Receipt reconstruction refuses mismatched EICs and unpublished editions, and
    # _reconcile_feed ignores stopped feeds or stale editions cleanly.
    from pyracast.metering.directory_reconcile import _reconcile_feed
    from pyracast.metering.models import MeterReceipt

    assert held_req.receipt_id is not None
    held_receipt_row = MeterReceipt.objects.select_related("request").get(pk=held_req.receipt_id)
    wrong_feed = MeterCollection.objects.create(
        source_kind="realtime_generation",
        eic=OTHER_CODE,
        provider_plant_id=feed.provider_plant_id,
        opened_at=NOW,
    )
    assert period_store.receipt_from_record(held_receipt_row, wrong_feed) is None
    unpublished_receipt = MeterReceipt(
        request=held_receipt_row.request,
        outcome="admitted",
        edition_id=999_999,
        recorded_at=t7,
    )
    assert period_store.receipt_from_record(unpublished_receipt, feed) is None
    MeterCollection.objects.filter(pk=wrong_feed.pk).update(
        status="stopped", stopped_at=t7, stopped_reason="test stop"
    )
    _reconcile_feed(wrong_feed)
    monkeypatch.setattr(timezone, "now", lambda: t7 + timedelta(days=1))
    _reconcile_feed(feed)


def test_same_night_deduplication_requires_complete_acquisition_made_that_night(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import time

    from django.db import transaction

    from pyracast.metering import period_store

    monkeypatch.setattr(period_store, "store", period_store.PlatformMeterStore())
    feed = feed_of()
    before_midnight = datetime.combine(
        NEXT_NIGHT.astimezone(TIMEZONE).date() - DAY, time(23, 59), TIMEZONE
    )
    seed_collection(feed, before_midnight)
    today_night = NEXT_NIGHT.astimezone(TIMEZONE).date()
    recovered_day = today_night - 2 * DAY
    partial_day = today_night - 3 * DAY
    complete_tonight_day = today_night - 4 * DAY

    # 1. Acquired at 23:59 (prior night), crashed after store_answer, recovered at 00:05 new night.
    recovered_req = MeterRequirement.objects.get(
        period__collection=feed, period__period_start=recovered_day
    )
    respond(monkeypatch, httpx.Response(200, json={"items": items(recovered_day, 24)}))
    with monkeypatch.context() as crash:
        crash.setattr(transaction, "on_commit", lambda *args, **kwargs: None)
        crash.setattr(acquisition, "_settle_stored", lambda *args: False)
        acquisition.acquire_meter_period(
            recovered_req.pk, admit=lambda *_: True, now=before_midnight
        )
    after_midnight = datetime.combine(today_night, time(0, 5), TIMEZONE)
    assert acquisition.recover_requirement(recovered_req.pk, after_midnight)
    recovered_req.refresh_from_db()
    assert recovered_req.status == "completed"
    assert recovered_req.attempt_ended_at == after_midnight

    # 2. Rolling initial answered PARTIALLY at 08:10 (creates a background publication_recheck).
    at_0810 = datetime.combine(today_night, time(8, 10), TIMEZONE)
    partial_req = MeterRequirement.objects.get(
        period__collection=feed, period__period_start=partial_day
    )
    respond(monkeypatch, httpx.Response(200, json={"items": items(partial_day, 12)}))
    acquisition.acquire_meter_period(partial_req.pk, admit=lambda *_: True, now=at_0810)
    partial_req.refresh_from_db()
    assert partial_req.status == "completed_partial"
    bg_recheck = MeterRequirement.objects.get(
        period=partial_req.period, reason="publication_recheck", status="pending"
    )
    assert bg_recheck.background is True

    # 3. Rolling initial answered COMPLETELY at 00:10 (made AND completed tonight).
    at_0010 = datetime.combine(today_night, time(0, 10), TIMEZONE)
    complete_req = MeterRequirement.objects.get(
        period__collection=feed, period__period_start=complete_tonight_day
    )
    respond(monkeypatch, httpx.Response(200, json={"items": items(complete_tonight_day, 24)}))
    acquisition.acquire_meter_period(complete_req.pk, admit=lambda *_: True, now=at_0010)
    complete_req.refresh_from_db()
    assert complete_req.status == "completed"

    # Scheduling at 08:15 must queue foreground nightly for (1) and (2), superseding the
    # background recheck on (2), while deduplicating only (3).
    schedule_night(feed.pk, datetime.combine(today_night, time(8, 15), TIMEZONE))

    assert MeterRequirement.objects.filter(
        period=recovered_req.period, reason="nightly", status="pending", background=False
    ).exists()
    assert MeterRequirement.objects.filter(
        period=partial_req.period, reason="nightly", status="pending", background=False
    ).exists()
    bg_recheck.refresh_from_db()
    assert bg_recheck.status == "superseded"
    assert not MeterRequirement.objects.filter(
        period=complete_req.period, reason="nightly"
    ).exists()


def test_directory_omission_pauses_checks_and_requests_bounded_recheck_until_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import time
    from typing import cast

    from django.utils import timezone

    from pyracast.epias import EpiasClient, EpiasPlant
    from pyracast.metering import directory_reconcile, period_store
    from pyracast.metering.directory_models import (
        DirectoryHead,
        DirectoryRefresh,
        DirectoryRefreshStatus,
        DirectoryScope,
    )
    from pyracast.metering.directory_reconcile import reconcile_market_directory
    from pyracast.metering.market_admission import reserve
    from pyracast.metering.market_directory import (
        NEGATIVE_RECHECK,
        _publish,
        _validated,
        run_market_directory_refresh,
    )
    from pyracast.metering.market_priority import DIRECTORY, due_requirements
    from pyracast.metering.models import MeterIncident, MeterSubscription
    from tests.support.market_directory import UNRELATED
    from tests.support.metering import FixtureClient, connected

    class Directory(FixtureClient):
        def __init__(self, rows: tuple[EpiasPlant, ...]) -> None:
            super().__init__()
            self.rows = rows

        def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
            return self.rows

    monkeypatch.setattr(period_store, "store", period_store.PlatformMeterStore())
    _, _, link = connected(monkeypatch)
    sub = MeterSubscription.objects.get(connection=link, source_kind="realtime_generation")
    feed = sub.collection
    matched_row = EpiasPlant(feed.provider_plant_id, feed.eic, "Solar", "SOL")

    # Schedule night at 01:00 Istanbul so yesterday has an open nightly check.
    night_day = NEXT_NIGHT.astimezone(TIMEZONE).date()
    t_0100 = datetime.combine(night_day, time(1, 0), TIMEZONE)
    monkeypatch.setattr(timezone, "now", lambda: t_0100)
    schedule_night(feed.pk, t_0100)
    yesterday_req = MeterRequirement.objects.get(
        period__collection=feed,
        period__period_start=night_day - DAY,
        status="pending",
    )

    # A shortened valid directory answer at 01:00 omits the plant's ID while settlement stays fresh.
    rt_head, _ = DirectoryHead.objects.get_or_create(scope=DirectoryScope.REALTIME)
    st_head, _ = DirectoryHead.objects.get_or_create(scope=DirectoryScope.SETTLEMENT)
    _publish(rt_head, _validated((UNRELATED,), t_0100))
    _publish(st_head, _validated((UNRELATED,), t_0100))
    reconcile_market_directory(t_0100)

    feed.refresh_from_db()
    yesterday_req.refresh_from_db()
    assert (feed.status, feed.block_reason) == ("blocked_directory", "directory_omitted")
    # Pending requirements are paused (kept pending), never cancelled or superseded.
    assert yesterday_req.status == "pending"
    assert not due_requirements(t_0100).filter(period__collection=feed).exists()
    # An omission immediately schedules a bounded recheck minutes later independently of
    # the night's 6h freshness window; immediate ordinary demand pulls it forward to now.
    recheck = DirectoryRefresh.objects.get(
        scope=DirectoryScope.REALTIME, status=DirectoryRefreshStatus.PENDING
    )
    assert recheck.available_at == t_0100 + NEGATIVE_RECHECK
    from pyracast.metering.market_directory import request_directory_refresh

    request_directory_refresh(
        (DirectoryScope.REALTIME,), t_0100, available_at=t_0100 + timedelta(minutes=2)
    )
    recheck.refresh_from_db()
    assert recheck.available_at == t_0100 + timedelta(minutes=2)
    DirectoryRefresh.objects.filter(pk=recheck.pk).update(available_at=t_0100 + NEGATIVE_RECHECK)

    # Run bounded rechecks while the omission persists; after OMISSION_RECHECK_LIMIT newer
    # editions the automatic omission recheck stops.
    limit = directory_reconcile.OMISSION_RECHECK_LIMIT
    current_time = t_0100
    for attempt in range(limit):
        current_time = current_time + NEGATIVE_RECHECK
        monkeypatch.setattr(timezone, "now", lambda at=current_time: at)
        reserved = reserve(current_time)
        assert reserved is not None
        assert reserved[0] == DIRECTORY
        assert DirectoryRefresh.objects.get(pk=reserved[1]).scope == DirectoryScope.REALTIME
        assert run_market_directory_refresh(
            reserved[1],
            now=current_time,
            client=cast(EpiasClient, Directory((UNRELATED,))),
            require_reservation=True,
        )
        reconcile_market_directory(current_time)
        feed.refresh_from_db()
        assert (feed.status, feed.block_reason) == ("blocked_directory", "directory_omitted")
        has_next = DirectoryRefresh.objects.filter(
            scope=DirectoryScope.REALTIME, status=DirectoryRefreshStatus.PENDING
        ).exists()
        assert has_next is (attempt + 1 < limit)

    # First newer verified edition restoring the plant's identity automatically resumes the
    # feed and continues yesterday's preserved pending check without loss.
    t_recover = current_time + NEGATIVE_RECHECK
    monkeypatch.setattr(timezone, "now", lambda: t_recover)
    _publish(rt_head, _validated((matched_row, UNRELATED), t_recover))
    reconcile_market_directory(t_recover)
    feed.refresh_from_db()
    yesterday_req.refresh_from_db()
    assert (feed.status, feed.block_reason) == ("active", "")
    assert not MeterIncident.objects.filter(collection=feed, resolved_at__isnull=True).exists()
    assert yesterday_req.status == "pending"
    assert due_requirements(t_recover).filter(pk=yesterday_req.pk).exists()
    respond(monkeypatch, httpx.Response(200, json={"items": items(night_day - DAY, 24)}))
    acquire(yesterday_req, t_recover)
    assert yesterday_req.status == "completed"


def test_blank_directory_key_pauses_and_rechecks_until_verified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import time
    from typing import cast

    from django.utils import timezone

    from pyracast.epias import EpiasClient, EpiasPlant
    from pyracast.metering import directory_reconcile, period_store
    from pyracast.metering.directory_models import (
        DirectoryEntry,
        DirectoryRefresh,
        DirectoryRefreshStatus,
        DirectoryScope,
    )
    from pyracast.metering.directory_reconcile import reconcile_market_directory
    from pyracast.metering.market_admission import reserve
    from pyracast.metering.market_directory import NEGATIVE_RECHECK, run_market_directory_refresh
    from pyracast.metering.market_priority import DIRECTORY, due_requirements
    from pyracast.metering.models import MeterIncident, MeterSubscription
    from tests.support.market_directory import UNRELATED, publish
    from tests.support.meter_periods import OTHER_CODE
    from tests.support.metering import FixtureClient, connected

    class Directory(FixtureClient):
        def __init__(self, rows: tuple[EpiasPlant, ...]) -> None:
            super().__init__()
            self.rows = rows

        def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
            return self.rows

        def list_settlement_plants(
            self, *, deadline: float | None = None
        ) -> tuple[EpiasPlant, ...]:
            return (UNRELATED,)

    monkeypatch.setattr(period_store, "store", period_store.PlatformMeterStore())
    _, _, link = connected(monkeypatch)
    sub = MeterSubscription.objects.get(connection=link, source_kind="realtime_generation")
    feed = sub.collection
    matched_row = EpiasPlant(feed.provider_plant_id, feed.eic, "Solar", "SOL")
    keyless_row = EpiasPlant(feed.provider_plant_id, None, "Solar", "SOL")

    night_day = NEXT_NIGHT.astimezone(TIMEZONE).date()
    t_0100 = datetime.combine(night_day, time(1, 0), TIMEZONE)
    monkeypatch.setattr(timezone, "now", lambda: t_0100)

    keyless_client = cast(EpiasClient, Directory((keyless_row, UNRELATED)))
    rt_refresh = publish(DirectoryScope.REALTIME, keyless_client, t_0100)
    assert rt_refresh.status == "succeeded"
    assert rt_refresh.published_edition is not None
    assert (
        DirectoryEntry.objects.get(
            content_id=rt_refresh.published_edition.content_id,
            provider_plant_id=feed.provider_plant_id,
        ).match_eic
        == ""
    )
    assert publish(DirectoryScope.SETTLEMENT, keyless_client, t_0100).status == "succeeded"

    schedule_night(feed.pk, t_0100)
    yesterday_req = MeterRequirement.objects.get(
        period__collection=feed,
        period__period_start=night_day - DAY,
        status="pending",
    )
    reconcile_market_directory(t_0100)

    feed.refresh_from_db()
    yesterday_req.refresh_from_db()
    assert (feed.status, feed.block_reason) == ("blocked_directory", "directory_omitted")
    assert MeterIncident.objects.filter(
        collection=feed,
        period__isnull=True,
        resolved_at__isnull=True,
        fault_kind="directory_omitted",
    ).exists()
    assert yesterday_req.status == "pending"
    assert not due_requirements(t_0100).filter(period__collection=feed).exists()
    acquire(yesterday_req, t_0100)
    assert not MeterTransmission.objects.filter(requirement__period__collection=feed).exists()

    limit = directory_reconcile.OMISSION_RECHECK_LIMIT
    current_time = t_0100
    for attempt in range(limit):
        current_time = current_time + NEGATIVE_RECHECK
        monkeypatch.setattr(timezone, "now", lambda at=current_time: at)
        reserved = reserve(current_time)
        assert reserved is not None
        assert reserved[0] == DIRECTORY
        assert DirectoryRefresh.objects.get(pk=reserved[1]).scope == DirectoryScope.REALTIME
        assert run_market_directory_refresh(
            reserved[1],
            now=current_time,
            client=keyless_client,
            require_reservation=True,
        )
        reconcile_market_directory(current_time)
        feed.refresh_from_db()
        assert (feed.status, feed.block_reason) == ("blocked_directory", "directory_omitted")
        has_next = DirectoryRefresh.objects.filter(
            scope=DirectoryScope.REALTIME, status=DirectoryRefreshStatus.PENDING
        ).exists()
        assert has_next is (attempt + 1 < limit)

    t_recover = current_time + NEGATIVE_RECHECK
    monkeypatch.setattr(timezone, "now", lambda: t_recover)
    assert (
        publish(
            DirectoryScope.REALTIME,
            cast(EpiasClient, Directory((matched_row, UNRELATED))),
            t_recover,
        ).status
        == "succeeded"
    )
    reconcile_market_directory(t_recover)
    feed.refresh_from_db()
    yesterday_req.refresh_from_db()
    assert (feed.status, feed.block_reason) == ("active", "")
    assert not MeterIncident.objects.filter(collection=feed, resolved_at__isnull=True).exists()
    assert due_requirements(t_recover).filter(pk=yesterday_req.pk).exists()
    respond(monkeypatch, httpx.Response(200, json={"items": items(night_day - DAY, 24)}))
    acquire(yesterday_req, t_recover)
    assert yesterday_req.status == "completed"

    # Control: a distinct non-blank EIC for the same provider plant ID stays a contradiction.
    from pyracast.metering.directory_models import DirectoryHead
    from pyracast.metering.market_directory import _publish, _validated

    t_contra = t_recover + NEGATIVE_RECHECK
    monkeypatch.setattr(timezone, "now", lambda: t_contra)
    reassigned = EpiasPlant(feed.provider_plant_id, OTHER_CODE, "Other", "OTH")
    rt_head = DirectoryHead.objects.get(scope=DirectoryScope.REALTIME)
    _publish(rt_head, _validated((reassigned, UNRELATED), t_contra))
    reconcile_market_directory(t_contra)
    feed.refresh_from_db()
    assert (feed.status, feed.block_reason) == ("blocked_directory", "directory_contradiction")
    assert not DirectoryRefresh.objects.filter(
        scope=DirectoryScope.REALTIME, status=DirectoryRefreshStatus.PENDING
    ).exists()


def test_directory_block_preserves_undated_d90_initial_past_next_day_horizon(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from typing import cast

    from django.utils import timezone

    from pyracast.epias import EpiasClient, EpiasPlant
    from pyracast.metering import period_store
    from pyracast.metering.directory_models import (
        DirectoryRefresh,
        DirectoryRefreshStatus,
        DirectoryScope,
    )
    from pyracast.metering.directory_reconcile import reconcile_market_directory
    from pyracast.metering.market_priority import due_requirements
    from pyracast.metering.models import EpiasCollectionJob, EpiasSnapshot, MeterSubscription
    from tests.support.market_directory import UNRELATED, publish
    from tests.support.meter_periods import OTHER_CODE
    from tests.support.metering import FixtureClient, connected

    class Directory(FixtureClient):
        def __init__(self, rows: tuple[EpiasPlant, ...]) -> None:
            super().__init__()
            self.rows = rows

        def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
            return self.rows

    monkeypatch.setattr(period_store, "store", period_store.PlatformMeterStore())
    _, _, link = connected(monkeypatch)
    sub = MeterSubscription.objects.get(connection=link, source_kind="realtime_generation")
    feed = sub.collection
    d90 = sub.entry_floor_day
    d90_req = MeterRequirement.objects.get(
        period__collection=feed, period__period_start=d90, reason="initial", status="pending"
    )
    d90_job = EpiasCollectionJob.objects.get(connection=link, requirement=d90_req)
    matched_row = EpiasPlant(feed.provider_plant_id, feed.eic, "Solar", "SOL")
    reassigned = EpiasPlant(feed.provider_plant_id, OTHER_CODE, "Other", "OTH")

    # Contradiction blocks the feed today without cancelling D-90 or requesting an immediate
    # omission recheck.
    t_block = NOW + timedelta(minutes=10)
    monkeypatch.setattr(timezone, "now", lambda: t_block)
    assert (
        publish(
            DirectoryScope.REALTIME, cast(EpiasClient, Directory((reassigned, UNRELATED))), t_block
        ).status
        == "succeeded"
    )
    reconcile_market_directory(t_block)

    feed.refresh_from_db()
    d90_req.refresh_from_db()
    d90_job.refresh_from_db()
    assert (feed.status, feed.block_reason) == ("blocked_directory", "directory_contradiction")
    assert d90_req.status == "pending"
    assert d90_job.status == "pending"
    assert not due_requirements(t_block).filter(pk=d90_req.pk).exists()
    assert not DirectoryRefresh.objects.filter(
        scope=DirectoryScope.REALTIME, status=DirectoryRefreshStatus.PENDING
    ).exists()

    # Next day (tomorrow's 90-day horizon no longer includes d90): newer verified directory
    # resumes the feed and the preserved undated D-90 initial requirement still collects and
    # projects into the subscriber's frozen floor.
    t_tomorrow = t_block + DAY
    monkeypatch.setattr(timezone, "now", lambda: t_tomorrow)
    assert (
        publish(
            DirectoryScope.REALTIME,
            cast(EpiasClient, Directory((matched_row, UNRELATED))),
            t_tomorrow,
        ).status
        == "succeeded"
    )
    reconcile_market_directory(t_tomorrow)

    feed.refresh_from_db()
    d90_req.refresh_from_db()
    assert (feed.status, feed.block_reason) == ("active", "")
    assert d90_req.status == "pending"
    assert due_requirements(t_tomorrow).filter(pk=d90_req.pk).exists()
    respond(monkeypatch, httpx.Response(200, json={"items": items(d90, 24)}))
    acquire(d90_req, t_tomorrow)
    assert d90_req.status == "completed"
    assert d90_req.attempt_ended_at is not None
    assert run_epias_job(d90_job.pk, now=d90_req.attempt_ended_at)
    assert EpiasSnapshot.objects.filter(job=d90_job, target_date=d90, complete=True).exists()


def test_quarantined_reread_leaves_held_admitted_receipt_projectable_until_replaced_or_withdrawn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, time
    from uuid import uuid4

    from pyracast.epias import EpiasDay
    from pyracast.metering import period_store
    from pyracast.metering.jobs import expire_meter_jobs, pending_epias_ids
    from pyracast.metering.models import (
        EpiasCollectionJob,
        EpiasSnapshot,
        MeterPeriod,
        MeterRequest,
        MeterSubscription,
        MeterWithdrawal,
    )
    from pyracast.metering.periods import publish_meter_edition, store_answer
    from pyracast.metering.subscriptions import ensure_subscriptions
    from tests.support.metering import connected

    monkeypatch.setattr(period_store, "store", period_store.PlatformMeterStore())
    system, _plant, link = connected(monkeypatch)
    MarketAccount.objects.get_or_create(pk=1)
    sub = MeterSubscription.objects.get(connection=link, source_kind="realtime_generation")
    feed = sub.collection
    night_day = NEXT_NIGHT.astimezone(TIMEZONE).date()
    yesterday = night_day - DAY
    day_start = datetime.combine(yesterday, time.min, TIMEZONE)
    day_end = datetime.combine(yesterday + DAY, time.min, TIMEZONE)
    endpoint = (
        "https://seffaflik.epias.com.tr/electricity-service/v1/generation/data/realtime-generation"
    )
    t_held = datetime.combine(night_day, time(0, 5), TIMEZONE)
    req_row = MeterRequest.objects.create(
        request_uuid=uuid4(),
        product="realtime_generation",
        market_zone=TIMEZONE.key,
        endpoint=endpoint,
        provider_identifier=feed.provider_plant_id,
        wire_start_day=yesterday,
        wire_end_day=yesterday,
        period_start=day_start.astimezone(UTC),
        period_end=day_end.astimezone(UTC),
        normalization_contract="hour-start-istanbul-v1",
        eic=feed.eic,
        directory_matched_at=t_held,
        directory_edition_ref="edition:1",
        requested_at=t_held,
    )
    readings = tuple(
        EpiasReading(day_start + timedelta(hours=h), f"{h:02}:00", Decimal("3.25"), None)
        for h in range(24)
    )
    held_receipt = store_answer(
        req_row.pk,
        uuid4(),
        t_held,
        EpiasDay(
            EpiasPlant(feed.provider_plant_id, feed.eic, "", ""),
            yesterday,
            readings,
            t_held,
            '{"items": []}',
            endpoint,
            "realtime_generation",
        ),
    )
    assert held_receipt.edition_id is not None
    publish_meter_edition(held_receipt.edition_id, held_receipt.pk, t_held)

    # Yesterday's complete receipt is held without a private snapshot yet.
    period, _ = MeterPeriod.objects.update_or_create(
        collection=feed,
        period_start=yesterday,
        period_end=yesterday,
        defaults={
            "coverage_state": "complete",
            "missing_hours": 0,
            "latest_receipt": held_receipt,
            "latest_complete_at": t_held,
            "latest_checked_at": t_held,
        },
    )
    MeterRequirement.objects.filter(period=period).delete()
    EpiasCollectionJob.objects.filter(connection=link, target_date=yesterday).delete()
    ensure_subscriptions([link], t_held + timedelta(minutes=1))
    held_job = EpiasCollectionJob.objects.get(
        connection=link, target_date=yesterday, requirement__isnull=True, receipt=held_receipt
    )

    # Nightly acquisition runs BEFORE the held projection and receives a quarantined empty reread.
    t_reread = t_held + timedelta(minutes=10)
    schedule_night(feed.pk, t_reread)
    nightly_req = MeterRequirement.objects.get(period=period, reason="nightly", status="pending")
    ensure_subscriptions([link], t_reread)
    nightly_job = EpiasCollectionJob.objects.get(connection=link, requirement=nightly_req)
    respond(monkeypatch, httpx.Response(200, json={"items": []}))
    acquire(nightly_req, t_reread)
    nightly_req.refresh_from_db()
    period.refresh_from_db()
    assert nightly_req.status == "completed_empty"
    assert nightly_req.receipt is not None
    assert nightly_req.receipt.outcome == "quarantined_destructive"
    assert period.coverage_state == "unresolved_conflict"
    assert period.latest_receipt_id == held_receipt.pk

    # The quarantined reread must NOT supersede the held projection of the valid admitted receipt,
    # while the quarantined reread's own projection job is superseded without writing a snapshot.
    t_proj = t_reread + timedelta(seconds=30)
    assert held_job.pk in pending_epias_ids(t_proj)
    assert nightly_job.pk not in pending_epias_ids(t_proj)
    expire_meter_jobs(t_proj)
    nightly_job.refresh_from_db()
    assert nightly_job.status == "superseded"
    assert run_epias_job(held_job.pk, now=t_proj)
    held_job.refresh_from_db()
    assert held_job.status == "succeeded"
    snap = EpiasSnapshot.objects.get(job=held_job, target_date=yesterday)
    assert snap.complete
    assert snap.readings[0]["total_mwh"] == "3.25"

    # A full withdrawal of the held receipt's edition DOES supersede a pending held projection.
    t_withdraw = t_proj + timedelta(minutes=5)
    EpiasCollectionJob.objects.filter(pk=held_job.pk).update(status="pending")
    assert held_receipt.edition is not None
    MeterWithdrawal.objects.create(
        edition=held_receipt.edition,
        starts_at=held_receipt.edition.period_start,
        ends_at=held_receipt.edition.period_end,
        notice_reference="full-withdrawal",
        notice_sha256="9" * 64,
        reason="Cancelled edition",
        effective_at=t_withdraw,
        recorded_by=system.admin,
    )
    assert not run_epias_job(held_job.pk, now=t_withdraw)
    held_job.refresh_from_db()
    assert held_job.status == "superseded"

    # An eligible admitted replacement also supersedes a pending earlier projection, while a
    # later quarantined reread (including one matching an earlier empty edition's digest) does NOT
    # supersede a requirement-backed admitted projection.
    MeterRequirement.objects.filter(period__collection=feed, status="pending").update(
        status="superseded"
    )
    day_two = yesterday - DAY
    period_two, _ = MeterPeriod.objects.get_or_create(
        collection=feed, period_start=day_two, period_end=day_two
    )
    EpiasCollectionJob.objects.filter(connection=link, target_date=day_two).delete()
    MeterRequirement.objects.filter(period=period_two).delete()
    t_zero = t_withdraw + timedelta(minutes=2)
    req_empty_first = MeterRequirement.objects.create(
        period=period_two,
        reason="nightly",
        generation=1,
        check_key=f"nightly:{day_two.isoformat()}:v0",
        scheduled_for=t_zero,
        available_at=t_zero,
    )
    respond(monkeypatch, httpx.Response(200, json={"items": []}))
    acquire(req_empty_first, t_zero)
    req_empty_first.refresh_from_db()
    assert req_empty_first.status == "completed_empty"
    assert req_empty_first.receipt is not None
    assert req_empty_first.receipt.outcome == "admitted"
    assert req_empty_first.receipt.edition_id is not None

    req_one = MeterRequirement.objects.get(period=period_two, status="pending")
    t_two = req_one.available_at
    ensure_subscriptions([link], t_two)
    job_one = EpiasCollectionJob.objects.get(connection=link, requirement=req_one)
    respond(monkeypatch, httpx.Response(200, json={"items": items(day_two, 24)}))
    acquire(req_one, t_two)
    req_one.refresh_from_db()
    assert req_one.status == "completed"
    assert req_one.receipt is not None

    t_two_q = t_two + timedelta(minutes=5)
    req_quarantined = MeterRequirement.objects.create(
        period=period_two,
        reason="nightly",
        generation=req_one.generation + 1,
        check_key=f"nightly:{day_two.isoformat()}:v2",
        scheduled_for=t_two_q,
        available_at=t_two_q,
    )
    ensure_subscriptions([link], t_two_q)
    respond(monkeypatch, httpx.Response(200, json={"items": []}))
    acquire(req_quarantined, t_two_q)
    req_quarantined.refresh_from_db()
    assert req_quarantined.receipt is not None
    assert req_quarantined.receipt.outcome == "quarantined_destructive"
    assert req_quarantined.receipt.edition_id is None
    assert req_quarantined.receipt.conflicting_edition_id == req_one.receipt.edition_id
    assert job_one.pk in pending_epias_ids(t_two_q + timedelta(seconds=30))

    req_replacement = MeterRequirement.objects.get(period=period_two, status="pending")
    t_two_ok = req_replacement.available_at
    ensure_subscriptions([link], t_two_ok)
    job_replacement = EpiasCollectionJob.objects.get(connection=link, requirement=req_replacement)
    replacement_items = items(day_two, 24)
    replacement_items[0]["total"] = 9.5
    respond(monkeypatch, httpx.Response(200, json={"items": replacement_items}))
    acquire(req_replacement, t_two_ok)
    req_replacement.refresh_from_db()
    assert req_replacement.status == "completed"
    t_two_proj = t_two_ok + timedelta(seconds=30)
    assert job_one.pk not in pending_epias_ids(t_two_proj)
    assert job_replacement.pk in pending_epias_ids(t_two_proj)
    assert not run_epias_job(job_one.pk, now=t_two_proj)
    job_one.refresh_from_db()
    assert job_one.status == "superseded"
    assert run_epias_job(job_replacement.pk, now=t_two_proj)
    assert (
        EpiasSnapshot.objects.get(job=job_replacement, target_date=day_two).readings[0]["total_mwh"]
        == "9.5"
    )


def test_concurrent_recovery_settles_once_and_works_without_auxiliary_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.periods import store_answer
    from tests.support.concurrency import paused_in

    monkeypatch.setattr(period_store, "store", period_store.PlatformMeterStore())
    req = pending()
    clock = Clock(NOW)
    claim = acquisition.claim_requirement(req.pk, clock)
    assert claim
    acquisition._arm(claim, clock, EpiasCall.REALTIME_GENERATION)
    stored = store_answer(
        claim.request.pk, claim.token, clock.now(), day_data(PROVIDER_PLANT, TARGET)
    )
    monkeypatch.setattr(period_store, "store", None)
    recover_at = NOW + 2 * LEASE
    first, second = paused_in(
        monkeypatch,
        acquisition,
        "_locked",
        lambda: acquisition.recover_requirement(req.pk, recover_at),
        lambda: acquisition.recover_requirement(req.pk, recover_at),
        after=True,
        require_blocking=True,
    )
    assert (first, second) == (True, False)
    req.refresh_from_db()
    assert (req.status, req.receipt_id, req.active_meter_request_id) == (
        "completed",
        stored.pk,
        None,
    )
    assert req.period.latest_receipt_id == stored.pk
    assert MeterTransmission.objects.get(requirement=req).status == "settled"


def test_expiry_recovers_published_active_request_receipt_from_platform_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from django.db import connections

    from pyracast.metering.periods import store_answer

    monkeypatch.setattr(period_store, "store", period_store.PlatformMeterStore())
    req = pending()
    clock = Clock(NOW)
    claim = acquisition.claim_requirement(req.pk, clock)
    assert claim
    acquisition._arm(claim, clock, EpiasCall.REALTIME_GENERATION)
    recover = acquisition._recover

    def store_on_other_connection() -> None:
        try:
            store_answer(
                claim.request.pk, claim.token, clock.now(), day_data(PROVIDER_PLANT, TARGET)
            )
        finally:
            connections.close_all()

    def publish_before_recover(target: MeterRequirement, now: datetime) -> bool:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(store_on_other_connection).result(timeout=20)
        return recover(target, now)

    monkeypatch.setattr(acquisition, "_recover", publish_before_recover)
    acquisition.expire_requirements(NOW + 2 * LEASE)
    req.refresh_from_db()
    assert (req.status, req.active_meter_request_id) == ("completed", None)
    assert req.receipt_id is not None
    assert req.period.latest_receipt_id == req.receipt_id
    tx = MeterTransmission.objects.get(requirement=req)
    assert (tx.status, tx.outcome_code, tx.stored_receipt_id) == (
        "settled",
        "ok_complete",
        req.receipt_id,
    )


def _pin_clock(monkeypatch: pytest.MonkeyPatch, initial: datetime) -> list[datetime]:
    from datetime import tzinfo
    from typing import Self

    from django.utils import timezone

    current = [initial]

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Self:
            return cls.fromtimestamp(current[0].timestamp(), tz)

    monkeypatch.setattr(timezone, "now", lambda: current[0])
    monkeypatch.setattr("pyracast.epias.datetime", FixedDateTime)
    return current


def _paginated_respond(
    monkeypatch: pytest.MonkeyPatch, *batches: list[dict[str, object]]
) -> list[str]:
    import json

    queue = list(batches)
    active: list[dict[str, object]] | None = None
    calls: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal active
        assert not connection.in_atomic_block
        account = MarketAccount.objects.get()
        assert account.lease_token
        tx = MeterTransmission.objects.get(status="armed", token=account.lease_token)
        calls.append(tx.call_kind)
        if str(request.url) == AUTH_URL:
            assert tx.call_kind == "sign_in"
            return httpx.Response(201, text=TICKET)
        assert tx.call_kind == "data_page"
        body = json.loads(request.content)
        page = body["page"]
        number = int(page["number"])
        size = int(page["size"])
        if number == 1:
            active = queue.pop(0)
        assert active is not None
        first = (number - 1) * size
        chunk = active[first : first + size]
        return httpx.Response(
            200,
            json={"items": chunk, "page": {"number": number, "size": size, "total": len(active)}},
        )

    client = EpiasClient(
        httpx.Client(transport=httpx.MockTransport(handle)), username=USERNAME, password=PASSWORD
    )
    monkeypatch.setattr(acquisition, "get_epias_client", lambda: client)
    return calls


def _day_items(day: date, value: float, *, hours: int = 24) -> list[dict[str, object]]:
    return [
        {
            "date": datetime.combine(day, datetime.min.time(), TIMEZONE)
            .replace(hour=i)
            .isoformat(),
            "hour": f"{i:02}:00",
            "total": value,
        }
        for i in range(hours)
    ]


def _month_items(
    start_day: date,
    end_day: date,
    provider_id: int,
    default_mwh: float,
    *,
    overrides: dict[date, float] | None = None,
) -> list[dict[str, object]]:
    day_values = overrides or {}
    rows: list[dict[str, object]] = []
    cur = start_day
    while cur <= end_day:
        val = day_values.get(cur, default_mwh)
        for hour in range(24):
            stamp = datetime.combine(cur, datetime.min.time(), TIMEZONE).replace(hour=hour)
            rows.append(
                {
                    "date": stamp.isoformat(),
                    "hour": hour,
                    "powerplantId": provider_id,
                    "total": val,
                }
            )
        cur += DAY
    return rows


def test_reconnect_projects_earlier_generation_after_full_withdrawal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    from pyracast.local_time import local_day_bounds
    from pyracast.metering.jobs import (
        expire_meter_jobs,
        pending_epias_ids,
        reserve_epias_dispatch,
    )
    from pyracast.metering.periods import withdraw_meter_edition
    from pyracast.plants.measurements import select_plant_meter
    from tests.support.plant_operations import make_plant

    monkeypatch.setattr(period_store, "store", period_store.PlatformMeterStore())
    system_a, plant_a = unconnected(monkeypatch)
    system_b, plant_b = make_plant(monkeypatch, label="s2-reconnect")
    clock = _pin_clock(monkeypatch, NOW)

    link_a = connect(plant_a, system_a.admin)
    connect(plant_b, system_b.admin)
    sub_a = MeterSubscription.objects.get(connection=link_a, source_kind="realtime_generation")
    feed = sub_a.collection

    # Disconnect S2 while S1 keeps the shared realtime feed active.
    clock[0] = NOW + timedelta(minutes=1)
    assert disconnect(plant_b, system_b.admin)

    day = TARGET
    day_partial = TARGET - DAY
    day_own = TARGET - 2 * DAY
    clock[0] = NOW + timedelta(minutes=5)
    req_a = MeterRequirement.objects.get(
        period__collection=feed, period__period_start=day, status="pending"
    )
    req_a2 = MeterRequirement.objects.get(
        period__collection=feed, period__period_start=day_partial, status="pending"
    )
    req_own = MeterRequirement.objects.get(
        period__collection=feed, period__period_start=day_own, status="pending"
    )
    _paginated_respond(
        monkeypatch,
        _day_items(day, 4.0),
        _day_items(day_partial, 4.1),
        _day_items(day_own, 4.2),
    )
    acquire(req_a, clock[0])
    acquire(req_a2, clock[0])
    acquire(req_own, clock[0])
    assert (req_a.status, req_a2.status, req_own.status) == ("completed", "completed", "completed")

    # Next night acquires yesterday first (priority 1), then gen 2 (B) for day and day_partial.
    clock[0] = NEXT_NIGHT
    schedule_night(feed.pk, clock[0])
    req_yday = MeterRequirement.objects.get(
        period__collection=feed,
        period__period_start=NEXT_NIGHT.astimezone(TIMEZONE).date() - DAY,
        status="pending",
    )
    req_b = MeterRequirement.objects.get(
        period__collection=feed, period__period_start=day, status="pending"
    )
    req_b2 = MeterRequirement.objects.get(
        period__collection=feed, period__period_start=day_partial, status="pending"
    )
    _paginated_respond(
        monkeypatch,
        _day_items(req_yday.period.period_start, 4.9),
        _day_items(day, 5.0),
        _day_items(day_partial, 5.1),
    )
    acquire(req_yday, clock[0])
    acquire(req_b, clock[0])
    acquire(req_b2, clock[0])
    assert req_b.generation > req_a.generation
    assert req_b.receipt is not None
    assert req_b.receipt.edition is not None
    assert req_b2.receipt is not None
    assert req_b2.receipt.edition is not None
    assert req_own.receipt is not None
    assert req_own.receipt.edition is not None
    ed_b = req_b.receipt.edition
    ed_b2 = req_b2.receipt.edition
    ed_own = req_own.receipt.edition

    # Fully withdraw B in two adjoining spans [00:00, 12:00) + [12:00, 24:00);
    # partially withdraw B2 [00:00, 12:00).
    clock[0] = NEXT_NIGHT + timedelta(hours=1)
    mid_b = ed_b.period_start + timedelta(hours=12)
    withdraw_meter_edition(
        system_a.admin.pk,
        edition_id=ed_b.pk,
        expected_content_sha256=ed_b.content_sha256,
        starts_at=ed_b.period_start,
        ends_at=mid_b,
        notice_reference="full-span-1",
        notice_sha256="1" * 64,
        reason="First half cancelled",
        now=clock[0],
    )
    withdraw_meter_edition(
        system_a.admin.pk,
        edition_id=ed_b.pk,
        expected_content_sha256=ed_b.content_sha256,
        starts_at=mid_b,
        ends_at=ed_b.period_end,
        notice_reference="full-span-2",
        notice_sha256="2" * 64,
        reason="Second half cancelled",
        now=clock[0],
    )
    withdraw_meter_edition(
        system_a.admin.pk,
        edition_id=ed_b2.pk,
        expected_content_sha256=ed_b2.content_sha256,
        starts_at=ed_b2.period_start,
        ends_at=ed_b2.period_start + timedelta(hours=12),
        notice_reference="partial-span",
        notice_sha256="3" * 64,
        reason="Morning half cancelled",
        now=clock[0],
    )

    # Advance outside the 7-day rolling horizon (still inside 90-day entry_floor_day) and reconnect.
    clock[0] = NOW + 15 * DAY
    sends_before = MeterTransmission.objects.count()
    reqs_for_day_before = MeterRequirement.objects.filter(
        period__collection=feed, period__period_start=day
    ).count()
    link_b = connect(plant_b, system_b.admin)
    assert MeterTransmission.objects.count() == sends_before
    assert (
        MeterRequirement.objects.filter(period__collection=feed, period__period_start=day).count()
        == reqs_for_day_before
    )

    job_a = EpiasCollectionJob.objects.get(
        connection=link_b,
        connection_revision=link_b.revision,
        target_date=day,
        requirement__isnull=False,
    )
    assert job_a.requirement_id == req_a.pk

    # S2's job for A must survive expiry, dispatch, reserve, claim and project A's readings.
    expire_meter_jobs(clock[0])
    job_a.refresh_from_db()
    assert job_a.status == "pending"
    assert job_a.pk in pending_epias_ids(clock[0])
    assert reserve_epias_dispatch(job_a.pk, clock[0])
    assert run_epias_job(job_a.pk, now=clock[0])
    job_a.refresh_from_db()
    assert job_a.status == "succeeded"

    plant_b.refresh_from_db()
    assert plant_b.current_configuration is not None
    day_start, day_end = local_day_bounds(day, plant_b.current_configuration.timezone)
    rows, dropped = select_plant_meter(plant_b, day_start, day_end, clock[0] + timedelta(minutes=1))
    assert dropped == 0
    assert len(rows) == 24
    assert all(row.energy_mwh == pytest.approx(4.0) for row in rows)

    # Control 1: partially withdrawn B2 still supersedes A2's requirement-backed job.
    job_b2 = EpiasCollectionJob.objects.get(
        connection=link_b,
        connection_revision=link_b.revision,
        target_date=day_partial,
        requirement__isnull=False,
    )
    assert job_b2.requirement_id == req_b2.pk

    # Control 2: own-edition full withdrawal supersedes an open pending job on expiry.
    job_own = EpiasCollectionJob.objects.get(
        connection=link_b,
        connection_revision=link_b.revision,
        target_date=day_own,
        requirement=req_own,
    )
    assert job_own.status == "pending"
    clock[0] = clock[0] + timedelta(minutes=5)
    withdraw_meter_edition(
        system_a.admin.pk,
        edition_id=ed_own.pk,
        expected_content_sha256=ed_own.content_sha256,
        starts_at=ed_own.period_start,
        ends_at=ed_own.period_end,
        notice_reference="own-full",
        notice_sha256="4" * 64,
        reason="Entire day cancelled",
        now=clock[0],
    )
    expire_meter_jobs(clock[0])
    job_own.refresh_from_db()
    assert job_own.status == "superseded"


def test_repeated_empty_answer_cannot_displace_complete_publication(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import time

    from pyracast.local_time import local_day_bounds
    from pyracast.metering.jobs import expire_meter_jobs, pending_epias_ids
    from pyracast.plants.measurements import select_plant_meter
    from tests.support.plant_operations import make_plant

    monkeypatch.setattr(period_store, "store", period_store.PlatformMeterStore())
    night_1 = datetime.combine(NEXT_NIGHT.astimezone(TIMEZONE).date(), time(1, 0), TIMEZONE)
    system_a, plant_a = unconnected(monkeypatch)
    system_b, plant_b = make_plant(monkeypatch, label="late-b-item5")
    clock = _pin_clock(monkeypatch, night_1)

    link_a = connect(plant_a, system_a.admin)
    sub_a = MeterSubscription.objects.get(connection=link_a, source_kind="realtime_generation")
    feed = sub_a.collection
    day = night_1.astimezone(TIMEZONE).date() - DAY
    period = MeterPeriod.objects.get(collection=feed, period_start=day, period_end=day)

    # Gen 1 (scheduled initial check for yesterday): EPİAŞ returns empty.
    req1 = MeterRequirement.objects.get(period=period, status="pending")
    _paginated_respond(monkeypatch, [])
    acquire(req1, clock[0])
    assert req1.status == "completed_empty"
    assert req1.receipt is not None
    assert req1.receipt.outcome == "admitted"
    period.refresh_from_db()
    assert period.coverage_state == "empty"

    # Gen 2 (scheduled publication recheck): EPİAŞ returns complete 24 hours; A projects it.
    req2 = MeterRequirement.objects.get(period=period, status="pending")
    clock[0] = req2.available_at
    _paginated_respond(monkeypatch, _day_items(day, 3.5))
    acquire(req2, clock[0])
    assert req2.status == "completed"
    assert req2.receipt is not None
    assert req2.receipt.edition is not None
    complete_receipt = req2.receipt
    complete_edition = req2.receipt.edition
    assert req2.attempt_ended_at is not None
    clock[0] = req2.attempt_ended_at + timedelta(seconds=1)
    job_a = EpiasCollectionJob.objects.get(connection=link_a, requirement=req2)
    assert run_epias_job(job_a.pk, now=clock[0])

    # Gen 3 (next night's scheduled rolling check inside 7-day window): identical empty answer.
    night_2 = night_1 + DAY
    clock[0] = night_2
    schedule_night(feed.pk, clock[0])
    yday_night_2 = night_2.astimezone(TIMEZONE).date() - DAY
    req_yday_2 = MeterRequirement.objects.get(
        period__collection=feed, period__period_start=yday_night_2, status="pending"
    )
    req3 = MeterRequirement.objects.get(period=period, status="pending")
    _paginated_respond(monkeypatch, _day_items(yday_night_2, 3.0), [])
    acquire(req_yday_2, clock[0])
    acquire(req3, clock[0])
    assert req3.receipt is not None
    assert req3.receipt.outcome == "quarantined_destructive"
    assert req3.receipt.quarantine_reason == "destructive_coverage_drop"
    assert req3.receipt.edition_id is None
    assert req3.receipt.conflicting_edition_id == complete_edition.pk
    period.refresh_from_db()
    assert period.coverage_state == "unresolved_conflict"
    assert period.latest_receipt_id == complete_receipt.pk

    # Plant B joins after gen 3 and must receive the complete 24-hour publication, not empty.
    clock[0] = night_2 + timedelta(minutes=10)
    sends_before = MeterTransmission.objects.count()
    link_b = connect(plant_b, system_b.admin)
    assert MeterTransmission.objects.count() == sends_before
    job_b = EpiasCollectionJob.objects.get(
        connection=link_b,
        target_date=day,
        requirement__status__in=("completed", "completed_partial", "completed_empty"),
    )
    assert job_b.requirement_id == req2.pk
    expire_meter_jobs(clock[0])
    assert job_b.pk in pending_epias_ids(clock[0])
    assert run_epias_job(job_b.pk, now=clock[0])

    plant_a.refresh_from_db()
    plant_b.refresh_from_db()
    assert plant_a.current_configuration is not None
    assert plant_b.current_configuration is not None
    day_start, day_end = local_day_bounds(day, plant_a.current_configuration.timezone)
    for plant in (plant_a, plant_b):
        rows, dropped = select_plant_meter(
            plant, day_start, day_end, clock[0] + timedelta(minutes=1)
        )
        assert dropped == 0
        assert len(rows) == 24
        assert all(row.energy_mwh == pytest.approx(3.5) for row in rows)


def test_late_subscriber_receives_withdrawn_month_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import time
    from typing import cast

    from pyracast.local_time import local_day_bounds
    from pyracast.metering.directory_models import DirectoryScope
    from pyracast.metering.jobs import (
        expire_meter_jobs,
        pending_epias_ids,
        reserve_epias_dispatch,
    )
    from pyracast.metering.periods import withdraw_meter_edition
    from pyracast.metering.subscriptions import reconcile_projections
    from pyracast.plants.measurements import select_plant_meter
    from tests.support.market_directory import publish
    from tests.support.plant_operations import make_plant

    monkeypatch.setattr(period_store, "store", period_store.PlatformMeterStore())
    t0 = datetime.combine(date(2026, 11, 10), time(1, 0), TIMEZONE)
    system_a, plant_a = unconnected(monkeypatch)
    system_b1, plant_b1 = make_plant(monkeypatch, label="late-b1-item7")
    system_b2, plant_b2 = make_plant(monkeypatch, label="late-b2-item7")
    clock = _pin_clock(monkeypatch, NOW)

    link_a = connect(plant_a, system_a.admin, SettlementClient())
    st_sub_a = MeterSubscription.objects.get(connection=link_a, source_kind="settlement_injection")
    st_feed = st_sub_a.collection

    month_start = date(2026, 10, 1)
    month_end = date(2026, 10, 31)
    day_d = date(2026, 10, 15)
    day_other = date(2026, 10, 16)
    period = MeterPeriod.objects.get(
        collection=st_feed, period_start=month_start, period_end=month_end
    )

    # Acquire & project S1 (pre-directory feed-local receipt) then S2 (attested receipt).
    clock[0] = t0
    schedule_night(st_feed.pk, clock[0])
    req_s1 = MeterRequirement.objects.get(period=period, status="pending")
    _paginated_respond(
        monkeypatch,
        _month_items(
            month_start, month_end, st_feed.provider_plant_id, 2.0, overrides={day_d: 1.5}
        ),
    )
    acquire(req_s1, clock[0])
    assert req_s1.status == "completed"
    assert req_s1.receipt is not None
    assert req_s1.receipt.edition is not None
    assert req_s1.attempt_ended_at is not None
    s1_receipt = req_s1.receipt
    clock[0] = req_s1.attempt_ended_at + timedelta(seconds=1)
    job_a_s1 = EpiasCollectionJob.objects.get(connection=link_a, requirement=req_s1)
    assert run_epias_job(job_a_s1.pk, now=clock[0])

    clock[0] = t0 + DAY
    assert (
        publish(DirectoryScope.SETTLEMENT, cast(EpiasClient, SettlementClient()), clock[0]).status
        == "succeeded"
    )
    schedule_night(st_feed.pk, clock[0])
    req_s2 = MeterRequirement.objects.get(period=period, status="pending")
    _paginated_respond(
        monkeypatch,
        _month_items(
            month_start, month_end, st_feed.provider_plant_id, 3.0, overrides={day_d: 4.5}
        ),
    )
    acquire(req_s2, clock[0])
    assert req_s2.status == "completed"
    assert req_s2.receipt is not None
    assert req_s2.receipt.edition is not None
    assert req_s2.attempt_ended_at is not None
    s2_edition = req_s2.receipt.edition
    clock[0] = req_s2.attempt_ended_at + timedelta(seconds=1)
    job_a_s2 = EpiasCollectionJob.objects.get(connection=link_a, requirement=req_s2)
    assert run_epias_job(job_a_s2.pk, now=clock[0])

    # Withdraw day_d from S2 only.
    clock[0] = clock[0] + timedelta(hours=1)
    d_start, d_end = local_day_bounds(day_d, TIMEZONE.key)
    other_start, other_end = local_day_bounds(day_other, TIMEZONE.key)
    withdraw_meter_edition(
        system_a.admin.pk,
        edition_id=s2_edition.pk,
        expected_content_sha256=s2_edition.content_sha256,
        starts_at=d_start,
        ends_at=d_end,
        notice_reference="s2-day-d-withdrawn",
        notice_sha256="5" * 64,
        reason="Settlement day recalled",
        now=clock[0],
    )

    # Four months later (outside rolling window, inside settlement entry_floor_day),
    # join B1 (primary-before-fallback) and B2 (fallback-before-primary) with zero market calls.
    t_join = datetime.combine(date(2027, 3, 10), time(1, 0), TIMEZONE)
    clock[0] = t_join
    sends_before = MeterTransmission.objects.count()
    link_b1 = connect(plant_b1, system_b1.admin, SettlementClient())
    assert MeterTransmission.objects.count() == sends_before

    primary_b1 = EpiasCollectionJob.objects.get(
        connection=link_b1, target_date=month_start, requirement=req_s2
    )
    fallback_b1 = EpiasCollectionJob.objects.get(
        connection=link_b1,
        target_date=month_start,
        requirement__isnull=True,
        receipt=s1_receipt,
    )
    expire_meter_jobs(clock[0])
    primary_b1.refresh_from_db()
    fallback_b1.refresh_from_db()
    assert (primary_b1.status, fallback_b1.status) == ("pending", "pending")
    ready = pending_epias_ids(clock[0])
    assert primary_b1.pk in ready
    assert fallback_b1.pk in ready
    assert reserve_epias_dispatch(fallback_b1.pk, clock[0])
    assert run_epias_job(primary_b1.pk, now=clock[0])
    assert run_epias_job(fallback_b1.pk, now=clock[0])
    fallback_b1.refresh_from_db()
    assert fallback_b1.status == "succeeded"
    assert list(
        EpiasSnapshot.objects.filter(job=fallback_b1).values_list("target_date", flat=True)
    ) == [day_d]

    snap_count_b1 = EpiasSnapshot.objects.filter(connection=link_b1).count()
    reconcile_projections(st_feed.pk, clock[0] + timedelta(minutes=5))
    expire_meter_jobs(clock[0] + timedelta(minutes=5))
    assert (
        EpiasCollectionJob.objects.filter(
            connection=link_b1, target_date=month_start, status="pending"
        ).count()
        == 0
    )
    assert EpiasSnapshot.objects.filter(connection=link_b1).count() == snap_count_b1

    # B2: execute fallback BEFORE primary and confirm identical readings and minimal writes.
    clock[0] = t_join + timedelta(minutes=10)
    link_b2 = connect(plant_b2, system_b2.admin, SettlementClient())
    assert MeterTransmission.objects.count() == sends_before
    primary_b2 = EpiasCollectionJob.objects.get(
        connection=link_b2, target_date=month_start, requirement=req_s2
    )
    fallback_b2 = EpiasCollectionJob.objects.get(
        connection=link_b2,
        target_date=month_start,
        requirement__isnull=True,
        receipt=s1_receipt,
    )
    expire_meter_jobs(clock[0])
    fallback_b2.refresh_from_db()
    assert fallback_b2.status == "pending"
    assert fallback_b2.pk in pending_epias_ids(clock[0])
    assert reserve_epias_dispatch(fallback_b2.pk, clock[0])
    assert run_epias_job(fallback_b2.pk, now=clock[0])
    assert list(
        EpiasSnapshot.objects.filter(job=fallback_b2).values_list("target_date", flat=True)
    ) == [day_d]
    assert run_epias_job(primary_b2.pk, now=clock[0])

    check_at = clock[0] + timedelta(minutes=1)
    for plant in (plant_a, plant_b1, plant_b2):
        rows_d, dropped_d = select_plant_meter(plant, d_start, d_end, check_at)
        rows_o, dropped_o = select_plant_meter(plant, other_start, other_end, check_at)
        assert (dropped_d, dropped_o) == (0, 0)
        assert len(rows_d) == 24
        assert all(r.energy_mwh == pytest.approx(1.5) for r in rows_d)
        assert len(rows_o) == 24
        assert all(r.energy_mwh == pytest.approx(3.0) for r in rows_o)
    assert MeterTransmission.objects.count() == sends_before


def test_withdrawal_restores_skipped_equal_settlement_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import time

    from pyracast.local_time import local_day_bounds
    from pyracast.metering.jobs import (
        expire_meter_jobs,
        pending_epias_ids,
        reserve_epias_dispatch,
    )
    from pyracast.metering.periods import withdraw_meter_edition
    from pyracast.metering.subscriptions import reconcile_projections
    from pyracast.plants.measurements import select_plant_meter
    from tests.support.plant_operations import make_plant

    monkeypatch.setattr(period_store, "store", period_store.PlatformMeterStore())
    t0 = datetime.combine(date(2026, 11, 10), time(1, 0), TIMEZONE)
    system_a, plant_a = unconnected(monkeypatch)
    system_b, plant_b = make_plant(monkeypatch, label="newcomer-b-item6")
    clock = _pin_clock(monkeypatch, NOW)

    link_a = connect(plant_a, system_a.admin, SettlementClient())
    st_sub_a = MeterSubscription.objects.get(connection=link_a, source_kind="settlement_injection")
    st_feed = st_sub_a.collection

    month_start = date(2026, 10, 1)
    month_end = date(2026, 10, 31)
    day_d = date(2026, 10, 10)
    day_e = date(2026, 10, 11)
    day_f = date(2026, 10, 12)
    period = MeterPeriod.objects.get(
        collection=st_feed, period_start=month_start, period_end=month_end
    )

    # Plant A projects S1 (2.0 MWh), then S2 (differs on day_e, equal on day_d and day_f).
    clock[0] = t0
    schedule_night(st_feed.pk, clock[0])
    req_s1 = MeterRequirement.objects.get(period=period, status="pending")
    _paginated_respond(
        monkeypatch, _month_items(month_start, month_end, st_feed.provider_plant_id, 2.0)
    )
    acquire(req_s1, clock[0])
    assert req_s1.receipt is not None
    assert req_s1.receipt.edition is not None
    assert req_s1.attempt_ended_at is not None
    s1_edition = req_s1.receipt.edition
    s1_pub_id = s1_edition.publication.pk
    clock[0] = req_s1.attempt_ended_at + timedelta(seconds=1)
    job_a_s1 = EpiasCollectionJob.objects.get(connection=link_a, requirement=req_s1)
    assert run_epias_job(job_a_s1.pk, now=clock[0])

    clock[0] = t0 + DAY
    schedule_night(st_feed.pk, clock[0])
    req_s2 = MeterRequirement.objects.get(period=period, status="pending")
    _paginated_respond(
        monkeypatch,
        _month_items(
            month_start, month_end, st_feed.provider_plant_id, 2.0, overrides={day_e: 5.0}
        ),
    )
    acquire(req_s2, clock[0])
    assert req_s2.receipt is not None
    assert req_s2.receipt.edition is not None
    assert req_s2.attempt_ended_at is not None
    s2_receipt = req_s2.receipt
    s2_edition = req_s2.receipt.edition
    s2_pub_id = s2_edition.publication.pk
    clock[0] = req_s2.attempt_ended_at + timedelta(seconds=1)
    job_a_s2 = EpiasCollectionJob.objects.get(connection=link_a, requirement=req_s2)
    assert run_epias_job(job_a_s2.pk, now=clock[0])

    # Confirm A skipped equal complete days day_d and day_f on S2 (still pointing only to S1).
    assert list(
        EpiasSnapshot.objects.filter(
            connection=link_a, source_kind="settlement_injection", target_date=day_d
        ).values_list("meter_publication_id", flat=True)
    ) == [s1_pub_id]
    assert list(
        EpiasSnapshot.objects.filter(
            connection=link_a, source_kind="settlement_injection", target_date=day_f
        ).values_list("meter_publication_id", flat=True)
    ) == [s1_pub_id]

    # Newcomer B joins and projects S2 directly (so B points to S2 on day_d and day_f).
    clock[0] = clock[0] + timedelta(hours=1)
    link_b = connect(plant_b, system_b.admin, SettlementClient())
    job_b_s2 = EpiasCollectionJob.objects.get(connection=link_b, requirement=req_s2)
    assert run_epias_job(job_b_s2.pk, now=clock[0])
    assert (
        EpiasSnapshot.objects.get(
            connection=link_b, source_kind="settlement_injection", target_date=day_d
        ).meter_publication_id
        == s2_pub_id
    )

    sends_before = MeterTransmission.objects.count()
    t_before_w = clock[0] + timedelta(minutes=30)

    # First withdrawal: withdraw day_d from S1 alone.
    t_w1 = clock[0] + timedelta(hours=1)
    clock[0] = t_w1
    d_start, d_end = local_day_bounds(day_d, TIMEZONE.key)
    withdraw_meter_edition(
        system_a.admin.pk,
        edition_id=s1_edition.pk,
        expected_content_sha256=s1_edition.content_sha256,
        starts_at=d_start,
        ends_at=d_end,
        notice_reference="s1-day-d-withdrawn",
        notice_sha256="6" * 64,
        reason="S1 day D recalled",
        now=t_w1,
    )
    repl_job = EpiasCollectionJob.objects.get(
        connection=link_a,
        target_date=month_start,
        requirement__isnull=True,
        receipt=s2_receipt,
    )
    assert not EpiasCollectionJob.objects.filter(
        connection=link_b, target_date=month_start, requirement__isnull=True
    ).exists()

    expire_meter_jobs(t_w1)
    repl_job.refresh_from_db()
    assert repl_job.status == "pending"
    assert repl_job.pk in pending_epias_ids(t_w1)
    assert reserve_epias_dispatch(repl_job.pk, t_w1)
    assert run_epias_job(repl_job.pk, now=t_w1)
    repl_job.refresh_from_db()
    assert repl_job.status == "succeeded"
    assert list(
        EpiasSnapshot.objects.filter(job=repl_job).values_list("target_date", flat=True)
    ) == [day_d]
    assert MeterTransmission.objects.count() == sends_before

    # Plant A now reads S2 on day_d (matching B), while historical cutoff < t_w1 stays pinned.
    rows_a, dropped_a = select_plant_meter(plant_a, d_start, d_end, t_w1 + timedelta(minutes=1))
    rows_b, dropped_b = select_plant_meter(plant_b, d_start, d_end, t_w1 + timedelta(minutes=1))
    assert (dropped_a, dropped_b) == (0, 0)
    assert len(rows_a) == len(rows_b) == 24
    assert all(r.energy_mwh == pytest.approx(2.0) for r in rows_a)
    assert all(
        r.snapshot is not None and r.snapshot.meter_publication_id == s2_pub_id for r in rows_a
    )
    hist_a, _ = select_plant_meter(plant_a, d_start, d_end, t_before_w)
    assert len(hist_a) == 24
    assert all(
        r.snapshot is not None and r.snapshot.meter_publication_id == s1_pub_id for r in hist_a
    )

    # Idempotency: repeated notice & reconciliation queue nothing and write nothing further.
    snap_count = EpiasSnapshot.objects.filter(connection=link_a).count()
    withdraw_meter_edition(
        system_a.admin.pk,
        edition_id=s1_edition.pk,
        expected_content_sha256=s1_edition.content_sha256,
        starts_at=d_start,
        ends_at=d_end,
        notice_reference="s1-day-d-withdrawn",
        notice_sha256="6" * 64,
        reason="S1 day D recalled",
        now=t_w1 + timedelta(minutes=5),
    )
    reconcile_projections(st_feed.pk, t_w1 + timedelta(minutes=5))
    repl_job.refresh_from_db()
    assert repl_job.status == "succeeded"
    assert EpiasSnapshot.objects.filter(connection=link_a).count() == snap_count

    # Second withdrawal on day_f of S1 re-arms the existing receipt-only job (no duplicate row).
    t_w2 = t_w1 + timedelta(hours=1)
    clock[0] = t_w2
    f_start, f_end = local_day_bounds(day_f, TIMEZONE.key)
    withdraw_meter_edition(
        system_a.admin.pk,
        edition_id=s1_edition.pk,
        expected_content_sha256=s1_edition.content_sha256,
        starts_at=f_start,
        ends_at=f_end,
        notice_reference="s1-day-f-withdrawn",
        notice_sha256="7" * 64,
        reason="S1 day F recalled",
        now=t_w2,
    )
    repl_job.refresh_from_db()
    assert repl_job.status == "pending"
    expire_meter_jobs(t_w2)
    repl_job.refresh_from_db()
    assert repl_job.status == "pending"
    assert repl_job.pk in pending_epias_ids(t_w2)
    assert reserve_epias_dispatch(repl_job.pk, t_w2)
    assert run_epias_job(repl_job.pk, now=t_w2)
    repl_job.refresh_from_db()
    assert (repl_job.status, repl_job.attempts) == ("succeeded", 2)
    assert list(
        EpiasSnapshot.objects.filter(job=repl_job, attempt=2).values_list("target_date", flat=True)
    ) == [day_f]
    rows_f, dropped_f = select_plant_meter(plant_a, f_start, f_end, t_w2 + timedelta(minutes=1))
    assert dropped_f == 0
    assert len(rows_f) == 24
    assert all(
        r.snapshot is not None and r.snapshot.meter_publication_id == s2_pub_id for r in rows_f
    )
    assert MeterTransmission.objects.count() == sends_before


def test_unattested_foreign_receipt_never_leaks_into_withdrawal_fallback_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, time

    from pyracast.local_time import local_day_bounds
    from pyracast.metering.models import MeterRequest
    from pyracast.metering.periods import (
        publish_meter_edition,
        store_answer,
        withdraw_meter_edition,
    )
    from pyracast.metering.subscriptions import period_fallback_days

    monkeypatch.setattr(period_store, "store", period_store.PlatformMeterStore())
    t0 = datetime.combine(date(2026, 11, 10), time(1, 0), TIMEZONE)
    system, plant = unconnected(monkeypatch)
    clock = _pin_clock(monkeypatch, NOW)
    link = connect(plant, system.admin, SettlementClient())
    st_sub = MeterSubscription.objects.get(connection=link, source_kind="settlement_injection")
    st_feed = st_sub.collection
    month_start = date(2026, 10, 1)
    month_end = date(2026, 10, 31)
    day_d = date(2026, 10, 10)
    period = MeterPeriod.objects.get(
        collection=st_feed, period_start=month_start, period_end=month_end
    )

    # Store an unattested receipt (request.eic == "") NOT attached to this feed's requirements.
    p_start = datetime.combine(month_start, time.min, TIMEZONE)
    p_end = datetime.combine(month_end + DAY, time.min, TIMEZONE)
    endpoint = (
        "https://seffaflik.epias.com.tr/electricity-service/v1/generation/data/injection-quantity"
    )
    MarketAccount.objects.get_or_create(pk=1)
    foreign_req = MeterRequest.objects.create(
        request_uuid=uuid4(),
        product="settlement_injection",
        market_zone=TIMEZONE.key,
        endpoint=endpoint,
        provider_identifier=st_feed.provider_plant_id,
        wire_start_day=month_start,
        wire_end_day=month_end,
        period_start=p_start.astimezone(UTC),
        period_end=p_end.astimezone(UTC),
        normalization_contract="hour-start-istanbul-v1",
        eic="",
        directory_matched_at=None,
        directory_edition_ref="",
        requested_at=t0 - DAY,
    )
    foreign_readings = tuple(
        EpiasReading(p_start + timedelta(hours=h), f"{(h % 24):02}:00", Decimal("9.9"), None)
        for h in range(((month_end - month_start).days + 1) * 24)
    )
    foreign_receipt = store_answer(
        foreign_req.pk,
        uuid4(),
        t0 - DAY,
        EpiasDay(
            EpiasPlant(st_feed.provider_plant_id, "", "", ""),
            month_start,
            foreign_readings,
            t0 - DAY,
            '{"items": []}',
            endpoint,
            "settlement_injection",
            month_end,
        ),
    )
    assert foreign_receipt.edition_id is not None
    publish_meter_edition(foreign_receipt.edition_id, foreign_receipt.pk, t0 - DAY)

    # Acquire & withdraw day_d on this feed's own S1.
    clock[0] = t0
    schedule_night(st_feed.pk, clock[0])
    req_s1 = MeterRequirement.objects.get(period=period, status="pending")
    _paginated_respond(
        monkeypatch, _month_items(month_start, month_end, st_feed.provider_plant_id, 2.0)
    )
    acquire(req_s1, clock[0])
    assert req_s1.receipt is not None
    assert req_s1.receipt.edition is not None
    s1_edition = req_s1.receipt.edition
    d_start, d_end = local_day_bounds(day_d, TIMEZONE.key)
    t_w = t0 + timedelta(hours=1)
    clock[0] = t_w
    withdraw_meter_edition(
        system.admin.pk,
        edition_id=s1_edition.pk,
        expected_content_sha256=s1_edition.content_sha256,
        starts_at=d_start,
        ends_at=d_end,
        notice_reference="foreign-isolation-test",
        notice_sha256="8" * 64,
        reason="Day withdrawn",
        now=t_w,
    )
    assert plant.current_configuration is not None
    assert period_fallback_days(st_sub, link, plant.current_configuration, period, t_w) == {}
    assert not EpiasCollectionJob.objects.filter(
        connection=link, requirement__isnull=True, receipt=foreign_receipt
    ).exists()

    # A separate plant on a different EIC with the same settlement ID has zero fallback candidates.
    from tests.support.meter_periods import OTHER_CODE, Meter, attach
    from tests.support.plant_operations import make_plant

    other_sys, other_plant = make_plant(monkeypatch, label="other-eic-same-settlement-id")
    clock = _pin_clock(monkeypatch, t_w + timedelta(minutes=1))
    other_link = attach(
        monkeypatch,
        other_plant,
        other_sys.admin,
        clock[0],
        Meter(realtime=9901, settlement=st_feed.provider_plant_id, code=OTHER_CODE),
    )
    other_sub = MeterSubscription.objects.get(
        connection=other_link, source_kind="settlement_injection"
    )
    other_period = MeterPeriod.objects.get(
        collection=other_sub.collection, period_start=month_start, period_end=month_end
    )
    other_plant.refresh_from_db()
    assert other_plant.current_configuration is not None
    assert (
        period_fallback_days(
            other_sub, other_link, other_plant.current_configuration, other_period, clock[0]
        )
        == {}
    )


def test_mid_lease_full_withdrawal_supersedes_projection_before_publish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, time
    from typing import cast

    from pyracast.background.clock import Clock
    from pyracast.metering.jobs import _publish, claim_epias_job
    from pyracast.metering.models import MeterRequest
    from pyracast.metering.periods import (
        publish_meter_edition,
        store_answer,
        withdraw_meter_edition,
    )
    from pyracast.metering.subscriptions import needed_fallback_days
    from tests.support.metering import FixtureClient
    from tests.support.plant_operations import make_plant

    monkeypatch.setattr(period_store, "store", period_store.PlatformMeterStore())
    t0 = datetime.combine(date(2026, 11, 10), time(1, 0), TIMEZONE)
    system, plant = unconnected(monkeypatch)
    later_sys, later_plant = make_plant(monkeypatch, label="after-withdrawn-month")
    clock = _pin_clock(monkeypatch, NOW)
    link = connect(plant, system.admin, SettlementClient())
    st_sub = MeterSubscription.objects.get(connection=link, source_kind="settlement_injection")
    st_feed = st_sub.collection
    month_start = date(2026, 10, 1)
    month_end = date(2026, 10, 31)
    period = MeterPeriod.objects.get(
        collection=st_feed, period_start=month_start, period_end=month_end
    )

    clock[0] = t0
    schedule_night(st_feed.pk, clock[0])
    req_s1 = MeterRequirement.objects.get(period=period, status="pending")
    _paginated_respond(
        monkeypatch, _month_items(month_start, month_end, st_feed.provider_plant_id, 2.0)
    )
    acquire(req_s1, clock[0])
    assert req_s1.receipt is not None
    assert req_s1.receipt.edition is not None
    s1_edition = req_s1.receipt.edition

    # Claim S1's projection job, then fully withdraw S1 before _publish: row lock supersedes it.
    s1_job = EpiasCollectionJob.objects.get(connection=link, requirement=req_s1)
    t_claim = t0 + timedelta(minutes=5)
    clock[0] = t_claim
    lease = claim_epias_job(s1_job.pk, now=t_claim)
    assert lease is not None
    t_withdraw = t_claim + timedelta(seconds=10)
    clock[0] = t_withdraw
    withdraw_meter_edition(
        system.admin.pk,
        edition_id=s1_edition.pk,
        expected_content_sha256=s1_edition.content_sha256,
        starts_at=s1_edition.period_start,
        ends_at=s1_edition.period_end,
        notice_reference="mid-lease-full-withdrawal",
        notice_sha256="9" * 64,
        reason="Cancelled mid-lease",
        now=t_withdraw,
    )
    assert not _publish(lease, Clock(t_withdraw + timedelta(seconds=1)))
    s1_job.refresh_from_db()
    assert s1_job.status == "superseded"
    assert not EpiasSnapshot.objects.filter(job=s1_job).exists()

    # A subscriber joining more than a year later has entry_floor_day past the withdrawn month.
    t_later = datetime.combine(date(2028, 1, 10), time(1, 0), TIMEZONE)
    clock[0] = t_later
    later_link = connect(later_plant, later_sys.admin, SettlementClient())
    later_plant.refresh_from_db()
    later_cfg = later_plant.current_configuration
    assert later_cfg is not None
    later_sub = MeterSubscription.objects.get(
        connection=later_link, source_kind="settlement_injection"
    )
    assert later_sub.entry_floor_day > month_end
    assert needed_fallback_days(later_sub, later_link, later_cfg, t_later) == {}

    # A hydrated held job displaced by a real admitted requirement on a feed with no withdrawals
    # is superseded on claim through the no-withdrawal fast path.
    clean_sys, clean_plant = make_plant(monkeypatch, label="stale-held-clean")
    clock = _pin_clock(monkeypatch, NOW)
    clean_eic = "40X000000000097X"
    clean_id = 779
    clean_identity = EpiasPlant(clean_id, clean_eic, "Clean Held", "")
    rt_endpoint = (
        "https://seffaflik.epias.com.tr/electricity-service/v1/generation/data/realtime-generation"
    )

    class CleanClient(FixtureClient):
        def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
            return (clean_identity,)

    MarketAccount.objects.get_or_create(pk=1)
    held_day = TARGET
    day_start = datetime.combine(held_day, time.min, TIMEZONE)
    day_end = datetime.combine(held_day + DAY, time.min, TIMEZONE)
    seed_req = MeterRequest.objects.create(
        request_uuid=uuid4(),
        product="realtime_generation",
        market_zone=TIMEZONE.key,
        endpoint=rt_endpoint,
        provider_identifier=clean_id,
        wire_start_day=held_day,
        wire_end_day=held_day,
        period_start=day_start.astimezone(UTC),
        period_end=day_end.astimezone(UTC),
        normalization_contract="hour-start-istanbul-v1",
        eic=clean_eic,
        directory_matched_at=NOW - DAY,
        directory_edition_ref="edition:1",
        requested_at=NOW - DAY,
    )
    seed_readings = tuple(
        EpiasReading(day_start + timedelta(hours=h), f"{h:02}:00", Decimal("1.5"), None)
        for h in range(24)
    )
    seed_receipt = store_answer(
        seed_req.pk,
        uuid4(),
        NOW - DAY,
        EpiasDay(
            clean_identity,
            held_day,
            seed_readings,
            NOW - DAY,
            '{"items": []}',
            rt_endpoint,
            "realtime_generation",
        ),
    )
    assert seed_receipt.edition is not None
    publish_meter_edition(seed_receipt.edition.pk, seed_receipt.pk, NOW - DAY)
    clean_link = connect(
        clean_plant, clean_sys.admin, cast(EpiasClient, CleanClient()), identity=clean_identity
    )
    held_job = EpiasCollectionJob.objects.get(
        connection=clean_link,
        target_date=held_day,
        requirement__isnull=True,
        receipt=seed_receipt,
    )
    clean_feed = MeterCollection.objects.get(eic=clean_eic, provider_plant_id=clean_id)
    clock[0] = NEXT_NIGHT
    schedule_night(clean_feed.pk, clock[0])
    yday_req = MeterRequirement.objects.get(
        period__collection=clean_feed,
        period__period_start=NEXT_NIGHT.astimezone(TIMEZONE).date() - DAY,
        status="pending",
    )
    day_req = MeterRequirement.objects.get(
        period__collection=clean_feed,
        period__period_start=held_day,
        status="pending",
    )
    _paginated_respond(
        monkeypatch,
        _day_items(yday_req.period.period_start, 2.0),
        _day_items(held_day, 2.5),
    )
    acquire(yday_req, clock[0])
    acquire(day_req, clock[0])
    assert not run_epias_job(held_job.pk, now=clock[0] + timedelta(minutes=1))
    held_job.refresh_from_db()
    assert held_job.status == "superseded"


def test_fallback_bridge_skips_non_withdrawn_periods_and_reuses_tick_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, time
    from typing import cast

    from django.test.utils import CaptureQueriesContext
    from dramatiq.brokers.stub import StubBroker

    from pyracast.metering.jobs import current_projection_filter, pending_epias_ids
    from pyracast.metering.models import MeterRequest
    from pyracast.metering.periods import (
        publish_meter_edition,
        store_answer,
        withdraw_meter_edition,
    )
    from pyracast.metering.requirements import FeedIdentity
    from pyracast.metering.subscriptions import eligible_fallback_job_ids
    from pyracast.orchestration.dispatcher import _publish_market
    from pyracast.orchestration.kinds import MARKET_KINDS, register_actors
    from tests.support.metering import FixtureClient

    monkeypatch.setattr(period_store, "store", period_store.PlatformMeterStore())
    system, plant = unconnected(monkeypatch)
    t_seed = NOW + timedelta(minutes=1)
    clock = _pin_clock(monkeypatch, t_seed)
    MarketAccount.objects.get_or_create(pk=1)

    eic = "40X000000000098Y"
    provider_id = 778
    plant_id = EpiasPlant(provider_id, eic, "Bridge Plant", "")
    endpoint = (
        "https://seffaflik.epias.com.tr/electricity-service/v1/generation/data/realtime-generation"
    )

    class BridgeClient(FixtureClient):
        def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
            return (plant_id,)

    def seed_day(day: date, mwh: str, at: datetime) -> tuple[int, int, str, datetime, datetime]:
        day_start = datetime.combine(day, time.min, TIMEZONE)
        day_end = datetime.combine(day + DAY, time.min, TIMEZONE)
        req = MeterRequest.objects.create(
            request_uuid=uuid4(),
            product="realtime_generation",
            market_zone=TIMEZONE.key,
            endpoint=endpoint,
            provider_identifier=provider_id,
            wire_start_day=day,
            wire_end_day=day,
            period_start=day_start.astimezone(UTC),
            period_end=day_end.astimezone(UTC),
            normalization_contract="hour-start-istanbul-v1",
            eic=eic,
            directory_matched_at=at,
            directory_edition_ref="edition:1",
            requested_at=at,
        )
        readings = tuple(
            EpiasReading(day_start + timedelta(hours=h), f"{h:02}:00", Decimal(mwh), None)
            for h in range(24)
        )
        receipt = store_answer(
            req.pk,
            uuid4(),
            at,
            EpiasDay(plant_id, day, readings, at, '{"items": []}', endpoint, "realtime_generation"),
        )
        assert receipt.edition is not None
        publish_meter_edition(receipt.edition.pk, receipt.pk, at)
        return (
            receipt.pk,
            receipt.edition.pk,
            receipt.edition.content_sha256,
            receipt.edition.period_start,
            receipt.edition.period_end,
        )

    day_withdrawn = TARGET - 2 * DAY
    clean_days = [TARGET - (3 + offset) * DAY for offset in range(6)]
    r1_id, _, _, _, _ = seed_day(day_withdrawn, "1.5", t_seed - 2 * DAY)
    _, ed2_id, ed2_sha, ed2_start, _ = seed_day(day_withdrawn, "2.5", t_seed - DAY)
    for clean_day in clean_days:
        seed_day(clean_day, "3.0", t_seed - DAY)

    link = connect(plant, system.admin, cast(EpiasClient, BridgeClient()), identity=plant_id)

    # Fast path before any withdrawal: current_projection_filter touches no job or period table.
    with CaptureQueriesContext(connection) as no_withdrawal_queries:
        current_projection_filter(t_seed)
    assert len(no_withdrawal_queries) == 1

    # Partially withdraw gen 2 on day_withdrawn only; clean_days hold no withdrawn edition.
    t_withdraw = t_seed + timedelta(minutes=1)
    clock[0] = t_withdraw
    withdraw_meter_edition(
        system.admin.pk,
        edition_id=ed2_id,
        expected_content_sha256=ed2_sha,
        starts_at=ed2_start,
        ends_at=ed2_start + timedelta(hours=12),
        notice_reference="bridge-partial-withdrawal",
        notice_sha256="a" * 64,
        reason="Half day recalled",
        now=t_withdraw,
    )
    fallback_job = EpiasCollectionJob.objects.get(
        connection=link, target_date=day_withdrawn, requirement__isnull=True, receipt_id=r1_id
    )
    clean_jobs = list(
        EpiasCollectionJob.objects.filter(
            connection=link, target_date__in=clean_days, requirement__isnull=True
        ).order_by("target_date")
    )
    assert len(clean_jobs) == 6

    t_check = t_withdraw + timedelta(minutes=1)
    clock[0] = t_check
    feed = MeterCollection.objects.get(eic=eic, provider_plant_id=provider_id)
    feed_id = FeedIdentity.for_feed(feed)
    assert eligible_fallback_job_ids(t_check, {}) == set()
    assert eligible_fallback_job_ids(t_check, {feed_id: {(clean_days[0], clean_days[0])}}) == set()
    assert eligible_fallback_job_ids(t_check, {feed_id: {(day_withdrawn, day_withdrawn)}}) == {
        fallback_job.pk
    }
    with CaptureQueriesContext(connection) as six_clean_queries:
        current_projection_filter(t_check)

    # Reserving all 8 open held/fallback jobs in one _publish_market tick reuses one context.
    broker = StubBroker()
    all_actors = register_actors(broker)
    market_actors = {kind.actor: all_actors[kind.actor] for kind in MARKET_KINDS}
    with monkeypatch.context() as dispatch_patch:
        dispatch_patch.setattr(
            "pyracast.orchestration.dispatcher.background_projections_allowed",
            lambda *_args, **_kwargs: True,
        )
        dispatch_patch.setattr(
            "pyracast.orchestration.dispatcher.reserve",
            lambda *_args, **_kwargs: None,
        )
        with CaptureQueriesContext(connection) as tick_queries:
            published = _publish_market(market_actors, t_check, extra_live_due=lambda *_: False)
    assert published == 8
    period_lookups = [
        q["sql"] for q in tick_queries if q["sql"].startswith('SELECT "metering_meterperiod"."id"')
    ]
    assert len(period_lookups) == 1

    # Finish 5 of the 6 clean held jobs: query count with 6 vs 1 clean held jobs must be identical.
    for clean_job in clean_jobs[1:]:
        assert run_epias_job(clean_job.pk, now=t_check)
    with CaptureQueriesContext(connection) as one_clean_queries:
        current_projection_filter(t_check)
    assert len(six_clean_queries) == len(one_clean_queries)

    ready_after = pending_epias_ids(t_check + timedelta(minutes=10))
    assert fallback_job.pk in ready_after
    assert clean_jobs[0].pk in ready_after


def test_chained_partial_withdrawals_converge_identically_in_either_fallback_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import time
    from typing import cast

    from pyracast.local_time import local_day_bounds
    from pyracast.metering.directory_models import DirectoryScope
    from pyracast.metering.jobs import (
        expire_meter_jobs,
        pending_epias_ids,
        reserve_epias_dispatch,
    )
    from pyracast.metering.periods import withdraw_meter_edition
    from pyracast.metering.subscriptions import reconcile_projections
    from pyracast.plants.measurements import select_plant_meter
    from tests.support.market_directory import publish
    from tests.support.plant_operations import make_plant

    monkeypatch.setattr(period_store, "store", period_store.PlatformMeterStore())
    t0 = datetime.combine(date(2026, 11, 10), time(1, 0), TIMEZONE)
    system_a, plant_a = unconnected(monkeypatch)
    system_b1, plant_b1 = make_plant(monkeypatch, label="chained-b1")
    system_b2, plant_b2 = make_plant(monkeypatch, label="chained-b2")
    clock = _pin_clock(monkeypatch, NOW)

    link_a = connect(plant_a, system_a.admin, SettlementClient())
    st_sub_a = MeterSubscription.objects.get(connection=link_a, source_kind="settlement_injection")
    st_feed = st_sub_a.collection

    month_start = date(2026, 10, 1)
    month_end = date(2026, 10, 31)
    day_d = date(2026, 10, 15)
    day_eq = date(2026, 10, 16)
    period = MeterPeriod.objects.get(
        collection=st_feed, period_start=month_start, period_end=month_end
    )

    clock[0] = t0
    assert (
        publish(DirectoryScope.SETTLEMENT, cast(EpiasClient, SettlementClient()), clock[0]).status
        == "succeeded"
    )

    # Acquire & project S1 (1.0), S2 (2.0), S3 (3.0 on day_d; equal to S1=1.0 on day_eq).
    receipts = []
    editions = []
    for day_offset, mwh, eq_mwh in ((0, 1.0, 1.0), (1, 2.0, 2.0), (2, 3.0, 1.0)):
        clock[0] = t0 + day_offset * DAY
        schedule_night(st_feed.pk, clock[0])
        req = MeterRequirement.objects.get(period=period, status="pending")
        _paginated_respond(
            monkeypatch,
            _month_items(
                month_start, month_end, st_feed.provider_plant_id, mwh, overrides={day_eq: eq_mwh}
            ),
        )
        acquire(req, clock[0])
        assert req.status == "completed"
        assert req.receipt is not None
        assert req.receipt.edition is not None
        assert req.attempt_ended_at is not None
        receipts.append(req.receipt)
        editions.append(req.receipt.edition)
        clock[0] = req.attempt_ended_at + timedelta(seconds=1)
        job_a = EpiasCollectionJob.objects.get(connection=link_a, requirement=req)
        assert run_epias_job(job_a.pk, now=clock[0])

    s1_receipt, s2_receipt, s3_receipt = receipts
    _, s2_edition, s3_edition = editions
    req_s3 = MeterRequirement.objects.get(period=period, receipt=s3_receipt)

    # Chained partial withdrawals on both day_d and day_eq: S3 [00:00, 12:00), S2 [00:00, 06:00).
    d_start, d_end = local_day_bounds(day_d, TIMEZONE.key)
    eq_start, eq_end = local_day_bounds(day_eq, TIMEZONE.key)
    clock[0] = clock[0] + timedelta(hours=1)
    for label, day_begin in (("d", d_start), ("eq", eq_start)):
        withdraw_meter_edition(
            system_a.admin.pk,
            edition_id=s3_edition.pk,
            expected_content_sha256=s3_edition.content_sha256,
            starts_at=day_begin,
            ends_at=day_begin + timedelta(hours=12),
            notice_reference=f"chained-s3-half-{label}",
            notice_sha256="1" * 64,
            reason="First half of S3 recalled",
            now=clock[0],
        )
        withdraw_meter_edition(
            system_a.admin.pk,
            edition_id=s2_edition.pk,
            expected_content_sha256=s2_edition.content_sha256,
            starts_at=day_begin,
            ends_at=day_begin + timedelta(hours=6),
            notice_reference=f"chained-s2-quarter-{label}",
            notice_sha256="2" * 64,
            reason="First quarter of S2 recalled",
            now=clock[0],
        )

    # Four months later, join B1 (S3 -> S2 -> S1) and B2 (S1 -> S3 -> S2).
    t_join = datetime.combine(date(2027, 3, 10), time(1, 0), TIMEZONE)
    sends_before = MeterTransmission.objects.count()

    clock[0] = t_join
    link_b1 = connect(plant_b1, system_b1.admin, SettlementClient())
    b1_s3 = EpiasCollectionJob.objects.get(connection=link_b1, requirement=req_s3)
    b1_s2 = EpiasCollectionJob.objects.get(
        connection=link_b1, target_date=month_start, requirement__isnull=True, receipt=s2_receipt
    )
    b1_s1 = EpiasCollectionJob.objects.get(
        connection=link_b1, target_date=month_start, requirement__isnull=True, receipt=s1_receipt
    )
    assert run_epias_job(b1_s3.pk, now=clock[0])
    clock[0] = clock[0] + timedelta(seconds=1)
    assert run_epias_job(b1_s2.pk, now=clock[0])
    clock[0] = clock[0] + timedelta(seconds=1)
    expire_meter_jobs(clock[0])
    assert b1_s1.pk in pending_epias_ids(clock[0])
    assert reserve_epias_dispatch(b1_s1.pk, clock[0])
    assert run_epias_job(b1_s1.pk, now=clock[0])

    # B2 runs older fallback S1 FIRST, then primary S3, then newer fallback S2.
    clock[0] = t_join + timedelta(minutes=10)
    link_b2 = connect(plant_b2, system_b2.admin, SettlementClient())
    b2_s3 = EpiasCollectionJob.objects.get(connection=link_b2, requirement=req_s3)
    b2_s2 = EpiasCollectionJob.objects.get(
        connection=link_b2, target_date=month_start, requirement__isnull=True, receipt=s2_receipt
    )
    b2_s1 = EpiasCollectionJob.objects.get(
        connection=link_b2, target_date=month_start, requirement__isnull=True, receipt=s1_receipt
    )
    assert run_epias_job(b2_s1.pk, now=clock[0])
    clock[0] = clock[0] + timedelta(seconds=1)
    assert run_epias_job(b2_s3.pk, now=clock[0])
    clock[0] = clock[0] + timedelta(seconds=1)
    expire_meter_jobs(clock[0])
    b2_s2.refresh_from_db()
    assert b2_s2.status == "pending"
    assert b2_s2.pk in pending_epias_ids(clock[0])
    assert reserve_epias_dispatch(b2_s2.pk, clock[0])
    assert run_epias_job(b2_s2.pk, now=clock[0])

    # All three plants read identical hourly MWh on day_d and day_eq regardless of job order.
    check_at = clock[0] + timedelta(minutes=1)
    expected_d = [1.0] * 6 + [2.0] * 6 + [3.0] * 12
    expected_eq = [1.0] * 6 + [2.0] * 6 + [1.0] * 12
    for plant in (plant_a, plant_b1, plant_b2):
        rows_d, dropped_d = select_plant_meter(plant, d_start, d_end, check_at)
        rows_eq, dropped_eq = select_plant_meter(plant, eq_start, eq_end, check_at)
        assert (dropped_d, dropped_eq) == (0, 0)
        assert [row.energy_mwh for row in rows_d] == pytest.approx(expected_d)
        assert [row.energy_mwh for row in rows_eq] == pytest.approx(expected_eq)

    # Reconciling again converges with zero pending jobs and zero extra market sends.
    reconcile_projections(st_feed.pk, check_at)
    expire_meter_jobs(check_at)
    pending_after = list(
        EpiasCollectionJob.objects.filter(
            connection__in=(link_a, link_b1, link_b2),
            source_kind="settlement_injection",
            target_date=month_start,
            status="pending",
        ).values_list("pk", "connection_id", "requirement_id", "receipt_id", "attempts")
    )
    assert pending_after == []
    assert MeterTransmission.objects.count() == sends_before
