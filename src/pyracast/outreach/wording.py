import re
import unicodedata
from dataclasses import dataclass

from django.core.exceptions import ValidationError
from django.utils.translation import gettext as _

LONG_TEXT_WORDS = 90
# A figure about a plant may only come from a checked comparison. "bu yüzden" is no percentage.
_FIGURES = re.compile(
    r"%\s*\d[\d.,]*|\d[\d.,]*\s*%|%"
    r"|\by[üu]zde(?!n(?:dir)?\b)\w*(?:\s+\d[\d.,]*)?"
    r"|(?:\d[\d.,]*\s*)?mwh\b",
    re.IGNORECASE,
)
_CLAIMS = re.compile(
    r"\bgaranti\w*|\ben iyi\w*|\bTL\b|\bdaha (?:az|iyi|yakın|doğru)\w*",  # noqa: RUF001 -- Turkish copy.
    re.IGNORECASE,
)


def readable(text: str) -> str:
    """One form for look-alike characters, without the invisible ones."""
    plain = unicodedata.normalize("NFKC", text.replace("\r\n", "\n").replace("\r", "\n"))
    return "".join(
        character
        for character in plain
        if character == "\n" or unicodedata.category(character) not in ("Cc", "Cf")
    )


def refuse_figures(text: str) -> None:
    if found := _FIGURES.search(readable(text)):
        raise ValidationError(
            _("“%(figure)s” cannot be typed by hand. Write the sentence without the figure."),
            code="figure",
            params={"figure": found[0].strip()},
        )


@dataclass(frozen=True)
class Hints:
    claims: tuple[str, ...]
    words: int

    @property
    def long(self) -> bool:
        return self.words > LONG_TEXT_WORDS


def hints(text: str) -> Hints:
    claims = dict.fromkeys(found[0] for found in _CLAIMS.finditer(text))
    return Hints(tuple(claims), len(text.split()))
