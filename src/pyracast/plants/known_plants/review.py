import hashlib
import json
import math
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal

from django.core.serializers.json import DjangoJSONEncoder
from django.utils.formats import date_format, number_format
from django.utils.translation import gettext as _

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
    SchemeKind,
    SellerKind,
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
type RecordVerdict = Literal["agrees", "differs"]

MEAN_EARTH_RADIUS_KM = 6371.0088
MIN_SITE_RADIUS_KM = 0.25
# Utility solar footprint is ~2 ha/MWp (0.02 km^2/MWp); 0.15 * sqrt(MWp) covers the half-span
# of an elongated parcel from array centre to corner or gate without reaching distant sites.
SITE_RADIUS_FACTOR_KM = 0.15
POWER_REL_TOL = 1e-4
POWER_ABS_TOL = 1e-4
AZIMUTH_TOL_DEG = 1.0
_COMBINING_MARKS = re.compile(r"[\u0300-\u036f]")


def _folded(text: str) -> str:
    letters = _COMBINING_MARKS.sub("", unicodedata.normalize("NFKD", text))
    return " ".join(letters.casefold().replace("\u0131", "i").split())


def _distance_km(start: tuple[float, float], end: tuple[float, float]) -> float:
    lat1, lon1 = map(math.radians, start)
    lat2, lon2 = map(math.radians, end)
    half = (
        math.sin((lat2 - lat1) / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    )
    return 2 * MEAN_EARTH_RADIUS_KM * math.asin(math.sqrt(min(1.0, half)))


def site_radius_km(
    dc_capacity_mw: float | None,
    permitted_power_mw: float | None,
    fallback_dc_mw: float | None = None,
) -> float:
    power = (
        dc_capacity_mw
        or (permitted_power_mw * 1.3 if permitted_power_mw else None)
        or fallback_dc_mw
        or 1.0
    )
    return max(MIN_SITE_RADIUS_KM, SITE_RADIUS_FACTOR_KM * math.sqrt(max(power, 0.0)))


def _circular_diff(a: float, b: float) -> float:
    diff = abs(a - b) % 360.0
    return min(diff, 360.0 - diff)


def _format_power(value: float | None, unit: str) -> str:
    if value is None:
        return _("Not known")
    formatted = number_format(round(value, 4), force_grouping=False)
    if "." in formatted or "," in formatted:
        formatted = formatted.rstrip("0").rstrip(".,")
    return f"{formatted} {unit}"


def _format_coords(latitude: float, longitude: float, province: str | None = None) -> str:
    coords = f"{latitude:.4f}°, {longitude:.4f}°"
    return f"{province} ({coords})" if province else coords


def _format_licence(
    licence_kind: str | None,
    seller: str | None,
    scheme: str | None,
    scheme_ends_on: date | None,
    seller_other: str | None = None,
) -> str:
    parts: list[str] = []
    if licence_kind in LicenceKind.values:
        parts.append(str(LicenceKind(licence_kind).label))
    if seller in SellerKind.values:
        seller_text = str(SellerKind(seller).label)
        if seller == SellerKind.OTHER and seller_other:
            seller_text = f"{seller_text} ({seller_other})"
        parts.append(seller_text)
    if scheme in SchemeKind.values:
        scheme_text = str(SchemeKind(scheme).label)
        if scheme_ends_on is not None:
            scheme_text = _("%(scheme)s (until %(date)s)") % {
                "scheme": scheme_text,
                "date": date_format(scheme_ends_on, "j M Y"),
            }
        parts.append(scheme_text)
    return " · ".join(parts) if parts else _("Not set")


def _format_mounting(mount_card: str | None, direction: str | None) -> str:
    if mount_card is None:
        return _("Not on record")
    if mount_card in MountCard.values:
        card_label = str(MountCard(mount_card).label)
    elif mount_card == MountKind.DUAL_AXIS.value:
        card_label = str(MountKind.DUAL_AXIS.label)
    elif mount_card == "custom":
        card_label = _("Custom layout")
    elif mount_card == "none":
        card_label = _("Not set")
    else:
        card_label = mount_card
    if direction is None:
        return card_label
    if direction in PanelDirection.values:
        dir_label = str(PanelDirection(direction).label)
    else:
        dir_label = direction
    return f"{card_label} · {dir_label}"


def _format_equipment(choice: str | None) -> str:
    if choice is None:
        return _("Not known")
    if choice == SiteEquipmentChoice.NONE.value:
        return _("None")
    if choice in SiteEquipmentChoice.values:
        return str(SiteEquipmentChoice(choice).label)
    return choice


def _entry_mounting(arrays: Sequence[CapacityArray]) -> tuple[str, str | None]:
    if len(arrays) == 1:
        arr = arrays[0]
        if arr.placement == ArrayPlacement.GROUND and arr.mount == MountKind.SINGLE_AXIS:
            return MountCard.TRACKER.value, None
        if arr.mount == MountKind.FIXED and arr.placement in (
            ArrayPlacement.GROUND,
            ArrayPlacement.ROOF,
        ):
            card = (
                MountCard.GROUND_FIXED.value
                if arr.placement == ArrayPlacement.GROUND
                else MountCard.ROOF.value
            )
            if "azimuth" in arr.provenance or arr.azimuth is None:
                return card, PanelDirection.NOT_SURE.value
            for name, deg in DIRECTION_AZIMUTH.items():
                if _circular_diff(arr.azimuth, deg) <= AZIMUTH_TOL_DEG:
                    return card, name
            return card, f"{arr.azimuth:g}°"
        if arr.mount == MountKind.DUAL_AXIS:
            return MountKind.DUAL_AXIS.value, None
        if arr.mount == MountKind.OTHER:
            return MountCard.OTHER.value, arr.other_description or None
    if len(arrays) == 2 and all(
        a.mount == MountKind.FIXED and a.placement == arrays[0].placement for a in arrays
    ):
        azimuths = {
            round(a.azimuth)
            for a in arrays
            if a.azimuth is not None and "azimuth" not in a.provenance
        }
        shares = {a.dc_share for a in arrays}
        if azimuths == {90, 270} and shares == {Decimal("0.500000")}:
            card = (
                MountCard.GROUND_FIXED.value
                if arrays[0].placement == ArrayPlacement.GROUND
                else MountCard.ROOF.value
            )
            return card, PanelDirection.EAST_WEST.value
    return "custom", None


def _entry_equipment(row: Row) -> str | None:
    storage = row.storage.present
    other = row.other_generation.present
    if storage is None or other is None:
        return None
    if storage and other:
        return SiteEquipmentChoice.BOTH.value
    if storage:
        return SiteEquipmentChoice.STORAGE.value
    if other:
        return SiteEquipmentChoice.OTHER_GENERATION.value
    return SiteEquipmentChoice.NONE.value


@dataclass(frozen=True, slots=True)
class ComparedFact:
    key: str
    label: str
    status: FactStatus
    record_text: str
    entry_text: str
    record_value: object
    entry_value: object
    detail: str = ""
    extra_audit: dict[str, object] | None = None

    def audit_entry(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "status": self.status,
            "record": self.record_value,
            "entry": self.entry_value,
        }
        if self.extra_audit:
            payload.update(self.extra_audit)
        return payload


@dataclass(frozen=True, slots=True)
class PublicRecordComparison:
    as_of: date
    eic: str
    verdict: RecordVerdict
    facts: tuple[ComparedFact, ...]
    sources: tuple[str, ...]
    other_workspaces: int = 0
    inverter_capacity_text: str = ""
    fingerprint: str = ""

    @property
    def differences(self) -> tuple[ComparedFact, ...]:
        return tuple(item for item in self.facts if item.status != "agrees")

    @property
    def agreed(self) -> tuple[ComparedFact, ...]:
        return tuple(item for item in self.facts if item.status == "agrees")

    def audit_details(self) -> dict[str, object]:
        return {
            "as_of": self.as_of.isoformat(),
            "eic": self.eic,
            "verdict": self.verdict,
            "compared": {item.key: item.audit_entry() for item in self.facts},
            "other_workspaces": self.other_workspaces,
        }


def _record_fingerprint(
    as_of: date,
    eic: str,
    verdict: RecordVerdict,
    facts: Sequence[ComparedFact],
    sources: Sequence[str],
) -> str:
    payload = {
        "as_of": as_of.isoformat(),
        "eic": eic,
        "verdict": verdict,
        "compared": {item.key: item.audit_entry() for item in facts},
        "sources": list(sources),
    }
    encoded = json.dumps(payload, cls=DjangoJSONEncoder, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def compare_public_record(
    region: Region,
    plant: Plant,
    declaration_record: PlantSubmission | PlantConfiguration | None,
    capacity_rows: Sequence[Row],
    regime_rows: Sequence[RegimeRow],
    *,
    eic: str,
    verified_eic: bool,
    eic_status_text: str = "",
    registered_name: str = "",
    other_workspaces: int = 0,
) -> PublicRecordComparison | None:
    normalized = normalize_eic(eic)
    if not normalized:
        return None
    catalog = load_known_plants()
    known: KnownPlantFacts | None = catalog.by_eic.get(normalized)
    if known is None:
        return None

    row = capacity_rows[0] if capacity_rows else None
    regime = regime_rows[0] if regime_rows else None
    not_on_record = _("Not on record")
    items: list[ComparedFact] = []

    # 1. Code
    code_agrees = verified_eic and normalized == known.eic
    items.append(
        ComparedFact(
            key="code",
            label=_("EIC code"),
            status="agrees" if code_agrees else "differs",
            record_text=known.eic,
            entry_text=(
                normalized
                if code_agrees or not eic_status_text
                else f"{normalized} · {eic_status_text}"
            ),
            record_value=known.eic,
            entry_value=normalized if code_agrees else {"eic": normalized, "verified": False},
        )
    )

    # 2. Name
    allowed_names = {_folded(n) for n in (known.name, registered_name) if n and n.strip()}
    record_name = known.name or registered_name or None
    if not allowed_names:
        name_status: FactStatus = "missing_in_record"
    elif _folded(plant.name) in allowed_names:
        name_status = "agrees"
    else:
        name_status = "differs"
    items.append(
        ComparedFact(
            key="name",
            label=_("Plant name"),
            status=name_status,
            record_text=record_name or not_on_record,
            entry_text=plant.name,
            record_value=record_name,
            entry_value=plant.name,
        )
    )

    # 3. DC panel power
    if known.dc_capacity_mw is None:
        dc_status: FactStatus = "missing_in_record"
    elif row is None or len(capacity_rows) != 1:
        dc_status = "differs"
    elif math.isclose(
        row.dc_capacity_mw, known.dc_capacity_mw, rel_tol=POWER_REL_TOL, abs_tol=POWER_ABS_TOL
    ):
        dc_status = "agrees"
    else:
        dc_status = "differs"
    entry_dc_text = _format_power(row.dc_capacity_mw if row else None, "MWp")
    if len(capacity_rows) > 1:
        entry_dc_text = _("%(power)s (%(steps)s capacity entries)") % {
            "power": entry_dc_text,
            "steps": len(capacity_rows),
        }
    items.append(
        ComparedFact(
            key="dc_capacity_mw",
            label=_("Panel power (DC)"),
            status=dc_status,
            record_text=(
                _format_power(known.dc_capacity_mw, "MWp")
                if known.dc_capacity_mw is not None
                else not_on_record
            ),
            entry_text=entry_dc_text,
            record_value=known.dc_capacity_mw,
            entry_value=(
                row.dc_capacity_mw
                if row is not None and len(capacity_rows) == 1
                else [r.dc_capacity_mw for r in capacity_rows]
                if capacity_rows
                else None
            ),
        )
    )

    # 4. Permitted / licence power
    if known.permitted_power_mw is None:
        perm_status: FactStatus = "missing_in_record"
    elif row is None or row.export_limit_mw is None or len(capacity_rows) != 1:
        perm_status = "differs"
    elif math.isclose(
        row.export_limit_mw,
        known.permitted_power_mw,
        rel_tol=POWER_REL_TOL,
        abs_tol=POWER_ABS_TOL,
    ):
        perm_status = "agrees"
    else:
        perm_status = "differs"
    items.append(
        ComparedFact(
            key="permitted_power_mw",
            label=_("Licence power"),
            status=perm_status,
            record_text=(
                _format_power(known.permitted_power_mw, "MW")
                if known.permitted_power_mw is not None
                else not_on_record
            ),
            entry_text=_format_power(row.export_limit_mw if row else None, "MW"),
            record_value=known.permitted_power_mw,
            entry_value=row.export_limit_mw if row is not None else None,
        )
    )

    # 5. Place within the plant's own size
    if known.latitude is None or known.longitude is None:
        items.append(
            ComparedFact(
                key="place",
                label=_("Location"),
                status="missing_in_record",
                record_text=known.province or not_on_record,
                entry_text=_format_coords(region.latitude, region.longitude),
                record_value=None,
                entry_value=[region.latitude, region.longitude],
            )
        )
    else:
        dist = round(
            _distance_km((region.latitude, region.longitude), (known.latitude, known.longitude)), 3
        )
        radius = round(
            site_radius_km(
                known.dc_capacity_mw,
                known.permitted_power_mw,
                row.dc_capacity_mw if row is not None else None,
            ),
            3,
        )
        place_agrees = dist <= radius
        dist_detail = (
            _("%(distance)s km away (within %(radius)s km)")
            if place_agrees
            else _("%(distance)s km away (plant size limit %(radius)s km)")
        ) % {
            "distance": number_format(round(dist, 2), force_grouping=False),
            "radius": number_format(round(radius, 2), force_grouping=False),
        }
        items.append(
            ComparedFact(
                key="place",
                label=_("Location"),
                status="agrees" if place_agrees else "differs",
                record_text=_format_coords(known.latitude, known.longitude, known.province),
                entry_text=_format_coords(region.latitude, region.longitude),
                record_value=[known.latitude, known.longitude],
                entry_value=[region.latitude, region.longitude],
                detail=dist_detail,
                extra_audit={"distance_km": dist, "radius_km": radius},
            )
        )

    # 6. Licence and sales
    record_licence_audit: dict[str, object] = {
        "licence_kind": LicenceKind.LICENSED.value,
        "seller": known.seller,
        "scheme": known.scheme,
        "scheme_ends_on": known.scheme_ends_on.isoformat() if known.scheme_ends_on else None,
    }
    entry_licence_audit: dict[str, object] | None = (
        {
            "licence_kind": regime.licence_kind,
            "seller": regime.seller,
            "seller_other": regime.seller_other,
            "scheme": regime.scheme,
            "scheme_ends_on": regime.scheme_ends_on.isoformat() if regime.scheme_ends_on else None,
        }
        if regime is not None
        else None
    )
    if regime is None or len(regime_rows) != 1:
        licence_status: FactStatus = "differs"
    else:
        known_mismatch = (
            regime.licence_kind != LicenceKind.LICENSED
            or (
                known.seller is not None
                and (regime.seller != known.seller or bool(regime.seller_other))
            )
            or (
                known.scheme is not None
                and (regime.scheme != known.scheme or regime.scheme_ends_on != known.scheme_ends_on)
            )
        )
        if known_mismatch:
            licence_status = "differs"
        elif known.seller is None or known.scheme is None:
            licence_status = "missing_in_record"
        else:
            licence_status = "agrees"
    entry_licence_text = (
        _format_licence(
            regime.licence_kind,
            regime.seller,
            regime.scheme,
            regime.scheme_ends_on,
            regime.seller_other,
        )
        if regime is not None
        else _("Not declared")
    )
    if len(regime_rows) > 1:
        entry_licence_text = _("%(licence)s (%(steps)s entries)") % {
            "licence": entry_licence_text,
            "steps": len(regime_rows),
        }
    items.append(
        ComparedFact(
            key="licence",
            label=_("Licence and sales"),
            status=licence_status,
            record_text=_format_licence(
                LicenceKind.LICENSED.value, known.seller, known.scheme, known.scheme_ends_on
            ),
            entry_text=entry_licence_text,
            record_value=record_licence_audit,
            entry_value=entry_licence_audit,
        )
    )

    # 7. Mounting and direction
    entry_mount_card, entry_direction = (
        _entry_mounting(row.arrays) if row is not None else ("none", None)
    )
    if known.mount_card is None:
        mount_status: FactStatus = "missing_in_record"
    elif known.mount_card == MountCard.TRACKER.value:
        mount_status = "agrees" if entry_mount_card == MountCard.TRACKER.value else "differs"
    elif entry_mount_card != known.mount_card:
        mount_status = "differs"
    elif known.direction is None:
        mount_status = "missing_in_record"
    else:
        mount_status = "agrees" if entry_direction == known.direction else "differs"
    items.append(
        ComparedFact(
            key="mounting",
            label=_("Mounting"),
            status=mount_status,
            record_text=_format_mounting(known.mount_card, known.direction),
            entry_text=_format_mounting(entry_mount_card, entry_direction),
            record_value={"mount_card": known.mount_card, "direction": known.direction},
            entry_value={"mount_card": entry_mount_card, "direction": entry_direction},
        )
    )

    # 8. Production start
    entry_start = declaration_record.production_start if declaration_record is not None else None
    row_start = row.first_day if row is not None else None
    if known.production_start is None:
        start_status: FactStatus = "missing_in_record"
    elif entry_start == known.production_start and (
        row_start is None or row_start == known.production_start
    ):
        start_status = "agrees"
    else:
        start_status = "differs"
    items.append(
        ComparedFact(
            key="production_start",
            label=_("Production start"),
            status=start_status,
            record_text=(
                date_format(known.production_start, "j F Y")
                if known.production_start is not None
                else not_on_record
            ),
            entry_text=(
                date_format(entry_start, "j F Y") if entry_start is not None else _("Not set")
            ),
            record_value=known.production_start.isoformat() if known.production_start else None,
            entry_value=entry_start.isoformat() if entry_start else None,
        )
    )

    # 9. On-site equipment (storage / other generation)
    entry_equip = _entry_equipment(row) if row is not None else None
    if known.site_equipment is None:
        equip_status: FactStatus = "missing_in_record"
    elif row is None:
        equip_status = "differs"
    else:
        rec_storage, rec_other = equipment_presence(known.site_equipment)
        equip_status = (
            "agrees"
            if row.storage.present is rec_storage and row.other_generation.present is rec_other
            else "differs"
        )
    items.append(
        ComparedFact(
            key="site_equipment",
            label=_("On-site equipment"),
            status=equip_status,
            record_text=(
                _format_equipment(known.site_equipment)
                if known.site_equipment is not None
                else not_on_record
            ),
            entry_text=_format_equipment(entry_equip),
            record_value=known.site_equipment,
            entry_value=entry_equip,
        )
    )

    verdict: RecordVerdict = (
        "agrees" if all(item.status == "agrees" for item in items) else "differs"
    )
    facts_tuple = tuple(items)
    inverter_text = (
        _format_power(row.inverter_capacity_mw, "MW AC")
        if row is not None and row.inverter_capacity_mw is not None
        else _("Not known")
    )
    return PublicRecordComparison(
        as_of=catalog.as_of,
        eic=known.eic,
        verdict=verdict,
        facts=facts_tuple,
        sources=known.sources,
        other_workspaces=other_workspaces,
        inverter_capacity_text=inverter_text,
        fingerprint=_record_fingerprint(
            catalog.as_of, known.eic, verdict, facts_tuple, known.sources
        ),
    )
