import re
from typing import Literal, NamedTuple, get_args

Language = Literal["en", "tr"]
LANGUAGES: tuple[Language, ...] = get_args(Language)
LANGUAGE_COOKIE = "pyracast_language"
# Counts characters of the header as received, which WSGI gives as one Latin-1 character per octet.
ACCEPT_LANGUAGE_LIMIT = 8192
OWS = " \t"
_RANGE = re.compile(r"[a-z]{1,8}(?:-[a-z0-9]{1,8})*|\*", re.IGNORECASE | re.ASCII)
_QVALUE = re.compile(r"0(?:\.[0-9]{0,3})?|1(?:\.0{0,3})?", re.ASCII)


class LanguageRange(NamedTuple):
    primary: str
    weight: float


def explicit_language(value: str | None) -> Language | None:
    return value if value in LANGUAGES else None


def language_range(item: str) -> LanguageRange | None:
    tag, separator, parameter = item.partition(";")
    tag = tag.strip(OWS)
    if _RANGE.fullmatch(tag) is None:
        return None
    primary = tag.lower().split("-", 1)[0]
    if not separator:
        return LanguageRange(primary, 1.0)
    parameter = parameter.strip(OWS)
    quality = parameter[2:]
    if parameter[:2] not in {"q=", "Q="} or _QVALUE.fullmatch(quality) is None:
        return None
    return LanguageRange(primary, float(quality))


def browser_language(header: str) -> tuple[Language | None, frozenset[str]]:
    if len(header) > ACCEPT_LANGUAGE_LIMIT:
        return None, frozenset({"*"})
    ranked: list[tuple[float, Language]] = []
    rejected: set[str] = set()
    for item in header.split(","):
        found = language_range(item)
        if found is None:
            continue
        if found.weight == 0:
            rejected.add(found.primary)
        elif found.primary in LANGUAGES:
            ranked.append((found.weight, found.primary))
    if ranked:
        return max(ranked, key=lambda candidate: candidate[0])[1], frozenset(rejected)
    return None, frozenset(rejected)


# web/src/i18n/request-language.ts applies the same rule before a page renders.
def negotiated_language(cookie: str | None, accept_language: str, country: str | None) -> Language:
    chosen = explicit_language(cookie)
    if chosen is not None:
        return chosen
    browser, rejected = browser_language(accept_language)
    if browser is not None:
        return browser
    fallback: Language = "tr" if country == "TR" else "en"
    return fallback if fallback not in rejected and "*" not in rejected else "en"
