import re
from dataclasses import dataclass
from enum import StrEnum

EIC_PATTERN = r"[A-Z0-9-]{16}"
EIC_LENGTH = 16


class EicRefusal(StrEnum):
    CHARACTERS = "characters"
    LENGTH = "length"


@dataclass(frozen=True, slots=True)
class AcceptedEic:
    code: str


@dataclass(frozen=True, slots=True)
class RefusedEic:
    reason: EicRefusal


type EicCheck = AcceptedEic | RefusedEic


def is_eic(value: str) -> bool:
    return re.fullmatch(EIC_PATTERN, value) is not None


def check_eic_format(text: str) -> EicCheck:
    code = text.strip()
    if not code.isascii():
        return RefusedEic(EicRefusal.CHARACTERS)
    if len(code) != EIC_LENGTH:
        return RefusedEic(EicRefusal.LENGTH)
    code = code.upper()
    if not is_eic(code):
        return RefusedEic(EicRefusal.CHARACTERS)
    return AcceptedEic(code)
