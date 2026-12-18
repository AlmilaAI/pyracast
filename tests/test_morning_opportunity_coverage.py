from datetime import date, datetime, timedelta

import httpx
import pytest
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.models import Tenant
from pyracast.epias import TIMEZONE
from pyracast.forecast_method.contract import Member
from pyracast.hosted_weather.fetching import fetch_history_item
from pyracast.hosted_weather.models import HostedRun, MorningOpportunity, WeatherPurchaseAttempt
from pyracast.hosted_weather.plan import HistoryItem
from pyracast.hosted_weather.selection import evaluate_held_weather, summaries, summary
from pyracast.hosted_weather.settlement import settle_acquisition_attempt
from pyracast.metering import acquisition, official_publication_runtime, official_schedules
from pyracast.metering.market_admission import may_claim, reserve
from pyracast.metering.market_priority import DIRECTORY, DISCOVERY, METER, PLAN, PUBLICATION
from pyracast.metering.models import (
    EpiasConnection,
    EpiasConnectionRevision,
    EpiasJobStatus,
    MarketAccount,
    MeterCollection,
    MeterPeriod,
    MeterRequirement,
    OfficialRequest,
    OfficialResource,
    OfficialScheduleJob,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_acquisition import Scope, demand
from pyracast.method_forecasts.gate import gate_run
from pyracast.method_forecasts.morning_schedule import morning_opportunity_open, opportunity
from pyracast.openmeteo.access import Mode, configured_access
from pyracast.openmeteo.series import HourWindow, Model, ModelSeries, Point
from pyracast.orchestration.kinds import MARKET_KINDS, register_actors
from tests.support.hosted_weather import POINT
from tests.support.late_morning import plant_at_the_same_point
from tests.support.morning import (
    CATCH_UP,
    DAY,
    GATE_ICON,
    ICON,
    MINUTE,
    REFERENCE,
    TICK,
    TOMORROW,
    WINDOW,
    Morning,
    hold_run,
    is_gate,
    morning_version,
    weather,
)
from tests.support.morning import morning as morning
from tests.support.official_schedule_jobs import UNIT, JobProvider, manual_mapping
from tests.support.plant_operations import make_plant
from tests.support.weather_acquisitions import purchase

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("kind", [METER, DIRECTORY, PLAN, DISCOVERY, PUBLICATION])
def test_an_opportunity_opened_after_reservation_prevents_history_delivery(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    at = CATCH_UP[0]
    work_id = 5
    schedule_job: (
        MeterRequirement | OfficialScheduleJob | ScheduleDiscoveryJob | OfficialRequest | None
    ) = None
    resource: OfficialResource | None = None
    if kind == METER:
        local_day = at.astimezone(TIMEZONE).date()
        feed = MeterCollection.objects.create(
            eic=UNIT.uevcb_eic,
            provider_plant_id=71,
            source_kind="realtime_generation",
            opened_at=at - DAY,
        )
        period = MeterPeriod.objects.create(
            collection=feed, period_start=local_day - 2 * DAY, period_end=local_day - 2 * DAY
        )
        schedule_job = MeterRequirement.objects.create(
            period=period,
            check_key="initial",
            reason="initial",
            background=True,
            scheduled_for=at,
            available_at=at,
            dispatched_at=at,
        )
        monkeypatch.setattr(
            acquisition,
            "get_epias_client",
            lambda: pytest.fail("Background meter job must not contact EPIAS during morning guard"),
        )
        work_id = schedule_job.pk
    elif kind in (PLAN, DISCOVERY):
        with monkeypatch.context() as setup_patch:
            system, plant = make_plant(setup_patch)
            setup_patch.setattr(official_schedules, "get_epias_client", JobProvider)
            if kind == PLAN:
                mapping = manual_mapping(system, plant)
                schedule_job = OfficialScheduleJob.objects.create(
                    mapping=mapping,
                    target_date=at.astimezone(TIMEZONE).date(),
                    available_at=at,
                    retry_until=at + timedelta(hours=1),
                    dispatched_at=at,
                )
            else:
                connection_row = EpiasConnection.objects.create(
                    plant=plant,
                    provider_plant_id=71,
                    eic="40W000000000788C",
                    name="Internal solar",
                    connected_by=system.admin,
                )
                revision = EpiasConnectionRevision.objects.create(
                    connection=connection_row,
                    revision=connection_row.revision,
                    meter_period_start=connection_row.revision,
                    code_run_start=connection_row.revision,
                    provider_plant_id=connection_row.provider_plant_id,
                    eic=connection_row.eic,
                    connected_at=at,
                )
                schedule_job = ScheduleDiscoveryJob.objects.create(
                    connection_revision=revision,
                    available_at=at,
                    dispatched_at=at,
                )
        Tenant.objects.filter(pk=system.tenant.pk).update(is_internal=True)
        monkeypatch.setattr(
            official_schedules,
            "get_epias_client",
            lambda: pytest.fail("Internal market job must not contact EPIAS during morning guard"),
        )
        work_id = schedule_job.pk
    elif kind == PUBLICATION:
        local_day = at.astimezone(TIMEZONE).date()
        resource = OfficialResource.objects.create(
            uevcb_eic=UNIT.uevcb_eic,
            opened_at=at - DAY,
            last_org_id=UNIT.organization_id,
            last_uevcb_id=UNIT.uevcb_id,
            last_identity_date=local_day,
        )
        schedule_job = demand(Scope.plan(resource, local_day - DAY), at, "history")
        OfficialRequest.objects.filter(pk=schedule_job.pk).update(dispatched_at=at)
        monkeypatch.setattr(
            official_publication_runtime,
            "get_epias_client",
            lambda: pytest.fail("History publication must not contact EPIAS during morning guard"),
        )
        work_id = schedule_job.pk
    row = opportunity(POINT, Mode.PAID, "Europe/Istanbul", REFERENCE, at)
    row.save()
    if kind == PUBLICATION:
        assert reserve(at, PUBLICATION, extra_live_due=morning_opportunity_open) is None
    MarketAccount.objects.update_or_create(
        pk=1, defaults={"kind": kind, "work_id": work_id, "reserved_until": at + TICK}
    )
    with transaction.atomic():
        assert not may_claim(
            kind, work_id, at, require_reservation=True, extra_live_due=morning_opportunity_open
        )
    assert MarketAccount.objects.get().reserved_until is None
    monkeypatch.setattr(timezone, "now", lambda: at)
    actor = next(job for job in MARKET_KINDS if job.actor == kind)
    if schedule_job is not None:
        schedule_job.refresh_from_db()
        assert (schedule_job.status, schedule_job.attempts, schedule_job.dispatched_at) == (
            EpiasJobStatus.PENDING,
            0,
            None,
        )
        type(schedule_job).objects.filter(pk=schedule_job.pk).update(dispatched_at=at)
    MarketAccount.objects.filter(pk=1).update(kind=kind, work_id=work_id, reserved_until=at + TICK)
    with CaptureQueriesContext(connection) as queries:
        actor.deliver(work_id)
    assert any(MorningOpportunity._meta.db_table in query["sql"] for query in queries)
    account = MarketAccount.objects.get()
    assert account.reserved_until is None
    assert account.lease_token is None
    if schedule_job is not None:
        schedule_job.refresh_from_db()
        assert (schedule_job.status, schedule_job.attempts, schedule_job.dispatched_at) == (
            EpiasJobStatus.PENDING,
            0,
            None,
        )
        MorningOpportunity.objects.filter(pk=row.pk).update(status="superseded")
        assert not morning_opportunity_open(at, at + TICK)
        type(schedule_job).objects.filter(pk=schedule_job.pk).update(dispatched_at=at)
        MarketAccount.objects.filter(pk=1).update(
            kind=kind, work_id=work_id, reserved_until=at + TICK
        )
        checked: list[tuple[datetime, datetime]] = []

        def block_live(start: datetime, end: datetime) -> bool:
            checked.append((start, end))
            return True

        actors = register_actors(StubBroker(), extra_live_due=block_live)
        actors[kind].fn(work_id)
        assert checked
        account = MarketAccount.objects.get()
        assert account.reserved_until is None
        assert account.lease_token is None
        schedule_job.refresh_from_db()
        assert (schedule_job.status, schedule_job.attempts, schedule_job.dispatched_at) == (
            EpiasJobStatus.PENDING,
            0,
            None,
        )
        if resource is not None:
            local_day = at.astimezone(TIMEZONE).date()
            daily = demand(Scope.plan(resource, local_day), at, "daily")
            open_row = opportunity(Point(40, 35), Mode.PAID, "Europe/Istanbul", REFERENCE, at)
            open_row.save()
            assert morning_opportunity_open(at, at + TICK)
            assert reserve(at, PUBLICATION, extra_live_due=morning_opportunity_open) == (
                PUBLICATION,
                daily.pk,
            )
            with transaction.atomic():
                assert may_claim(
                    PUBLICATION,
                    daily.pk,
                    at,
                    require_reservation=True,
                    extra_live_due=morning_opportunity_open,
                )
            provider = JobProvider()
            monkeypatch.setattr(official_publication_runtime, "get_epias_client", lambda: provider)
            assert reserve(at, PUBLICATION, extra_live_due=morning_opportunity_open) == (
                PUBLICATION,
                daily.pk,
            )
            actor.deliver(daily.pk)
            daily.refresh_from_db()
            assert daily.status == EpiasJobStatus.SUCCEEDED
            assert provider.requests == [daily.target_date]
            next_daily = demand(Scope.plan(resource, local_day + DAY), at, "daily")
            assert reserve(at, PUBLICATION, extra_live_due=block_live) == (
                PUBLICATION,
                next_daily.pk,
            )
            actors[PUBLICATION].fn(next_daily.pk)
            next_daily.refresh_from_db()
            assert next_daily.status == EpiasJobStatus.SUCCEEDED
            assert provider.requests == [daily.target_date, next_daily.target_date]


def test_a_late_equal_confirmation_cannot_settle_an_earlier_gap(morning: Morning) -> None:
    member = Member.IFS025
    run = gate_run(member, REFERENCE)
    item = HistoryItem(Model(member), "single_run", run, HourWindow(run, run + 3 * DAY))

    def partial(at: datetime) -> ModelSeries:
        return fetch_history_item(
            item,
            configured_access(),
            POINT,
            now=lambda: at,
            transport=httpx.MockTransport(lambda request: weather(request, missing=15)),
        )

    first = purchase(item, REFERENCE - TICK)
    settle_acquisition_attempt(
        first.token, partial(REFERENCE - TICK), clock=lambda: REFERENCE - TICK
    )
    morning_version(morning)
    morning.transport(lambda r: httpx.Response(503) if is_gate(r, member) else weather(r))
    morning.cycle(WINDOW[-1] + TICK)
    earlier = MorningOpportunity.objects.get(status="sealed")
    before = list(morning.rows().values())
    records = earlier.runs
    assert not earlier.all_gates_settled
    assert earlier.weather_ids is not None
    assert earlier.snapshot_at is not None
    snapshot = tuple(map(summary, summaries(HostedRun.objects.filter(pk__in=earlier.weather_ids))))
    late = run + DAY
    equal = purchase(item, late, version=2)
    result = settle_acquisition_attempt(equal.token, partial(late), clock=lambda: late)
    assert result.outcome == "reused_equal"
    day = REFERENCE.date()
    requirement: dict[HistoryItem, tuple[date, ...]] = {item: (day,)}
    for cutoff, repairable in ((earlier.snapshot_at, True), (late, False)):
        held = evaluate_held_weather(
            POINT, Mode.PAID, requirement, cutoff=cutoff, zone=earlier.timezone, snapshot=snapshot
        )
        assert held[item].days[day].repairable is repairable
    earlier.refresh_from_db()
    assert earlier.runs == records
    assert not earlier.all_gates_settled
    assert list(morning.rows().values()) == before


def test_complementary_whole_revisions_need_no_private_repair(morning: Morning) -> None:
    plant_at_the_same_point(morning)
    morning_version(morning)
    first = hold_run(ICON, GATE_ICON, REFERENCE - TICK, missing=9)
    second = hold_run(ICON, GATE_ICON, REFERENCE - TICK, version=2, missing=33)
    morning.cycle(REFERENCE + TICK)
    assert [request.url.params["models"] for request in morning.received] == [
        m for m in Member if m != ICON
    ]
    assert not WeatherPurchaseAttempt.objects.filter(item__model=ICON).exists()
    sealed = MorningOpportunity.objects.get()
    assert sealed.all_gates_settled
    assert sealed.weather_ids is not None
    assert {first, second}.issubset(sealed.weather_ids)
    assert morning.rows().get(target_date=TOMORROW).inputs["target_runs"][ICON]["id"] == first
    assert (
        morning.rows().get(target_date=REFERENCE.date()).inputs["target_runs"][ICON]["id"] == second
    )


def test_a_busy_gate_passes_a_rate_limit_to_the_next_opportunity(morning: Morning) -> None:
    from decimal import Decimal

    from pyracast.hosted_weather.accounting import reserve_receipt
    from pyracast.hosted_weather.capacity import Admission, active_period, item_spec, lock_service
    from pyracast.hosted_weather.coordination import arm_attempt, lock_item, reserve_attempt
    from pyracast.hosted_weather.models import AttemptPurpose, Usage
    from pyracast.method_forecasts.morning_opportunities import deliver_morning_opportunity
    from pyracast.method_forecasts.morning_schedule import schedule_morning_opportunities
    from pyracast.openmeteo.client import OpenMeteoError

    at = WINDOW[1] - TICK
    item = HistoryItem(
        Model(ICON), "single_run", GATE_ICON, HourWindow(GATE_ICON, GATE_ICON + 3 * DAY)
    )
    with transaction.atomic():
        service = lock_service(Mode.PAID)
        assert service.active_terms is not None
        attempt = reserve_attempt(
            lock_item(POINT, Mode.PAID, item),
            1,
            at,
            purpose=AttemptPurpose.INITIAL,
            slot=REFERENCE,
            opportunity=REFERENCE,
        )
        receipt = reserve_receipt(
            service,
            Admission(service.active_terms, active_period(service, at), Decimal(1)),
            item_spec(item.kind),
            Usage.MORNING,
            at,
            attempt=attempt,
        )
        assert arm_attempt(attempt, at, receipt=receipt, allowed=True)
    morning.now = WINDOW[1]
    schedule_morning_opportunities(morning.now)
    row = MorningOpportunity.objects.get()

    def settle(delay: float) -> None:
        assert not connection.in_atomic_block
        assert len(morning.received) == 3
        settle_acquisition_attempt(
            attempt.token,
            OpenMeteoError(
                "provider_request_failed", retryable=True, status_code=429, retry_after_seconds=60
            ),
            clock=lambda: morning.now,
        )

    deliver_morning_opportunity(row.pk, wait=settle)
    row.refresh_from_db()
    assert len(morning.received) == 3
    assert row.runs
    assert {r["outcome"] for r in row.runs if r["member"] == ICON} == {"skipped_retry_after"}
    assert row.blocked_until == morning.now + MINUTE


def test_morning_opportunity_buys_through_weather_accounting_and_respects_refusals(
    morning: Morning,
) -> None:
    from decimal import Decimal

    from pyracast.hosted_weather.models import (
        Usage,
        WeatherReceipt,
        WeatherService,
        WeatherUsage,
    )
    from pyracast.method_forecasts.fetching import Fetches, RunCheck
    from pyracast.method_forecasts.morning_opportunities import deliver_morning_opportunity
    from pyracast.method_forecasts.morning_schedule import schedule_morning_opportunities
    from tests.support.weather_accounts import deny_access

    morning_version(morning)
    WeatherService.objects.filter(mode=Mode.PAID).update(admission_paused=True)
    morning.now = WINDOW[0] + TICK
    schedule_morning_opportunities(morning.now)
    paused = MorningOpportunity.objects.get(check_at=WINDOW[0])
    deliver_morning_opportunity(paused.pk)
    paused.refresh_from_db()
    assert morning.received == []
    assert not WeatherReceipt.objects.exists()
    assert not WeatherUsage.objects.exists()
    assert paused.status == "sealed"
    assert paused.outcomes is not None
    assert paused.outcomes["access"] == "admission_paused"

    WeatherService.objects.filter(mode=Mode.PAID).update(admission_paused=False)
    morning.now = WINDOW[1] + TICK
    schedule_morning_opportunities(morning.now)
    bought = MorningOpportunity.objects.get(check_at=WINDOW[1])
    deliver_morning_opportunity(bought.pk)
    bought.refresh_from_db()
    assert len(morning.received) == len(Member)
    assert bought.status == "sealed"
    assert bought.all_gates_settled
    receipts = WeatherReceipt.objects.filter(usage_class=Usage.MORNING, status="settled")
    assert receipts.count() == len(Member)
    assert all(receipt.billed_weight > 0 for receipt in receipts)
    usage = WeatherUsage.objects.get(
        service__mode=Mode.PAID, utc_date=morning.now.date(), usage_class=Usage.MORNING
    )
    assert usage.calls == len(Member)
    assert usage.billed_weight == sum(receipt.billed_weight for receipt in receipts)

    # Exhausting operational capacity refuses the next morning opportunity with zero provider calls.
    service = WeatherService.objects.select_related("active_terms").get(mode=Mode.PAID)
    assert service.active_terms is not None
    assert service.active_terms.monthly_allowance is not None
    usage.billed_weight = service.active_terms.monthly_allowance
    usage.save(update_fields=("billed_weight",))
    morning.now = REFERENCE + DAY + TICK
    schedule_morning_opportunities(morning.now)
    exhausted = MorningOpportunity.objects.get(reference_at=REFERENCE + DAY)
    deliver_morning_opportunity(exhausted.pk)
    exhausted.refresh_from_db()
    assert len(morning.received) == len(Member)
    assert WeatherReceipt.objects.count() == len(Member)
    assert exhausted.status == "sealed"
    assert not exhausted.all_gates_settled

    # An account incident opened after claim refuses admission with zero provider calls.
    usage.billed_weight = Decimal(len(Member))
    usage.save(update_fields=("billed_weight",))
    morning.now = REFERENCE + 2 * DAY + TICK
    schedule_morning_opportunities(morning.now)
    denied = MorningOpportunity.objects.get(reference_at=REFERENCE + 2 * DAY)
    original_run = Fetches.run

    def refuse_after_claim(fetches: Fetches) -> tuple[RunCheck, ...]:
        deny_access(morning.now)
        return original_run(fetches)

    with morning.monkeypatch.context() as patch:
        patch.setattr(Fetches, "run", refuse_after_claim)
        deliver_morning_opportunity(denied.pk)
    denied.refresh_from_db()
    assert len(morning.received) == len(Member)
    assert WeatherReceipt.objects.count() == len(Member)
    assert denied.status == "sealed"
    assert denied.key_refused
    assert denied.outcomes == {"access": "provider_access_denied"}


def test_morning_opportunity_joins_an_active_withdrawal_repair_claim(morning: Morning) -> None:
    from pyracast.accounts.authorization import Platform
    from pyracast.hosted_weather.models import RecheckCause, Usage, WeatherReceipt
    from pyracast.method_forecasts.morning_opportunities import deliver_morning_opportunity
    from pyracast.method_forecasts.morning_schedule import schedule_morning_opportunities
    from pyracast.orchestration.weather_withdrawal import (
        preview_run_withdrawal,
        withdraw_hosted_run,
    )
    from tests.support.weather_acquisitions import series

    morning_version(morning)
    for member in Member:
        if member != ICON:
            hold_run(member, gate_run(member, REFERENCE), REFERENCE - TICK)
    old = hold_run(ICON, GATE_ICON, REFERENCE - 2 * TICK)
    access = Platform(morning.system.admin)
    preview = preview_run_withdrawal(access, old, now=REFERENCE - TICK)
    withdraw_hosted_run(
        access, old, reason="Bad sensor", preview_token=preview.token, now=REFERENCE - TICK
    )
    item = HistoryItem(
        Model(ICON), "single_run", GATE_ICON, HourWindow(GATE_ICON, GATE_ICON + 3 * DAY)
    )
    repair = purchase(item, REFERENCE, version=2, arm=True)
    assert repair.item.cause == RecheckCause.WITHDRAWN_REPAIR
    morning.now = REFERENCE + TICK
    schedule_morning_opportunities(morning.now)
    row = MorningOpportunity.objects.get(check_at=REFERENCE)
    repaired: list[int] = []

    def finish_repair(delay: float) -> None:
        assert not connection.in_atomic_block
        settled = settle_acquisition_attempt(
            repair.token, series(item, morning.now, "elevation"), clock=lambda: morning.now
        )
        assert settled.stored_run_id is not None
        repaired.append(settled.stored_run_id)

    deliver_morning_opportunity(row.pk, wait=finish_repair)
    row.refresh_from_db()
    assert repaired
    assert row.status == "sealed"
    assert row.all_gates_settled
    assert row.weather_ids is not None
    assert repaired[0] in row.weather_ids
    assert old not in row.weather_ids
    assert morning.received == []
    assert not WeatherReceipt.objects.filter(usage_class=Usage.MORNING).exists()
