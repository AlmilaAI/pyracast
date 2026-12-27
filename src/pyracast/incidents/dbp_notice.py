from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from math import isfinite
from typing import Literal, TypeGuard

from pyracast.incidents.capacity_timeline import CapacityInService
from pyracast.incidents.models import PARTIAL_EFFECTS, IncidentKind, OutageEffect, PlantIncident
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
# concerns it.
DBP_EFFECTIVE_FROM = date(2027, 1, 1)
DBP_PLANT_THRESHOLD_MW = 30.0

type Filer = Literal["plant", "aggregator"]
type Certainty = Literal["required", "possible"]


@dataclass(frozen=True, slots=True)
class DbpNotice:
    certainty: Certainty
    filer: Filer
    facility: str
    eic: str | None
    uevcb: str | None
    available_mw: float | None
    unavailable_mw: float | None


@dataclass(frozen=True, slots=True)
class _Evaluation:
    certainty: Certainty
    filer: Filer
    day: date
    available_mw: float | None = None
    unavailable_mw: float | None = None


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


def _evaluate_moment(
    day: date, regime: RegimeRow | None, capacity: Row | None, active: Sequence[PlantIncident]
) -> _Evaluation | None:
    filer: Filer = "aggregator" if regime and regime.seller == SellerKind.AGGREGATOR else "plant"
    if capacity is None or (limit := _grid_limit_mw(capacity, regime)) is None:
        return _Evaluation("possible", filer, day)
    lost_mw, has_unknown = _power_out_mw(day, capacity, limit, active)
    threshold = DBP_PLANT_THRESHOLD_MW - 1e-6
    concerns_filer = lost_mw >= threshold or (filer == "aggregator" and lost_mw > 0)
    if concerns_filer:
        unavailable = round(min(limit, lost_mw), 2)
        available = round(max(0.0, limit - unavailable), 2)
        certainty: Certainty = "required" if regime and lost_mw >= threshold else "possible"
        return _Evaluation(certainty, filer, day, available, unavailable)
    could_concern_filer = has_unknown and (filer == "aggregator" or limit >= threshold)
    return _Evaluation("possible", filer, day) if could_concern_filer else None


def _evaluate_outage(
    outage: PlantIncident,
    open_outages: Sequence[PlantIncident],
    today: date,
    capacities: Sequence[Row],
    regimes: Sequence[RegimeRow],
) -> _Evaluation | None:
    def covers(item: PlantIncident, moment: datetime) -> bool:
        return item.starts_at <= moment and (item.ends_at is None or item.ends_at > moment)

    zone = MARKET_ZONE.key
    start_day = local_day(outage.starts_at, zone)
    end = outage.ends_at
    end_day = local_day(end - timedelta(microseconds=1), zone) if end else None
    horizon = end_day or max(start_day, today, outage.expected_return_on or start_day)
    if horizon < DBP_EFFECTIVE_FROM:
        return None
    first_day = max(start_day, DBP_EFFECTIVE_FROM)
    marks = {first_day, today}
    marks.update(row.first_day for row in capacities)
    marks.update(row.first_day for row in regimes)
    marks.update(local_day(item.starts_at, zone) for item in open_outages)
    results: list[_Evaluation] = []
    for day in sorted(day for day in marks if first_day <= day <= (end_day or day)):
        regime = in_force(regimes, day)
        if (
            regime
            and regime.licence_kind != LicenceKind.LICENSED
            and regime.seller != SellerKind.AGGREGATOR
        ):
            continue
        day_start, day_end = local_day_bounds(day, zone)
        anchor = max(day_start, outage.starts_at)
        moments = {anchor}
        for item in open_outages:
            if anchor < item.starts_at < day_end and covers(outage, item.starts_at):
                moments.add(item.starts_at)
        for moment in sorted(moments):
            active = [item for item in open_outages if covers(item, moment)]
            if result := _evaluate_moment(day, regime, in_force(capacities, day), active):
                results.append(result)
    return max(results, key=lambda row: (row.certainty, row.unavailable_mw or -1.0), default=None)


def _uevcb_on(mappings: Iterable[OfficialScheduleMapping], day: date) -> str | None:
    codes = {
        unit.uevcb_eic
        for mapping in mappings
        if mapping.starts_on <= day and (not mapping.ends_before or day < mapping.ends_before)
        for unit in mapping.units.all()
    }
    return next(iter(codes)) if len(codes) == 1 else None


def dbp_notices_for_list(
    plant: Plant, incidents: Sequence[PlantIncident], *, now: datetime
) -> dict[int, DbpNotice]:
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
    today = local_day(now, MARKET_ZONE.key)
    evaluated = {
        item: result
        for item in open_outages
        if (result := _evaluate_outage(item, open_outages, today, capacities, regimes))
    }
    if not evaluated:
        return {}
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
            facility=facility,
            eic=plant_eic or getattr(outage.declared_configuration, "eic", "") or None,
            uevcb=_uevcb_on(prefetched, result.day),
            available_mw=result.available_mw,
            unavailable_mw=result.unavailable_mw,
        )
        for outage, result in evaluated.items()
    }
