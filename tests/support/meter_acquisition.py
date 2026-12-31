from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from datetime import date, datetime

import pytest
from django.utils import timezone

from pyracast.background.clock import Clock
from pyracast.epias import EpiasCall, EpiasDay, EpiasPlant
from pyracast.metering import acquisition, period_store
from pyracast.metering.acquisition import Claim, claim_requirement
from pyracast.metering.jobs import run_epias_job as project
from pyracast.metering.models import EpiasCollectionJob, MeterRequirement
from pyracast.metering.period_store import Receipt
from pyracast.plants.past_start import learning_start

type Fetcher = Callable[[EpiasPlant, date], EpiasDay]
type ProductionAdmission = Callable[[int, datetime], bool]


@dataclass
class MemoryPeriods:
    receipts: dict[tuple[int, int], Receipt] = field(default_factory=dict)

    def held(self, requirement: MeterRequirement) -> Receipt | None:
        return self.receipts.get((requirement.pk, requirement.generation))

    def retain(self, requirement: MeterRequirement, receipt: Receipt) -> None:
        key = requirement.pk, requirement.generation
        assert self.receipts.setdefault(key, receipt) == receipt


def install_store(monkeypatch: pytest.MonkeyPatch) -> MemoryPeriods:
    store = MemoryPeriods()
    monkeypatch.setattr(period_store, "store", store)
    return store


def ready_projection(
    store: MemoryPeriods,
    job: EpiasCollectionJob,
    answer: EpiasDay,
    now: datetime,
    *,
    competing: Collection[tuple[str, int]],
    expect_next: tuple[str, int] | None,
) -> None:
    from tests.support.job_states import complete_meter_requirement

    req = job.requirement
    assert req is not None
    req = complete_meter_requirement(
        req,
        now=now,
        fetch=lambda *_: answer,
        competing=competing,
        expect_next=expect_next,
        extra_live_due=lambda *_: False,
    )
    if store.held(req) is None:
        store.retain(req, Receipt(answer, now))


def claim_market_job(
    job_id: int, now: datetime, *, admit_background: ProductionAdmission | None = None
) -> Claim | None:
    del admit_background
    clock = Clock(now)
    identifier = (
        EpiasCollectionJob.objects.filter(pk=job_id)
        .values_list("requirement_id", flat=True)
        .first()
    )
    return claim_requirement(identifier, clock) if identifier else None


def run_meter_job(
    job_id: int,
    *,
    fetch: Fetcher | None = None,
    now: datetime | None = None,
    admit_background: ProductionAdmission | None = None,
) -> bool:
    at = now or timezone.now()
    job = EpiasCollectionJob.objects.select_related("requirement").filter(pk=job_id).first()
    if job is None:
        return False
    req = job.requirement
    if req is None:
        return project(job_id, now=at)
    clock = Clock(at)
    with pytest.MonkeyPatch.context() as patch:
        if period_store.store is None:
            install_store(patch)
        if fetch is not None:
            patch.setattr(acquisition, "get_epias_client", lambda: FixtureMeter(fetch))
        if not req.background or admit_background is None or admit_background(req.pk, at):
            acquisition.acquire_meter_period(req.pk, now=at)
        return project(job_id, now=clock.now())


@dataclass
class FixtureMeter:
    fetch: Fetcher

    def fetch_day(self, plant: EpiasPlant, day: date, *, deadline: float) -> EpiasDay:
        from pyracast.epias import SendEvent, _before

        _before(deadline, send=SendEvent(EpiasCall.REALTIME_GENERATION, 1))
        return self.fetch(plant, day)

    def fetch_settlement(
        self, plant: EpiasPlant, day: date, end: date, *, deadline: float, whole: bool = False
    ) -> EpiasDay:
        from pyracast.epias import SendEvent, _before

        _before(deadline, send=SendEvent(EpiasCall.SETTLEMENT_INJECTION, 1))
        return self.fetch(plant, day)


def bind_projection(
    job: EpiasCollectionJob,
    *,
    answered: bool = False,
    reason: str = "nightly",
    check_key: str | None = None,
    competing: Collection[tuple[str, int]] = (),
    expect_next: tuple[str, int] | None = None,
) -> MeterRequirement:
    from pyracast.epias import TIMEZONE
    from pyracast.metering.market_calendar import entry_floor
    from pyracast.metering.meter_periods import meter_period_start
    from pyracast.metering.models import MeterCollection, MeterPeriod, MeterSubscription
    from tests.support.job_states import complete_meter_requirement

    link = job.connection
    at = job.scheduled_for
    kind = job.source_kind
    day = at.astimezone(TIMEZONE).date()
    feed, _ = MeterCollection.objects.get_or_create(
        eic=link.eic,
        provider_plant_id=job.provider_plant["id"],
        source_kind=kind,
        defaults={"opened_at": at},
    )
    sub, _ = MeterSubscription.objects.get_or_create(
        connection=link,
        source_kind=kind,
        meter_period_start=meter_period_start(link),
        defaults={
            "plant_id": link.plant_id,
            "collection": feed,
            "entered_at": at,
            "entry_market_day": day,
            "entry_floor_day": entry_floor(
                day, settlement=kind == "settlement_injection", first=learning_start()
            ),
        },
    )
    assert sub.collection_id == feed.pk
    period, _ = MeterPeriod.objects.get_or_create(
        collection=feed,
        period_start=job.target_date,
        period_end=job.period_end_day or job.target_date,
    )
    req = MeterRequirement.objects.create(
        period=period,
        scheduled_for=at,
        available_at=at,
        reason=reason,
        check_key=check_key or f"{reason}:{day}:{period.meterrequirement_set.count()}",
    )
    job.requirement = req
    job.subscription = sub
    job.save(update_fields=("subscription", "requirement"))
    if answered:
        req = complete_meter_requirement(
            req,
            now=at,
            competing=competing,
            expect_next=expect_next,
            extra_live_due=lambda *_: False,
        )
    return req
