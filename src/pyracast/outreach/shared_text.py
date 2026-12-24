"""A text that goes to several firms names none of them."""

import re
from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass
from itertools import chain, pairwise

from django.utils.translation import gettext as _

from pyracast.accounts.models import Tenant
from pyracast.errors import DomainError, ErrorCode
from pyracast.outreach.models import Contact
from pyracast.outreach.people import Firm
from pyracast.outreach.wording import name_key, readable
from pyracast.plants.models import Plant

_BEFORE_A_NAME = frozenset({"sayin", "merhaba"})
_AFTER_A_NAME = frozenset({"bey", "hanim"})


@dataclass(frozen=True)
class _Word:
    typed: str
    key: str


def _words(text: str) -> list[_Word]:
    # The dot a wrong lower case leaves on an i would cut the word in two.
    plain = readable(text).replace("\u0307", "")
    return [_Word(typed, name_key(typed)) for typed in re.findall(r"\w+", plain)]


def _found(words: list[_Word], name: str) -> str:
    """The name as it stands in the text, also with a Turkish ending. A name of one word can be
    an ordinary word, so it counts only with a capital and without an ending."""
    keys = [word.key for word in _words(name)]
    for start in range(len(words) - len(keys) + 1) if keys else ():
        part = words[start : start + len(keys)]
        *first, last = (word.key for word in part)
        if len(keys) == 1:
            same = last == keys[0] and part[0].typed[0].isupper()
        else:
            same = first == keys[:-1] and last.startswith(keys[-1])
        if same:
            return " ".join(word.typed for word in part)
    return ""


def _addressed(line: str, name: str) -> str:
    """One of a person's names in a greeting: “Merhaba Mehmet” or “Mehmet Bey”."""
    keys = {word.key for word in _words(name)}
    for one, other in pairwise(_words(line)):
        if (one.key in _BEFORE_A_NAME and other.key in keys) or (
            one.key in keys and other.key in _AFTER_A_NAME
        ):
            return f"{one.typed} {other.typed}"
    return ""


def _names_of_customers(firms: Collection[Firm]) -> Iterator[str]:
    yield from (firm.name for firm in firms)
    yield from Tenant.objects.filter(is_internal=False).values_list("name", flat=True)
    yield from Contact.objects.exclude(firm_name="").values_list("firm_name", flat=True).distinct()
    yield from (
        Plant.objects.active()
        .filter(region__tenant__is_internal=False)
        .values_list("name", flat=True)
    )


def refuse_names_of_one(
    texts: Mapping[str, str], *, firms: Collection[Firm], people: Collection[str]
) -> None:
    """`texts` by the field each was typed in."""
    # A contact of one word, such as “Santral”, is only looked for in a greeting.
    names = sorted({*_names_of_customers(firms), *(name for name in people if " " in name)})
    for field, text in texts.items():
        words, lines = _words(text), text.splitlines()
        everywhere = (_found(words, name) for name in names)
        greeted = (_addressed(line, name) for line in lines for name in people)
        found = next(filter(None, chain(everywhere, greeted)), "")
        if found:
            raise DomainError(
                ErrorCode.INVALID_REQUEST,
                _("“%(name)s” is a name. This text goes to several companies; write it without.")
                % {"name": found},
                field=field,
            )
