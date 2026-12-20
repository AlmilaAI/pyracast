from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime

from django.core.exceptions import ValidationError
from django.db.models import QuerySet
from django.utils import timezone

from pyracast.accounts.authorization import WorkspaceAccess, authorize
from pyracast.db import read_snapshot
from pyracast.errors import UNEXPECTED, DomainError, ErrorCode
from pyracast.forecasts.faults import DamagedStoredDataError, log_fault, stored_data
from pyracast.forecasts.selection import RequestedMode
from pyracast.plants.forecasting import require_resolution, with_latest_known_configuration
from pyracast.plants.intervals import DEFAULT_FORECAST_INTERVAL_MINUTES, plant_forecast_interval
from pyracast.plants.issue_choice import Chosen, chosen_days
from pyracast.plants.issued_forecasts import retrospective_days
from pyracast.plants.method_outlook import method_outlook, retrospective_value
from pyracast.plants.models import Plant
from pyracast.plants.production import plant_today, production_total
from pyracast.regions.models import Region

FORECAST_DAYS = range(-366, 3)


def plant_outlook(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    *,
    target_date: date,
    resolution_minutes: int | None = None,
    forecast_id: int | None = None,
    mode: RequestedMode = "auto",
    prepare: Callable[[QuerySet[Plant], datetime], QuerySet[Plant]] | None = None,
    forecast_basis: Callable[[Chosen], Mapping[str, object] | None] | None = None,
    assumed_state: Callable[[Chosen], Mapping[str, object] | None] | None = None,
    readiness: Callable[[Plant, datetime], Sequence[object]] | None = None,
) -> dict[str, object]:
    with read_snapshot():
        authorize(access, tenant_id)
        region = (
            Region.objects.active().select_related("tenant").get(pk=region_id, tenant_id=tenant_id)
        )
        plants = Plant.objects.filter(pk=plant_id, region=region)
        plant = plants.get()
        plant.region = region
        now = timezone.now()
        today = plant_today(plant, now)
        if resolution_minutes is not None:
            require_resolution(resolution_minutes)
        requested = plant_forecast_interval(plant, resolution_minutes)
        if (target_date - today).days not in FORECAST_DAYS:
            raise DomainError(ErrorCode.DATE_OUT_OF_RANGE)
        if mode == "best" and target_date >= today:
            raise ValidationError({"selection_mode": [UNEXPECTED]})
        with stored_data("plant", plant.pk, target_date, "outlook"):
            selections = chosen_days(
                plant,
                target_date,
                target_date,
                now=now,
                production=lambda day: production_total(plant, day, now),
                mode=mode,
                forecast_id=forecast_id,
            )
            chosen = selections[target_date]
            if chosen.issue is None and target_date >= today and prepare is not None:
                plant = with_latest_known_configuration(prepare(plants, now), now).get()
            outlook = day_outlook(
                plant, target_date, now, resolution_minutes=requested, chosen=chosen
            )
            outlook.update(
                tenant_id=region.tenant_id,
                workspace_name=region.tenant.name,
                region_id=region.pk,
                plant_name=plant.name,
                forecast_basis=forecast_basis(chosen) if forecast_basis else None,
            )
            outlook["assumed_state"] = assumed_state(chosen) if assumed_state else None
            outlook["retrospective"] = None
            if (
                mode == "auto"
                and forecast_id is None
                and target_date < today
                and chosen.issue is None
            ):
                issue = retrospective_days(plant.pk, target_date, target_date, today).get(
                    target_date
                )
                if issue is not None:
                    try:
                        value = retrospective_value(issue, requested)
                        selected = Chosen(issue, None)
                        outlook["retrospective"] = {
                            **value,
                            "forecast_basis": forecast_basis(selected) if forecast_basis else None,
                            "assumed_state": assumed_state(selected) if assumed_state else None,
                        }
                    except DamagedStoredDataError as damage:
                        log_fault("plant", plant.pk, target_date, "retrospective", damage)
                    else:
                        outlook["unavailable_reason"] = "forecast_unavailable"
            if readiness is not None:
                outlook["forecast_reasons"] = (
                    readiness(plant, now)
                    if target_date >= today
                    and outlook["result"] is None
                    and outlook["retrospective"] is None
                    else ()
                )
            return outlook


def day_outlook(
    plant: Plant,
    target_date: date,
    now: datetime,
    *,
    resolution_minutes: int = DEFAULT_FORECAST_INTERVAL_MINUTES,
    chosen: Chosen,
) -> dict[str, object]:
    return method_outlook(
        plant,
        chosen.issue,
        target_date,
        now,
        resolution_minutes=resolution_minutes,
        past=target_date < plant_today(plant, now),
        selection=chosen.selection,
    )
