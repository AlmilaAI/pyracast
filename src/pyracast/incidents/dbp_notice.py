from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from math import isfinite
from typing import Literal, TypeGuard

from django.db.models import Q

from pyracast.incidents.capacity_timeline import CapacityInService
from pyracast.incidents.capacity_timeline import in_force as covers
from pyracast.incidents.models import PARTIAL_EFFECTS, IncidentKind, OutageEffect, PlantIncident
from pyracast.incidents.open_losses import open_loss_states_for_incidents
from pyracast.incidents.operations import partial_outage
from pyracast.local_time import local_day_bounds
from pyracast.metering.code_state import is_operator_hold
from pyracast.metering.models import EpiasConnection, OfficialScheduleMapping
from pyracast.plants.capacity import Row, in_force, local_day, plant_capacity
from pyracast.plants.models import LicenceKind, Plant, PlantCapacity, SellerKind
from pyracast.plants.plan_source import MARKET_ZONE
from pyracast.plants.regime import RegimeRow, plant_regime

# Under EPDK Board Decision 14967 (Official Gazette 20 October 2026, no. 33406, Articles 3(a)
# and 4(a), Annex row 1), a licensed plant losing 30 MW or more of available capacity must be
# reported on DBP within one hour. Under the Transparency and Market Abuse Regulation (14 February
# 2026, no. 33168; amended 23 May 2026, no. 33262), the duty starts on 1 January 2027, changes
# update without delay (Article 7(1)), and aggregators file for their plants (Article 7(6)), which
# tell them at once. An aggregator counts 50 MW over its portfolio, so a plant's loss of any size
# concerns it. The platform's form (EPİAŞ user guide, April 2026, p. 5) takes a start, an end and
# the unavailable capacity per row, with as many rows as the capacity changes.
DBP_EFFECTIVE_FROM = date(2027, 1, 1)
DBP_PLANT_THRESHOLD_MW = 30.0

type ProposedAt = Callable[[Sequence[int]], Mapping[int, datetime]]
type Filer = Literal["plant", "aggregator"]
type Certainty = Literal["required", "possible"]


@dataclass(frozen=True, slots=True)
class DbpCapacityRow:
    """One capacity row of the platform's form: the plant's whole loss from start to end."""

    starts_at: datetime
    ends_at: datetime | None
    # A part of the plant is recorded in whole days, so the hour of such an edge is not known.
    starts_by_day: bool
    ends_by_day: bool
    available_mw: float | None
    unavailable_mw: float | None


@dataclass(frozen=True, slots=True)
class DbpNotice:
    certainty: Certainty
    filer: Filer
    planned: bool
    # Other records run during this one, so its rows carry their loss too.
    overlaps: bool
    facility: str
    eic: str | None
    uevcb: str | None
    rows: tuple[DbpCapacityRow, ...]
    # The expected day of return, while it has not passed; the form asks for an hour as well.
    return_on: date | None


@dataclass(frozen=True, slots=True)
class _Counted:
    """A record as the notice counts it."""

    incident: PlantIncident
    # Its recorded end, else the close of a day of return still awaited.
    until: datetime | None
    return_on: date | None


@dataclass(frozen=True, slots=True)
class _Stretch:
    """A part of an outage in which the same records and the same plant facts hold."""

    starts_at: datetime
    ends_at: datetime | None
    day: date
    regime: RegimeRow | None
    limit_mw: float | None
    lost_mw: float
    has_unknown: bool


@dataclass(frozen=True, slots=True)
class _Concern:
    certainty: Certainty
    filer: Filer
    day: date
    lost_mw: float | None = None


@dataclass(frozen=True, slots=True)
class _Evaluation:
    certainty: Certainty
    filer: Filer
    day: date
    rows: tuple[DbpCapacityRow, ...]
    overlaps: bool
    return_on: date | None


def _is_positive(value: float | None) -> TypeGuard[float]:
    return value is not None and isfinite(value) and value > 0


def _grid_limit_mw(capacity: Row, regime: RegimeRow | None) -> float | None:
    export_mw, inverter_mw = capacity.export_limit_mw, capacity.inverter_capacity_mw
    licence_mw = regime.licence_power_mwe if regime else None
    recorded = (export_mw, licence_mw, inverter_mw, regime.connection_power_mw if regime else None)
    if any(value is not None and not _is_positive(value) for value in recorded):
        return None
    if _is_positive(export_mw) and _is_positive(inverter_mw):
        return min(export_mw, inverter_mw)
    return next((value for value in recorded if _is_positive(value)), None)


def _power_out_mw(
    day: date, capacity: Row, limit_before: float, active: Sequence[PlantIncident]
) -> tuple[float, bool]:
    if any(item.effect == OutageEffect.PLANT_STOPPED for item in active):
        return limit_before, False
    has_unknown = any(item.effect == OutageEffect.UNKNOWN for item in active)
    partials = tuple(partial_outage(item) for item in active if item.effect in PARTIAL_EFFECTS)
    if not partials:
        return 0.0, has_unknown
    try:
        service = CapacityInService(day, capacity, partials)
        limits: list[float] = []
        if (inverter_left := service.inverter_ac_mw) is not None:
            limits.append(inverter_left)
        elif service.stations_out:
            limits.append(limit_before * (1.0 - service.share_out))
        if ceilings := [loss.panels_mw for loss in partials if loss.panels_mw is not None]:
            base_ac = capacity.inverter_capacity_mw or limit_before
            limits.append(base_ac * min(ceilings) / capacity.dc_capacity_mw)
    except ValueError:
        return 0.0, True
    return max(0.0, limit_before - max(0.0, min(limit_before, *limits))), has_unknown


def _change_points(
    start: datetime,
    end: datetime | None,
    records: Sequence[_Counted],
    days: Iterable[date],
) -> list[datetime]:
    zone = MARKET_ZONE.key
    edges = {edge for item in records for edge in (item.incident.starts_at, item.until) if edge}
    edges.update(local_day_bounds(day, zone)[0] for day in (*days, DBP_EFFECTIVE_FROM))
    inner = (edge for edge in edges if start < edge and (end is None or edge < end))
    return [start, *sorted(inner)]


def _stretch(
    starts_at: datetime,
    ends_at: datetime | None,
    records: Sequence[_Counted],
    capacities: Sequence[Row],
    regimes: Sequence[RegimeRow],
) -> _Stretch:
    day = local_day(starts_at, MARKET_ZONE.key)
    regime, capacity = in_force(regimes, day), in_force(capacities, day)
    limit = None if capacity is None else _grid_limit_mw(capacity, regime)
    lost_mw, has_unknown = 0.0, False
    if capacity is not None and limit is not None:
        active = [
            item.incident
            for item in records
            if covers((item.incident.starts_at, item.until), starts_at)
        ]
        power_out, has_unknown = _power_out_mw(day, capacity, limit, active)
        # Float noise only: a loss just under the threshold must not round up to it.
        lost_mw = round(min(limit, power_out), 6)
    return _Stretch(starts_at, ends_at, day, regime, limit, lost_mw, has_unknown)


def _concern(stretch: _Stretch) -> _Concern | None:
    regime, limit, lost_mw = stretch.regime, stretch.limit_mw, stretch.lost_mw
    filer: Filer = "aggregator" if regime and regime.seller == SellerKind.AGGREGATOR else "plant"
    if regime and regime.licence_kind != LicenceKind.LICENSED and filer == "plant":
        return None
    if limit is None:
        return _Concern("possible", filer, stretch.day)
    over_threshold = lost_mw >= DBP_PLANT_THRESHOLD_MW
    if over_threshold or (filer == "aggregator" and lost_mw > 0):
        certainty: Certainty = "required" if regime and over_threshold else "possible"
        return _Concern(certainty, filer, stretch.day, lost_mw)
    could_concern_filer = stretch.has_unknown and (
        filer == "aggregator" or limit >= DBP_PLANT_THRESHOLD_MW
    )
    return _Concern("possible", filer, stretch.day) if could_concern_filer else None


def _capacity_rows(
    outage: PlantIncident, stretches: Sequence[_Stretch], records: Sequence[_Counted]
) -> tuple[DbpCapacityRow, ...]:
    hours_known = {
        edge
        for item in records
        if item.incident.effect not in PARTIAL_EFFECTS
        for edge in (item.incident.starts_at, item.incident.ends_at)
    }
    if outage.effect in PARTIAL_EFFECTS:
        # A stop that begins at the midnight where this loss ends says nothing of its last hour.
        hours_known -= {outage.starts_at, outage.ends_at}
    rows: list[DbpCapacityRow] = []
    for stretch in stretches:
        limit, unavailable, available = stretch.limit_mw, None, None
        if limit is not None and stretch.lost_mw > 0:
            unavailable = round(stretch.lost_mw, 2)
            available = round(limit - stretch.lost_mw, 2)
        elif limit is not None and not stretch.has_unknown:
            continue
        row = DbpCapacityRow(
            starts_at=stretch.starts_at,
            ends_at=stretch.ends_at,
            starts_by_day=stretch.starts_at not in hours_known,
            ends_by_day=stretch.ends_at is not None and stretch.ends_at not in hours_known,
            available_mw=available,
            unavailable_mw=unavailable,
        )
        last = rows[-1] if rows else None
        if (
            last
            and last.ends_at == row.starts_at
            and (last.available_mw, last.unavailable_mw) == (available, unavailable)
        ):
            rows[-1] = replace(last, ends_at=row.ends_at, ends_by_day=row.ends_by_day)
        else:
            rows.append(row)
    return tuple(rows)


def _counted(incident: PlantIncident, awaited: date | None, today: date) -> _Counted:
    """A day of return that passed, or that a later answer used up, closes nothing."""
    return_on = awaited if not incident.ends_at and awaited and awaited >= today else None
    until = incident.ends_at
    if return_on:
        until = local_day_bounds(return_on, MARKET_ZONE.key)[1]
    return _Counted(incident, until, return_on)


def _overlaps(outage: _Counted, records: Sequence[_Counted]) -> bool:
    return any(
        item.incident.pk != outage.incident.pk
        and item.incident.effect != OutageEffect.UNKNOWN
        and (outage.until is None or item.incident.starts_at < outage.until)
        and (item.until is None or item.until > outage.incident.starts_at)
        for item in records
    )


def _evaluate_outage(
    outage: _Counted,
    records: Sequence[_Counted],
    now: datetime,
    capacities: Sequence[Row],
    regimes: Sequence[RegimeRow],
) -> _Evaluation | None:
    zone = MARKET_ZONE.key
    start, end = outage.incident.starts_at, outage.incident.ends_at
    start_day = local_day(start, zone)
    horizon = (
        local_day(end - timedelta(microseconds=1), zone)
        if end
        else max(start_day, local_day(now, zone), outage.return_on or start_day)
    )
    if horizon < DBP_EFFECTIVE_FROM:
        return None
    days = [row.first_day for row in capacities] + [row.first_day for row in regimes]
    points = _change_points(start, outage.until, records, days)
    stretches = [
        _stretch(since, until, records, capacities, regimes)
        for since, until in zip(points, [*points[1:], end], strict=True)
    ]
    duty_from = local_day_bounds(DBP_EFFECTIVE_FROM, zone)[0]
    concerns = [
        (stretch.ends_at is None or stretch.ends_at > now, concern)
        for stretch in stretches
        if stretch.starts_at >= duty_from and (concern := _concern(stretch))
    ]
    if not concerns:
        return None
    # Who files follows the seller of the time still ahead; a duty already met in the past stays.
    _, current = max(
        concerns,
        key=lambda item: (item[0], item[1].certainty == "required", item[1].lost_mw or -1.0),
    )
    required = any(concern.certainty == "required" for _, concern in concerns)
    return _Evaluation(
        "required" if required else "possible",
        current.filer,
        current.day,
        _capacity_rows(outage.incident, stretches, records),
        _overlaps(outage, records),
        outage.return_on,
    )


def _records_beside(plant: Plant, listed: Sequence[PlantIncident]) -> list[PlantIncident]:
    """Every record of the plant that runs during a listed one, on whatever page it stands."""
    since = min(item.starts_at for item in listed)
    return list(
        PlantIncident.objects.filter(
            Q(ends_at__isnull=True) | Q(ends_at__gt=since),
            plant=plant,
            cancelled_at__isnull=True,
        )
        .exclude(kind=IncidentKind.PRICE)
        .select_related("declared_configuration")
    )


def _uevcb_on(mappings: Iterable[OfficialScheduleMapping], day: date) -> str | None:
    codes = {
        unit.uevcb_eic
        for mapping in mappings
        if mapping.starts_on <= day and (not mapping.ends_before or day < mapping.ends_before)
        for unit in mapping.units.all()
    }
    return next(iter(codes)) if len(codes) == 1 else None


def dbp_notices_for_list(
    plant: Plant, incidents: Sequence[PlantIncident], *, now: datetime, proposed_at: ProposedAt
) -> dict[int, DbpNotice]:
    """A record an approval made was entered when `proposed_at` says it was proposed."""
    open_outages = [
        item
        for item in incidents
        if not item.cancelled_at
        and item.kind != IncidentKind.PRICE
        and (not item.ends_at or item.ends_at > now)
    ]
    if not open_outages or plant.region.timezone != MARKET_ZONE.key:
        return {}
    regimes: tuple[RegimeRow, ...] = info[1] if (info := plant_regime(plant)) else ()
    try:
        _, capacities = plant_capacity(plant)
    except PlantCapacity.DoesNotExist:
        capacities = ()
    incidents = _records_beside(plant, open_outages)
    states = open_loss_states_for_incidents(
        plant, [item for item in incidents if item.expected_return_on], now
    )
    today = local_day(now, MARKET_ZONE.key)
    records = [
        _counted(
            item,
            states[item.pk].expected_return_on if item.pk in states else item.expected_return_on,
            today,
        )
        for item in incidents
    ]
    # Read again here, so a record cancelled or ended since the page was read gets no card.
    listed = {item.pk for item in open_outages}
    evaluated = {
        item.incident: result
        for item in records
        if item.incident.pk in listed
        and (not item.incident.ends_at or item.incident.ends_at > now)
        and (result := _evaluate_outage(item, records, now, capacities, regimes))
    }
    if not evaluated:
        return {}
    proposed = proposed_at([item.pk for item in evaluated])
    connection = EpiasConnection.objects.filter(plant_id=plant.pk).first()
    if connection and not (connection.enabled or is_operator_hold(connection)):
        connection = None
    facility = (connection.name if connection else "") or plant.name
    config_eic = getattr(plant.current_configuration, "eic", "")
    plant_eic = (connection.eic if connection else "") or config_eic
    mappings = OfficialScheduleMapping.objects.filter(plant_id=plant.pk, revoked_at__isnull=True)
    prefetched = list(mappings.prefetch_related("units"))
    return {
        outage.pk: DbpNotice(
            certainty=result.certainty,
            filer=result.filer,
            planned=outage.starts_at > proposed.get(outage.pk, outage.created_at),
            overlaps=result.overlaps,
            facility=facility,
            eic=plant_eic or getattr(outage.declared_configuration, "eic", "") or None,
            uevcb=_uevcb_on(prefetched, result.day),
            rows=result.rows,
            return_on=result.return_on,
        )
        for outage, result in evaluated.items()
    }
