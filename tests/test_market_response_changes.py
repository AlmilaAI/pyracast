import json
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from django.contrib.auth.models import User
from django.db import transaction
from django.utils import timezone
from django.utils.translation import override

from pyracast.accounts.authorization import Member
from pyracast.background.clock import Clock
from pyracast.epias import (
    AUTH_URL,
    TIMEZONE,
    EpiasCall,
    EpiasClient,
    EpiasError,
    OfficialKgupDay,
)
from pyracast.incidents.operations import save_incident
from pyracast.irradiance import local_day_bounds
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasSnapshot,
    OfficialScheduleDiscoveryError,
    OfficialScheduleHour,
    OfficialScheduleJob,
    OfficialScheduleSnapshot,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_schedule_runtime import (
    run_official_schedule_job,
)
from pyracast.metering.official_schedule_scheduler import (
    DAY,
    RECHECK_WAIT,
    RETURN_PAUSES,
    enqueue_official_schedule_jobs,
    queue_official_schedule_backfill,
    request_official_schedule_recheck,
    retry_missed_official_schedules,
)
from pyracast.metering.official_schedules import (
    OfficialScheduleUnitInput,
    configure_official_schedule,
)
from pyracast.metering.requirements import schedule_night
from pyracast.metering.scheduler import enqueue_due_epias_jobs
from pyracast.method_forecasts.capacity_save import save_capacity
from pyracast.orchestration.delivery_health import Window, check, delivery_health, listed
from pyracast.plants.capacity import (
    Correct,
    Row,
    assumed_array_for_mounting,
    capacity_rows,
    record_capacity,
)
from pyracast.plants.measurements import select_measurements, select_plant_meter
from pyracast.plants.models import CapacityOrigin, Plant, ProductionObservation
from pyracast.plants.production import production_total
from pyracast.platform_admin.health import summarize_health
from pyracast.regions.models import Region
from pyracast.trash import purge_expired
from tests.support.domain import NOW, System
from tests.support.epias import PASSWORD, TICKET, USERNAME
from tests.support.metering import (
    NEXT_NIGHT,
    connect,
    connected,
    day_data,
    disconnect,
    run_admitted_epias_job,
)
from tests.support.metering_settlement import link_settlement
from tests.support.method_issues import capacity_of
from tests.support.official_schedule import automatic_mapping, stored_snapshot
from tests.support.official_schedule_dispatch import reserve_official_schedule_jobs
from tests.support.official_schedule_jobs import (
    MIDNIGHT,
    TODAY,
    UNIT,
    JobProvider,
    manual_mapping,
)
from tests.support.official_schedule_jobs import setup as setup
from tests.support.restore_hold import hold, lift

pytestmark = pytest.mark.django_db(transaction=True)
NIGHT_2 = NEXT_NIGHT + timedelta(days=1)
NIGHT_3 = NEXT_NIGHT + timedelta(days=2)
FIRST_REQUEST = MIDNIGHT + timedelta(minutes=5)
LAG = timedelta(minutes=5)
Answer = Callable[[httpx.Request], httpx.Response]
SECOND_UNIT = OfficialScheduleUnitInput(31, 842, "40W000000000842X")


def hours_of(day: date, *, minute: int = 0) -> list[datetime]:
    start = datetime.combine(day, datetime.min.time(), TIMEZONE)
    return [start + timedelta(hours=hour, minutes=minute) for hour in range(24)]


def meter_rows(
    day: date,
    *,
    settlement: bool = False,
    end_day: date | None = None,
    minute: int = 0,
    **changes: object,
) -> list[dict[str, object]]:
    stamps = [
        stamp
        for offset in range(((end_day or day) - day).days + 1)
        for stamp in hours_of(day + timedelta(days=offset), minute=minute)
    ]
    return [
        {
            "date": stamp.isoformat(),
            "hour": stamp.hour if settlement else f"{stamp.hour:02}:00",
            "total": 1.5,
            **changes,
        }
        for stamp in stamps
    ]


def energy_renamed(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    return [
        {("toplam" if key == "total" else key): value for key, value in row.items()} for row in rows
    ]


def pages(rows: list[dict[str, object]], *, total_key: str = "total") -> Answer:
    def answer(request: httpx.Request) -> httpx.Response:
        number = json.loads(request.content)["page"]["number"]
        return httpx.Response(
            200,
            json={
                "items": rows[(number - 1) * 100 : number * 100],
                "page": {"number": number, "size": 100, total_key: len(rows)},
            },
        )

    return answer


class Market:
    def __init__(self, answer: Answer) -> None:
        self.answer = answer
        self.requests: list[str] = []

    def client(self) -> EpiasClient:
        def handle(request: httpx.Request) -> httpx.Response:
            if str(request.url) == AUTH_URL:
                return httpx.Response(201, text=TICKET)
            self.requests.append(request.url.path.rsplit("/", 1)[-1])
            return self.answer(request)

        return EpiasClient(
            httpx.Client(transport=httpx.MockTransport(handle)),
            username=USERNAME,
            password=PASSWORD,
        )


def use_market(monkeypatch: pytest.MonkeyPatch, answer: Answer) -> Market:
    market = Market(answer)
    monkeypatch.setattr("pyracast.metering.acquisition.get_epias_client", market.client)
    return market


def changed_alarm(now: datetime) -> int:
    return delivery_health(now, LAG).counts["market_response_changed"]


def nightly_job(monkeypatch: pytest.MonkeyPatch) -> EpiasCollectionJob:
    connected(monkeypatch)
    return enqueued_night(monkeypatch)


def enqueued_night(monkeypatch: pytest.MonkeyPatch) -> EpiasCollectionJob:
    monkeypatch.setattr("pyracast.background.clock.time.monotonic", lambda: 0.0)
    identifiers = enqueue_due_epias_jobs(now=NEXT_NIGHT)
    return EpiasCollectionJob.objects.get(
        pk__in=identifiers, target_date=NEXT_NIGHT.date() - timedelta(days=1)
    )


def reread_after_yesterday(night: datetime, day: date) -> EpiasCollectionJob:
    identifiers = enqueue_due_epias_jobs(now=night)
    nights = EpiasCollectionJob.objects.filter(
        pk__in=identifiers, source_kind="realtime_generation"
    )
    yesterday = nights.get(target_date=night.astimezone(TIMEZONE).date() - timedelta(days=1))
    assert run_admitted_epias_job(yesterday.pk, fetch=day_data, now=night)
    return nights.get(target_date=day)


def changed_realtime(day: date) -> Answer:
    return pages(energy_renamed(meter_rows(day)))


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(lambda day: changed_realtime(day), id="energy-key-renamed"),
        pytest.param(lambda day: pages(meter_rows(day, total="1.5")), id="energy-as-text"),
        pytest.param(
            lambda day: pages(meter_rows(day), total_key="count"), id="page-count-renamed"
        ),
        pytest.param(lambda day: pages(meter_rows(day, minute=15)), id="quarter-hours"),
    ],
)
def test_a_changed_realtime_answer_fails_the_job_at_once_and_alarms_for_its_region(
    monkeypatch: pytest.MonkeyPatch, answer: Callable[[date], Answer]
) -> None:
    job = nightly_job(monkeypatch)
    market = use_market(monkeypatch, answer(job.target_date))
    assert not run_admitted_epias_job(job.pk, now=NEXT_NIGHT)
    job.refresh_from_db()
    assert job.requirement
    assert job.requirement.status == "failed"
    assert job.requirement.last_error in {"response_changed", "invalid_pagination"}
    assert (job.requirement.last_call, job.requirement.last_call_status) == ("", "")
    assert job.requirement.attempt_ended_at == NEXT_NIGHT
    assert market.requests == ["realtime-generation"]
    assert not EpiasSnapshot.objects.filter(job=job).exists()
    report = delivery_health(NEXT_NIGHT, LAG)
    assert report.counts["market_response_changed"] == 1
    assert report.counts["failed_metering"] == 0
    assert report.counts["open_market_incidents"] == 1
    assert "market_response_changed" in report.alarms
    regions = listed(check("market_response_changed"), Window(NEXT_NIGHT, LAG))
    assert list(regions.values_list("pk", flat=True)) == [job.plant.region_id]


@pytest.mark.parametrize("night_reading", [0, -0.003])
def test_a_small_negative_night_hour_keeps_the_other_hours(
    monkeypatch: pytest.MonkeyPatch, night_reading: float
) -> None:
    job = nightly_job(monkeypatch)
    rows = meter_rows(job.target_date)
    rows[2]["total"] = night_reading
    market = use_market(monkeypatch, pages(rows))
    for half_hours in range(4):
        now = NEXT_NIGHT + half_hours * timedelta(minutes=30)
        assert job.requirement
        schedule_night(job.requirement.period.collection_id, now)
        enqueue_due_epias_jobs(now=now)
        run_admitted_epias_job(job.pk, now=now)
    job.refresh_from_db()
    assert job.requirement
    assert (job.requirement.status, job.requirement.last_error) == ("completed", "")
    assert len(market.requests) == 1
    snapshot = EpiasSnapshot.objects.get(job=job)
    assert snapshot.complete
    assert Decimal(snapshot.readings[2]["total_mwh"]) == 0
    assert snapshot.raw_payload["items"][2]["total"] == night_reading


def test_a_larger_negative_hour_is_missing_and_leaves_the_other_hours(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = nightly_job(monkeypatch)
    rows = meter_rows(job.target_date)
    rows[2]["total"] = -0.6
    use_market(monkeypatch, pages(rows))
    run_admitted_epias_job(job.pk, now=NEXT_NIGHT)
    snapshot = EpiasSnapshot.objects.get(job=job)
    totals = [row["total_mwh"] for row in snapshot.readings]
    assert totals == ["1.5"] * 2 + [None] + ["1.5"] * 21
    assert not snapshot.complete
    assert snapshot.meter_publication is not None
    edition = snapshot.meter_publication.edition
    assert edition.readings[2]["total_mwh"] == "-0.6"
    assert edition.raw_items[2]["total"] == -0.6


def settlement_link(monkeypatch: pytest.MonkeyPatch) -> EpiasConnection:
    linked = link_settlement(monkeypatch)
    monkeypatch.setattr("pyracast.background.clock.time.monotonic", lambda: 0.0)
    return linked


def test_a_changed_settlement_answer_fails_the_month_instead_of_awaiting_publication(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    linked = settlement_link(monkeypatch)
    job = EpiasCollectionJob.objects.get(
        connection=linked, source_kind="settlement_injection", target_date=date(2026, 9, 1)
    )
    rows = energy_renamed(meter_rows(job.target_date, settlement=True, end_day=job.period_end_day))
    market = use_market(monkeypatch, pages(rows))
    assert not run_admitted_epias_job(job.pk, now=NOW)
    job.refresh_from_db()
    assert job.requirement
    assert job.requirement.status == "failed"
    assert job.requirement.last_error in {"response_changed", "invalid_pagination"}
    assert job.requirement.attempt_ended_at == NOW
    assert market.requests == ["injection-quantity"] * 8
    assert not EpiasSnapshot.objects.filter(job=job).exists()
    assert changed_alarm(NOW) == 1


def test_a_changed_reread_keeps_the_stored_day_and_a_manual_entry_for_customers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    collected = nightly_job(monkeypatch)
    plant, day = collected.plant, collected.target_date
    assert run_admitted_epias_job(collected.pk, fetch=day_data, now=NEXT_NIGHT)
    configuration = plant.current_configuration
    assert configuration is not None
    start, end = local_day_bounds(day, configuration.timezone)
    manual = ProductionObservation.objects.create(
        plant=plant,
        configuration=configuration,
        measurement_basis=configuration.measurement_basis,
        starts_at=start + timedelta(hours=12),
        ends_at=start + timedelta(hours=13),
        energy_mwh=4,
        quality="valid",
        source="manual",
        recorded_by=configuration.created_by,
    )
    reread = reread_after_yesterday(NIGHT_2, day)
    use_market(monkeypatch, changed_realtime(day))
    assert not run_admitted_epias_job(reread.pk, now=NIGHT_2)
    reread.refresh_from_db()
    assert reread.requirement is not None
    assert (reread.requirement.status, reread.requirement.last_error) == (
        "failed",
        "response_changed",
    )
    assert not EpiasSnapshot.objects.filter(job=reread).exists()
    rows, _ = select_measurements(configuration, start, end, NIGHT_2)
    assert [(row.energy_mwh, row.source) for row in rows] == [
        *[(1.5, "realtime_generation")] * 12,
        (4, "manual"),
        *[(1.5, "realtime_generation")] * 11,
    ]
    assert rows[12].pk == manual.pk
    assert production_total(plant, day, NIGHT_2) == 1.5 * 23 + 4


def test_a_changed_settlement_answer_leaves_the_realtime_figure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    linked = settlement_link(monkeypatch)
    day = date(2026, 9, 15)
    realtime = EpiasCollectionJob.objects.get(
        connection=linked, source_kind="realtime_generation", target_date=day
    )
    assert run_admitted_epias_job(realtime.pk, fetch=day_data, now=NOW)
    month = EpiasCollectionJob.objects.get(
        connection=linked, source_kind="settlement_injection", target_date=date(2026, 9, 1)
    )
    rows = energy_renamed(
        meter_rows(month.target_date, settlement=True, end_day=month.period_end_day)
    )
    use_market(monkeypatch, pages(rows))
    assert not run_admitted_epias_job(month.pk, now=NOW)
    month.refresh_from_db()
    assert month.requirement
    assert (month.requirement.status, month.requirement.last_error) == (
        "failed",
        "response_changed",
    )
    configuration = linked.plant.current_configuration
    assert configuration is not None
    start, end = local_day_bounds(day, configuration.timezone)
    rows_shown, _ = select_measurements(configuration, start, end, NOW)
    assert [(row.energy_mwh, row.source) for row in rows_shown] == [
        (1.5, "realtime_generation")
    ] * 24


def failed_reread(monkeypatch: pytest.MonkeyPatch) -> EpiasCollectionJob:
    collected = nightly_job(monkeypatch)
    assert run_admitted_epias_job(collected.pk, fetch=day_data, now=NEXT_NIGHT)
    reread = reread_after_yesterday(NIGHT_2, collected.target_date)
    use_market(monkeypatch, changed_realtime(collected.target_date))
    assert not run_admitted_epias_job(reread.pk, now=NIGHT_2)
    reread.refresh_from_db()
    assert reread.requirement is not None
    assert (reread.requirement.status, reread.requirement.last_error) == (
        "failed",
        "response_changed",
    )
    assert changed_alarm(NIGHT_2) == 1
    return reread


def test_only_a_later_success_of_the_same_day_clears_the_alarm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    failed = failed_reread(monkeypatch)
    identifiers = enqueue_due_epias_jobs(now=NIGHT_3)
    nights = EpiasCollectionJob.objects.filter(
        pk__in=identifiers, source_kind="realtime_generation"
    )
    other_day = nights.get(target_date=failed.target_date + timedelta(days=2))
    assert run_admitted_epias_job(other_day.pk, fetch=day_data, now=NIGHT_3)
    assert changed_alarm(NIGHT_3) == 1
    same_day = nights.get(target_date=failed.target_date)
    assert run_admitted_epias_job(same_day.pk, fetch=day_data, now=NIGHT_3)
    same_day.refresh_from_db()
    assert same_day.attempt_ended_at == NIGHT_3
    assert changed_alarm(NIGHT_3) == 0


def test_a_superseding_reconnect_preserves_the_alarm(monkeypatch: pytest.MonkeyPatch) -> None:
    failed = failed_reread(monkeypatch)
    administrator = EpiasConnection.objects.get().connected_by
    assert administrator is not None
    disconnect(failed.plant, administrator)
    connect(failed.plant, administrator)
    assert changed_alarm(NIGHT_2) == 1


def test_an_unresolved_incident_stays_counted_after_a_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    failed_reread(monkeypatch)
    assert changed_alarm(NIGHT_2 + timedelta(days=1)) == 1
    assert changed_alarm(NIGHT_2 + timedelta(days=1, seconds=1)) == 1


def test_a_restore_hold_leaves_an_unresolved_public_incident_intact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archived = nightly_job(monkeypatch)
    use_market(monkeypatch, changed_realtime(archived.target_date))
    assert not run_admitted_epias_job(archived.pk, now=NEXT_NIGHT)
    archived_row = EpiasCollectionJob.objects.values().get(pk=archived.pk)
    restored_at = NEXT_NIGHT + timedelta(hours=1)
    monkeypatch.setattr(timezone, "now", lambda: restored_at)
    recovery = hold()

    assert EpiasCollectionJob.objects.values().get(pk=archived.pk) == archived_row
    held = delivery_health(restored_at, LAG)
    assert held.alarms.keys() >= {"restore_hold", "market_response_changed"}
    with override("en"):
        shown = [item.key for item in summarize_health(held).checks]
    assert shown[0] == "restore_hold"
    assert "market_response_changed" in shown
    aged = delivery_health(NEXT_NIGHT + timedelta(days=1, seconds=1), LAG)
    assert (aged.counts["market_response_changed"], aged.alarms.get("restore_hold")) == (1, 1)

    User.objects.create(username="operator", is_staff=True, is_superuser=True)
    lift("operator", recovery, restored_at)
    fresh = reread_after_yesterday(NIGHT_2, archived.target_date)
    use_market(monkeypatch, changed_realtime(archived.target_date))
    assert not run_admitted_epias_job(fresh.pk, now=NIGHT_2)
    fresh.refresh_from_db()
    assert fresh.requirement
    assert (fresh.requirement.last_error, fresh.requirement.attempt_ended_at) == (
        "response_changed",
        NIGHT_2,
    )
    assert changed_alarm(NIGHT_2 + timedelta(seconds=1)) == 1


@pytest.mark.parametrize("status", [404, 400])
def test_a_refused_realtime_request_is_asked_again_and_keeps_its_cause_without_alarm(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    job = nightly_job(monkeypatch)
    use_market(monkeypatch, lambda _: httpx.Response(status))
    assert not run_admitted_epias_job(job.pk, now=NEXT_NIGHT)
    job.refresh_from_db()
    assert job.requirement
    assert (job.requirement.status, job.requirement.last_error) == ("pending", "http_4xx")
    assert (job.requirement.last_call, job.requirement.last_call_status) == (
        "realtime_generation",
        str(status),
    )
    assert changed_alarm(NEXT_NIGHT) == 0


def test_a_body_that_is_not_json_keeps_the_nightly_retry_without_alarm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Clock, "elapsed", lambda _clock: 0.0)
    job = nightly_job(monkeypatch)
    use_market(monkeypatch, lambda _: httpx.Response(200, text="not json"))
    assert not run_admitted_epias_job(job.pk, now=NEXT_NIGHT)
    job.refresh_from_db()
    assert job.requirement
    assert (job.requirement.status, job.requirement.last_error) == ("pending", "network")
    retry = NEXT_NIGHT + timedelta(minutes=30)
    assert job.requirement.available_at == retry
    assert changed_alarm(NEXT_NIGHT) == 0


def test_a_stored_provider_plant_without_an_identity_sends_no_request_and_no_alarm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = nightly_job(monkeypatch)
    EpiasCollectionJob.objects.filter(pk=job.pk).update(
        provider_plant={**job.provider_plant, "id": 0}
    )
    from pyracast.metering.jobs import run_epias_job

    market = use_market(monkeypatch, changed_realtime(job.target_date))
    assert not run_epias_job(job.pk, now=NEXT_NIGHT)
    job.refresh_from_db()
    assert job.status == "superseded"
    assert market.requests == []
    assert changed_alarm(NEXT_NIGHT) == 0


class PlanMarket(JobProvider):
    def __init__(self, answer: Callable[[date], httpx.Response]) -> None:
        super().__init__()
        self.answer = answer

    def first_kgup(
        self,
        organization_id: int,
        uevcb_id: int,
        target_date: date,
        *,
        deadline: float | None = None,
    ) -> OfficialKgupDay:
        self._record_call("plan", target_date)
        self.requests.append(target_date)

        def handle(request: httpx.Request) -> httpx.Response:
            if str(request.url) == AUTH_URL:
                return httpx.Response(201, text=TICKET)
            return self.answer(target_date)

        with httpx.Client(transport=httpx.MockTransport(handle)) as http:
            return EpiasClient(http, username=USERNAME, password=PASSWORD).first_kgup(
                organization_id, uevcb_id, target_date, deadline=deadline
            )


def plan_answer(day: date, **renames: str) -> httpx.Response:
    rows = [
        {
            "date": stamp.isoformat(),
            "time": f"{stamp.hour:02}:00",
            "gunes": 2.5,
            "toplam": 2.5,
        }
        for stamp in hours_of(day)
    ]
    rows = [{renames.get(key, key): value for key, value in row.items()} for row in rows]
    return httpx.Response(
        200, json={"items": rows, "page": {"number": 1, "size": 100, "total": len(rows)}}
    )


def changed_plan(day: date) -> httpx.Response:
    return plan_answer(day, gunes="gunesEnerjisi", toplam="toplamUretim")


def use_plan_market(
    monkeypatch: pytest.MonkeyPatch, answer: Callable[[date], httpx.Response]
) -> PlanMarket:
    market = PlanMarket(answer)
    monkeypatch.setattr("pyracast.metering.official_schedules.get_epias_client", lambda: market)
    return market


def daily_plan_job(
    system: System, plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> OfficialScheduleJob:
    mapping = manual_mapping(system, plant)
    for offset in range(7):
        stored_snapshot(mapping, mapping.starts_on + offset * DAY, NOW)
    enqueue_official_schedule_jobs(MIDNIGHT + timedelta(seconds=22))
    monkeypatch.setattr(timezone, "now", lambda: FIRST_REQUEST)
    monkeypatch.setattr("pyracast.background.clock.time.monotonic", lambda: 0.0)
    job = OfficialScheduleJob.objects.get(mapping=mapping, target_date=TODAY + DAY)
    assert reserve_official_schedule_jobs(FIRST_REQUEST) == [job.pk]
    return job


def official_alarm(now: datetime) -> int:
    assert changed_alarm(now) == 0
    return delivery_health(now, LAG).counts["official_schedule_incidents"]


def test_a_changed_plan_answer_is_recorded_counted_and_keeps_its_returns(
    setup: tuple[System, Plant, JobProvider], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant, _ = setup
    job = daily_plan_job(system, plant, monkeypatch)
    use_plan_market(monkeypatch, changed_plan)
    assert not run_official_schedule_job(job.pk, now=FIRST_REQUEST)
    job.refresh_from_db()
    assert (job.status, job.last_error, job.automatic_returns) == (
        "pending",
        "epias_response_changed",
        1,
    )
    assert job.response_changed_at == FIRST_REQUEST
    assert not OfficialScheduleSnapshot.objects.filter(target_date=job.target_date).exists()
    assert official_alarm(FIRST_REQUEST) == 1


def week_old_plan(
    system: System, plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> tuple[OfficialScheduleJob, date]:
    mapping = manual_mapping(system, plant)
    day = mapping.starts_on
    assert queue_official_schedule_backfill(system.admin, plant.pk, day, day + DAY, now=NOW) == 2
    monkeypatch.setattr("pyracast.background.clock.time.monotonic", lambda: 0.0)
    return OfficialScheduleJob.objects.get(mapping=mapping, target_date=day), day + DAY


def test_an_old_plan_day_failing_on_a_return_is_counted_until_its_own_success(
    setup: tuple[System, Plant, JobProvider], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant, _ = setup
    job, other_day = week_old_plan(system, plant, monkeypatch)
    answers = {job.target_date: changed_plan, other_day: plan_answer}
    use_plan_market(monkeypatch, lambda day: answers[day](day))
    assert not run_official_schedule_job(job.pk, now=job.available_at)
    job.refresh_from_db()
    assert (job.status, job.last_error, job.automatic_returns) == (
        "pending",
        "epias_response_changed",
        1,
    )
    returned_at = job.available_at
    assert not run_official_schedule_job(job.pk, now=returned_at)
    job.refresh_from_db()
    assert job.response_changed_at == returned_at
    assert official_alarm(returned_at) == 1
    other = OfficialScheduleJob.objects.get(mapping=job.mapping, target_date=other_day)
    assert run_official_schedule_job(other.pk, now=returned_at)
    assert official_alarm(returned_at) == 1
    answers[job.target_date] = plan_answer
    assert run_official_schedule_job(job.pk, now=job.available_at)
    assert official_alarm(job.available_at) == 0


def failed_after_its_returns(
    system: System, plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> tuple[OfficialScheduleJob, datetime]:
    job, _ = week_old_plan(system, plant, monkeypatch)
    use_plan_market(monkeypatch, changed_plan)
    for _ in range(len(RETURN_PAUSES) + 1):
        ended = job.available_at
        assert not run_official_schedule_job(job.pk, now=ended)
        job.refresh_from_db()
    assert (job.status, job.last_error) == ("failed", "epias_response_changed")
    return job, ended


def changed_once(
    system: System, plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> tuple[OfficialScheduleJob, datetime]:
    job, _ = week_old_plan(system, plant, monkeypatch)
    use_plan_market(monkeypatch, changed_plan)
    ended = job.available_at
    assert not run_official_schedule_job(job.pk, now=ended)
    return job, ended


def failed_recheck(
    system: System, plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> tuple[OfficialScheduleJob, datetime]:
    mapping = manual_mapping(system, plant)
    stored_snapshot(mapping, mapping.starts_on, NOW - DAY)
    assert request_official_schedule_recheck(system.admin, plant.pk, mapping.starts_on, now=NOW)
    monkeypatch.setattr("pyracast.background.clock.time.monotonic", lambda: 0.0)
    use_plan_market(monkeypatch, changed_plan)
    job = OfficialScheduleJob.objects.get(mapping=mapping, target_date=mapping.starts_on)
    assert not run_official_schedule_job(job.pk, now=NOW)
    job.refresh_from_db()
    assert (job.status, job.last_error) == ("failed", "epias_response_changed")
    return job, NOW


def automatic_return(system: System, job: OfficialScheduleJob, at: datetime) -> bool:
    return OfficialScheduleJob.objects.filter(
        pk=job.pk, status="pending", automatic_returns=1
    ).exists()


def retry_missed(system: System, job: OfficialScheduleJob, at: datetime) -> bool:
    return retry_missed_official_schedules(system.admin, job.mapping.plant_id, now=at) == 1


def backfill(system: System, job: OfficialScheduleJob, at: datetime) -> bool:
    day = job.target_date
    return (
        queue_official_schedule_backfill(system.admin, job.mapping.plant_id, day, day, now=at) == 1
    )


def recheck(system: System, job: OfficialScheduleJob, at: datetime) -> bool:
    return request_official_schedule_recheck(
        system.admin, job.mapping.plant_id, job.target_date, now=at
    )


@pytest.mark.parametrize(
    ("failed", "queue_again"),
    [
        pytest.param(changed_once, automatic_return, id="automatic-return"),
        pytest.param(failed_after_its_returns, retry_missed, id="retry-missed"),
        pytest.param(failed_after_its_returns, backfill, id="backfill"),
        pytest.param(failed_recheck, recheck, id="saved-day-recheck"),
    ],
)
def test_a_changed_plan_day_queued_again_stays_counted_until_an_attempt_collects_it(
    setup: tuple[System, Plant, JobProvider],
    monkeypatch: pytest.MonkeyPatch,
    failed: Callable[[System, Plant, pytest.MonkeyPatch], tuple[OfficialScheduleJob, datetime]],
    queue_again: Callable[[System, OfficialScheduleJob, datetime], bool],
) -> None:
    system, plant, _ = setup
    job, ended = failed(system, plant, monkeypatch)
    queued_at = ended + RECHECK_WAIT
    assert queue_again(system, job, queued_at)
    due = max(queued_at, OfficialScheduleJob.objects.get(pk=job.pk).available_at)
    assert official_alarm(due) == 1
    counted_while_running: list[int] = []

    def collected(day: date) -> httpx.Response:
        counted_while_running.append(official_alarm(due))
        return plan_answer(day)

    use_plan_market(monkeypatch, collected)
    assert run_official_schedule_job(job.pk, now=due)
    assert counted_while_running == [1]
    assert official_alarm(due) == 0
    assert recheck(system, job, due + RECHECK_WAIT)
    assert official_alarm(due + RECHECK_WAIT) == 0


def unpublished_after_a_change_then_retried(
    system: System, plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> tuple[OfficialScheduleJob, datetime, datetime]:
    job, changed_at = changed_once(system, plant, monkeypatch)
    job.refresh_from_db()
    returned_at = job.available_at
    use_plan_market(monkeypatch, lambda _: httpx.Response(200, json={"items": []}))
    assert not run_official_schedule_job(job.pk, now=returned_at)
    job.refresh_from_db()
    assert (job.status, job.last_error, job.response_changed_at) == (
        "awaiting_publication",
        "unpublished_data",
        changed_at,
    )
    assert official_alarm(returned_at) == 1
    retried_at = returned_at + RECHECK_WAIT
    assert retry_missed(system, job, retried_at)
    assert official_alarm(retried_at) == 1
    return job, changed_at, retried_at


def test_a_changed_plan_day_left_awaiting_publication_stays_counted_beyond_a_day(
    setup: tuple[System, Plant, JobProvider], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant, _ = setup
    _, changed_at, _ = unpublished_after_a_change_then_retried(system, plant, monkeypatch)
    assert official_alarm(changed_at + DAY) == 1
    assert official_alarm(changed_at + DAY + timedelta(seconds=1)) == 1


def test_a_changed_plan_day_left_awaiting_publication_is_counted_until_stored(
    setup: tuple[System, Plant, JobProvider], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant, _ = setup
    job, _, retried_at = unpublished_after_a_change_then_retried(system, plant, monkeypatch)
    use_plan_market(monkeypatch, plan_answer)
    assert run_official_schedule_job(job.pk, now=retried_at)
    assert official_alarm(retried_at) == 0


def test_a_changed_plan_day_set_aside_by_a_mapping_change_stays_counted(
    setup: tuple[System, Plant, JobProvider], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant, provider = setup
    day = TODAY - DAY
    mapping = automatic_mapping(system, plant, day, NOW, provider_plant_id=22, unit=UNIT)
    job = OfficialScheduleJob.objects.create(mapping=mapping, target_date=day, available_at=NOW)
    monkeypatch.setattr("pyracast.background.clock.time.monotonic", lambda: 0.0)
    provider.error = EpiasError("invalid_epias_schema", call=EpiasCall.PLAN, received=True)
    assert not run_official_schedule_job(job.pk, now=NOW)
    job.refresh_from_db()
    assert (job.status, job.last_error, job.automatic_returns) == (
        "pending",
        "epias_response_changed",
        1,
    )
    assert mapping.connection_revision is not None
    ScheduleDiscoveryJob.objects.create(
        connection_revision=mapping.connection_revision,
        available_at=NOW,
        status="failed",
        last_error=OfficialScheduleDiscoveryError.MAPPING_CHANGED,
    )
    returned_at = job.available_at
    assert not run_official_schedule_job(job.pk, now=returned_at)
    job.refresh_from_db()
    assert (job.status, job.response_changed_at) == ("superseded", NOW)
    assert official_alarm(returned_at) == 1
    assert official_alarm(NOW + DAY + timedelta(seconds=1)) == 1


def test_a_daily_plan_refused_at_0005_then_collected_raises_no_alarm(
    setup: tuple[System, Plant, JobProvider], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant, _ = setup
    job = daily_plan_job(system, plant, monkeypatch)
    answers: list[Callable[[date], httpx.Response]] = [
        lambda _: httpx.Response(400),
        plan_answer,
    ]
    use_plan_market(monkeypatch, lambda day: answers[0](day))
    assert not run_official_schedule_job(job.pk, now=FIRST_REQUEST)
    job.refresh_from_db()
    assert (job.status, job.last_error) == ("pending", "epias_provider_failure")
    answers.pop(0)
    monkeypatch.setattr(timezone, "now", lambda: job.available_at)
    assert run_official_schedule_job(job.pk, now=job.available_at)
    job.refresh_from_db()
    assert job.status == "succeeded"
    assert changed_alarm(job.available_at) == 0


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        (lambda _: httpx.Response(200, json={"items": []}), "unpublished_data"),
        (lambda _: httpx.Response(404), "epias_provider_failure"),
    ],
)
def test_an_unpublished_or_refused_plan_keeps_its_outcome_without_alarm(
    setup: tuple[System, Plant, JobProvider],
    monkeypatch: pytest.MonkeyPatch,
    answer: Callable[[date], httpx.Response],
    error: str,
) -> None:
    system, plant, _ = setup
    job, _ = week_old_plan(system, plant, monkeypatch)
    use_plan_market(monkeypatch, answer)
    assert not run_official_schedule_job(job.pk, now=job.available_at)
    job.refresh_from_db()
    assert job.last_error == error
    assert job.status in ("pending", "failed")
    assert changed_alarm(NOW) == 0


def hour_of(value: float) -> Answer:
    def answer(request: httpx.Request) -> httpx.Response:
        day = datetime.fromisoformat(json.loads(request.content)["startDate"]).date()
        rows = meter_rows(day)
        rows[12]["total"] = value
        return pages(rows)(request)

    return answer


def test_an_hour_above_ten_times_the_power_ceiling_refuses_the_whole_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = nightly_job(monkeypatch)
    use_market(monkeypatch, hour_of(46_000))
    assert not run_admitted_epias_job(job.pk, now=NEXT_NIGHT)
    job.refresh_from_db()
    assert (job.status, job.last_error) == ("failed", "epias_response_changed")
    assert not EpiasSnapshot.objects.filter(job=job).exists()
    assert changed_alarm(NEXT_NIGHT) == 1
    assert production_total(job.plant, job.target_date, NEXT_NIGHT) is None


def test_a_plan_hour_above_ten_times_the_power_ceiling_is_refused(
    setup: tuple[System, Plant, JobProvider], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant, provider = setup
    job, _ = week_old_plan(system, plant, monkeypatch)
    provider.result = Decimal(46_000)
    assert not run_official_schedule_job(job.pk, now=job.available_at)
    job.refresh_from_db()
    assert job.last_error == "capacity_refused"
    assert delivery_health(NOW, LAG).counts["official_schedule_capacity_refused"] == 1
    assert official_alarm(NOW) == 0
    assert not OfficialScheduleSnapshot.objects.exists()


def test_a_plan_of_a_plant_without_a_current_configuration_is_stored_without_the_bound(
    setup: tuple[System, Plant, JobProvider], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant, provider = setup
    job, _ = week_old_plan(system, plant, monkeypatch)
    Plant.objects.filter(pk=plant.pk).update(current_configuration=None)
    provider.result = Decimal(46_000)
    assert run_official_schedule_job(job.pk, now=job.available_at)
    assert set(OfficialScheduleHour.objects.values_list("planned_mwh", flat=True)) == {
        Decimal(46_000)
    }


@pytest.mark.parametrize("value", [120, 46_000])
def test_a_true_reading_and_a_day_before_the_first_capacity_row_are_stored(
    monkeypatch: pytest.MonkeyPatch, value: int
) -> None:
    job = nightly_job(monkeypatch)
    administrator = EpiasConnection.objects.get().connected_by
    assert administrator is not None
    if value > 120:
        record_capacity(
            job.plant,
            [
                Row(
                    1,
                    job.target_date + timedelta(days=1),
                    100,
                    130,
                    arrays=(assumed_array_for_mounting("fixed"),),
                )
            ],
            actor=administrator,
            origin=CapacityOrigin.PLATFORM,
            revision=2,
            recorded_at=NOW,
        )
    use_market(monkeypatch, hour_of(value))
    assert run_admitted_epias_job(job.pk, now=NEXT_NIGHT)
    job.refresh_from_db()
    assert job.status == "succeeded"
    assert EpiasSnapshot.objects.get(job=job).readings[12]["total_mwh"] == str(value)


def test_a_private_job_marker_alone_never_creates_a_shared_alarm(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, _ = setup
    automatic = automatic_mapping(system, plant, TODAY - 6 * DAY, NOW)
    OfficialScheduleJob.objects.create(
        mapping=automatic,
        target_date=TODAY - DAY,
        available_at=NOW,
        status="failed",
        last_error="epias_response_changed",
        response_changed_at=NOW,
    )
    assert official_alarm(NOW) == 0
    manual_mapping(system, plant)
    assert official_alarm(NOW) == 0


@pytest.mark.parametrize(
    ("value", "collected", "status", "stored"),
    [
        pytest.param(4.1, True, "succeeded", ["4.1"], id="exactly-ten-times"),
        pytest.param(4.100001, False, "failed", [], id="just-above"),
    ],
)
def test_an_hour_is_refused_only_above_ten_times_the_power_ceiling(
    monkeypatch: pytest.MonkeyPatch, value: float, collected: bool, status: str, stored: list[str]
) -> None:
    job = nightly_job(monkeypatch)
    administrator = EpiasConnection.objects.get().connected_by
    assert administrator is not None
    record_capacity(
        job.plant,
        [Row(1, job.target_date, 0.41, 130, arrays=(assumed_array_for_mounting("fixed"),))],
        actor=administrator,
        origin=CapacityOrigin.PLATFORM,
        revision=2,
        recorded_at=NOW,
    )
    use_market(monkeypatch, hour_of(value))
    assert run_admitted_epias_job(job.pk, now=NEXT_NIGHT) is collected
    job.refresh_from_db()
    assert job.status == status
    assert [
        snapshot.readings[12]["total_mwh"] for snapshot in EpiasSnapshot.objects.filter(job=job)
    ] == stored


PARTIAL_OUTAGES: dict[str, dict[str, Any]] = {
    "stations-out": {
        "kind": "inverter",
        "effect": "stations_out",
        "stations_out": [5],
        "available_dc_mw": None,
    },
    "panels-at-50-mwp": {
        "kind": "panels",
        "effect": "reduced_capacity",
        "stations_out": [],
        "available_dc_mw": 50,
    },
}


def partial_outage_all_day(system: System, plant: Plant, day: date, outage: dict[str, Any]) -> None:
    scope = (Member(system.member), system.tenant.pk, system.region.pk, plant.pk)
    for row in capacity_rows(capacity_of(plant)):
        save_capacity(
            *scope,
            capacity_of(plant).revision,
            Correct(replace(row, inverter_station_count=28)),
        )
    first_day_out, _ = local_day_bounds(day, TIMEZONE.key)
    save_incident(
        *scope, title="Partial outage", notes="", starts_at=first_day_out, ends_at=None, **outage
    )


@pytest.mark.parametrize("outage", [None, *PARTIAL_OUTAGES], ids=["no-outage", *PARTIAL_OUTAGES])
@pytest.mark.parametrize(
    ("value", "kept"),
    [
        pytest.param(120, True, id="true-reading"),
        pytest.param(750, True, id="above-the-panels-in-service-below-the-installed-bound"),
        pytest.param(46_000, False, id="implausible"),
    ],
)
def test_a_partial_outage_keeps_exactly_the_hours_the_plausibility_bound_keeps(
    monkeypatch: pytest.MonkeyPatch, outage: str | None, value: int, kept: bool
) -> None:
    system, plant, _ = connected(monkeypatch)
    job = enqueued_night(monkeypatch)
    if outage is not None:
        partial_outage_all_day(system, plant, job.target_date, PARTIAL_OUTAGES[outage])
    use_market(monkeypatch, hour_of(value))
    run_admitted_epias_job(job.pk, now=NEXT_NIGHT)
    start, end = local_day_bounds(job.target_date, TIMEZONE.key)
    read_at = datetime.now(UTC)

    rows, dropped = select_plant_meter(plant, start, end, read_at)

    stored = [(stamp, value if stamp.hour == 12 else 1.5) for stamp in hours_of(job.target_date)]
    assert dropped == 0
    assert [(row.starts_at, row.energy_mwh) for row in rows] == (stored if kept else [])


def test_plan_units_within_the_bound_alone_are_refused_when_their_sum_is_not(
    setup: tuple[System, Plant, JobProvider], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant, provider = setup
    provider.known_units = (UNIT, SECOND_UNIT)
    mapping = configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=TODAY - 6 * DAY,
        ends_before=None,
        units=(UNIT, SECOND_UNIT),
    )
    day = mapping.starts_on
    assert queue_official_schedule_backfill(system.admin, plant.pk, day, day, now=NOW) == 1
    monkeypatch.setattr("pyracast.background.clock.time.monotonic", lambda: 0.0)
    job = OfficialScheduleJob.objects.get(mapping=mapping, target_date=day)
    provider.revision = "same"
    provider.result = Decimal(600)
    assert not run_official_schedule_job(job.pk, now=job.available_at)
    job.refresh_from_db()
    assert job.last_error == "capacity_refused"
    assert delivery_health(NOW, LAG).counts["official_schedule_capacity_refused"] == 1
    assert official_alarm(NOW) == 0
    assert not OfficialScheduleSnapshot.objects.exists()


def test_market_response_change_alarm_survives_24h_reconnect_and_plant_purge_until_resolved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    failed = failed_reread(monkeypatch)
    at = NIGHT_2 + timedelta(days=1, seconds=1)
    assert changed_alarm(at) == 1
    administrator = failed.connection.connected_by
    assert administrator is not None
    monkeypatch.setattr(timezone, "now", lambda: at)
    disconnect(failed.plant, administrator)
    connect(failed.plant, administrator)
    assert changed_alarm(at) == 1
    region = failed.plant.region
    Region.objects.filter(pk=region.pk).update(deleted_at=at)
    later = at + timedelta(days=31)
    assert purge_expired(later)["regions"] == 1
    assert {"market_response_changed", "open_market_incidents"} & delivery_health(
        later, LAG
    ).alarms.keys()


def test_both_job_tables_accept_a_changed_market_response(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, _ = setup
    connect(plant, system.admin)
    meter = EpiasCollectionJob.objects.order_by("pk").first()
    assert meter is not None
    plan = OfficialScheduleJob.objects.create(
        mapping=manual_mapping(system, plant), target_date=TODAY, available_at=NOW
    )
    for model, pk in ((EpiasCollectionJob, meter.pk), (OfficialScheduleJob, plan.pk)):
        with transaction.atomic():
            model.objects.filter(pk=pk).update(last_error="epias_response_changed")
        assert model.objects.filter(pk=pk, last_error="epias_response_changed").exists()
