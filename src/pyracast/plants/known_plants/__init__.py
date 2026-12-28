import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from importlib.resources import files
from types import MappingProxyType
from typing import Any

from pyracast.eic import normalize_eic


@dataclass(frozen=True, slots=True)
class SnowClearingEvidence:
    practice: str
    source: str
    as_of: date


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
    snow_clearing: SnowClearingEvidence | None = None
    sources: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class KnownPlantCatalog:
    as_of: date
    by_eic: Mapping[str, KnownPlantFacts]


def _facts(entry: Mapping[str, Any]) -> KnownPlantFacts:
    snow = entry.get("snow_clearing")
    return KnownPlantFacts(
        eic=entry["eic"],
        name=entry.get("name"),
        province=entry.get("province"),
        latitude=float(entry["latitude"]) if "latitude" in entry else None,
        longitude=float(entry["longitude"]) if "longitude" in entry else None,
        mount_card=entry.get("mount_card"),
        direction=entry.get("direction"),
        dc_capacity_mw=float(entry["dc_capacity_mw"]) if "dc_capacity_mw" in entry else None,
        permitted_power_mw=(
            float(entry["permitted_power_mw"]) if "permitted_power_mw" in entry else None
        ),
        production_start=(
            date.fromisoformat(entry["production_start"]) if "production_start" in entry else None
        ),
        site_equipment=entry.get("site_equipment"),
        seller=entry.get("seller"),
        scheme=entry.get("scheme"),
        scheme_ends_on=(
            date.fromisoformat(entry["scheme_ends_on"]) if "scheme_ends_on" in entry else None
        ),
        snow_clearing=SnowClearingEvidence(
            snow["practice"], snow["source"], date.fromisoformat(snow["as_of"])
        )
        if snow
        else None,
        sources=tuple(entry["sources"]),
    )


@lru_cache(maxsize=1)
def load_known_plants() -> KnownPlantCatalog:
    path = files("pyracast.plants.known_plants").joinpath("known_plants.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    return KnownPlantCatalog(
        as_of=date.fromisoformat(data["as_of"]),
        by_eic=MappingProxyType({entry["eic"]: _facts(entry) for entry in data["plants"]}),
    )


def known_plant(eic: str) -> KnownPlantFacts | None:
    return load_known_plants().by_eic.get(normalize_eic(eic))
