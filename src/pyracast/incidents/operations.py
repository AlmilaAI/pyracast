from datetime import datetime
from math import isfinite
from typing import Any
from uuid import UUID

from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from pyracast.accounts.authorization import WorkspaceAccess, authorize_change
from pyracast.accounts.models import WorkspaceRole
from pyracast.errors import UNEXPECTED, ConflictError, DomainError, ErrorCode
from pyracast.incidents.models import (
    CREATE_KEY_FIELDS,
    IncidentKind,
    IncidentRevision,
    PlantIncident,
)
from pyracast.plants.capacity import Row, capacity_rows, current_capacity, in_force, local_day
from pyracast.plants.incident_policy import incident_period
from pyracast.plants.models import Plant, PlantConfiguration
from pyracast.plants.preparation import incidents_changed
from pyracast.regions.models import Region


class StaleIncidentError(ConflictError):
    def __init__(self, current: PlantIncident) -> None:
        super().__init__(ErrorCode.INCIDENT_REVISION_CHANGED)
        self.current = current


def _snapshot(row: PlantIncident) -> dict[str, object]:
    return {
        "kind": row.kind,
        "title": row.title,
        "notes": row.notes,
        "starts_at": row.starts_at.isoformat(),
        "ends_at": row.ends_at.isoformat() if row.ends_at else None,
        "available_dc_mw": row.available_dc_mw,
        "available_inverter_mw": row.available_inverter_mw,
        "available_export_mw": row.available_export_mw,
        "declared_configuration_id": row.declared_configuration_id,
        "declared_dc_mw": row.declared_dc_mw,
        "cancelled_at": row.cancelled_at.isoformat() if row.cancelled_at else None,
    }


def lock_incident_plant(
    tenant_id: int, region_id: int, plant_id: int, *, lock: bool = True
) -> Plant:
    regions = Region.objects.active()
    plants = Plant.objects.select_related("current_configuration")
    if lock:
        regions = regions.select_for_update()
        plants = plants.select_for_update(of=("self",))
    regions.get(pk=region_id, tenant_id=tenant_id)
    return plants.get(pk=plant_id, region_id=region_id)


def capacity_at_start(configuration: PlantConfiguration, start: datetime) -> Row:
    rows = capacity_rows(current_capacity(configuration.plant_id))
    return in_force(rows, local_day(start, configuration.timezone)) or rows[0]


INCIDENT_VALUES = frozenset(
    {
        "kind",
        "title",
        "notes",
        "starts_at",
        "ends_at",
        "available_dc_mw",
        "available_inverter_mw",
        "available_export_mw",
    }
)


def _validate(values: dict[str, Any], configuration: PlantConfiguration, now: datetime) -> Row:
    if values.keys() != INCIDENT_VALUES:
        raise DomainError(ErrorCode.INVALID_REQUEST, UNEXPECTED)
    _validate_period(values["starts_at"], values["ends_at"], now)
    _validate_text(values)
    return _validate_capacity(values, configuration)


def _validate_period(start: datetime, end: datetime | None, now: datetime) -> None:
    if start.utcoffset() is None:
        raise DomainError(ErrorCode.INVALID_REQUEST, UNEXPECTED, field="starts_at")
    if start > now:
        raise DomainError(ErrorCode.INCIDENT_STARTS_IN_FUTURE, field="starts_at")
    if end is not None:
        _validate_end(start, end, now)


def _validate_text(values: dict[str, Any]) -> None:
    if values["kind"] not in IncidentKind.values:
        raise DomainError(ErrorCode.INVALID_REQUEST, UNEXPECTED, field="kind")
    title, notes = values["title"], values["notes"]
    if not isinstance(title, str) or not title.strip() or len(title) > 200:
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("Enter a title of at most 200 characters."),
            field="title",
        )
    if not isinstance(notes, str) or len(notes) > 2000:
        raise DomainError(
            ErrorCode.INVALID_REQUEST, _("Enter notes of at most 2,000 characters."), field="notes"
        )


def _validate_capacity(values: dict[str, Any], configuration: PlantConfiguration) -> Row:
    capacity = capacity_at_start(configuration, values["starts_at"])
    for field, baseline in (
        ("available_dc_mw", capacity.dc_capacity_mw),
        ("available_inverter_mw", configuration.inverter_capacity_mw),
        ("available_export_mw", capacity.export_limit_mw),
    ):
        value = values[field]
        if value is None:
            continue
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not isfinite(value)
            or value < 0
        ):
            raise DomainError(
                ErrorCode.INVALID_REQUEST,
                _("Enter zero or a positive number."),
                field=field,
            )
        if baseline is not None and value > baseline:
            raise DomainError(ErrorCode.INCIDENT_CAPACITY_EXCEEDED, field=field)
    return capacity


def _validate_end(start: datetime, end: datetime, now: datetime) -> None:
    if end.utcoffset() is None:
        raise DomainError(ErrorCode.INVALID_REQUEST, UNEXPECTED, field="ends_at")
    if end <= start:
        raise DomainError(ErrorCode.INCIDENT_ENDS_BEFORE_START, field="ends_at")
    if end > now:
        raise DomainError(ErrorCode.INCIDENT_ENDS_IN_FUTURE, field="ends_at")


def _write(row: PlantIncident, actor: User) -> PlantIncident:
    previous = (
        PlantIncident.objects.values_list("starts_at", "ends_at", "cancelled_at").get(
            pk=row.pk, plant_id=row.plant_id
        )
        if row.pk is not None
        else None
    )
    row.save()
    IncidentRevision.objects.create(
        incident=row, revision=row.revision, snapshot=_snapshot(row), actor=actor
    )
    before = incident_period(*previous) if previous is not None else None
    if before != incident_period(row.starts_at, row.ends_at, row.cancelled_at):
        incidents_changed(row.plant_id)
    return row


def _replay(
    actor: User, plant: Plant, key: UUID | None, values: dict[str, Any]
) -> PlantIncident | None:
    if key is None:
        return None
    asked = PlantIncident(plant=plant, created_by=actor, idempotency_key=key, **values)
    previous = PlantIncident.objects.filter(
        **{name: getattr(asked, name) for name in CREATE_KEY_FIELDS}
    ).first()
    if previous is None:
        return None
    created = previous.revisions.get(revision=1).snapshot
    if any(created[name] != value for name, value in _snapshot(asked).items() if name in values):
        raise ConflictError(ErrorCode.IDEMPOTENCY_KEY_REUSED)
    return previous


def _overlapping(
    plant: Plant, row: PlantIncident, values: dict[str, Any]
) -> QuerySet[PlantIncident]:
    others = PlantIncident.objects.filter(plant=plant, cancelled_at__isnull=True).exclude(pk=row.pk)
    if values["ends_at"] is not None:
        others = others.filter(starts_at__lt=values["ends_at"])
    return others.filter(Q(ends_at__isnull=True) | Q(ends_at__gt=values["starts_at"]))


def prepare_incident(
    actor: User,
    plant: Plant,
    *,
    incident_id: int | None = None,
    expected_revision: int | None = None,
    values: dict[str, Any],
    lock: bool = True,
) -> PlantIncident:
    if incident_id is None:
        configuration = plant.current_configuration
        if configuration is None:
            raise DomainError(ErrorCode.CONFIGURATION_UNAVAILABLE)
        row = PlantIncident(
            plant=plant,
            declared_configuration=configuration,
            created_by=actor,
            updated_by=actor,
        )
    else:
        rows = PlantIncident.objects.select_related("declared_configuration")
        if lock:
            rows = rows.select_for_update()
        row = rows.get(pk=incident_id, plant=plant)
        if expected_revision != row.revision:
            raise StaleIncidentError(row)
        if row.cancelled_at is not None:
            raise DomainError(ErrorCode.INCIDENT_CLOSED)
        configuration = (
            plant.current_configuration
            if values.get("ends_at") is None
            else row.declared_configuration
        )
        if configuration is None:
            raise DomainError(ErrorCode.CONFIGURATION_UNAVAILABLE)
        row.declared_configuration = configuration
        row.revision += 1
        row.updated_by = actor
    capacity = _validate(values, configuration, timezone.now())
    row.declared_dc_mw = capacity.dc_capacity_mw
    if _overlapping(plant, row, values).exists():
        raise DomainError(ErrorCode.INCIDENT_OVERLAP, field="starts_at")
    for name, value in values.items():
        setattr(row, name, value)
    return row


def save_incident(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    *,
    incident_id: int | None = None,
    expected_revision: int | None = None,
    **values: Any,
) -> PlantIncident:
    with transaction.atomic():
        actor = authorize_change(access, tenant_id, role=WorkspaceRole.ADMIN).user
        plant = lock_incident_plant(tenant_id, region_id, plant_id)
        row = prepare_incident(
            actor,
            plant,
            incident_id=incident_id,
            expected_revision=expected_revision,
            values=values,
        )
        return _write(row, actor)


def create_incident(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    *,
    idempotency_key: UUID | None = None,
    **values: Any,
) -> PlantIncident:
    with transaction.atomic():
        actor = authorize_change(access, tenant_id, role=WorkspaceRole.ADMIN).user
        plant = lock_incident_plant(tenant_id, region_id, plant_id)
        previous = _replay(actor, plant, idempotency_key, values)
        if previous is not None:
            return previous
        row = prepare_incident(actor, plant, values=values)
        row.idempotency_key = idempotency_key
        return _write(row, actor)


def prepare_incident_finish(
    actor: User,
    plant: Plant,
    *,
    incident_id: int,
    expected_revision: int,
    ends_at: datetime | None = None,
    cancel: bool = False,
    lock: bool = True,
) -> PlantIncident:
    rows = PlantIncident.objects.all()
    if lock:
        rows = rows.select_for_update()
    row = rows.get(pk=incident_id, plant=plant)
    if row.revision != expected_revision:
        raise StaleIncidentError(row)
    if row.cancelled_at is not None or (not cancel and row.ends_at is not None):
        raise DomainError(ErrorCode.INCIDENT_CLOSED)
    now = timezone.now()
    if cancel:
        row.cancelled_at = now
    elif ends_at is None:
        raise DomainError(
            ErrorCode.INVALID_REQUEST, _("Enter when the outage ended."), field="ends_at"
        )
    else:
        _validate_end(row.starts_at, ends_at, now)
        row.ends_at = ends_at
    row.revision += 1
    row.updated_by = actor
    return row


def finish_incident(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    *,
    incident_id: int,
    expected_revision: int,
    ends_at: datetime | None = None,
    cancel: bool = False,
) -> PlantIncident:
    with transaction.atomic():
        actor = authorize_change(access, tenant_id, role=WorkspaceRole.ADMIN).user
        plant = lock_incident_plant(tenant_id, region_id, plant_id)
        row = prepare_incident_finish(
            actor,
            plant,
            incident_id=incident_id,
            expected_revision=expected_revision,
            ends_at=ends_at,
            cancel=cancel,
        )
        return _write(row, actor)
