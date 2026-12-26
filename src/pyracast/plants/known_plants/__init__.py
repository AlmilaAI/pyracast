import json
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from importlib.resources import files
from math import isfinite
from types import MappingProxyType
from typing import Any

from pyracast.eic import AcceptedEic, check_eic, normalize_eic
from pyracast.plants.regime import ENDING_SCHEMES, LICENSED_SCHEMES, LICENSED_SELLERS
from pyracast.plants.registration_rules import MountCard, PanelDirection, SiteEquipmentChoice

ALLOWED_KEYS = frozenset(
    {
        "eic",
        "name",
        "province",
        "latitude",
        "longitude",
        "mount_card",
        "direction",
        "dc_capacity_mw",
        "permitted_power_mw",
        "production_start",
        "site_equipment",
        "seller",
        "scheme",
        "scheme_ends_on",
        "sources",
    }
)


@dataclass(frozen=True, slots=True)
class KnownPlantFacts:
    eic: str
    name: str | None = None
    province: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    mount_card: str | None = None
    direction: str | None = None
    dc_capacity_mw: float | None = None
    permitted_power_mw: float | None = None
    production_start: date | None = None
    site_equipment: str | None = None
    seller: str | None = None
    scheme: str | None = None
    scheme_ends_on: date | None = None
    sources: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class KnownPlantCatalog:
    as_of: date
    by_eic: Mapping[str, KnownPlantFacts]


def _opt_str(entry: Mapping[str, Any], key: str) -> str | None:
    if key not in entry:
        return None
    raw = entry[key]
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"Known plant {key!r} must be a non-empty string.")
    return raw.strip()


def _opt_float(
    entry: Mapping[str, Any],
    key: str,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
    positive: bool = False,
) -> float | None:
    if key not in entry:
        return None
    raw = entry[key]
    if isinstance(raw, bool) or not isinstance(raw, int | float) or not isfinite(raw):
        raise ValueError(f"Known plant {key!r} must be a finite number.")
    value = float(raw)
    if positive and value <= 0:
        raise ValueError(f"Known plant {key!r} must be positive.")
    if minimum is not None and value < minimum:
        raise ValueError(f"Known plant {key!r} is below {minimum}.")
    if maximum is not None and value > maximum:
        raise ValueError(f"Known plant {key!r} is above {maximum}.")
    return value


def _opt_choice(entry: Mapping[str, Any], key: str, allowed: Collection[str]) -> str | None:
    value = _opt_str(entry, key)
    if value is not None and value not in allowed:
        raise ValueError(f"Known plant {key!r} has unsupported value {value!r}.")
    return value


def _opt_date(entry: Mapping[str, Any], key: str) -> date | None:
    raw = _opt_str(entry, key)
    if raw is None:
        return None
    return date.fromisoformat(raw)


def _sources(entry: Mapping[str, Any]) -> tuple[str, ...]:
    if "sources" not in entry:
        return ()
    raw = entry["sources"]
    if not isinstance(raw, list) or not all(isinstance(item, str) and item.strip() for item in raw):
        raise ValueError("Known plant 'sources' must be a list of non-empty strings.")
    return tuple(item.strip() for item in raw)


def _parse_entry(entry: Any) -> KnownPlantFacts:
    if not isinstance(entry, Mapping):
        raise ValueError("Known plant entry must be a mapping.")
    extra = set(entry.keys()) - ALLOWED_KEYS
    if extra:
        raise ValueError(f"Known plant entry has unexpected keys: {sorted(extra)}.")
    raw_eic = entry.get("eic")
    if not isinstance(raw_eic, str) or check_eic(raw_eic) != AcceptedEic(raw_eic):
        raise ValueError(f"Known plant has invalid EIC: {raw_eic!r}.")
    mount_card = _opt_choice(entry, "mount_card", MountCard.values)
    direction = _opt_choice(entry, "direction", PanelDirection.values)
    if direction is not None and mount_card not in (None, MountCard.ROOF, MountCard.GROUND_FIXED):
        raise ValueError(f"Known plant {raw_eic} has direction for mount_card {mount_card!r}.")
    scheme = _opt_choice(entry, "scheme", LICENSED_SCHEMES)
    scheme_ends_on = _opt_date(entry, "scheme_ends_on")
    if scheme_ends_on is not None and scheme not in ENDING_SCHEMES:
        raise ValueError(f"Known plant {raw_eic} has scheme_ends_on without an ending scheme.")
    return KnownPlantFacts(
        eic=raw_eic,
        name=_opt_str(entry, "name"),
        province=_opt_str(entry, "province"),
        latitude=_opt_float(entry, "latitude", minimum=-90.0, maximum=90.0),
        longitude=_opt_float(entry, "longitude", minimum=-180.0, maximum=180.0),
        mount_card=mount_card,
        direction=direction,
        dc_capacity_mw=_opt_float(entry, "dc_capacity_mw", positive=True),
        permitted_power_mw=_opt_float(entry, "permitted_power_mw", positive=True),
        production_start=_opt_date(entry, "production_start"),
        site_equipment=_opt_choice(entry, "site_equipment", SiteEquipmentChoice.values),
        seller=_opt_choice(entry, "seller", LICENSED_SELLERS),
        scheme=scheme,
        scheme_ends_on=scheme_ends_on,
        sources=_sources(entry),
    )


def parse_known_plants(data: Mapping[str, Any]) -> KnownPlantCatalog:
    as_of_raw = data.get("as_of")
    if not isinstance(as_of_raw, str):
        raise ValueError("Known plants catalog requires an ISO 'as_of' date.")
    as_of = date.fromisoformat(as_of_raw)
    plants_raw = data.get("plants")
    if not isinstance(plants_raw, list):
        raise ValueError("Known plants catalog requires a 'plants' list.")
    by_eic: dict[str, KnownPlantFacts] = {}
    for item in plants_raw:
        facts = _parse_entry(item)
        if facts.eic in by_eic:
            raise ValueError(f"Duplicate known plant EIC: {facts.eic}.")
        by_eic[facts.eic] = facts
    return KnownPlantCatalog(as_of=as_of, by_eic=MappingProxyType(by_eic))


@lru_cache(maxsize=1)
def load_known_plants() -> KnownPlantCatalog:
    path = files("pyracast.plants.known_plants").joinpath("known_plants.json")
    return parse_known_plants(json.loads(path.read_text(encoding="utf-8")))


def known_plant(eic: str) -> KnownPlantFacts | None:
    canonical = normalize_eic(eic)
    if not canonical:
        return None
    return load_known_plants().by_eic.get(canonical)
