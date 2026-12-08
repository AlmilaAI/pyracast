import re
import string
import unicodedata
from dataclasses import dataclass
from enum import StrEnum

EIC_PATTERN = r"[A-Z0-9-]{16}"
EIC_LENGTH = 16
EIC_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ-"
OBJECT_TYPES = frozenset("XYZWTVA")
_ASCII_UPPER = str.maketrans(string.ascii_lowercase, string.ascii_uppercase)


class EicRefusal(StrEnum):
    CHARACTERS = "characters"
    LENGTH = "length"
    SHAPE = "shape"
    MISTYPED = "mistyped"


@dataclass(frozen=True, slots=True)
class AcceptedEic:
    code: str


@dataclass(frozen=True, slots=True)
class RefusedEic:
    reason: EicRefusal


type EicCheck = AcceptedEic | RefusedEic


def is_eic(value: str) -> bool:
    return re.fullmatch(EIC_PATTERN, value) is not None


def _invisible(character: str) -> bool:
    category = unicodedata.category(character)
    return category[0] == "Z" or category in ("Cc", "Cf")


def normalize_eic(text: str) -> str:
    visible = "".join(character for character in text if not _invisible(character))
    return visible.translate(_ASCII_UPPER)


def check_eic_format(text: str) -> EicCheck:
    code = normalize_eic(text)
    if any(character not in EIC_ALPHABET for character in code):
        return RefusedEic(EicRefusal.CHARACTERS)
    if len(code) != EIC_LENGTH:
        return RefusedEic(EicRefusal.LENGTH)
    return AcceptedEic(code)


def _has_shape(code: str) -> bool:
    return code[:2].isdigit() and code[2] in OBJECT_TYPES and code[-1] != "-"


# ENTSO-E EIC Data Exchange Implementation Guide v1.2, pp. 20-21; 36 (a hyphen) is never valid.
def _check_value(identifier: str) -> int:
    weighted = sum(
        EIC_ALPHABET.index(character) * weight
        for character, weight in zip(identifier, range(16, 1, -1), strict=True)
    )
    return 36 - (weighted - 1) % 37


def check_eic(text: str) -> EicCheck:
    match check_eic_format(text):
        case RefusedEic() as refused:
            return refused
        case AcceptedEic(code=code) if not _has_shape(code):
            return RefusedEic(EicRefusal.SHAPE)
        case AcceptedEic(code=code) if EIC_ALPHABET.index(code[-1]) != _check_value(code[:-1]):
            return RefusedEic(EicRefusal.MISTYPED)
        case accepted:
            return accepted
