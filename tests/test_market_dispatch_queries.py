from datetime import timedelta
from typing import Any

import pytest
from django.utils import timezone

from pyracast.background.failures import BACK_OFF, Deferrals, ItemsFailedError
from pyracast.epias import TIMEZONE
from pyracast.metering import requirements, scheduler
from pyracast.metering.collection_models import (
    EpiasSourceKind,
    Fault,
    MeterCollection,
    MeterIncident,
)
from pyracast.metering.directory_models import DirectoryScope
from pyracast.metering.directory_reconcile import reconcile_market_directory
from pyracast.metering.models import (
    EpiasCollectionJob,
    MeterPeriod,
    MeterRequirement,
    OfficialScheduleJob,
    OfficialScheduleMapping,
)
from pyracast.metering.official_schedule_scheduler import enqueue_official_schedule_jobs
from pyracast.metering.periods import withdraw_meter_edition
from pyracast.metering.requirements import schedule_night
from pyracast.metering.scheduler import SWEEP_TURNS, enqueue_due_epias_jobs
from tests.support.budgets import assert_scale_invariant, captured_statements, count_queries
from tests.support.domain import NOW
from tests.support.market_directory import hold_directory
from tests.support.metering import NEXT_NIGHT, connected, day_data, run_admitted_epias_job
from tests.support.official_schedule import stored_snapshot
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
DAY = timedelta(days=1)


def test_quiet_night_and_directory_queries_do_not_grow_with_feeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NEXT_NIGHT)

    def measure(size: int) -> tuple[int, int]:
        feeds = [
            MeterCollection(
                pk=(index + 1) * SWEEP_TURNS,
                provider_plant_id=90000 + index,
                eic=f"40X{index:013}",
                source_kind=EpiasSourceKind.SETTLEMENT_INJECTION,
                opened_at=NOW,
            )
            for index in range(size)
        ]
        MeterCollection.objects.bulk_create(feeds[MeterCollection.objects.count() :])
        hold_directory((("Plant", "Unit", f.eic.lower()) for f in feeds), DirectoryScope.SETTLEMENT)
        enqueue_due_epias_jobs(now=NEXT_NIGHT - timedelta(minutes=1), turn=1)
        return (
            count_queries(lambda: enqueue_due_epias_jobs(now=NEXT_NIGHT, turn=1)),
            count_queries(lambda: reconcile_market_directory(NEXT_NIGHT)),
        )

    assert measure(51) == measure(510)


def test_quiet_history_queries_do_not_grow_with_mappings(monkeypatch: pytest.MonkeyPatch) -> None:
    _, plant = make_plant(monkeypatch)
    today = NEXT_NIGHT.astimezone(TIMEZONE).date()

    def seed(count: int) -> None:
        start = OfficialScheduleMapping.objects.count()
        OfficialScheduleMapping.objects.bulk_create(
            OfficialScheduleMapping(
                plant=plant, starts_on=today - (i + 1) * DAY, ends_before=today - i * DAY
            )
            for i in range(start, start + count)
        )

    assert_scale_invariant(
        seed, lambda: enqueue_official_schedule_jobs(NEXT_NIGHT), small=30, large=300
    )


def test_an_already_scheduled_night_is_projected_at_its_exact_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, link = connected(monkeypatch)
    feed_id = link.metersubscription_set.get(active=True).collection_id
    scheduled = schedule_night(feed_id, NEXT_NIGHT)
    assert scheduled
    jobs = EpiasCollectionJob.objects.filter(requirement_id__in=scheduled)
    assert not jobs.exists()
    other = (feed_id + 1) % SWEEP_TURNS
    projected = enqueue_due_epias_jobs(now=NEXT_NIGHT, turn=other)
    assert projected == list(jobs.order_by("-target_date").values_list("pk", flat=True))
    assert len(projected) == len(scheduled)
    assert enqueue_due_epias_jobs(now=NEXT_NIGHT + timedelta(seconds=1), turn=other) == projected


def test_a_withdrawal_alone_reopens_an_already_planned_night(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, link = connected(monkeypatch)
    job = EpiasCollectionJob.objects.get(connection=link, target_date=NOW.date() - 20 * DAY)
    assert run_admitted_epias_job(job.pk, fetch=day_data, now=NOW)
    period = MeterPeriod.objects.get(period_start=job.target_date)
    assert period.latest_receipt
    edition = period.latest_receipt.edition
    assert edition
    other = (period.collection_id + 1) % SWEEP_TURNS
    planned = enqueue_due_epias_jobs(now=NEXT_NIGHT, turn=other)
    later = NEXT_NIGHT + timedelta(minutes=1)
    withdraw_meter_edition(
        system.admin.pk,
        edition_id=edition.pk,
        expected_content_sha256=edition.content_sha256,
        starts_at=edition.period_start,
        ends_at=edition.period_end,
        notice_reference="Withdraw one day",
        notice_sha256="a" * 64,
        reason="Meter correction",
        now=later,
    )
    period.refresh_from_db()
    assert period.coverage_state == "complete"
    jobs = enqueue_due_epias_jobs(now=later, turn=other)
    period.refresh_from_db()
    assert period.coverage_state == "withdrawn"
    repair = EpiasCollectionJob.objects.get(
        requirement__period=period, requirement__reason="repair"
    )
    assert jobs == [*planned, repair.pk]


def test_a_job_and_its_receipt_cannot_hide_a_gap_in_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, plant = make_plant(monkeypatch)
    end = NOW.date()
    mapping = OfficialScheduleMapping.objects.create(
        plant=plant, starts_on=end - 3 * DAY, ends_before=end
    )
    OfficialScheduleJob.objects.create(mapping=mapping, target_date=end - DAY, available_at=NOW)
    stored_snapshot(mapping, end - DAY, NOW)
    stored_snapshot(mapping, end - 3 * DAY, NOW)

    enqueue_official_schedule_jobs(NEXT_NIGHT)

    assert set(mapping.collection_jobs.values_list("target_date", flat=True)) == {
        end - DAY,
        end - 2 * DAY,
    }


def test_a_failed_night_decision_defers_only_its_feed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scheduler, "_deferrals", Deferrals(BACK_OFF))
    first, second = MeterCollection.objects.bulk_create(
        MeterCollection(
            provider_plant_id=i, eic=f"40X{i:013}", source_kind="realtime_generation", opened_at=NOW
        )
        for i in (1, 2)
    )
    for feed in (first, second):
        requirements.seed_collection(feed, NEXT_NIGHT)
    plan = requirements._night_plan

    def decide(feed: MeterCollection, *args: Any) -> object:
        if feed == first:
            raise ValueError
        return plan(feed, *args)

    nightly = MeterRequirement.objects.filter(reason="nightly")
    with monkeypatch.context() as patch:
        patch.setattr(requirements, "_night_plan", decide)
        with pytest.raises(ItemsFailedError):
            enqueue_due_epias_jobs(now=NEXT_NIGHT)
    assert nightly.filter(period__collection=second).exists()
    enqueue_due_epias_jobs(now=NEXT_NIGHT + timedelta(seconds=1))
    assert not nightly.filter(period__collection=first).exists()
    enqueue_due_epias_jobs(now=NEXT_NIGHT + BACK_OFF)
    assert nightly.filter(period__collection=first).exists()


def test_a_fault_left_open_on_a_reopened_feed_is_resolved_by_a_newer_edition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NEXT_NIGHT)
    feed = MeterCollection.objects.create(
        provider_plant_id=90000,
        eic="40X0000000000001",
        source_kind=EpiasSourceKind.SETTLEMENT_INJECTION,
        opened_at=NOW,
    )
    fault = MeterIncident.objects.create(
        collection=feed,
        fault_kind=Fault.OMITTED,
        required_edition=feed.public_scope_key,
        opened_at=NOW,
    )
    hold_directory((("Plant", "Unit", feed.eic.lower()),), DirectoryScope.SETTLEMENT)

    reconcile_market_directory(NEXT_NIGHT)

    fault.refresh_from_db()
    assert fault.resolved_at == NEXT_NIGHT


def test_midnight_queues_every_connected_feed_without_repeating_projection_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.support.meter_periods import Meter
    from tests.support.metering import connect
    from tests.support.trash_operations import sibling_plant

    system, _, first = connected(monkeypatch)
    links = [first]
    for index in range(1, 10):
        provider = Meter(realtime=700 + index, code=f"40X{index:013}")
        links.append(
            connect(sibling_plant(system), system.admin, provider, identity=provider.identity)
        )
    midnight = NEXT_NIGHT - timedelta(hours=3)
    older = EpiasCollectionJob.objects.filter(connection=first).earliest("target_date")
    missing = older.requirement_id
    older.delete()
    turn = (first.metersubscription_set.get().collection_id + 1) % SWEEP_TURNS
    with captured_statements() as statements:
        ids = enqueue_due_epias_jobs(now=midnight, turn=turn)
    jobs = EpiasCollectionJob.objects.filter(pk__in=ids)
    assert len(ids) == 7 * len(links)
    assert list(jobs.order_by("-target_date", "pk").values_list("pk", flat=True)) == ids
    assert list(jobs.order_by("pk").values_list("connection_id", flat=True)) == [
        link.pk for link in links for _ in range(7)
    ]
    assert EpiasCollectionJob.objects.filter(connection=first, requirement_id=missing).exists()
    assert len(statements) <= 32 * len(links)
