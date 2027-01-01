from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from itertools import chain
from math import isfinite
from typing import Any, cast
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
    is_whole_plant_hour,
)
from pyracast.incidents.capacity_timeline import PartialOutage
from pyracast.incidents.evidence import PRICE_CALL, decode_moment, decode_recorded
from pyracast.incidents.models import (
    CREATE_KEY_FIELDS,
    EQUIPMENT_EFFECTS,
    GRID_LIMIT_KINDS,
    PARTIAL_EFFECTS,
    WHOLE_PLANT_EFFECTS,
    ContradictionResolution,
    IncidentKind,
    IncidentRevision,
    OpenLossAnswer,
    OutageEffect,
    PartialLossContradiction,
    PlantIncident,
    PriceStopSetting,
)
from pyracast.incidents.open_losses import (
    OpenLossQuestionKind,
    OpenLossQuestionState,
    current_open_loss_state,
    evaluate_open_loss_question,
    first_stated_at,
    is_open_stop,
    meter_may_move,
    return_is_awaited,
)
from pyracast.incidents.price_calls import PriceCall, hours_people_decided, price_calls_of
from pyracast.incidents.stop_decisions import outage_record_changed
from pyracast.local_time import local_day_bounds
from pyracast.plants.capacity import (
    BEFORE_PRODUCTION,
    capacity_rows,
    current_capacity,
    with_latest_capacity,
)
from pyracast.plants.display_units import plant_display_units
from pyracast.plants.forecast_update_wakes import request_forward_forecast_update
from pyracast.plants.intervals import Span, merge_spans
from pyracast.plants.models import MeasurementBasis, Plant, PlantConfiguration
from pyracast.plants.production import plant_today
from pyracast.plants.regime import market_pays, with_latest_regime
from pyracast.plants.stop_checks import open_loss_changed
from pyracast.regions.models import Region
from pyracast.stored_data import decoding


class StaleIncidentError(ConflictError):
    def __init__(self, current: PlantIncident) -> None:
        super().__init__(ErrorCode.INCIDENT_REVISION_CHANGED)
        self.current = current


def _snapshot(
    row: PlantIncident,
    *,
    stated_at: datetime | None = None,
    price_call: PriceCall | None = None,
) -> dict[str, object]:
    return {
        "kind": row.kind,
        "title": row.title,
        "notes": row.notes,
        "starts_at": row.starts_at.isoformat(),
        "ends_at": row.ends_at.isoformat() if row.ends_at else None,
        "planned": row.planned,
        "ended_from_production": row.ended_from_production,
        "effect": row.effect,
        "stations_out": list(row.stations_out),
        "available_dc_mw": row.available_dc_mw,
        "grid_limit_mw": row.grid_limit_mw,
        "declared_configuration_id": row.declared_configuration_id,
        "cancelled_at": row.cancelled_at.isoformat() if row.cancelled_at else None,
        **({"read_by_learning": True} if row.read_by_learning else {}),
        **({"stated_at": stated_at.isoformat()} if stated_at is not None else {}),
        **({PRICE_CALL: price_call.as_dict()} if price_call is not None else {}),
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
        row.starts_at,
        row.ends_at,
        frozenset(row.stations_out),
        row.available_dc_mw,
        grid_limit_mw=row.grid_limit_mw,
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
        "effect",
        "stations_out",
        "available_dc_mw",
        "grid_limit_mw",
    }
)
PLANNING_DAYS = 14
LONGEST_ESTIMATE_DAYS = 366
CAPACITY_REQUIRED = _("Enter the panel capacity still in service, or choose “Not known”.")
SAME_PANELS = _("Enter another panel capacity than the recorded one.")
STATIONS_REQUIRED = _("Choose the stations that are out.")


def _recorded_values(row: PlantIncident) -> dict[str, Any]:
    return {name: getattr(row, name) for name in INCIDENT_VALUES}


def _validate(values: dict[str, Any], now: datetime, zone: ZoneInfo) -> None:
    values.setdefault("grid_limit_mw", None)
    if values.keys() != INCIDENT_VALUES:
        raise DomainError(ErrorCode.INVALID_REQUEST, UNEXPECTED)
    _validate_period(values, now, zone)
    _validate_text(values)
    _validate_effect(values)
    _validate_grid_limit(values)


def _validate_period(values: Mapping[str, Any], now: datetime, zone: ZoneInfo) -> None:
    start: datetime = values["starts_at"]
    end: datetime | None = values["ends_at"]
    if start.utcoffset() is None:
        raise DomainError(ErrorCode.INVALID_REQUEST, UNEXPECTED, field="starts_at")
    if start > now:
        if values["effect"] == OutageEffect.UNKNOWN:
            raise DomainError(
                ErrorCode.INCIDENT_STARTS_IN_FUTURE, _("Choose what will be out."), field="effect"
            )
        if end is None:
            raise DomainError(
                ErrorCode.INVALID_REQUEST, _("Enter when the outage will end."), field="ends_at"
            )
        _refuse_part_of_hour("starts_at", start, zone)
        if start > _end_of_day(now, zone, days_ahead=PLANNING_DAYS):
            raise DomainError(
                ErrorCode.INVALID_REQUEST,
                _("Choose a time within the next 14 days."),
                field="starts_at",
            )
    if end is None:
        return
    _validate_end(start, end)
    if end > now:
        _refuse_part_of_hour("ends_at", end, zone)
        if end > _end_of_day(now, zone, days_ahead=LONGEST_ESTIMATE_DAYS):
            raise DomainError(
                ErrorCode.INVALID_REQUEST,
                _("Choose a time within the next year."),
                field="ends_at",
            )


def _refuse_later_return(
    end: datetime,
    now: datetime,
    *,
    effect: str = "",
    zone: ZoneInfo | None = None,
    proposed_at: datetime | None = None,
) -> None:
    """A return has already happened, except a legacy partial return for coming midnight."""
    if end <= now:
        return
    if (
        proposed_at is not None
        and zone is not None
        and effect in PARTIAL_EFFECTS
        and end == local_day_bounds(proposed_at.astimezone(zone).date(), zone.key)[1]
    ):
        return
    raise DomainError(ErrorCode.INCIDENT_ENDS_IN_FUTURE, field="ends_at")


def _refuse_start_before_production(
    starts_at: datetime, configuration: PlantConfiguration, zone: ZoneInfo
) -> None:
    if starts_at < local_day_bounds(configuration.production_start, zone.key)[0]:
        raise DomainError(ErrorCode.INVALID_REQUEST, BEFORE_PRODUCTION, field="starts_at")


def _refuse_part_of_hour(field: str, moment: datetime, zone: ZoneInfo) -> None:
    if not is_whole_plant_hour(moment, zone.key):
        raise DomainError(ErrorCode.INVALID_REQUEST, WHOLE_HOUR, field=field)


def _end_of_day(now: datetime, zone: ZoneInfo, *, days_ahead: int) -> datetime:
    day = now.astimezone(zone).date() + timedelta(days=days_ahead)
    return local_day_bounds(day, zone.key)[1]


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


def _validate_grid_limit(values: Mapping[str, Any]) -> None:
    limit = values["grid_limit_mw"]
    if values["effect"] != OutageEffect.GRID_LIMIT:
        if limit is not None:
            raise DomainError(ErrorCode.INVALID_REQUEST, UNEXPECTED, field="grid_limit_mw")
        return
    if values["kind"] not in GRID_LIMIT_KINDS:
        raise DomainError(ErrorCode.INVALID_REQUEST, UNEXPECTED, field="kind")
    if (
        isinstance(limit, bool)
        or not isinstance(limit, int | float)
        or not 0 <= limit < float("inf")
    ):
        raise DomainError(ErrorCode.INVALID_REQUEST, UNEXPECTED, field="grid_limit_mw")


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
    "grid_limit_mw",
    "read_by_learning",
)


def _write(
    plant: Plant,
    row: PlantIncident,
    actor: User | None,
    *,
    stated_at: datetime | None = None,
    wake: bool = True,
    price_call: PriceCall | None = None,
    split_off: PlantIncident | None = None,
) -> PlantIncident:
    """`split_off` is the record just written of the stations that left this one."""
    if actor is not None:
        row.automatic = row.read_by_learning = False
        _displace_price_calls(plant, row)
    previous = (
        PlantIncident.objects.values_list(*FORECAST_AFFECTING_INCIDENT_FIELDS, named=True).get(
            pk=row.pk, plant_id=row.plant_id
        )
        if row.pk is not None
        else None
    )
    current_fields = tuple(getattr(row, field) for field in FORECAST_AFFECTING_INCIDENT_FIELDS)
    now = timezone.now()
    # What the system adds to the past reaches the forecasts with their next round and does not
    # raise the question of a stop again.
    adds_to_past = price_call is not None and row.ends_at is not None and row.ends_at <= now
    forecast_changed = not adds_to_past and (
        previous is None or previous != current_fields or price_call is not None
    )
    row.save()
    revision = IncidentRevision.objects.create(
        incident=row,
        revision=row.revision,
        snapshot=_snapshot(row, stated_at=stated_at, price_call=price_call),
        actor=actor,
    )
    starts, effects = {row.starts_at}, {row.effect}
    if previous is not None:
        starts.add(previous.starts_at)
        effects.add(previous.effect)
    partial_changed = forecast_changed and bool(effects.intersection(PARTIAL_EFFECTS))
    if forecast_changed and effects.intersection(EQUIPMENT_EFFECTS):
        # Losses are weighed together, so what is out in one record decides about the others too.
        PartialLossContradiction.objects.filter(plant=plant, resolved_at__isnull=True).update(
            resolved_at=now,
            resolution=ContradictionResolution.STATE_CHANGED,
            resolved_by=actor,
        )
    if partial_changed or meter_may_move(row, now):
        open_loss_changed(plant.pk, now)
    if forecast_changed:
        Plant.objects.filter(pk=plant.pk).update(
            forecast_updates_dirty_since=Coalesce("forecast_updates_dirty_since", now),
            forecast_incident_revision_id=revision.pk,
        )
        plant.forecast_incident_revision_id = revision.pk
        if plant.forecast_updates_dirty_since is None:
            plant.forecast_updates_dirty_since = now
        if wake and actor is not None:
            request_forward_forecast_update(plant.pk)
    if forecast_changed:
        parts = [row] if split_off is None else [row, split_off]
        back_from = None if previous is None else _capacity_back_from(previous, parts)
        outage_record_changed(plant.pk, min(starts), now, back_from=back_from)
    return row


def _capacity_back_from(previous: Any, parts: Sequence[PlantIncident]) -> datetime | None:
    """From when what became of a record leaves more stations or panels in service than before."""
    if previous.effect not in EQUIPMENT_EFFECTS:
        return None
    row, began = parts[0], cast(datetime, previous.starts_at)
    if (
        row.cancelled_at is not None
        or row.effect != previous.effect
        or row.starts_at > began
        or not set(previous.stations_out).issubset(chain(*(part.stations_out for part in parts)))
        or (row.available_dc_mw or 0) > (previous.available_dc_mw or 0)
    ):
        return began
    first_end = min((part.ends_at for part in parts if part.ends_at is not None), default=None)
    if first_end is None or (previous.ends_at is not None and first_end >= previous.ends_at):
        return None
    return max(first_end, began)


def _replay(
    actor: User, plant: Plant, key: UUID | None, values: dict[str, Any]
) -> PlantIncident | None:
    if key is None or values.keys() != INCIDENT_VALUES:
        return None
    asked = PlantIncident(plant=plant, created_by=actor, idempotency_key=key, **values)
    previous = PlantIncident.objects.filter(
        **{name: getattr(asked, name) for name in CREATE_KEY_FIELDS}
    ).first()
    if previous is None:
        return None
    created = previous.revisions.get(revision=1).snapshot
    if any(
        created.get(name) != value for name, value in _snapshot(asked).items() if name in values
    ):
        raise ConflictError(ErrorCode.IDEMPOTENCY_KEY_REUSED)
    return previous


def whole_plant_outages_from(row: PlantIncident) -> QuerySet[PlantIncident]:
    """The plant's other recorded and planned ones that last beyond the start of this one."""
    return PlantIncident.objects.filter(
        Q(ends_at__isnull=True) | Q(ends_at__gt=row.starts_at),
        plant_id=row.plant_id,
        cancelled_at__isnull=True,
        effect__in=WHOLE_PLANT_EFFECTS,
    ).exclude(pk=row.pk)


def _refuse_overlap(plant: Plant, row: PlantIncident, *, field: str = "starts_at") -> None:
    """A plan and an observation may cover the same hours: neither is evidence of the other. The
    system's price stops give way when the plan is saved."""
    if row.effect not in WHOLE_PLANT_EFFECTS:
        return
    others = whole_plant_outages_from(row).filter(planned=row.planned, automatic=False)
    if row.ends_at is not None:
        others = others.filter(starts_at__lt=row.ends_at)
    other = others.order_by("starts_at", "pk").first()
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
    actor: User | None,
    plant: Plant,
    *,
    incident_id: int | None = None,
    expected_revision: int | None = None,
    values: dict[str, Any],
    lock: bool = True,
    stated_at: datetime | None = None,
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
        if (values.get("ends_at"), values.get("effect")) != (row.ends_at, row.effect):
            row.ended_from_production = False
    now = timezone.now()
    zone = ZoneInfo(plant.region.timezone)
    _validate(values, now, zone)
    if values["effect"] == OutageEffect.GRID_LIMIT and (
        plant.current_configuration is None
        or plant.current_configuration.measurement_basis != MeasurementBasis.NET_EXPORT
    ):
        raise DomainError(ErrorCode.INVALID_REQUEST, UNEXPECTED, field="effect")
    if values["starts_at"] != row.starts_at:
        _refuse_start_before_production(
            values["starts_at"], plant.current_configuration or configuration, zone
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


def _enter_price_call(
    plant: Plant, call: PriceCall, *, stated_at: datetime | None = None
) -> PlantIncident:
    values = {
        "kind": IncidentKind.PRICE,
        "title": "",
        "notes": "",
        "starts_at": call.starts_at,
        "ends_at": call.ends_at,
        "effect": OutageEffect.PLANT_STOPPED,
        "stations_out": [],
        "available_dc_mw": None,
    }
    row = prepare_incident(None, plant, values=values, stated_at=stated_at)
    row.automatic = True
    return _write(plant, row, None, stated_at=stated_at, price_call=call)


def _revise_price_call(
    plant: Plant, row: PlantIncident, call: PriceCall, *, cancel: bool = False
) -> None:
    row.revision += 1
    row.updated_by = None
    if cancel:
        row.cancelled_at = timezone.now()
    _write(plant, row, None, price_call=call)


def _held_price_calls(
    plant: Plant, start: datetime, end: datetime
) -> list[tuple[PlantIncident, PriceCall]]:
    rows = list(
        PlantIncident.objects.select_for_update()
        .filter(
            plant=plant,
            automatic=True,
            cancelled_at__isnull=True,
            starts_at__lt=end,
            ends_at__gt=start,
        )
        .order_by("starts_at", "pk")
    )
    calls = price_calls_of(rows)
    return [(row, calls[row.pk]) for row in rows]


def _foretold_at(held: PlantIncident) -> datetime:
    """When the system told a stop, for hours that may be over by now."""
    first = IncidentRevision.objects.get(incident=held, revision=1)
    with decoding("incident_revision", first.pk):
        stated = decode_moment(decode_recorded(first).get("stated_at"))
    return min(stated or held.created_at, held.starts_at)


def _displace_price_calls(plant: Plant, row: PlantIncident) -> None:
    """What a person plans or saw takes its hours from the like of the system's price stops, which
    keep the others."""
    if row.cancelled_at is not None or row.effect not in WHOLE_PLANT_EFFECTS:
        return
    now = timezone.now()
    span = row.starts_at, row.ends_at or max(row.starts_at, now)
    for held, call in _held_price_calls(plant, *span):
        if held.pk == row.pk or held.planned != row.planned:
            continue
        _revise_price_call(plant, held, call, cancel=True)
        stated_at = _foretold_at(held) if held.planned else None
        for rest in call.runs([span]):
            _enter_price_call(plant, rest, stated_at=stated_at)


def settle_price_calls(
    plant: Plant,
    period: Span,
    call: PriceCall | None,
    *,
    stated_at: datetime | None = None,
) -> bool:
    """Whether the system's price stops of a period had to change to be those of `call`, one for
    each unbroken run of the hours that no person decided. The caller holds the plant lock."""
    wanted = {
        (run.starts_at, run.ends_at): run
        for run in (call.runs(hours_people_decided(plant.pk, *period)) if call else ())
    }
    changed = False
    for row, held in _held_price_calls(plant, *period):
        run = wanted.pop((row.starts_at, cast(datetime, row.ends_at)), None)
        # A new name of the rule is no reason to tell the same stop again.
        if run is None or replace(run, rule=held.rule) != held:
            changed = True
            _revise_price_call(plant, row, run or held, cancel=run is None)
    for run in wanted.values():
        changed = True
        _enter_price_call(plant, run, stated_at=stated_at)
    if changed:
        request_forward_forecast_update(plant.pk)
    return changed


@dataclass(frozen=True, slots=True)
class PastPriceStops:
    """What the system would have told about past days, and what it only saw afterwards.

    `told` holds each call with the moment at which the system would have entered it.
    """

    told: Sequence[tuple[PriceCall, datetime]]
    seen: Sequence[PriceCall]
    # The days that show a live forecast, which keep what was told of them then.
    live: Collection[date]
    # The first day without such stops after a day, by the plant's pay and the firm's choice.
    until: Callable[[date], datetime | None]


def settle_past_price_calls(plant: Plant, period: Span, past: PastPriceStops) -> None:
    """Make the system's price stops of past days those of `past`. A stop that was entered before
    its hours was told and stays, and so does what a person's plan left of it. Hours that a person
    recorded are left alone. The caller holds the plant lock."""
    zone = ZoneInfo(plant.region.timezone)
    held = _held_price_calls(plant, *period)
    was_told = {
        row.pk
        for row, _ in held
        if row.planned
        and (row.created_at < row.starts_at or row.starts_at.astimezone(zone).date() in past.live)
    }
    settled = merge_spans(
        [
            *hours_people_decided(plant.pk, *period, observed=True),
            *(
                (row.starts_at, cast(datetime, row.ends_at))
                for row, _ in held
                if row.pk in was_told
            ),
        ]
    )
    wanted = {
        (True, run.starts_at, run.ends_at): (run, stated_at)
        for call, stated_at in past.told
        for run in call.runs(settled)
    } | {
        (False, run.starts_at, run.ends_at): (run, None)
        for call in past.seen
        for run in call.runs(settled)
    }
    for row, call in held:
        if row.pk in was_told:
            run: PriceCall | None = replace(
                call, until=past.until(row.starts_at.astimezone(zone).date())
            )
        else:
            run, _ = wanted.pop((row.planned, row.starts_at, call.ends_at), (None, None))
        # The limit and the prices stay as they were first told.
        if run is None or run.until != call.until:
            _revise_price_call(plant, row, run or call, cancel=run is None)
    for run, stated_at in wanted.values():
        _enter_price_call(plant, run, stated_at=stated_at)


def hide_price_calls(plant: Plant, *, hidden: bool) -> None:
    """Keep the hours of the system's price stops from the learning, or give them back to it. The
    caller holds the plant lock."""
    rows = list(
        PlantIncident.objects.select_for_update()
        .filter(plant=plant, automatic=True, cancelled_at__isnull=True, read_by_learning=hidden)
        .order_by("pk")
    )
    calls = price_calls_of(rows)
    for row in rows:
        row.read_by_learning = not hidden
        _revise_price_call(plant, row, calls[row.pk])
    request_forward_forecast_update(plant.pk)


def set_price_stops(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    *,
    automatic: bool,
    own_limit: Decimal | None = None,
) -> None:
    """Where the system calls the plant no more, the stops of the days to come go at once and none
    is entered any more. The firm's own limit, in TL/MWh, holds under any pay."""
    with transaction.atomic():
        actor = authorize_change(access, tenant_id, role=WorkspaceRole.ADMIN).user
        plant = lock_incident_plant(tenant_id, region_id, plant_id)
        now = timezone.now()
        today = plant_today(plant, now)
        paid = market_pays(plant, today + timedelta(days=1)) is True
        # Business rule: where the market does not pay, "off" takes back the firm's limit alone.
        # From its first market day on the plant is called like any other that never chose.
        PriceStopSetting.objects.create(
            plant=plant,
            automatic=automatic or not paid,
            own_limit=own_limit,
            changed_at=now,
            changed_by=actor,
        )
        if own_limit is None and not (automatic and paid):
            _, midnight = local_day_bounds(today, plant.region.timezone)
            settle_price_calls(plant, (midnight, midnight + timedelta(days=PLANNING_DAYS)), None)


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
        return _write(plant, row, actor, stated_at=stated_at)


def _create(
    actor: User,
    plant: Plant,
    key: UUID | None,
    values: dict[str, Any],
    *,
    wake: bool = True,
) -> PlantIncident:
    values.setdefault("grid_limit_mw", None)
    previous = _replay(actor, plant, key, values)
    if previous is not None:
        return previous
    row = prepare_incident(actor, plant, values=values)
    row.idempotency_key = key
    return _write(plant, row, actor, wake=wake)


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
            _create(
                actor,
                plant,
                key,
                {**values, "starts_at": starts_at, "ends_at": ends_at},
                wake=False,
            )
            for key, (starts_at, ends_at) in zip(keys, periods, strict=False)
        ]
        if check_impact is not None and not recorded:
            check_impact(plant, rows)
        if not recorded and rows:
            request_forward_forecast_update(plant.pk)
        return rows


def _period_key(key: UUID | None, index: int) -> UUID | None:
    return key if key is None or index == 0 else uuid5(key, str(index))


def prepare_incident_finish(
    actor: User,
    plant: Plant,
    *,
    incident_id: int,
    expected_revision: int,
    ends_at: datetime | None = None,
    cancel: bool = False,
    lock: bool = True,
    proposed_at: datetime | None = None,
) -> PlantIncident:
    rows = PlantIncident.objects.all()
    if lock:
        rows = rows.select_for_update()
    row = rows.get(pk=incident_id, plant=plant)
    # An end only the readings moved, which the person has not seen, yields to the person's.
    overrules = row.updated_by_id is None and row.revision == expected_revision + 1
    if row.revision != expected_revision and not overrules:
        raise StaleIncidentError(row)
    now = timezone.now()
    ended = row.ends_at is not None and row.ends_at <= now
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
        _refuse_later_return(
            ends_at,
            now,
            effect=row.effect,
            zone=ZoneInfo(plant.region.timezone),
            proposed_at=proposed_at,
        )
        row.ends_at = ends_at
        row.ended_from_production = False
        _refuse_overlap(plant, row, field="ends_at")
        _check_partial(plant, row)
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
    proposed_at: datetime | None = None,
) -> PlantIncident:
    with transaction.atomic():
        actor = authorize_change(access, tenant_id, role=WorkspaceRole.ADMIN).user
        plant = lock_incident_plant(tenant_id, region_id, plant_id)
        if ends_at is not None and (
            confirmed := _confirm_stated_end(actor, plant, incident_id, expected_revision, ends_at)
        ):
            return confirmed
        row = prepare_incident_finish(
            actor,
            plant,
            incident_id=incident_id,
            expected_revision=expected_revision,
            ends_at=ends_at,
            cancel=cancel,
            proposed_at=proposed_at,
        )
        if check_impact is not None:
            check_impact(plant, row)
        _write(plant, row, actor)
        return row


def _confirm_stated_end(
    actor: User, plant: Plant, incident_id: int, expected_revision: int, ends_at: datetime
) -> PlantIncident | None:
    """The stated end, where a question about it stands; None where it is another report."""
    row = PlantIncident.objects.select_for_update().get(pk=incident_id, plant=plant)
    if (row.revision, row.ends_at) != (expected_revision, ends_at):
        return None
    asked = current_open_loss_state(plant, row, timezone.now())
    if asked is None or asked[1].kind != OpenLossQuestionKind.RAN_OVER:
        return None
    return _back_as_stated(actor, plant, row, asked[1].stations_back)


def _back_as_stated(
    actor: User, plant: Plant, row: PlantIncident, answered: Collection[int]
) -> PlantIncident:
    """The record keeps its end and is not asked about again. Stations of it that were not
    `answered` about, since another record held them, get one of their own."""
    if set(row.stations_out).difference(answered):
        row = _move_end(actor, plant, row, answered, row.ends_at, None)
    _answer(plant, row.revisions.get(revision=row.revision), actor)
    # The meter may be comparing this end with its readings right now.
    open_loss_changed(plant.pk, timezone.now())
    return row


def _answer(plant: Plant, revision: IncidentRevision, actor: User) -> OpenLossAnswer:
    """The latest answer of a day stands for it: another loss may end, and ask again, in between.
    A page that shows the earlier one, known by its id, is out of date."""
    now = timezone.now()
    today = plant_today(plant, now)
    OpenLossAnswer.objects.filter(revision=revision, answered_on=today).delete()
    return OpenLossAnswer.objects.create(
        revision=revision, actor=actor, answered_at=now, answered_on=today
    )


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
        row = _running_loss(plant, incident_id, expected_revision, ends_at)
        if not set(stations_back) < set(row.stations_out):
            raise DomainError(ErrorCode.INVALID_REQUEST, UNEXPECTED, field="stations_back")
        back, rest = _divide(actor, plant, row, stations_back, ends_at, rest_ends_at=row.ends_at)
        if check_impact is not None:
            check_impact(plant, (back, rest))
        # In this order no moment between the two revisions reads fewer stations out than were.
        _write(plant, back, actor, wake=False)
        _write(plant, rest, actor, split_off=back)
        if rest.ends_at is None:
            _answer(plant, rest.revisions.get(revision=rest.revision), actor)
        return rest


def _running_loss(
    plant: Plant, incident_id: int, expected_revision: int, changed_at: datetime
) -> PlantIncident:
    row = PlantIncident.objects.select_for_update().get(pk=incident_id, plant=plant)
    if row.revision != expected_revision:
        raise StaleIncidentError(row)
    now = timezone.now()
    if not return_is_awaited(row, now):
        raise DomainError(ErrorCode.INCIDENT_CLOSED)
    _refuse_later_return(changed_at, now)
    return row


def change_panels(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    *,
    incident_id: int,
    expected_revision: int,
    ends_at: datetime,
    available_dc_mw: float,
    check_impact: Callable[[Plant, Sequence[PlantIncident]], None] | None = None,
) -> PlantIncident:
    """Another total of panels is in service: the record ends at that hour and one with the new
    total begins, so every past day keeps the total it had."""
    with transaction.atomic():
        actor = authorize_change(access, tenant_id, role=WorkspaceRole.ADMIN).user
        plant = lock_incident_plant(tenant_id, region_id, plant_id)
        row = _running_loss(plant, incident_id, expected_revision, ends_at)
        recorded = _recorded_values(row)
        if row.effect != OutageEffect.REDUCED_CAPACITY:
            raise DomainError(ErrorCode.INVALID_REQUEST, UNEXPECTED, field="available_dc_mw")
        if row.available_dc_mw == available_dc_mw:
            raise DomainError(ErrorCode.INVALID_REQUEST, SAME_PANELS, field="available_dc_mw")
        begun = prepare_incident(
            actor,
            plant,
            values={**recorded, "starts_at": ends_at, "available_dc_mw": available_dc_mw},
        )
        ended = prepare_incident(
            actor,
            plant,
            incident_id=row.pk,
            expected_revision=row.revision,
            values={**recorded, "ends_at": ends_at},
        )
        if check_impact is not None:
            check_impact(plant, (begun, ended))
        # In this order no moment between the two revisions counts all panels as in service.
        _write(plant, begun, actor, wake=False)
        _write(plant, ended, actor)
        if begun.ends_at is None:
            _answer(plant, begun.revisions.get(revision=begun.revision), actor)
        return ended


def _divide(
    actor: User,
    plant: Plant,
    row: PlantIncident,
    stations: Collection[int],
    ends_at: datetime,
    *,
    rest_ends_at: datetime | None,
) -> tuple[PlantIncident, PlantIncident]:
    """A new record of the stations that came back, and the old one with the rest. Unwritten."""
    recorded = _recorded_values(row)
    back = prepare_incident(
        actor,
        plant,
        values={**recorded, "stations_out": sorted(stations), "ends_at": ends_at},
    )
    rest = prepare_incident(
        actor,
        plant,
        incident_id=row.pk,
        expected_revision=row.revision,
        values={
            **recorded,
            "stations_out": [number for number in row.stations_out if number not in stations],
            "ends_at": rest_ends_at,
        },
    )
    return back, rest


def move_end_from_production(plant: Plant, row: PlantIncident, ends_at: datetime | None) -> None:
    """Without an end the stop goes on. The caller holds the locks a person's own correction
    takes."""
    moved = prepare_incident(
        None,
        plant,
        incident_id=row.pk,
        expected_revision=row.revision,
        values={**_recorded_values(row), "ends_at": ends_at},
    )
    moved.ended_from_production = ends_at is not None
    if ends_at is not None and not moved.planned:
        moved.planned = _was_planned_until_reopened(row) and not (
            whole_plant_outages_from(moved).filter(planned=True, starts_at__lt=ends_at).exists()
        )
    _write(plant, moved, None)


def _was_planned_until_reopened(row: PlantIncident) -> bool:
    """Whether the meter took the end from a plan and nobody has changed the record since."""
    reopening, *stated = row.revisions.order_by("-revision")[:2]
    return reopening.actor_id is None and any(revision.snapshot["planned"] for revision in stated)


def _move_end(
    actor: User,
    plant: Plant,
    row: PlantIncident,
    answered: Collection[int],
    ends_at: datetime | None,
    check_impact: ImpactCheck | None,
) -> PlantIncident:
    """A passed end becomes `ends_at`, or none until the return is reported. Of its stations that
    holds for those `answered` about; the rest keeps its end, and its question if open."""
    rest, split_off = set(row.stations_out).difference(answered), None
    if rest and row.ends_at is not None:
        stated_at = first_stated_at(row)
        split_off, moved = _divide(actor, plant, row, rest, row.ends_at, rest_ends_at=ends_at)
        _write(plant, split_off, actor, stated_at=stated_at, wake=False)
    else:
        moved = prepare_incident(
            actor,
            plant,
            incident_id=row.pk,
            expected_revision=row.revision,
            values={**_recorded_values(row), "ends_at": ends_at},
        )
    if check_impact is not None:
        check_impact(plant, moved)
    return _write(plant, moved, actor, split_off=split_off)


@dataclass(frozen=True, slots=True)
class RecordedOpenLossAnswer:
    incident: PlantIncident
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
    stations: Collection[int] | None = None,
    ends_at: datetime | None = None,
    check_impact: ImpactCheck | None = None,
) -> RecordedOpenLossAnswer:
    """The loss goes on, or ended at `ends_at`, which may be the end it was asked about. `stations`
    are those the question named; the answer is about the ones it still asks about."""
    if not isinstance(question, str) or question not in OpenLossQuestionKind.values:
        raise DomainError(ErrorCode.INVALID_REQUEST, UNEXPECTED, field="question")
    question_kind = OpenLossQuestionKind(question)
    if ends_at is not None and question_kind != OpenLossQuestionKind.RAN_OVER:
        raise DomainError(ErrorCode.INVALID_REQUEST, UNEXPECTED, field="ends_at")
    with transaction.atomic():
        actor = authorize_change(access, tenant_id, role=WorkspaceRole.ADMIN).user
        plant = lock_incident_plant(tenant_id, region_id, plant_id)
        row = PlantIncident.objects.select_for_update().get(pk=incident_id, plant=plant)
        if row.revision != expected_revision:
            raise StaleIncidentError(row)
        now = timezone.now()
        asked = current_open_loss_state(plant, row, now)
        if asked is None:
            if stations is not None:
                raise StaleIncidentError(row)
            raise DomainError(ErrorCode.INCIDENT_CLOSED)
        current_revision, state = asked
        if state.kind != question_kind or state.latest_answer_id != previous_answer_id:
            raise StaleIncidentError(row)
        answered = set(state.stations_back)
        if stations is not None and not (answered := answered.intersection(stations)):
            raise StaleIncidentError(row)
        if question_kind == OpenLossQuestionKind.RAN_OVER:
            if ends_at == row.ends_at:
                row = _back_as_stated(actor, plant, row, answered)
                return RecordedOpenLossAnswer(row, OpenLossQuestionState(None, None, None))
            row = _move_end(actor, plant, row, answered, ends_at, check_impact)
            current_revision = row.revisions.get(revision=row.revision)
        if question_kind == OpenLossQuestionKind.METER_CONTRADICTION:
            PartialLossContradiction.objects.filter(incident=row, resolved_at__isnull=True).update(
                resolved_at=now,
                resolution=ContradictionResolution.DISMISSED,
                resolved_by=actor,
            )
        if row.ends_at is not None:
            # An answer beside a stated end would confirm that end.
            return RecordedOpenLossAnswer(row, OpenLossQuestionState(None, None, None))
        answer = _answer(plant, current_revision, actor)
        return RecordedOpenLossAnswer(row, evaluate_open_loss_question(answer, answer.answered_on))
