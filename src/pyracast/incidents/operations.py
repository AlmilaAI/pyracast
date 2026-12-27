from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from math import isfinite
from typing import Any
from uuid import UUID, uuid5
from zoneinfo import ZoneInfo

from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Q, QuerySet
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from pyracast.accounts.authorization import WorkspaceAccess, authorize_change
from pyracast.accounts.models import WorkspaceRole
from pyracast.errors import UNEXPECTED, ConflictError, DomainError, ErrorCode
from pyracast.incidents.capacity_in_service import (
    WHOLE_HOUR,
    check_partial_outages,
    check_whole_days,
    is_whole_plant_hour,
)
from pyracast.incidents.capacity_timeline import PartialOutage
from pyracast.incidents.models import (
    CREATE_KEY_FIELDS,
    PARTIAL_EFFECTS,
    WHOLE_PLANT_EFFECTS,
    ContradictionResolution,
    IncidentKind,
    IncidentRevision,
    OpenLossAnswer,
    OutageEffect,
    PartialLossContradiction,
    PlantIncident,
)
from pyracast.incidents.open_losses import (
    OpenLossQuestionKind,
    OpenLossQuestionState,
    current_open_loss_state,
    evaluate_open_loss_question,
    is_open_loss,
    is_open_stop,
)
from pyracast.incidents.stop_decisions import whole_plant_record_changed
from pyracast.local_time import local_day_bounds
from pyracast.plants.capacity import (
    BEFORE_PRODUCTION,
    capacity_rows,
    current_capacity,
    local_day,
    with_latest_capacity,
)
from pyracast.plants.display_units import plant_display_units
from pyracast.plants.models import Plant, PlantConfiguration
from pyracast.plants.production import plant_today
from pyracast.plants.regime import with_latest_regime
from pyracast.plants.stop_checks import open_loss_changed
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
        "planned": row.planned,
        "ended_from_production": row.ended_from_production,
        "expected_return_on": row.expected_return_on.isoformat()
        if row.expected_return_on
        else None,
        "effect": row.effect,
        "stations_out": list(row.stations_out),
        "available_dc_mw": row.available_dc_mw,
        "declared_configuration_id": row.declared_configuration_id,
        "cancelled_at": row.cancelled_at.isoformat() if row.cancelled_at else None,
    }


def lock_incident_plant(
    tenant_id: int, region_id: int, plant_id: int, *, lock: bool = True
) -> Plant:
    regions = Region.objects.active()
    plants: QuerySet[Plant] = Plant.objects.select_related("current_configuration", "region")
    if lock:
        regions = regions.select_for_update()
        plants = plants.select_for_update(of=("self",))
    else:
        plants = with_latest_regime(with_latest_capacity(plants))
    regions.get(pk=region_id, tenant_id=tenant_id)
    return plants.get(pk=plant_id, region_id=region_id)


def partial_outage(row: PlantIncident) -> PartialOutage:
    return PartialOutage(
        row.starts_at, row.ends_at, frozenset(row.stations_out), row.available_dc_mw
    )


def live_partial_outages(
    plant_id: int, *, excluding: int | None = None
) -> tuple[PartialOutage, ...]:
    rows = PlantIncident.objects.filter(
        plant_id=plant_id, cancelled_at__isnull=True, effect__in=PARTIAL_EFFECTS
    )
    if excluding is not None:
        rows = rows.exclude(pk=excluding)
    return tuple(partial_outage(row) for row in rows.order_by("pk"))


def _check_partial(plant: Plant, row: PlantIncident) -> None:
    """Under the plant lock every capacity save and outage write meets the same records."""
    if row.effect not in PARTIAL_EFFECTS:
        return
    written, zone = partial_outage(row), plant.region.timezone
    check_whole_days(written, zone)
    check_partial_outages(
        capacity_rows(current_capacity(plant.pk)),
        written,
        live_partial_outages(plant.pk, excluding=row.pk),
        zone,
        units=plant_display_units(plant),
    )


INCIDENT_VALUES = frozenset(
    {
        "kind",
        "title",
        "notes",
        "starts_at",
        "ends_at",
        "expected_return_on",
        "effect",
        "stations_out",
        "available_dc_mw",
    }
)
PLANNING_DAYS = 14
CAPACITY_REQUIRED = _("Enter the panel capacity still in service, or choose Effect unknown.")
STATIONS_REQUIRED = _("Choose the stations that are out.")


def normalize_incident_values(values: Mapping[str, Any]) -> dict[str, Any]:
    normalized = dict(values)
    normalized.setdefault("expected_return_on", None)
    return normalized


def _recorded_values(row: PlantIncident) -> dict[str, Any]:
    return {name: getattr(row, name) for name in INCIDENT_VALUES}


def _is_calendar_day(value: object) -> bool:
    return isinstance(value, date) and not isinstance(value, datetime)


def _validate_expected_return_on(values: Mapping[str, Any]) -> None:
    expected = values["expected_return_on"]
    if expected is None:
        return
    if not _is_calendar_day(expected):
        raise DomainError(ErrorCode.INVALID_REQUEST, UNEXPECTED, field="expected_return_on")
    if values["effect"] not in PARTIAL_EFFECTS or values["ends_at"] is not None:
        raise DomainError(ErrorCode.INVALID_REQUEST, UNEXPECTED, field="expected_return_on")


def _check_expected_return_on(
    plant: Plant,
    values: Mapping[str, Any],
    *,
    row: PlantIncident | None,
    previous_revision: int | None,
    previous_expected: date | None,
) -> None:
    expected: date | None = values["expected_return_on"]
    if expected is None:
        return
    if expected <= local_day(values["starts_at"], plant.region.timezone):
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("Choose a day after the day it started."),
            field="expected_return_on",
        )
    if row is None or previous_revision is None or previous_expected is None:
        return
    latest_answer = (
        OpenLossAnswer.objects.filter(revision__incident=row, revision__revision=previous_revision)
        .order_by("-answered_on", "-pk")
        .first()
    )
    if (
        latest_answer is not None
        and latest_answer.answered_on >= previous_expected
        and expected <= latest_answer.answered_on
    ):
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            gettext("Choose a day after %(date)s, or leave this blank.")
            % {"date": date_format(latest_answer.answered_on, "j F Y")},
            field="expected_return_on",
        )


def _validate(
    row: PlantIncident, values: dict[str, Any], now: datetime, stated_at: datetime, zone: ZoneInfo
) -> None:
    if values.keys() != INCIDENT_VALUES:
        raise DomainError(ErrorCode.INVALID_REQUEST, UNEXPECTED)
    _validate_period(
        values, now, zone, can_be_planned=_can_be_planned(row, values, stated_at, zone)
    )
    _validate_text(values)
    _validate_effect(values)
    _validate_expected_return_on(values)


def _can_be_planned(
    row: PlantIncident, values: Mapping[str, Any], stated_at: datetime, zone: ZoneInfo
) -> bool:
    """A job on some stations is stated with its end from the start. One that began without an end
    is a loss: only its return ends it, never the day on which somebody expects it."""
    effect: str = values["effect"]
    if effect != OutageEffect.STATIONS_OUT:
        return effect == OutageEffect.PLANT_STOPPED
    if not row._state.adding:
        return row.ends_at is not None
    start: datetime = values["starts_at"]
    return start.astimezone(zone).date() >= stated_at.astimezone(zone).date()


def _validate_period(
    values: Mapping[str, Any], now: datetime, zone: ZoneInfo, *, can_be_planned: bool
) -> None:
    start: datetime = values["starts_at"]
    end: datetime | None = values["ends_at"]
    if start.utcoffset() is None:
        raise DomainError(ErrorCode.INVALID_REQUEST, UNEXPECTED, field="starts_at")
    if start > now:
        if not can_be_planned:
            raise DomainError(ErrorCode.INCIDENT_STARTS_IN_FUTURE, field="starts_at")
        if end is None:
            raise DomainError(
                ErrorCode.INVALID_REQUEST, _("Enter when the outage will end."), field="ends_at"
            )
        _validate_planned_time("starts_at", start, now, zone)
    if end is None:
        return
    _validate_end(start, end)
    if can_be_planned:
        if end > now:
            _validate_planned_time("ends_at", end, now, zone)
    else:
        _refuse_later_end(values["effect"], end, now, zone)


def _refuse_later_end(effect: str, end: datetime, now: datetime, zone: ZoneInfo) -> None:
    """A partial loss covers whole days: one repaired today can end at the coming midnight."""
    if effect in PARTIAL_EFFECTS:
        if end > local_day_bounds(now.astimezone(zone).date(), zone.key)[1]:
            raise DomainError(
                ErrorCode.INCIDENT_ENDS_IN_FUTURE,
                _("Choose tomorrow or an earlier day."),
                field="ends_at",
            )
    elif end > now:
        raise DomainError(ErrorCode.INCIDENT_ENDS_IN_FUTURE, field="ends_at")


def _refuse_start_before_production(
    starts_at: datetime, configuration: PlantConfiguration, zone: ZoneInfo
) -> None:
    if starts_at < local_day_bounds(configuration.production_start, zone.key)[0]:
        raise DomainError(ErrorCode.INVALID_REQUEST, BEFORE_PRODUCTION, field="starts_at")


def _validate_planned_time(field: str, moment: datetime, now: datetime, zone: ZoneInfo) -> None:
    if not is_whole_plant_hour(moment, zone.key):
        raise DomainError(ErrorCode.INVALID_REQUEST, WHOLE_HOUR, field=field)
    last_day = now.astimezone(zone).date() + timedelta(days=PLANNING_DAYS)
    if moment > local_day_bounds(last_day, zone.key)[1]:
        raise DomainError(
            ErrorCode.INVALID_REQUEST, _("Choose a time within the next 14 days."), field=field
        )


def _validate_text(values: dict[str, Any]) -> None:
    if values["kind"] not in IncidentKind.values:
        raise DomainError(ErrorCode.INVALID_REQUEST, UNEXPECTED, field="kind")
    title, notes = values["title"], values["notes"]
    if not isinstance(title, str) or len(title) > 200:
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("Enter a title of at most 200 characters."),
            field="title",
        )
    if not isinstance(notes, str) or len(notes) > 2000:
        raise DomainError(
            ErrorCode.INVALID_REQUEST, _("Enter notes of at most 2,000 characters."), field="notes"
        )


def _validate_effect(values: dict[str, Any]) -> None:
    effect, stations, panels = values["effect"], values["stations_out"], values["available_dc_mw"]
    if effect not in OutageEffect.values:
        raise DomainError(ErrorCode.INVALID_REQUEST, UNEXPECTED, field="effect")
    if (
        not isinstance(stations, list)
        or any(isinstance(number, bool) or not isinstance(number, int) for number in stations)
        or any(number < 1 for number in stations)
        or stations != sorted(set(stations))
    ):
        raise DomainError(ErrorCode.INVALID_REQUEST, UNEXPECTED, field="stations_out")
    if (effect == OutageEffect.STATIONS_OUT) != bool(stations):
        if effect == OutageEffect.STATIONS_OUT:
            raise DomainError(ErrorCode.INVALID_REQUEST, STATIONS_REQUIRED, field="stations_out")
        raise DomainError(ErrorCode.INVALID_REQUEST, UNEXPECTED, field="stations_out")
    if (effect == OutageEffect.REDUCED_CAPACITY) != (panels is not None):
        if effect == OutageEffect.REDUCED_CAPACITY:
            raise DomainError(ErrorCode.INVALID_REQUEST, CAPACITY_REQUIRED, field="available_dc_mw")
        raise DomainError(ErrorCode.INVALID_REQUEST, UNEXPECTED, field="available_dc_mw")
    if panels is not None and (
        isinstance(panels, bool) or not isinstance(panels, (int, float)) or not isfinite(panels)
    ):
        raise DomainError(ErrorCode.INVALID_REQUEST, UNEXPECTED, field="available_dc_mw")


def _validate_end(start: datetime, end: datetime) -> None:
    if end.utcoffset() is None:
        raise DomainError(ErrorCode.INVALID_REQUEST, UNEXPECTED, field="ends_at")
    if end <= start:
        raise DomainError(ErrorCode.INCIDENT_ENDS_BEFORE_START, field="ends_at")


FORECAST_AFFECTING_INCIDENT_FIELDS = (
    "starts_at",
    "ends_at",
    "cancelled_at",
    "effect",
    "stations_out",
    "available_dc_mw",
)


def _write(plant: Plant, row: PlantIncident, actor: User | None) -> PlantIncident:
    previous = (
        PlantIncident.objects.values_list(*FORECAST_AFFECTING_INCIDENT_FIELDS).get(
            pk=row.pk, plant_id=row.plant_id
        )
        if row.pk is not None
        else None
    )
    current_fields = tuple(getattr(row, field) for field in FORECAST_AFFECTING_INCIDENT_FIELDS)
    forecast_changed = previous is None or previous != current_fields
    row.save()
    revision = IncidentRevision.objects.create(
        incident=row, revision=row.revision, snapshot=_snapshot(row), actor=actor
    )
    now = timezone.now()
    starts, effects = {row.starts_at}, {row.effect}
    if previous is not None:
        starts.add(previous[0])
        effects.add(previous[3])
    partial_changed = forecast_changed and bool(effects.intersection(PARTIAL_EFFECTS))
    if partial_changed:
        # Losses are weighed together, so what is out in one record decides about the others too.
        PartialLossContradiction.objects.filter(plant=plant, resolved_at__isnull=True).update(
            resolved_at=now,
            resolution=ContradictionResolution.STATE_CHANGED,
            resolved_by=actor,
        )
    if partial_changed or is_open_loss(row):
        open_loss_changed(plant.pk, now)
    if forecast_changed:
        Plant.objects.filter(pk=plant.pk).update(
            forecast_updates_dirty_since=Coalesce("forecast_updates_dirty_since", now),
            forecast_incident_revision_id=revision.pk,
        )
        plant.forecast_incident_revision_id = revision.pk
        if plant.forecast_updates_dirty_since is None:
            plant.forecast_updates_dirty_since = now
    if forecast_changed and effects.intersection(WHOLE_PLANT_EFFECTS):
        whole_plant_record_changed(plant.pk, min(starts), now)
    return row


def _replay(
    actor: User, plant: Plant, key: UUID | None, values: dict[str, Any]
) -> PlantIncident | None:
    if key is None:
        return None
    normalized = normalize_incident_values(values)
    if normalized.keys() != INCIDENT_VALUES:
        return None
    expected = normalized["expected_return_on"]
    if expected is not None and not _is_calendar_day(expected):
        return None
    asked = PlantIncident(plant=plant, created_by=actor, idempotency_key=key, **normalized)
    previous = PlantIncident.objects.filter(
        **{name: getattr(asked, name) for name in CREATE_KEY_FIELDS}
    ).first()
    if previous is None:
        return None
    created = previous.revisions.get(revision=1).snapshot
    if any(
        created.get(name) != value for name, value in _snapshot(asked).items() if name in normalized
    ):
        raise ConflictError(ErrorCode.IDEMPOTENCY_KEY_REUSED)
    return previous


def _refuse_overlap(plant: Plant, row: PlantIncident, *, field: str = "starts_at") -> None:
    """A plan and an observation may cover the same hours: neither is evidence of the other."""
    if row.effect not in WHOLE_PLANT_EFFECTS:
        return
    others = PlantIncident.objects.filter(
        plant=plant,
        cancelled_at__isnull=True,
        effect__in=WHOLE_PLANT_EFFECTS,
        planned=row.planned,
    ).exclude(pk=row.pk)
    if row.ends_at is not None:
        others = others.filter(starts_at__lt=row.ends_at)
    other = (
        others.filter(Q(ends_at__isnull=True) | Q(ends_at__gt=row.starts_at))
        .order_by("starts_at", "pk")
        .first()
    )
    if other is not None:
        starts_at = other.starts_at.astimezone(ZoneInfo(plant.region.timezone))
        message = (
            gettext(
                "The plant is already recorded as stopped (start: %(start)s). Correct that record."
            )
            if is_open_stop(other)
            else gettext(
                "The outage that starts on %(start)s covers part of this time. "
                "Correct that outage, or change the start or the end."
            )
        )
        raise DomainError(
            ErrorCode.INCIDENT_OVERLAP,
            message % {"start": date_format(starts_at, "j F H:i")},
            field=field,
        )


def prepare_incident(
    actor: User,
    plant: Plant,
    *,
    incident_id: int | None = None,
    expected_revision: int | None = None,
    values: dict[str, Any],
    lock: bool = True,
    stated_at: datetime | None = None,
) -> PlantIncident:
    values = normalize_incident_values(values)
    previous_revision: int | None = None
    previous_expected: date | None = None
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
        previous_revision = row.revision
        previous_expected = row.expected_return_on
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
        if (values.get("ends_at"), values.get("effect")) != (row.ends_at, row.effect):
            row.ended_from_production = False
    now = timezone.now()
    zone = ZoneInfo(plant.region.timezone)
    _validate(row, values, now, stated_at or now, zone)
    if values["starts_at"] != row.starts_at:
        _refuse_start_before_production(
            values["starts_at"], plant.current_configuration or configuration, zone
        )
    _check_expected_return_on(
        plant,
        values,
        row=None if incident_id is None else row,
        previous_revision=previous_revision,
        previous_expected=previous_expected,
    )
    for name, value in values.items():
        setattr(row, name, value)
    row.planned = (
        row.effect == OutageEffect.PLANT_STOPPED
        and row.ends_at is not None
        and (row.planned or row.ends_at > (stated_at or now))
    )
    _refuse_overlap(plant, row)
    _check_partial(plant, row)
    return row


type ImpactCheck = Callable[[Plant, PlantIncident], None]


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
    check_impact: ImpactCheck | None = values.pop("check_impact", None)
    stated_at: datetime | None = values.pop("stated_at", None)
    with transaction.atomic():
        actor = authorize_change(access, tenant_id, role=WorkspaceRole.ADMIN).user
        plant = lock_incident_plant(tenant_id, region_id, plant_id)
        row = prepare_incident(
            actor,
            plant,
            incident_id=incident_id,
            expected_revision=expected_revision,
            values=values,
            stated_at=stated_at,
        )
        if check_impact is not None:
            check_impact(plant, row)
        return _write(plant, row, actor)


def _create(
    actor: User,
    plant: Plant,
    key: UUID | None,
    values: dict[str, Any],
) -> PlantIncident:
    previous = _replay(actor, plant, key, values)
    if previous is not None:
        return previous
    row = prepare_incident(actor, plant, values=values)
    row.idempotency_key = key
    return _write(plant, row, actor)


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
        return _create(actor, plant, idempotency_key, values)


def create_incidents(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    *,
    periods: Sequence[tuple[datetime, datetime | None]],
    idempotency_key: UUID | None = None,
    check_impact: Callable[[Plant, Sequence[PlantIncident]], None] | None = None,
    **values: Any,
) -> list[PlantIncident]:
    """One record per period, all or none; a repeated key answers with the same records. The check
    sees all new records together and undoes them when it refuses."""
    with transaction.atomic():
        actor = authorize_change(access, tenant_id, role=WorkspaceRole.ADMIN).user
        plant = lock_incident_plant(tenant_id, region_id, plant_id)
        keys = [_period_key(idempotency_key, index) for index in range(len(periods) + 1)]
        recorded = PlantIncident.objects.filter(
            plant=plant, created_by=actor, idempotency_key__in=keys
        ).count()
        if recorded not in (0, len(periods)):
            raise ConflictError(ErrorCode.IDEMPOTENCY_KEY_REUSED)
        rows = [
            _create(actor, plant, key, {**values, "starts_at": starts_at, "ends_at": ends_at})
            for key, (starts_at, ends_at) in zip(keys, periods, strict=False)
        ]
        if check_impact is not None and not recorded:
            check_impact(plant, rows)
        return rows


def _period_key(key: UUID | None, index: int) -> UUID | None:
    return key if key is None or index == 0 else uuid5(key, str(index))


def prepare_incident_finish(
    actor: User | None,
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
    # An end only the readings gave, which the person has not seen, yields to the person's.
    overrules = row.updated_by_id is None and row.revision == expected_revision + 1
    if row.revision != expected_revision and not overrules:
        raise StaleIncidentError(row)
    now = timezone.now()
    # A partial return may be stated before its midnight; only an edit corrects it from then on.
    ended = row.ends_at is not None and (row.ends_at <= now or row.effect in PARTIAL_EFFECTS)
    if row.cancelled_at is not None or (ended and not cancel and not overrules):
        raise DomainError(ErrorCode.INCIDENT_CLOSED)
    if cancel:
        row.cancelled_at = now
    elif ends_at is None:
        raise DomainError(
            ErrorCode.INVALID_REQUEST, _("Enter when the outage ended."), field="ends_at"
        )
    else:
        _validate_end(row.starts_at, ends_at)
        _refuse_later_end(row.effect, ends_at, now, ZoneInfo(plant.region.timezone))
        row.ends_at = ends_at
        row.ended_from_production = actor is None
        _refuse_overlap(plant, row, field="ends_at")
        _check_partial(plant, row)
    row.expected_return_on = None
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
    check_impact: ImpactCheck | None = None,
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
        if check_impact is not None:
            check_impact(plant, row)
        return _write(plant, row, actor)


def return_stations(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    *,
    incident_id: int,
    expected_revision: int,
    ends_at: datetime,
    stations_back: list[int],
    check_impact: Callable[[Plant, Sequence[PlantIncident]], None] | None = None,
) -> PlantIncident:
    """Some stations of an open record are back: they get an ended record of their own, and the
    record stays open for the rest, so every past day keeps all the stations that were out."""
    with transaction.atomic():
        actor = authorize_change(access, tenant_id, role=WorkspaceRole.ADMIN).user
        plant = lock_incident_plant(tenant_id, region_id, plant_id)
        row = PlantIncident.objects.select_for_update().get(pk=incident_id, plant=plant)
        if row.revision != expected_revision:
            raise StaleIncidentError(row)
        if not is_open_loss(row):
            raise DomainError(ErrorCode.INCIDENT_CLOSED)
        if not set(stations_back) < set(row.stations_out):
            raise DomainError(ErrorCode.INVALID_REQUEST, UNEXPECTED, field="stations_back")
        now = timezone.now()
        _refuse_later_end(row.effect, ends_at, now, ZoneInfo(plant.region.timezone))
        today = plant_today(plant, now)
        recorded = _recorded_values(row)
        expected = row.expected_return_on
        back = prepare_incident(
            actor,
            plant,
            values={
                **recorded,
                "stations_out": stations_back,
                "ends_at": ends_at,
                "expected_return_on": None,
            },
        )
        rest = prepare_incident(
            actor,
            plant,
            incident_id=incident_id,
            expected_revision=expected_revision,
            values={
                **recorded,
                "stations_out": [
                    number for number in row.stations_out if number not in stations_back
                ],
                "expected_return_on": expected if expected and expected > today else None,
            },
        )
        if check_impact is not None:
            check_impact(plant, (back, rest))
        # In this order no moment between the two revisions reads fewer stations out than were.
        _write(plant, back, actor)
        _write(plant, rest, actor)
        OpenLossAnswer.objects.create(
            revision=rest.revisions.get(revision=rest.revision),
            actor=actor,
            answered_at=now,
            answered_on=today,
        )
        return rest


def end_stop_from_production(plant: Plant, row: PlantIncident, resumed_at: datetime) -> None:
    """The caller holds the locks a person's own correction takes."""
    ended = prepare_incident_finish(
        None, plant, incident_id=row.pk, expected_revision=row.revision, ends_at=resumed_at
    )
    _write(plant, ended, None)


def _reopen(
    actor: User, plant: Plant, row: PlantIncident, check_impact: ImpactCheck | None
) -> PlantIncident:
    """The job runs past its planned end; from now on its return ends it."""
    reopened = prepare_incident(
        actor,
        plant,
        incident_id=row.pk,
        expected_revision=row.revision,
        values={**_recorded_values(row), "ends_at": None},
    )
    if check_impact is not None:
        check_impact(plant, reopened)
    return _write(plant, reopened, actor)


@dataclass(frozen=True, slots=True)
class RecordedOpenLossAnswer:
    incident: PlantIncident
    answer: OpenLossAnswer
    state: OpenLossQuestionState


def record_open_loss_answer(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    *,
    incident_id: int,
    expected_revision: int,
    question: str,
    previous_answer_id: int | None = None,
    check_impact: ImpactCheck | None = None,
) -> RecordedOpenLossAnswer:
    if not isinstance(question, str) or question not in OpenLossQuestionKind.values:
        raise DomainError(ErrorCode.INVALID_REQUEST, UNEXPECTED, field="question")
    question_kind = OpenLossQuestionKind(question)
    with transaction.atomic():
        actor = authorize_change(access, tenant_id, role=WorkspaceRole.ADMIN).user
        plant = lock_incident_plant(tenant_id, region_id, plant_id)
        row = PlantIncident.objects.select_for_update().get(pk=incident_id, plant=plant)
        if row.revision != expected_revision:
            raise StaleIncidentError(row)
        now = timezone.now()
        asked = current_open_loss_state(plant, row, now)
        if asked is None:
            raise DomainError(ErrorCode.INCIDENT_CLOSED)
        current_revision, state = asked
        if state.kind != question_kind or state.latest_answer_id != previous_answer_id:
            raise StaleIncidentError(row)
        if row.ends_at is not None:
            row = _reopen(actor, plant, row, check_impact)
            current_revision = row.revisions.get(revision=row.revision)
        today = plant_today(plant, now)
        if question_kind == OpenLossQuestionKind.METER_CONTRADICTION:
            PartialLossContradiction.objects.filter(incident=row, resolved_at__isnull=True).update(
                resolved_at=now,
                resolution=ContradictionResolution.DISMISSED,
                resolved_by=actor,
            )
            answer, _ = OpenLossAnswer.objects.get_or_create(
                revision=current_revision,
                answered_on=today,
                defaults={"actor": actor, "answered_at": now},
            )
        else:
            answer = OpenLossAnswer.objects.create(
                revision=current_revision,
                actor=actor,
                answered_at=now,
                answered_on=today,
            )
        answered_state = evaluate_open_loss_question(
            expected_return_on=row.expected_return_on,
            latest_answer_on=answer.answered_on,
            latest_answer_id=answer.pk,
            today=today,
        )
        return RecordedOpenLossAnswer(incident=row, answer=answer, state=answered_state)
