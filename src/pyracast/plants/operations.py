from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import Max
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext, gettext_lazy

from pyracast.accounts.acting import ActingRole
from pyracast.accounts.authorization import ActedBy, Platform, WorkspaceAccess, authorize_change
from pyracast.accounts.models import WorkspaceRole
from pyracast.connections.currency import binding_is_current, connection_is_authorized
from pyracast.eic import AcceptedEic, EicRefusal, RefusedEic, check_eic
from pyracast.errors import (
    NO_NEW_FORECAST_DATA,
    TECHNICAL_DETAILS_CHANGED,
    ConflictError,
    DomainError,
    ErrorCode,
)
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
)
from pyracast.plants.events import DisconnectCause, record_plant_event
from pyracast.plants.models import (
    COMPARED_CONFIGURATION_FIELDS,
    CalibrationRun,
    Plant,
    PlantConfiguration,
    PlantEventAction,
    PlantSubmission,
    ProductionObservation,
)
from pyracast.plants.parameters import (
    EIC_REFUSALS,
    PlantParameters,
    declaration,
    declared_parameters,
)

if TYPE_CHECKING:
    from pyracast.metering.models import EpiasConnection
from pyracast.regions.audit import record_audit
from pyracast.regions.models import AuditAction, Region, RegionStatus, approved_at_current_revision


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


def _save_configuration(
    actor: User, plant: Plant, region: Region, parameters: PlantParameters
) -> None:
    previous_configuration = plant.current_configuration_id
    _activate_configuration(actor, plant, region, parameters)
    _enqueue_initial_metering(plant, previous_configuration)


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


def _activate_configuration(
    actor: User, plant: Plant, region: Region, parameters: PlantParameters
) -> None:
    previous = None
    if plant.current_configuration_id is not None:
        previous = PlantConfiguration.objects.get(pk=plant.current_configuration_id)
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
        **parameters.declared(),
    )
    plant.current_configuration = configuration
    plant.save(update_fields=("current_configuration",))
    now = timezone.now()
    supersede_open_runs([plant.pk], SupersedeReason.CONFIGURATION_CHANGED, now)
    record_plant_event(
        plant_id=plant.pk,
        actor=actor,
        action=PlantEventAction.CONFIGURATION_CREATED,
        details={
            "configuration_id": configuration.pk,
            "changed_fields": _changed_fields(previous, configuration),
        },
    )


def _enqueue_initial_metering(plant: Plant, previous_configuration: int | None) -> None:
    from pyracast.metering.models import EpiasCollectionJob, EpiasConnection
    from pyracast.metering.scheduler import enqueue_initial_backfill

    if previous_configuration is not None:
        EpiasCollectionJob.supersede_configuration(previous_configuration)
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


def create_plant(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    parameters: PlantParameters,
    capacity: Values,
    *,
    eic_confirmed_as_registered: bool = False,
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
            eic_confirmed_as_registered=eic_confirmed_as_registered,
        )
        declare_capacity(
            actor,
            plant,
            region,
            capacity,
            parameters.production_start,
            origin=capacity_origin(access),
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
    eic_confirmed_as_registered: bool = False,
) -> bool:
    """`eic_confirmed_as_registered` is the platform administrator's word that a new code whose
    last character does not match is exactly as registered; it waives nothing else."""
    if eic_confirmed_as_registered and by.role is not ActingRole.PLATFORM:
        raise ValueError("Only the platform administrator confirms a plant code as registered.")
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
    previous_eic = current.eic if current is not None else ""
    confirmed = _require_acceptable_new_eic(
        previous_eic, parameters.eic, confirmed_as_registered=eic_confirmed_as_registered
    )
    if parameters.production_start > local_day(timezone.now(), region.timezone):
        raise DomainError(ErrorCode.INVALID_REQUEST, EARLIER_DAY, field="production_start")
    if earliest_day is not None and parameters.production_start > earliest_day:
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            gettext("Choose %(date)s or an earlier day.")
            % {"date": date_format(earliest_day, "j F Y")},
            field="production_start",
        )
    previous_revision = plant.parameters_revision
    changed = current != parameters
    manages_lookup = changed and (current is not None or bool(parameters.eic))
    held = _lock_code_change(plant, previous_eic, parameters.eic) if manages_lookup else None
    _rename(actor, plant, region, parameters.name)
    activated = False
    if current is None or current.declared() != parameters.declared() or rebound:
        if approved:
            _activate_configuration(actor, plant, region, parameters)
            activated = True
        else:
            _submit(actor, plant, parameters, eic_confirmed_as_registered=confirmed)
    if current is not None and changed:
        plant.parameters_revision += 1
        plant.save(update_fields=("parameters_revision",))
    if manages_lookup:
        _record_code_change(by, plant, held, previous_eic, parameters.eic, previous_revision)
    if activated:
        _enqueue_initial_metering(plant, configuration.pk if configuration is not None else None)
    return True


def _lock_code_change(plant: Plant, previous_eic: str, new_eic: str) -> EpiasConnection | None:
    from pyracast.metering.models import EicLookup, EpiasConnection

    held_eic = EpiasConnection.objects.filter(plant=plant).values_list("eic", flat=True).first()
    EicLookup.lock_codes(previous_eic, new_eic, held_eic or "")
    if held_eic is not None:
        return EpiasConnection.objects.select_for_update().get(plant=plant)
    return None


def _record_code_change(
    by: ActedBy,
    plant: Plant,
    held: EpiasConnection | None,
    previous_eic: str,
    new_eic: str,
    previous_revision: int,
) -> None:
    from pyracast.metering.models import EicLookup

    if held is not None and previous_eic != new_eic and held.eic != new_eic:
        held.release_declaration(
            by=by,
            cause=(DisconnectCause.PLANT_CODE_CHANGED if new_eic else DisconnectCause.CODE_REMOVED),
        )
    EicLookup.record_declaration(plant.pk, previous_revision, plant.parameters_revision, new_eic)


def _require_acceptable_new_eic(previous: str, eic: str, *, confirmed_as_registered: bool) -> bool:
    """True only when the platform administrator's confirmation let a mistyped-looking new code
    through. A blank or unchanged code is never checked, so a stored code never blocks a save."""
    if not eic or eic == previous:
        return False
    match check_eic(eic):
        case AcceptedEic():
            return False
        case RefusedEic(reason=EicRefusal.MISTYPED) if confirmed_as_registered:
            return True
        case refused:
            raise DomainError(ErrorCode.INVALID_REQUEST, EIC_REFUSALS[refused.reason], field="eic")


def _submit(
    actor: User, plant: Plant, parameters: PlantParameters, *, eic_confirmed_as_registered: bool
) -> None:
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
        details={"eic_confirmed_as_registered": eic_confirmed_as_registered},
    )


def activate_submitted_plants(actor: User, region: Region) -> None:
    for plant in (
        Plant.objects.select_for_update(of=("self",))
        .select_related("submission", "current_configuration")
        .filter(region=region)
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
        _save_configuration(actor, plant, region, parameters)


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
                configuration=configuration, created_at__lte=now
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
