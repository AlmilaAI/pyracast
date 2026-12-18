from collections.abc import Iterable

from pyracast.epias import EpiasPlant


def directory_match_key(raw_eic: str | None) -> str:
    return raw_eic.strip().upper() if raw_eic is not None and raw_eic.isascii() else ""


def matching_plants(directory: Iterable[EpiasPlant], eic: str) -> tuple[EpiasPlant, ...]:
    return tuple(plant for plant in directory if directory_match_key(plant.eic) == eic)
