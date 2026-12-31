import json
from collections.abc import Callable
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import cast

import pytest
from django.contrib.auth.models import User
from django.db import connection, transaction
from django.db.models import QuerySet
from django.utils import timezone

from pyracast.accounts.acting import ActingRole
from pyracast.accounts.authorization import (
    ActedBy,
    Platform,
    lock_platform_operator,
    require_platform_admin,
)
from pyracast.epias import TIMEZONE, EpiasClient, EpiasDay, EpiasPlant, EpiasReading
from pyracast.errors import DomainError, ErrorCode
from pyracast.metering import market_calendar, requirements
from pyracast.metering.code_state import plant_code_state
from pyracast.metering.models import (
    EicVerification,
    EpiasCollectionJob,
    EpiasConnection,
    LookupOutcome,
    PlantCodeProposal,
    ProposalOrigin,
    ProposalResolution,
)
from pyracast.metering.operations import (
    VerifiedMeter,
    connect_epias,
    disconnect_epias,
    locked_connection,
    locked_metering_plant,
    locked_open_proposal,
    metering_configuration_is_current,
)
from pyracast.metering.plant_codes import _connect_proposal, connect_proposal
from pyracast.metering.requirements import schedule_night
from pyracast.metering.subscriptions import reconcile_projections
from pyracast.plants.models import Plant
from pyracast.plants.production import native_production_days
from tests.support.domain import NOW, System
from tests.support.market_directory import UNRELATED, check_proposal
from tests.support.meter_acquisition import Fetcher, run_meter_job
from tests.support.plant_operations import make_plant

PROVIDER_PLANT = EpiasPlant(7, "40X000000000001R", "Solar plant", "Solar")


NEXT_NIGHT = NOW + timedelta(hours=11)


def shorten_meter_history(patch: pytest.MonkeyPatch, *, days: int = 12, months: int = 3) -> None:
    """A connected plant asks for its last days and months instead of a quarter and a year."""

    def horizon(today: date, *, settlement: bool, first: date) -> tuple[tuple[date, date], ...]:
        if settlement:
            return market_calendar.completed_months(today, months)
        return tuple((day, day) for day in market_calendar.recent_days(today, days))

    patch.setattr(requirements, "horizon", horizon)


class FixtureClient:
    def __init__(self, action: Callable[[], None] = lambda: None) -> None:
        self.calls = 0
        self.action = action

    def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
        assert not connection.in_atomic_block
        self.calls += 1
        self.action()
        return (PROVIDER_PLANT,)

    def resolve_settlement_plant(self, eic: str) -> EpiasPlant | None:
        return None

    def list_settlement_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
        assert not connection.in_atomic_block
        return (UNRELATED,)

    def fetch_day(self, plant: EpiasPlant, day: date, *, deadline: float | None = None) -> EpiasDay:
        assert not connection.in_atomic_block
        return day_data(plant, day)


def day_data(plant: EpiasPlant, day: date) -> EpiasDay:
    timestamp = datetime.combine(day, datetime.min.time(), tzinfo=TIMEZONE)
    return EpiasDay(
        plant,
        day,
        tuple(
            EpiasReading(timestamp + timedelta(hours=i), f"{i:02}:00", Decimal("1.5"), None)
            for i in range(24)
        ),
        NOW,
        json.dumps({"items": [{"total": "1.5", "sun": None}]}),
    )


def connect(
    plant: Plant,
    actor: User,
    client: FixtureClient | EpiasClient | None = None,
    *,
    identity: EpiasPlant = PROVIDER_PLANT,
) -> EpiasConnection:
    require_platform_admin(actor)
    provider = client if client is not None else FixtureClient()
    assert identity.eic is not None
    selected = next(row for row in provider.list_plants() if row.id == identity.id)
    assert selected.eic == identity.eic
    settlement = provider.resolve_settlement_plant(identity.eic)
    meter = VerifiedMeter(
        identity.eic, selected.id, settlement.id if settlement else None, selected.name
    )
    with transaction.atomic():
        if lock_platform_operator(actor.pk) is None:
            require_platform_admin(User.objects.get(pk=actor.pk))
        locked = locked_metering_plant(plant.pk)
        if locked is None or not metering_configuration_is_current(locked):
            raise DomainError(ErrorCode.CONFIGURATION_UNAVAILABLE)
        existing = locked_connection(locked)
        now = timezone.now()
        open_proposal = locked_open_proposal(locked)
        if open_proposal is not None:
            EicVerification.objects.filter(lookup=open_proposal).delete()
            open_proposal.retired_at = now
            open_proposal.resolution = ProposalResolution.REPLACED
            open_proposal.save(update_fields=("retired_at", "resolution"))
        proposal = PlantCodeProposal.objects.create(
            plant=locked,
            eic=meter.eic,
            origin=ProposalOrigin.PLATFORM,
            proposed_by=actor,
            proposed_at=now,
            outcome=LookupOutcome.MATCHED,
            provider_plant_id=meter.provider_plant_id,
            settlement_plant_id=meter.settlement_plant_id,
            epias_name=meter.name or "Solar plant",
            offer_realtime_id=meter.provider_plant_id,
            offer_settlement_id=meter.settlement_plant_id,
            offer_registered_name=meter.name or "Solar plant",
            available_at=now,
            looked_up_at=now,
        )
        state = plant_code_state(locked)
        _connect_proposal(
            locked,
            existing,
            proposal,
            ActedBy(actor, ActingRole.PLATFORM),
            accepted_version=state.version,
        )
    return EpiasConnection.objects.get(plant=plant)


def disconnect(plant: Plant, actor: User) -> bool:
    require_platform_admin(actor)
    if not EpiasConnection.objects.filter(plant=plant).exists():
        return False
    return disconnect_epias(
        plant.pk,
        access=Platform(actor),
        expected_version=plant_code_state(plant).version,
    )


def verify_queued_meter(
    plant: Plant,
    actor: User,
    client: FixtureClient,
    *,
    provider_plant_id: int = PROVIDER_PLANT.id,
) -> None:
    assert PROVIDER_PLANT.eic is not None
    open_proposal = PlantCodeProposal.objects.open().filter(plant=plant).first()
    if (
        open_proposal is not None
        and open_proposal.outcome == LookupOutcome.PENDING
        and not open_proposal.manual_only
    ):
        open_proposal.outcome = LookupOutcome.NOT_FOUND
        open_proposal.looked_up_at = timezone.now()
        open_proposal.save(update_fields=("outcome", "looked_up_at"))
    state = plant_code_state(plant)
    connect_epias(
        plant.pk,
        access=Platform(actor),
        proposal_id=open_proposal.pk if open_proposal is not None else None,
        expected_version=state.version,
        provider_plant_id=provider_plant_id,
    )
    proposal = PlantCodeProposal.objects.open().filter(plant=plant).first()
    assert proposal is not None
    check_proposal(proposal.pk, client=cast(EpiasClient, client))
    proposal.refresh_from_db()
    if (
        proposal.retired_at is None
        and proposal.operator_verified
        and proposal.manual_error == ""
        and proposal.outcome == LookupOutcome.MATCHED
        and proposal.provider_plant_id == provider_plant_id
        and User.objects.filter(
            pk=actor.pk, is_active=True, is_staff=True, is_superuser=True
        ).exists()
        and Plant.objects.filter(
            pk=plant.pk,
            region__deleted_at__isnull=True,
            region__status="approved",
            current_configuration__isnull=False,
        ).exists()
    ):
        plant.refresh_from_db()
        next_state = plant_code_state(plant)
        connect_proposal(
            Platform(actor),
            plant.region.tenant_id,
            plant.region_id,
            plant.pk,
            proposal_id=proposal.pk,
            expected_version=next_state.version,
        )


def unconnected(
    monkeypatch: pytest.MonkeyPatch, *, mounting_type: str = "fixed"
) -> tuple[System, Plant]:
    monkeypatch.setattr("pyracast.metering.market_directory.get_epias_client", FixtureClient)
    return make_plant(monkeypatch, mounting_type=mounting_type)


def connected(
    monkeypatch: pytest.MonkeyPatch, *, mounting_type: str = "fixed"
) -> tuple[System, Plant, EpiasConnection]:
    system, plant = unconnected(monkeypatch, mounting_type=mounting_type)
    return system, plant, connect(plant, system.admin)


def allow_background_production(_job_id: int, _now: datetime) -> bool:
    return True


def run_admitted_epias_job(
    job_id: int, *, fetch: Fetcher | None = None, now: datetime | None = None
) -> bool:
    return run_meter_job(job_id, fetch=fetch, now=now, admit_background=allow_background_production)


def production_total(plant: Plant, day: date, now: datetime) -> float | None:
    return native_production_days(plant, day, day, now).days[0].total_mwh


def _jobs_of_the_night(
    linked: EpiasConnection, now: datetime, reasons: tuple[str, ...]
) -> list[int]:
    requirements: list[int] = []
    for subscription in linked.metersubscription_set.filter(active=True).order_by("collection_id"):
        requirements += schedule_night(subscription.collection_id, now)
        reconcile_projections(subscription.collection_id, now)
    return list(
        EpiasCollectionJob.objects.filter(
            connection=linked,
            connection_revision=linked.revision,
            requirement_id__in=requirements,
            requirement__reason__in=reasons,
        )
        .order_by("source_kind", "-target_date")
        .values_list("pk", flat=True)
    )


def night_jobs(linked: EpiasConnection, now: datetime) -> list[int]:
    return _jobs_of_the_night(linked, now, ("initial", "reopen", "nightly"))


def repair_jobs(linked: EpiasConnection, now: datetime) -> list[int]:
    return _jobs_of_the_night(linked, now, ("repair",))


def unfinished_jobs(linked: EpiasConnection) -> QuerySet[EpiasCollectionJob]:
    return EpiasCollectionJob.objects.filter(connection=linked, status__in=("pending", "running"))


def foreground_jobs_ready_at(
    linked: EpiasConnection, now: datetime
) -> QuerySet[EpiasCollectionJob]:
    jobs = EpiasCollectionJob.objects.filter(
        pk__in=night_jobs(linked, NEXT_NIGHT),
        background=False,
        target_date__lt=now.astimezone(TIMEZONE).date(),
    )
    from pyracast.metering.models import MeterRequirement

    MeterRequirement.objects.filter(pk__in=jobs.values("requirement_id")).update(
        available_at=now, retry_until=None
    )
    jobs.update(available_at=now, retry_until=None)
    return jobs.order_by("pk")
