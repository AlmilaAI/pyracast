import json
from datetime import date
from importlib.resources import files
from math import isfinite
from typing import Any

import pytest

from pyracast.eic import AcceptedEic, check_eic
from pyracast.plants.capacity import check_production_start
from pyracast.plants.known_plants import known_plant, load_known_plants, parse_known_plants
from pyracast.plants.regime import ENDING_SCHEMES, LICENSED_SCHEMES, LICENSED_SELLERS
from pyracast.plants.registration_rules import (
    MountCard,
    PanelDirection,
    RegistrationLicenceChoice,
    SiteEquipmentChoice,
    build_registration,
)
from pyracast.plants.serializers import PlantRegistrationInput
from pyracast.regions.zones import ISTANBUL_ZONE, zone_at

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
REQUIRED_KEYS = frozenset({"eic", "name", "sources"})
REGISTRATION_KEYS = frozenset(
    {
        "name",
        "latitude",
        "longitude",
        "mount_card",
        "dc_capacity_mw",
        "production_start",
        "site_equipment",
    }
)


def _raw_text() -> str:
    path = files("pyracast.plants").joinpath("known_plants", "known_plants.json")
    return path.read_text(encoding="utf-8")


def _load() -> tuple[date, list[dict[str, Any]]]:
    payload = json.loads(_raw_text())
    assert set(payload) == {"as_of", "plants"}
    as_of = date.fromisoformat(payload["as_of"])
    plants = payload["plants"]
    assert isinstance(plants, list)
    assert len(plants) > 0
    return as_of, plants


def test_file_layout_is_one_sorted_plant_per_line() -> None:
    lines = _raw_text().splitlines()
    _, plants = _load()
    assert len(lines) == len(plants) + 2
    eics = [plant["eic"] for plant in plants]
    assert eics == sorted(eics)
    assert len(eics) == len(set(eics))


def _check_positive_number(value: Any) -> None:
    assert isinstance(value, int | float)
    assert not isinstance(value, bool)
    assert isfinite(value)
    assert value > 0


def test_every_entry_follows_schema_and_domain_invariants() -> None:
    as_of, plants = _load()
    for plant in plants:
        keys = set(plant)
        assert REQUIRED_KEYS <= keys <= ALLOWED_KEYS
        assert all(value is not None for value in plant.values())

        eic = plant["eic"]
        assert isinstance(eic, str)
        assert check_eic(eic) == AcceptedEic(eic)
        assert isinstance(plant["name"], str)
        assert plant["name"].strip() == plant["name"]

        sources = plant["sources"]
        assert isinstance(sources, list)
        assert len(sources) > 0
        assert all(isinstance(s, str) and s.strip() for s in sources)
        assert all("transitionzero" not in s.lower() and "tz-sam" not in s.lower() for s in sources)

        if "province" in plant:
            assert isinstance(plant["province"], str)
            assert plant["province"].strip()

        assert ("latitude" in plant) == ("longitude" in plant)
        if "latitude" in plant:
            lat, lon = plant["latitude"], plant["longitude"]
            for coord in (lat, lon):
                assert isinstance(coord, int | float)
                assert not isinstance(coord, bool)
                assert isfinite(coord)
            assert zone_at(float(lat), float(lon)) == ISTANBUL_ZONE

        mount_card = plant.get("mount_card")
        if mount_card is not None:
            assert mount_card in MountCard.values
            if mount_card in (MountCard.GROUND_FIXED, MountCard.ROOF):
                assert plant.get("direction") in PanelDirection.values
            else:
                assert "direction" not in plant
        else:
            assert "direction" not in plant

        for field in ("dc_capacity_mw", "permitted_power_mw"):
            if field in plant:
                _check_positive_number(plant[field])
        if "dc_capacity_mw" in plant and "permitted_power_mw" in plant:
            assert plant["permitted_power_mw"] <= plant["dc_capacity_mw"]

        if "production_start" in plant:
            check_production_start(date.fromisoformat(plant["production_start"]), as_of)

        if "site_equipment" in plant:
            assert plant["site_equipment"] in SiteEquipmentChoice.values

        if "seller" in plant:
            assert plant["seller"] in LICENSED_SELLERS

        if "scheme" in plant:
            assert plant["scheme"] in LICENSED_SCHEMES
            if "scheme_ends_on" in plant:
                assert plant["scheme"] in ENDING_SCHEMES
                date.fromisoformat(plant["scheme_ends_on"])
        else:
            assert "scheme_ends_on" not in plant


def test_complete_entries_pass_registration_serializer_and_rules() -> None:
    as_of, plants = _load()
    checked = 0
    for plant in plants:
        if not set(plant) >= REGISTRATION_KEYS:
            continue
        payload: dict[str, Any] = {
            "name": plant["name"],
            "mount_card": plant["mount_card"],
            "licence_choice": RegistrationLicenceChoice.LICENSED,
            "eic": plant["eic"],
            "dc_capacity_mw": plant["dc_capacity_mw"],
            "production_start": plant["production_start"],
            "site_equipment": plant["site_equipment"],
        }
        if "direction" in plant:
            payload["direction"] = plant["direction"]
        if "seller" in plant:
            payload["seller"] = plant["seller"]
        if "permitted_power_mw" in plant:
            payload["permitted_power_mw"] = plant["permitted_power_mw"]

        serializer = PlantRegistrationInput(data=payload)
        assert serializer.is_valid(), f"{plant['eic']}: {serializer.errors}"
        built = build_registration(
            serializer.registration_answers(),
            latitude=float(plant["latitude"]),
            today=as_of,
        )
        assert built.eic == plant["eic"]
        assert not built.warnings, f"{plant['eic']}: {built.warnings}"
        checked += 1

    assert checked >= 49


def test_loader_caches_catalog_and_exposes_site_equipment() -> None:
    catalog = load_known_plants()
    assert load_known_plants() is catalog
    _, plants = _load()
    assert len(catalog.by_eic) == len(plants)
    for row in plants:
        facts = known_plant(row["eic"].lower())
        assert facts is not None
        assert facts.site_equipment == row.get("site_equipment")
    # Real storage-licensed plant omits site_equipment; wind+solar sets other_generation.
    oze = known_plant("40W000005013262Q")
    assert oze is not None
    assert oze.site_equipment is None
    intepe = known_plant("40W000000000502J")
    assert intepe is not None
    assert intepe.site_equipment == "other_generation"


@pytest.mark.parametrize(
    "bad_entry",
    [
        {"eic": "INVALID"},
        {"eic": "40W0000000123055", "unknown_key": 1},
        {"eic": "40W0000000123055", "mount_card": "tracker", "direction": "south"},
        {"eic": "40W0000000123055", "scheme": "market", "scheme_ends_on": "2029-12-31"},
        {"eic": "40W0000000123055", "dc_capacity_mw": -1},
        {"eic": "40W0000000123055", "site_equipment": "nuclear"},
    ],
)
def test_known_plants_parser_refuses_invalid_entries(bad_entry: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="Known plant"):
        parse_known_plants({"as_of": "2026-12-26", "plants": [bad_entry]})
