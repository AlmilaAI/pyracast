import re
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import islice

from pyracast.eic import AcceptedEic, check_eic, normalize_eic
from pyracast.metering.directory_models import DirectoryEntry, DirectoryHead, DirectoryScope
from pyracast.plants.known_plants import KnownPlantFacts, load_known_plants

MINIMUM_LETTERS = 3
MOST_RESULTS = 8
_COMBINING_MARKS = re.compile(r"[\u0300-\u036f]")


@dataclass(frozen=True, slots=True)
class RegisteredPlant:
    name: str
    code: str
    known_facts: KnownPlantFacts | None = None


@dataclass(frozen=True, slots=True)
class RegisteredPlants:
    plants: tuple[RegisteredPlant, ...]
    more: bool
    list_held: bool = True


def folded(text: str) -> str:
    """The text without case, accents and doubled spaces; the Turkish i without a dot is an i."""
    letters = _COMBINING_MARKS.sub("", unicodedata.normalize("NFKD", text))
    return " ".join(letters.casefold().replace("\u0131", "i").split())


def _distance(name: str, wanted: str) -> int | None:
    if name.startswith(wanted):
        return 0
    if wanted in name:
        return 1
    return 2 if all(word in name for word in wanted.split()) else None


def _code_distance(code: str, wanted_code: str) -> int | None:
    if len(wanted_code) < MINIMUM_LETTERS:
        return None
    if code == wanted_code:
        return -1
    if code.startswith(wanted_code):
        return 0
    return 1 if wanted_code in code else None


def _by_closeness(content_id: int, wanted: str, wanted_code: str) -> Iterator[RegisteredPlant]:
    known_by_eic = load_known_plants().by_eic
    found: dict[RegisteredPlant, int] = {}
    rows = DirectoryEntry.objects.filter(content_id=content_id).exclude(match_eic="")
    for name, short_name, code in rows.values_list("name", "short_name", "match_eic"):
        facts = known_by_eic.get(code)
        texts = (name, short_name, facts.name) if facts and facts.name else (name, short_name)
        distances = [
            distance for text in texts if (distance := _distance(folded(text), wanted)) is not None
        ]
        if (code_dist := _code_distance(code, wanted_code)) is not None:
            distances.append(code_dist)
        if distances:
            plant = RegisteredPlant(name.strip() or short_name.strip(), code, facts)
            found[plant] = min(*distances, found.get(plant, 2))
    yield from sorted(found, key=lambda plant: (found[plant], folded(plant.name), plant.code))


def plants_named(text: str) -> RegisteredPlants:
    """Plants of the held real-time list, the one a proposed code is matched in."""
    content_id = (
        DirectoryHead.objects.filter(scope=DirectoryScope.REALTIME)
        .values_list("current_edition__content_id", flat=True)
        .first()
    )
    if content_id is None:
        return RegisteredPlants((), more=False, list_held=False)
    usable = (
        plant
        for plant in _by_closeness(content_id, folded(text), normalize_eic(text))
        if check_eic(plant.code) == AcceptedEic(plant.code)
    )
    plants = tuple(islice(usable, MOST_RESULTS + 1))
    return RegisteredPlants(plants[:MOST_RESULTS], more=len(plants) > MOST_RESULTS)
