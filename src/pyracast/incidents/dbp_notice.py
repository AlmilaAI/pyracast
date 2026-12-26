from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from math import isfinite
from typing import Literal, TypeGuard

from pyracast.incidents.capacity_timeline import CapacityInService, PartialOutage
from pyracast.incidents.models import PARTIAL_EFFECTS, IncidentKind, OutageEffect, PlantIncident
from pyracast.local_time import local_day_bounds
from pyracast.metering.code_state import is_operator_hold
from pyracast.metering.models import EpiasConnection, OfficialScheduleMapping
from pyracast.plants.capacity import Row, in_force, local_day, plant_capacity
from pyracast.plants.models import LicenceKind, Plant, PlantCapacity, SellerKind
from pyracast.plants.plan_source import MARKET_ZONE
from pyracast.plants.regime import RegimeRow, plant_regime

# EPDK Decision 14967 (RG 20/10/2026 no. 33406) Art. 3(a), 4(a) & Annex Row 1: >= 30 MW plant
# unavailability within 1 h. Transparency Regulation (RG 14/02/2026 no. 33168, amended RG
# 23/05/2026 no. 33262): effective 01/01/2027; Art. 7(1) updates; Art. 7(6) aggregator files.
DBP_EFFECTIVE_FROM = date(2027, 1, 1)
DBP_PLANT_THRESHOLD_MW = 30.0
MAX_PLAUSIBLE_DC_AC_RATIO = 2.5  # Licence Regulation Art. 12(15) caps solar DC at 2x MWe.
_THRESH = DBP_PLANT_THRESHOLD_MW - 1e-6
_ZONE = MARKET_ZONE.key

type _Hit = tuple[
    int, float, Literal["required", "possible"], RegimeRow | None, date, float | None, float | None
]


@dataclass(frozen=True, slots=True)
class DbpNotice:
    certainty: Literal["required", "possible"]
    filer: Literal["plant", "aggregator"]
    facility: str
    eic: str | None
    uevcb: str | None
    available_mw: float | None
    unavailable_mw: float | None


def _pos(value: float | None) -> TypeGuard[float]:
    return value is not None and isfinite(value) and value > 0


def _loss_at(
    day: date, cap: Row, limit: float, active: Sequence[PlantIncident]
) -> tuple[float, bool]:
    if any(i.effect == OutageEffect.PLANT_STOPPED for i in active):
        return limit, False
    has_unk = any(i.effect == OutageEffect.UNKNOWN for i in active)
    partials = tuple(
        PartialOutage(i.starts_at, i.ends_at, frozenset(i.stations_out), i.available_dc_mw)
        for i in active
        if i.effect in PARTIAL_EFFECTS
    )
    if not partials:
        return 0.0, has_unk
    service = CapacityInService(day, cap, partials)
    try:
        caps: list[float] = []
        if (inv_left := service.inverter_ac_mw) is not None:
            caps.append(inv_left)
        elif service.stations_out:
            caps.append(limit * (1.0 - service.share_out))
        if ceilings := [p.panels_mw for p in partials if p.panels_mw is not None]:
            base = cap.inverter_capacity_mw if _pos(cap.inverter_capacity_mw) else limit
            caps.append(base * min(ceilings) / cap.dc_capacity_mw)
    except ValueError:
        return 0.0, True
    return max(0.0, limit - max(0.0, min(limit, *caps))), has_unk


def _eval_moment(
    day: date, reg: RegimeRow | None, cap: Row | None, active: Sequence[PlantIncident]
) -> _Hit | None:
    possible: _Hit = (1, -1.0, "possible", reg, day, None, None)
    if cap is None:
        return possible
    exp, inv = cap.export_limit_mw, cap.inverter_capacity_mw
    lic, conn = (reg.licence_power_mwe, reg.connection_power_mw) if reg else (None, None)
    vals = (exp, lic, inv, conn)
    if any(v is not None and (not isfinite(v) or v <= 0) for v in vals) or not (
        pos := [v for v in vals if _pos(v)]
    ):
        return possible
    limit = min(exp, inv) if (_pos(exp) and _pos(inv)) else pos[0]
    max_grid = max([v for v in (exp, lic, conn) if _pos(v)], default=limit)
    dc = cap.dc_capacity_mw
    upper = max(max_grid, dc if isfinite(dc) and dc > limit * MAX_PLAUSIBLE_DC_AC_RATIO else 0.0)
    loss, has_unk = _loss_at(day, cap, limit, active)
    if loss >= _THRESH:
        unavail = round(min(limit, loss), 2)
        avail = round(max(0.0, limit - unavail), 2)
        cert: Literal["required", "possible"] = "required" if reg else "possible"
        return (2 if reg else 1, unavail, cert, reg, day, avail, unavail)
    if (loss > 0 and upper > limit and upper * loss / limit >= _THRESH) or (
        has_unk and upper >= _THRESH
    ):
        return possible
    return None


def _best_for_incident(
    inc: PlantIncident,
    open_rows: Sequence[PlantIncident],
    today: date,
    cap_rows: Sequence[Row],
    reg_rows: Sequence[RegimeRow],
) -> _Hit | None:
    start = local_day(inc.starts_at, _ZONE)
    last = local_day(inc.ends_at - timedelta(microseconds=1), _ZONE) if inc.ends_at else None
    if (last or max(start, today, inc.expected_return_on or start)) < DBP_EFFECTIVE_FROM:
        return None
    others = [
        o
        for o in open_rows
        if o.pk != inc.pk
        and (o.ends_at is None or o.ends_at > inc.starts_at)
        and (inc.ends_at is None or o.starts_at < inc.ends_at)
    ]
    first = max(start, DBP_EFFECTIVE_FROM)
    marks = [first, today, *(r.first_day for r in cap_rows), *(r.first_day for r in reg_rows)]
    marks.extend(local_day(o.starts_at, _ZONE) for o in others)
    best: _Hit | None = None
    for day in sorted({d for d in marks if d >= first and (last is None or d <= last)}):
        reg = in_force(reg_rows, day)
        if reg and reg.licence_kind != LicenceKind.LICENSED:
            continue
        cap = in_force(cap_rows, day)
        day_start, day_end = local_day_bounds(day, _ZONE)
        anchor = max(day_start, inc.starts_at)
        moments = {anchor} | {
            o.starts_at
            for o in others
            if anchor < o.starts_at < day_end and (inc.ends_at is None or o.starts_at < inc.ends_at)
        }
        for m in sorted(moments):
            active = [
                o
                for o in (inc, *others)
                if o.starts_at <= m and (o.ends_at is None or o.ends_at > m)
            ]
            if (hit := _eval_moment(day, reg, cap, active)) and (
                best is None or hit[:2] > best[:2]
            ):
                best = hit
    return best


def dbp_notices_for_list(
    plant: Plant, incidents: Sequence[PlantIncident], *, now: datetime
) -> dict[int, DbpNotice]:
    """Compute quiet DBP notices for open/coming outages using only the rows already loaded."""
    open_rows = [
        r
        for r in incidents
        if r.cancelled_at is None
        and r.kind != IncidentKind.PRICE
        and (r.ends_at is None or r.ends_at > now)
    ]
    if plant.region.timezone != _ZONE or not open_rows:
        return {}
    reg_rows: tuple[RegimeRow, ...] = info[1] if (info := plant_regime(plant)) else ()
    try:
        _, cap_rows = plant_capacity(plant)
    except PlantCapacity.DoesNotExist:
        cap_rows = ()
    today = local_day(now, _ZONE)
    hits = [
        (i, h)
        for i in open_rows
        if (h := _best_for_incident(i, open_rows, today, cap_rows, reg_rows))
    ]
    if not hits:
        return {}
    conn = EpiasConnection.objects.filter(plant_id=plant.pk).first()
    live = conn if conn and (conn.enabled or is_operator_hold(conn)) else None
    facility = (live.name if live else "") or plant.name
    cfg = plant.current_configuration
    plant_eic = (live.eic if live else "") or (cfg.eic if cfg else "")
    qs = OfficialScheduleMapping.objects.filter(plant_id=plant.pk, revoked_at__isnull=True)
    mappings = [
        (m.starts_on, m.ends_before, [u.uevcb_eic for u in m.units.all()])
        for m in qs.prefetch_related("units")
    ]
    notices: dict[int, DbpNotice] = {}
    for inc, (_, _, certainty, reg, peak, avail_mw, unavail_mw) in hits:
        units = {u for s, e, us in mappings if s <= peak and (e is None or peak < e) for u in us}
        decl = inc.declared_configuration if inc.declared_configuration_id else None
        notices[inc.pk] = DbpNotice(
            certainty=certainty,
            filer="aggregator" if reg and reg.seller == SellerKind.AGGREGATOR else "plant",
            facility=facility,
            eic=plant_eic or (decl.eic if decl else "") or None,
            uevcb=next(iter(units)) if len(units) == 1 else None,
            available_mw=avail_mw,
            unavailable_mw=unavail_mw,
        )
    return notices
