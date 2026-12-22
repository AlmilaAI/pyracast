from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import Max, Min
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext, gettext_lazy

from pyracast.accounts.authorization import ActedBy, Platform, WorkspaceAccess, authorize_change
from pyracast.accounts.models import WorkspaceRole
from pyracast.connections.currency import binding_is_current, connection_is_authorized
from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.errors import (
    NO_NEW_FORECAST_DATA,
    TECHNICAL_DETAILS_CHANGED,
    ConflictError,
    DomainError,
    ErrorCode,
)
from pyracast.irradiance import local_day_bounds
from pyracast.plants.calibration_runs import (
    OPEN_STATUSES,
    SupersedeReason,
    create_run,
    current_activation,
    pin_inputs,
    supersede_open_runs,
)
from pyracast.plants.capacity import (
    EARLIER_DAY,
    Values,
    capacity_origin,
    capacity_rows,
    current_capacity,
    declare_capacity,
    first_capacity_day,
    in_force,
    limit_changes,
    local_day,
    with_latest_capacity,
)
from pyracast.plants.events import record_plant_event
from pyracast.plants.intervals import require_forecast_interval
from pyracast.plants.measurements import unbound_observation_floor
from pyracast.plants.models import (
    COMPARED_CONFIGURATION_FIELDS,
    CalibrationRun,
    Plant,
    PlantConfiguration,
    PlantEventAction,
    PlantSubmission,
    ProductionObservation,
    wake_forecast_updates,
)
from pyracast.plants.observations import manual_observation_scope
from pyracast.plants.parameters import (
    PlantParameters,
    declaration,
    declared_parameters,
)
from pyracast.plants.regime import (
    InitialRegime,
    declare_initial_regime,
    regime_origin,
    with_latest_regime,
)
from pyracast.plants.stop_checks import stop_evidence_changed
from pyracast.regions.audit import record_audit
from pyracast.regions.models import AuditAction, Region, RegionStatus, approved_at_current_revision


class _Unset:
    pass


_UNSET = _Unset()


class StaleParametersError(ConflictError):
    def __init__(self, current: Plant) -> None:
        super().__init__(ErrorCode.PLANT_PARAMETERS_CHANGED)
        self.current = current


def configuration_is_current(configuration: PlantConfiguration) -> bool:
    return (
        Plant.objects.active()
        .filter(
            approved_at_current_revision("region__"),
            pk=configuration.plant_id,
            current_configuration_id=configuration.pk,
            region_id=configuration.region_id,
            region__approved_revision=configuration.region_revision,
        )
        .exists()
    )


def provider_configuration_is_current(configuration: PlantConfiguration) -> bool:
    binding = configuration.binding
    return (
        binding is not None
        and configuration_is_current(configuration)
        and binding_is_current(binding)
    )


class PlantEditBlock(models.TextChoices):
    SUSPENDED = "suspended"


EDIT_BLOCK_MESSAGES = {
    PlantEditBlock.SUSPENDED: gettext_lazy(
        "Pyracast suspended this plant, so its technical details cannot be changed."
    ),
}


def plant_edit_block(region: Region) -> PlantEditBlock | None:
    return PlantEditBlock.SUSPENDED if region.status == RegionStatus.SUSPENDED else None


def current_configuration(plant: Plant) -> PlantConfiguration:
    if plant.current_configuration_id is None:
        raise DomainError(ErrorCode.CONFIGURATION_UNAVAILABLE)
    configuration = PlantConfiguration.objects.select_related("binding__provider_account").get(
        pk=plant.current_configuration_id, plant=plant
    )
    if not provider_configuration_is_current(configuration):
        binding = configuration.binding
        blocked = binding is None or not connection_is_authorized(binding)
        raise DomainError(
            ErrorCode.CONFIGURATION_CHANGED, NO_NEW_FORECAST_DATA if blocked else None
        )
    return configuration


def _changed_fields(
    previous: PlantConfiguration | None, configuration: PlantConfiguration
) -> list[str]:
    attributes = {
        field.name: field.attname
        for field in PlantConfiguration._meta.concrete_fields
        if field.name in COMPARED_CONFIGURATION_FIELDS
    }
    return [
        name
        for name, attribute in attributes.items()
        if previous is None or getattr(previous, attribute) != getattr(configuration, attribute)
    ]


def activate_configuration(
    actor: User,
    plant: Plant,
    region: Region,
    parameters: PlantParameters,
    *,
    eic: str | None = None,
    code_run: int | None = None,
    event_actor: User | _Unset | None = _UNSET,
) -> PlantConfiguration:
    previous = None
    if plant.current_configuration_id is not None:
        previous = PlantConfiguration.objects.get(pk=plant.current_configuration_id)
    resolved_eic = eic if eic is not None else (previous.eic if previous is not None else "")
    resolved_run = (
        code_run if code_run is not None else (previous.code_run if previous is not None else 0)
    )
    configuration = PlantConfiguration.objects.create(
        plant=plant,
        region=region,
        revision=1 if previous is None else previous.revision + 1,
        region_revision=region.revision,
        latitude=region.latitude,
        longitude=region.longitude,
        timezone=region.timezone,
        binding_id=region.approved_binding_id,
        created_by=actor,
        eic=resolved_eic,
        code_run=resolved_run,
        **parameters.declared(),
    )
    plant.current_configuration = configuration
    plant.save(update_fields=("current_configuration",))
    now = timezone.now()
    if previous is not None and (previous.latitude, previous.longitude) != (
        configuration.latitude,
        configuration.longitude,
    ):
        _judge_stops_by_the_light_of_the_new_place(plant.pk, now)
    supersede_open_runs([plant.pk], SupersedeReason.CONFIGURATION_CHANGED, now)
    wake_forecast_updates(region.pk, now)
    recorded_actor = actor if isinstance(event_actor, _Unset) else event_actor
    record_plant_event(
        plant_id=plant.pk,
        actor=recorded_actor,
        action=PlantEventAction.CONFIGURATION_CREATED,
        details={
            "configuration_id": configuration.pk,
            "changed_fields": _changed_fields(previous, configuration),
        },
    )
    return configuration


def _judge_stops_by_the_light_of_the_new_place(plant_id: int, now: datetime) -> None:
    if (first := _first_reading(plant_id)) is not None:
        stop_evidence_changed(plant_id, first, now)


def _first_reading(plant_id: int) -> datetime | None:
    from pyracast.metering.models import EpiasSnapshot, carries_reading

    metered = (
        EpiasSnapshot.objects.filter(carries_reading(), connection__plant_id=plant_id)
        .order_by("target_date")
        .values_list("target_date", flat=True)
        .first()
    )
    entered = ProductionObservation.objects.filter(plant_id=plant_id).aggregate(
        first=Min("starts_at")
    )["first"]
    starts = [entered, local_day_bounds(metered, MARKET_ZONE.key)[0] if metered else None]
    return min((start for start in starts if start is not None), default=None)


def _enqueue_initial_metering(plant: Plant, previous_configuration: int | None) -> None:
    from pyracast.metering.models import EpiasCollectionJob, EpiasConnection
    from pyracast.metering.scheduler import enqueue_initial_backfill, record_knowledge

    if previous_configuration is not None:
        EpiasCollectionJob.supersede_configuration(previous_configuration)
    else:
        record_knowledge(plant.pk)
    connection = EpiasConnection.objects.filter(plant=plant, enabled=True).first()
    if connection is not None:
        enqueue_initial_backfill(connection, timezone.now())


def _rename(actor: User, plant: Plant, region: Region, name: str) -> None:
    if plant.name == name:
        return
    record_plant_event(
        plant_id=plant.pk,
        actor=actor,
        action=PlantEventAction.PLANT_RENAMED,
        details={"old": plant.name, "new": name},
    )
    plant.name = name
    plant.save(update_fields=("name",))
    if region.name != name:
        region.name = name
        region.save(update_fields=("name",))
        record_audit(
            actor=actor, region=region, action=AuditAction.REGION_RENAMED, revision=region.revision
        )


def lock_plant_for_parameter_edit(plant_id: int, region: Region) -> Plant:
    return (
        Plant.objects.select_for_update(of=("self",))
        .select_related("submission", "current_configuration")
        .get(pk=plant_id, region=region)
    )


def set_plant_forecast_interval(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    interval_minutes: int,
) -> Plant:
    require_forecast_interval(interval_minutes)
    with transaction.atomic():
        actor = authorize_change(access, tenant_id, role=WorkspaceRole.ADMIN).user
        region = Region.objects.active().select_for_update().get(pk=region_id, tenant_id=tenant_id)
        if block := plant_edit_block(region):
            raise DomainError(ErrorCode.PLANT_EDIT_BLOCKED, EDIT_BLOCK_MESSAGES[block])
        plant = lock_plant_for_parameter_edit(plant_id, region)
        if plant.forecast_interval_minutes != interval_minutes:
            previous = plant.forecast_interval_minutes
            plant.forecast_interval_minutes = interval_minutes
            plant.save(update_fields=("forecast_interval_minutes",))
            record_plant_event(
                PlantEventAction.FORECAST_INTERVAL_CHANGED,
                plant_id=plant.pk,
                actor=actor,
                details={
                    "previous_minutes": previous,
                    "forecast_interval_minutes": interval_minutes,
                },
            )
        return (
            with_latest_regime(with_latest_capacity(Plant.objects.filter(pk=plant.pk)))
            .select_related("current_configuration", "submission", "region", "epiasconnection")
            .get()
        )


def create_plant(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    parameters: PlantParameters,
    capacity: Values,
    *,
    regime: InitialRegime | None = None,
) -> Plant:
    with transaction.atomic():
        actor = authorize_change(access, tenant_id, role=WorkspaceRole.ADMIN).user
        region = Region.objects.active().select_for_update().get(pk=region_id, tenant_id=tenant_id)
        if Plant.objects.filter(region=region).exists():
            raise DomainError(ErrorCode.LOCATION_ALREADY_HAS_PLANT)
        plant = Plant.objects.create(region=region, name=parameters.name)
        save_locked_plant_parameters(
            ActedBy.of(access),
            plant,
            region,
            parameters,
            expected_revision=None,
            earliest_day=None,
        )
        declare_capacity(
            actor,
            plant,
            region,
            capacity,
            parameters.production_start,
            origin=capacity_origin(access),
        )
        if regime is not None:
            declare_initial_regime(
                actor,
                plant,
                region,
                regime,
                parameters.production_start,
                origin=regime_origin(access),
            )
        return plant


def revise_plant(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    parameters: PlantParameters,
    *,
    expected_revision: int | None = None,
) -> Plant:
    """`expected_revision` is the parameter revision the change was made from; a different
    change saved since then refuses it. None overwrites, as the operator command does unless
    it is given a revision."""
    return revise_plant_outcome(
        access, tenant_id, region_id, plant_id, parameters, expected_revision=expected_revision
    ).plant


@dataclass(frozen=True)
class PlantRevision:
    """`before` is the parameters revision the save started from under the plant's lock."""

    plant: Plant
    before: int
    changed: bool


def revise_plant_outcome(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    parameters: PlantParameters,
    *,
    expected_revision: int | None = None,
) -> PlantRevision:
    with transaction.atomic():
        authorize_change(access, tenant_id, role=WorkspaceRole.ADMIN)
        region = Region.objects.active().select_for_update().get(pk=region_id, tenant_id=tenant_id)
        plant = lock_plant_for_parameter_edit(plant_id, region)
        before = plant.parameters_revision
        changed = save_locked_plant_parameters(
            ActedBy.of(access),
            plant,
            region,
            parameters,
            expected_revision,
            earliest_day=first_capacity_day(plant.pk),
        )
        return PlantRevision(plant, before, changed)


def save_locked_plant_parameters(
    by: ActedBy,
    plant: Plant,
    region: Region,
    parameters: PlantParameters,
    expected_revision: int | None,
    *,
    earliest_day: date | None,
) -> bool:
    if block := plant_edit_block(region):
        raise DomainError(ErrorCode.PLANT_EDIT_BLOCKED, EDIT_BLOCK_MESSAGES[block])
    actor = by.person
    current = declared_parameters(plant)
    configuration = plant.current_configuration
    approved = (
        region.status == RegionStatus.APPROVED and region.approved_revision == region.revision
    )
    rebound = approved and (
        configuration is None or configuration.region_revision != region.approved_revision
    )
    if current == parameters and not rebound:
        return False
    if current != parameters and expected_revision not in (None, plant.parameters_revision):
        raise StaleParametersError(plant)
    if parameters.production_start > local_day(timezone.now(), region.timezone):
        raise DomainError(ErrorCode.INVALID_REQUEST, EARLIER_DAY, field="production_start")
    if earliest_day is not None and parameters.production_start > earliest_day:
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            gettext("Choose %(date)s or an earlier day.")
            % {"date": date_format(earliest_day, "j F Y")},
            field="production_start",
        )
    changed = current != parameters
    _rename(actor, plant, region, parameters.name)
    activated = False
    if current is None or current.declared() != parameters.declared() or rebound:
        if approved:
            activate_configuration(actor, plant, region, parameters)
            activated = True
        else:
            _submit(actor, plant, parameters)
    if current is not None and changed:
        plant.parameters_revision += 1
        plant.save(update_fields=("parameters_revision",))
    if activated:
        _enqueue_initial_metering(plant, configuration.pk if configuration is not None else None)
    return True


def _submit(actor: User, plant: Plant, parameters: PlantParameters) -> None:
    """Records the declaration for the plant's review; approval activates it."""
    plant.submission, _ = PlantSubmission.objects.update_or_create(
        plant=plant,
        defaults={
            **parameters.declared(),
            "submitted_by": actor,
            "base_configuration_id": plant.current_configuration_id,
        },
    )
    record_plant_event(
        plant_id=plant.pk,
        actor=actor,
        action=PlantEventAction.SUBMISSION_SAVED,
        details={},
    )


def set_region_metering(region_id: int, *, suspended: bool = False) -> None:
    from pyracast.metering.scheduler import ensure_region_metering

    ensure_region_metering(region_id, timezone.now(), suspended=suspended)


def activate_submitted_plants(actor: User, region: Region) -> None:
    from pyracast.metering.models import EpiasCollectionJob
    from pyracast.metering.scheduler import record_knowledge

    for plant in (
        Plant.objects.select_for_update(of=("self",))
        .select_related("submission", "current_configuration")
        .filter(region=region)
        .order_by("pk")
    ):
        record = declaration(plant)
        if record is None:
            raise DomainError(ErrorCode.PLANT_SUBMISSION_REQUIRED)
        if (
            isinstance(record, PlantConfiguration)
            and record.region_revision == region.approved_revision
        ):
            continue
        parameters = PlantParameters.of(plant.name, record)
        previous = plant.current_configuration_id
        activate_configuration(actor, plant, region, parameters)
        if previous:
            EpiasCollectionJob.supersede_configuration(previous)
        else:
            record_knowledge(plant.pk)
    set_region_metering(region.pk)


def request_calibration(
    access: Platform,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    *,
    configuration_id: int,
    start_date: date,
    end_date: date,
) -> CalibrationRun:
    with transaction.atomic():
        actor = authorize_change(access, tenant_id).user
        region = Region.objects.active().select_for_update().get(pk=region_id, tenant_id=tenant_id)
        plant = Plant.objects.select_for_update().get(pk=plant_id, region=region)
        configuration = current_configuration(plant)
        now = timezone.now()
        if configuration_id != configuration.pk:
            raise ValidationError(TECHNICAL_DETAILS_CHANGED)
        if (
            not 7 <= (end_date - start_date).days + 1 <= 90
            or end_date >= now.astimezone(ZoneInfo(configuration.timezone)).date()
        ):
            raise ValidationError(
                gettext("Choose a period of 7 to 90 days that ends before today.")
            )
        capacity = current_capacity(plant.pk)
        row = in_force(
            limit_changes(capacity_rows(capacity)), local_day(now, configuration.timezone)
        )
        if row is None:
            raise DomainError(ErrorCode.CONFIGURATION_UNAVAILABLE)
        if start_date < row.first_day:
            raise ValidationError(
                gettext("Choose a period that starts on %(date)s or later.")
                % {"date": row.first_day.isoformat()}
            )
        pending = CalibrationRun.objects.filter(plant=plant, status__in=OPEN_STATUSES).first()
        if pending is not None:
            if (pending.configuration_id, pending.window_start, pending.window_end) == (
                configuration.pk,
                start_date,
                end_date,
            ):
                return pending
            raise ValidationError(gettext("A calibration is already queued or being calculated."))
        watermark = (
            ProductionObservation.objects.filter(
                manual_observation_scope(
                    plant.pk,
                    configuration.measurement_basis,
                    configuration.code_run,
                    unbound_floor=unbound_observation_floor(plant.pk, now),
                ),
                created_at__lte=now,
            ).aggregate(last=Max("pk"))["last"]
            or 0
        )
        return create_run(
            plant,
            configuration,
            pin_inputs(configuration, start_date, end_date, now, watermark),
            capacity=capacity,
            comparison=current_activation(plant, configuration),
            requested_by=actor,
        )
