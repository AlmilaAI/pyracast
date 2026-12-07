from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Literal, TypedDict

from django.contrib.auth.models import User
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext

from pyracast.accounts.authorization import WorkspaceAccess, authorize_change
from pyracast.accounts.models import WorkspaceRole
from pyracast.errors import ConflictError, DomainError, ErrorCode
from pyracast.irradiance import local_day_bounds
from pyracast.plants.models import (
    Plant,
    PlantProductionPlan,
    PlantProductionPlanHour,
    ProductionPlanSource,
)
from pyracast.regions.models import Region


@dataclass(frozen=True, slots=True)
class PlanHourInput:
    starts_at: datetime
    energy_mwh: Decimal
    shortfall_cost_per_mwh: Decimal | None = None
    surplus_cost_per_mwh: Decimal | None = None
    currency: str | None = None


@dataclass(frozen=True, slots=True)
class PlanInput:
    target_date: date
    decision_at: datetime
    measurement_basis: str
    source_version: str
    hours: Sequence[PlanHourInput]


class PlanImportResult(TypedDict):
    plans_recorded: int
    plans_enriched: int
    plans_unchanged: int


HOUR = timedelta(hours=1)


def import_production_plans(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    plans: Sequence[PlanInput],
) -> PlanImportResult:
    counts: PlanImportResult = {"plans_recorded": 0, "plans_enriched": 0, "plans_unchanged": 0}
    with transaction.atomic():
        actor = authorize_change(access, tenant_id, role=WorkspaceRole.ADMIN).user
        region = Region.objects.active().select_for_update().get(pk=region_id, tenant_id=tenant_id)
        plant = Plant.objects.select_for_update().get(pk=plant_id, region=region)
        now = timezone.now()
        for index, plan in enumerate(plans):
            _validate_timestamps(plan, region.timezone, now, index)
            outcome = _record_plan(plant, plan, actor, now, index)
            counts[outcome] += 1
    return counts


def _validate_timestamps(plan: PlanInput, zone: str, now: datetime, index: int) -> None:
    try:
        start, end = local_day_bounds(plan.target_date, zone)
    except (ValueError, OverflowError) as error:
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            gettext("Enter a delivery date that exists in the plant's time zone."),
            field=f"plans.{index}.target_date",
        ) from error
    if plan.decision_at > now or plan.decision_at > start:
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            gettext("Enter a past decision time at or before the start of the delivery day."),
            field=f"plans.{index}.decision_at",
        )
    for hour_index, hour in enumerate(plan.hours):
        instant = hour.starts_at.astimezone(UTC)
        if not start <= instant <= end - HOUR or (instant - start) % HOUR:
            raise DomainError(
                ErrorCode.INVALID_REQUEST,
                gettext("Enter the start of a whole hour within the delivery day."),
                field=f"plans.{index}.hours.{hour_index}.starts_at",
            )


def _record_plan(
    plant: Plant, data: PlanInput, actor: User, now: datetime, index: int
) -> Literal["plans_recorded", "plans_enriched", "plans_unchanged"]:
    plan, created = PlantProductionPlan.objects.get_or_create(
        plant=plant,
        target_date=data.target_date,
        decision_at=data.decision_at,
        defaults={
            "measurement_basis": data.measurement_basis,
            "source": ProductionPlanSource.COMPANY,
            "source_version": data.source_version,
            "recorded_by": actor,
        },
    )
    if created:
        PlantProductionPlanHour.objects.bulk_create(
            [
                PlantProductionPlanHour(
                    plan=plan,
                    starts_at=hour.starts_at,
                    energy_mwh=hour.energy_mwh,
                    shortfall_cost_per_mwh=hour.shortfall_cost_per_mwh,
                    surplus_cost_per_mwh=hour.surplus_cost_per_mwh,
                    currency=hour.currency,
                    cost_recorded_at=now if hour.currency is not None else None,
                    cost_recorded_by=actor if hour.currency is not None else None,
                )
                for hour in data.hours
            ]
        )
        return "plans_recorded"
    if (
        plan.measurement_basis != data.measurement_basis
        or plan.source != ProductionPlanSource.COMPANY
        or plan.source_version != data.source_version
    ):
        raise ConflictError(ErrorCode.PRODUCTION_PLAN_CONFLICT, field=f"plans.{index}")

    existing = {hour.starts_at: hour for hour in PlantProductionPlanHour.objects.filter(plan=plan)}
    if {hour.starts_at for hour in data.hours} != existing.keys():
        raise ConflictError(ErrorCode.PRODUCTION_PLAN_CONFLICT, field=f"plans.{index}.hours")

    enriched = []
    for hour_index, hour in enumerate(data.hours):
        saved = existing[hour.starts_at]
        if saved.energy_mwh != hour.energy_mwh:
            raise ConflictError(
                ErrorCode.PRODUCTION_PLAN_CONFLICT,
                field=f"plans.{index}.hours.{hour_index}.energy_mwh",
            )
        if hour.currency is None:
            continue
        if saved.currency is None:
            saved.currency = hour.currency
            saved.shortfall_cost_per_mwh = hour.shortfall_cost_per_mwh
            saved.surplus_cost_per_mwh = hour.surplus_cost_per_mwh
            saved.cost_recorded_at = now
            saved.cost_recorded_by = actor
            enriched.append(saved)
        elif (
            saved.currency != hour.currency
            or saved.shortfall_cost_per_mwh != hour.shortfall_cost_per_mwh
            or saved.surplus_cost_per_mwh != hour.surplus_cost_per_mwh
        ):
            raise ConflictError(
                ErrorCode.PRODUCTION_PLAN_CONFLICT, field=f"plans.{index}.hours.{hour_index}"
            )
    if not enriched:
        return "plans_unchanged"
    PlantProductionPlanHour.objects.bulk_update(
        enriched,
        (
            "currency",
            "shortfall_cost_per_mwh",
            "surplus_cost_per_mwh",
            "cost_recorded_at",
            "cost_recorded_by",
        ),
    )
    return "plans_enriched"
