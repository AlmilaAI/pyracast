from collections.abc import Iterable

from pyracast.epias import EpiasPlant


def matching_plants(directory: Iterable[EpiasPlant], eic: str) -> tuple[EpiasPlant, ...]:
    return tuple(
        plant
        for plant in directory
        if plant.eic is not None and plant.eic.isascii() and plant.eic.strip().upper() == eic
    )
