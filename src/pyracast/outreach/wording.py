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
# So may a verdict on who was closer. The word end keeps "soon" and "from nearer" free.
_VERDICTS = re.compile(
    r"\b(?:daha|(?:biz|kgüp|plan\w*)['’]?[dt][ae]n)\s+(?:az|düşük|küçük|iyi|doğru|isabetli|yakın)"  # noqa: RUF001 -- Turkish copy.
    r"(?:y?[dt][iıuü]r?)?\b"  # noqa: RUF001 -- Turkish copy.
    r"|\bbelirgin\s+(?:bir\s+)?fark\w*",
    re.IGNORECASE,
)
# The four letters that other languages read as i and I, and the dot a wrong lower case leaves.
_TURKISH_I = str.maketrans({"İ": "i", "I": "i", "ı": "i", "\u0307": None})  # noqa: RUF001 -- Turkish letters.
_PROMISES = re.compile(r"\bgaranti\w*|\ben iyi\w*|\bTL\b", re.IGNORECASE)


def readable(text: str) -> str:
    """One form for look-alike characters, without the invisible ones."""
    plain = unicodedata.normalize("NFKC", text.replace("\r\n", "\n").replace("\r", "\n"))
    return "".join(
        character
        for character in plain
        if character == "\n" or unicodedata.category(character) not in ("Cc", "Cf")
    )


def one_line(text: str) -> str:
    """Letters typed in two parts become one character: the PDF draws no others."""
    return " ".join(unicodedata.normalize("NFC", text).split())


def name_key(name: str) -> str:
    """The same for every spelling of one name."""
    return " ".join(readable(name).translate(_TURKISH_I).casefold().split())


def refuse_figures_and_verdicts(text: str) -> None:
    text = readable(text)
    if found := _FIGURES.search(text):
        raise ValidationError(
            _("“%(figure)s” cannot be typed by hand. Write the sentence without the figure."),
            code="figure",
            params={"figure": found[0].strip()},
        )
    if found := _VERDICTS.search(text):
        raise ValidationError(
            _("“%(verdict)s” cannot be typed by hand. Only the comparison says who was closer."),
            code="verdict",
            params={"verdict": found[0]},
        )


@dataclass(frozen=True)
class Hints:
    promises: tuple[str, ...]
    words: int
    most_words: int = LONG_TEXT_WORDS

    @property
    def long(self) -> bool:
        return self.words > self.most_words


def hints(text: str) -> Hints:
    promises = dict.fromkeys(found[0] for found in _PROMISES.finditer(text))
    return Hints(tuple(promises), len(text.split()))
