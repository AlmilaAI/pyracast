import hashlib
import json
import math
import re
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from itertools import groupby
from typing import Literal

from django.core.serializers.json import DjangoJSONEncoder

from pyracast.eic import normalize_eic
from pyracast.plants.capacity import CapacityArray, Row
from pyracast.plants.known_plants import KnownPlantFacts, load_known_plants
from pyracast.plants.models import (
    ArrayPlacement,
    LicenceKind,
    MountKind,
    Plant,
    PlantConfiguration,
    PlantSubmission,
)
from pyracast.plants.regime import RegimeRow
from pyracast.plants.registration_rules import (
    DIRECTION_AZIMUTH,
    MountCard,
    PanelDirection,
    SiteEquipmentChoice,
    equipment_presence,
)
from pyracast.regions.models import Region

type FactStatus = Literal["agrees", "differs", "missing_in_record"]
type RecordVerdict = Literal["agrees", "differs", "incomplete"]
type EpiasCardState = Literal[
    "", "automatic", "awaiting_customer", "checking", "needs_check", "not_connected"
]

# ~2 ha/MWp utility solar footprint; 0.15 * sqrt(MWp) covers center-to-corner on elongated sites.
MIN_SITE_RADIUS_KM = 0.25
SITE_RADIUS_FACTOR_KM = 0.15
POWER_TOL = 1e-4
_COMBINING = re.compile(r"[\u0300-\u036f]")
_STORAGE_NAME = re.compile(r"\b(?:dges|depolamali)\b")
_EQUIPMENT = {equipment_presence(c): c.value for c in SiteEquipmentChoice}


def _folded(text: str) -> str:
    stripped = _COMBINING.sub("", unicodedata.normalize("NFKD", text))
    return " ".join(stripped.casefold().replace("\u0131", "i").split())


def _name_implies_storage(name: str | None) -> bool:
    return bool(name and _STORAGE_NAME.search(_folded(name)))


def _distance_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = (
        math.sin((lat2 - lat1) / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    )
    return 2 * 6371.0088 * math.asin(math.sqrt(min(1.0, h)))


def site_radius_km(dc_mw: float | None, permitted_mw: float | None) -> float:
    """Allowed site radius derived strictly from the public record's own power."""
    power = dc_mw or (permitted_mw * 1.3 if permitted_mw else None)
    if not power or power <= 0:
        return MIN_SITE_RADIUS_KM
    return max(MIN_SITE_RADIUS_KM, SITE_RADIUS_FACTOR_KM * math.sqrt(power))


def _card(placement: str) -> str:
    return (
        MountCard.GROUND_FIXED.value if placement == ArrayPlacement.GROUND else MountCard.ROOF.value
    )


def _entry_mounting(arrays: Sequence[CapacityArray]) -> tuple[str, str | None]:
    if len(arrays) == 1:
        a = arrays[0]
        if a.placement == ArrayPlacement.GROUND and a.mount == MountKind.SINGLE_AXIS:
            return MountCard.TRACKER.value, None
        if a.mount == MountKind.FIXED and a.placement in (
            ArrayPlacement.GROUND,
            ArrayPlacement.ROOF,
        ):
            card = _card(a.placement)
            if "azimuth" in a.provenance or a.azimuth is None:
                return card, PanelDirection.NOT_SURE.value
            for name, deg in DIRECTION_AZIMUTH.items():
                gap = abs(a.azimuth - deg) % 360.0
                if min(gap, 360.0 - gap) <= 1.0:
                    return card, name
            return card, f"{a.azimuth:g}°"
        if a.mount == MountKind.DUAL_AXIS:
            return MountCard.DUAL_AXIS.value, None
        if a.mount == MountKind.OTHER:
            return MountCard.OTHER.value, a.other_description or None
    if len(arrays) == 2 and all(
        a.mount == MountKind.FIXED and a.placement == arrays[0].placement for a in arrays
    ):
        az = {
            round(a.azimuth)
            for a in arrays
            if a.azimuth is not None and "azimuth" not in a.provenance
        }
        if az == {90, 270} and {a.dc_share for a in arrays} == {Decimal("0.500000")}:
            return _card(arrays[0].placement), PanelDirection.EAST_WEST.value
    return "custom", None


def _status(missing: bool, ok: bool) -> FactStatus:
    return "missing_in_record" if missing else ("agrees" if ok else "differs")


def _close(a: float | None, b: float | None) -> bool:
    return (
        a is not None and b is not None and math.isclose(a, b, rel_tol=POWER_TOL, abs_tol=POWER_TOL)
    )


@dataclass(frozen=True, slots=True)
class _Submitted:
    region: Region
    plant: Plant
    declaration: PlantSubmission | PlantConfiguration | None
    capacity_rows: Sequence[Row]
    regime_rows: Sequence[RegimeRow]
    row: Row | None
    regime: RegimeRow | None
    eic: str
    verified_eic: bool
    registered_name: str


@dataclass(frozen=True, slots=True)
class ComparedFact:
    key: str
    status: FactStatus
    record: object
    entry: object
    extra: dict[str, object] | None = None

    def audit_entry(self) -> dict[str, object]:
        return {
            "status": self.status,
            "record": self.record,
            "entry": self.entry,
            **(self.extra or {}),
        }


@dataclass(frozen=True, slots=True)
class PublicRecordComparison:
    as_of: date
    eic: str
    verdict: RecordVerdict
    facts: tuple[ComparedFact, ...]
    sources: tuple[str, ...]
    check_yourself: tuple[str, ...] = ()
    other_workspaces: int = 0
    inverter_capacity_mw: float | None = None
    province: str | None = None
    epias_card_state: EpiasCardState = ""
    pending_replacement: dict[str, str] | None = None
    fingerprint: str = ""

    @property
    def differences(self) -> tuple[ComparedFact, ...]:
        return tuple(f for f in self.facts if f.status == "differs")

    def audit_details(self) -> dict[str, object]:
        return {
            "as_of": self.as_of.isoformat(),
            "eic": self.eic,
            "verdict": self.verdict,
            "compared": {f.key: f.audit_entry() for f in self.facts},
            "check_yourself": list(self.check_yourself),
            "inverter_capacity_mw": self.inverter_capacity_mw,
            "province": self.province,
            "other_workspaces": self.other_workspaces,
            "epias_card_state": self.epias_card_state,
            "pending_replacement": self.pending_replacement,
        }


def _check_code(k: KnownPlantFacts, s: _Submitted) -> ComparedFact:
    ok = s.verified_eic and s.eic == k.eic
    return ComparedFact(
        "code", _status(False, ok), k.eic, s.eic if ok else {"eic": s.eic, "verified": False}
    )


def _check_name(k: KnownPlantFacts, s: _Submitted) -> ComparedFact:
    allowed = {_folded(n) for n in (k.name, s.registered_name) if n and n.strip()}
    return ComparedFact(
        "name",
        _status(not allowed, _folded(s.plant.name) in allowed),
        k.name or s.registered_name or None,
        s.plant.name,
    )


def _check_dc_power(k: KnownPlantFacts, s: _Submitted) -> ComparedFact:
    one = len(s.capacity_rows) == 1
    entry: object = (
        s.row.dc_capacity_mw
        if s.row and one
        else ([r.dc_capacity_mw for r in s.capacity_rows] or None)
    )
    ok = one and _close(s.row.dc_capacity_mw if s.row else None, k.dc_capacity_mw)
    return ComparedFact(
        "dc_capacity_mw", _status(k.dc_capacity_mw is None, ok), k.dc_capacity_mw, entry
    )


def _check_permitted_power(k: KnownPlantFacts, s: _Submitted) -> ComparedFact:
    export = s.row.export_limit_mw if s.row and len(s.capacity_rows) == 1 else None
    powers = {r.licence_power_mwe for r in s.regime_rows}
    licence = s.regime.licence_power_mwe if s.regime and len(powers) == 1 else None
    if licence is not None and export is not None and not _close(licence, export):
        entry: object = {"licence_power_mwe": licence, "export_limit_mw": export}
    else:
        entry = licence if licence is not None else export
    ok = (
        len(s.capacity_rows) == 1
        and len(powers) <= 1
        and (export is not None or licence is not None)
        and (export is None or _close(export, k.permitted_power_mw))
        and (licence is None or _close(licence, k.permitted_power_mw))
    )
    return ComparedFact(
        "permitted_power_mw", _status(k.permitted_power_mw is None, ok), k.permitted_power_mw, entry
    )


def _check_place(k: KnownPlantFacts, s: _Submitted) -> ComparedFact:
    entry = [s.region.latitude, s.region.longitude]
    if k.latitude is None or k.longitude is None:
        return ComparedFact("place", "missing_in_record", None, entry)
    dist = round(
        _distance_km((s.region.latitude, s.region.longitude), (k.latitude, k.longitude)), 3
    )
    radius = round(site_radius_km(k.dc_capacity_mw, k.permitted_power_mw), 3)
    return ComparedFact(
        "place",
        _status(False, dist <= radius),
        [k.latitude, k.longitude],
        entry,
        {"distance_km": dist, "radius_km": radius},
    )


def _check_licence(k: KnownPlantFacts, s: _Submitted) -> ComparedFact:
    rec = {
        "licence_kind": LicenceKind.LICENSED.value,
        "seller": k.seller,
        "scheme": k.scheme,
        "scheme_ends_on": k.scheme_ends_on.isoformat() if k.scheme_ends_on else None,
    }
    r = s.regime
    # A new support price or licence power is no new step here; the record states no price.
    pay = [
        (row.licence_kind, row.seller, row.seller_other, row.scheme, row.scheme_ends_on)
        for row in s.regime_rows
    ]
    steps = len(list(groupby(pay)))
    entry = (
        {
            "licence_kind": r.licence_kind,
            "seller": r.seller,
            "seller_other": r.seller_other,
            "scheme": r.scheme,
            "scheme_ends_on": r.scheme_ends_on.isoformat() if r.scheme_ends_on else None,
            **({"steps": steps} if steps > 1 else {}),
        }
        if r is not None
        else None
    )
    if r is None or steps != 1:
        return ComparedFact("licence", "differs", rec, entry)
    differs = (
        r.licence_kind != LicenceKind.LICENSED
        or (k.seller is not None and (r.seller != k.seller or bool(r.seller_other)))
        or (k.scheme is not None and (r.scheme != k.scheme or r.scheme_ends_on != k.scheme_ends_on))
    )
    status: FactStatus = (
        "differs" if differs else _status(k.seller is None or k.scheme is None, True)
    )
    return ComparedFact("licence", status, rec, entry)


def _check_mounting(k: KnownPlantFacts, s: _Submitted) -> ComparedFact:
    card, direction = _entry_mounting(s.row.arrays) if s.row else ("none", None)
    if k.mount_card is None:
        status: FactStatus = "missing_in_record"
    elif k.mount_card in (MountCard.TRACKER, MountCard.DUAL_AXIS):
        status = _status(False, card == k.mount_card)
    elif card != k.mount_card:
        status = "differs"
    else:
        status = _status(k.direction is None, direction == k.direction)
    return ComparedFact(
        "mounting",
        status,
        {"mount_card": k.mount_card, "direction": k.direction},
        {"mount_card": card, "direction": direction},
    )


def _check_production_start(k: KnownPlantFacts, s: _Submitted) -> ComparedFact:
    start = s.declaration.production_start if s.declaration else None
    ok = start == k.production_start and (s.row is None or s.row.first_day == k.production_start)
    return ComparedFact(
        "production_start",
        _status(k.production_start is None, ok),
        k.production_start.isoformat() if k.production_start else None,
        start.isoformat() if start else None,
    )


def _check_site_equipment(k: KnownPlantFacts, s: _Submitted) -> ComparedFact:
    pair = (s.row.storage.present, s.row.other_generation.present) if s.row else (None, None)
    entry = (
        _EQUIPMENT.get((pair[0], pair[1])) if pair[0] is not None and pair[1] is not None else None
    )
    ok = (
        s.row is not None
        and k.site_equipment is not None
        and pair == equipment_presence(k.site_equipment)
    )
    return ComparedFact(
        "site_equipment", _status(k.site_equipment is None, ok), k.site_equipment, entry
    )


FACT_CHECKS: tuple[Callable[[KnownPlantFacts, _Submitted], ComparedFact], ...] = (
    _check_code,
    _check_name,
    _check_dc_power,
    _check_permitted_power,
    _check_place,
    _check_licence,
    _check_mounting,
    _check_production_start,
    _check_site_equipment,
)


def _check_yourself_keys(
    known: KnownPlantFacts, facts: tuple[ComparedFact, ...]
) -> tuple[str, ...]:
    by_key = {f.key: f.status for f in facts}
    keys = [k for k in ("place", "permitted_power_mw") if by_key.get(k) == "missing_in_record"]
    if by_key.get("site_equipment") == "missing_in_record" and _name_implies_storage(known.name):
        keys.append("site_equipment")
    return tuple(keys)


def compare_public_record(
    region: Region,
    plant: Plant,
    declaration_record: PlantSubmission | PlantConfiguration | None,
    capacity_rows: Sequence[Row],
    regime_rows: Sequence[RegimeRow],
    *,
    eic: str,
    verified_eic: bool,
    registered_name: str = "",
    other_workspaces: int = 0,
    review_round: int = 0,
    epias_card_state: EpiasCardState = "",
    pending_replacement: dict[str, str] | None = None,
) -> PublicRecordComparison | None:
    normalized = normalize_eic(eic)
    catalog = load_known_plants()
    known = catalog.by_eic.get(normalized) if normalized else None
    if known is None:
        return None
    sub = _Submitted(
        region,
        plant,
        declaration_record,
        capacity_rows,
        regime_rows,
        capacity_rows[0] if capacity_rows else None,
        regime_rows[0] if regime_rows else None,
        normalized,
        verified_eic,
        registered_name,
    )
    facts = tuple(check(known, sub) for check in FACT_CHECKS)
    check_yourself = _check_yourself_keys(known, facts)
    verdict: RecordVerdict = (
        "differs"
        if any(f.status == "differs" for f in facts)
        else ("incomplete" if check_yourself else "agrees")
    )
    result = PublicRecordComparison(
        as_of=catalog.as_of,
        eic=known.eic,
        verdict=verdict,
        facts=facts,
        sources=known.sources,
        check_yourself=check_yourself,
        other_workspaces=other_workspaces,
        inverter_capacity_mw=sub.row.inverter_capacity_mw if sub.row else None,
        province=known.province,
        epias_card_state=epias_card_state,
        pending_replacement=pending_replacement,
    )
    digest_input = {
        **result.audit_details(),
        "sources": list(known.sources),
        "review_round": review_round,
    }
    fingerprint = hashlib.sha256(
        json.dumps(
            digest_input, cls=DjangoJSONEncoder, sort_keys=True, separators=(",", ":")
        ).encode()
    ).hexdigest()
    return replace(result, fingerprint=fingerprint)
