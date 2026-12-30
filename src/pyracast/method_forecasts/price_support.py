"""EPDK final lists (year.sheet.row), YEKA tenders and issuer switch dates.

The frozen 2024-27 extract covers public output IDs, not every licensed meter.
An estimated end of a market window can veto a cut, never establish market pay.
Verify both sheets and issuer exceptions before advancing the coverage years.
https://epdk.gov.tr/Detay/Icerik/3-0-72/yekdem
https://enerji.gov.tr/eigm-yenilenebilir-enerji-uretim-faaliyetleri-yeka-modeli
https://kap.org.tr/tr/api/file/download/4028328d9e2771a0019e5b04c87023c0#page=107
"""

import csv
from dataclasses import dataclass
from datetime import date
from functools import cache
from pathlib import Path

from pyracast.eic import is_eic

from .price_stop_rule import Pay


@dataclass(frozen=True, slots=True)
class Support:
    start: date
    until: date
    pay: Pay
    source: str
    confidence: str


@dataclass(frozen=True, slots=True)
class Unit:
    output_id: int
    eic: str
    spells: tuple[Support, ...]


def _annual(output_id: int, year: int, fact: str) -> tuple[Support, ...]:
    start, end = date(year, 1, 1), date(year + 1, 1, 1)
    kind, _, detail = fact.partition(":")
    if kind == "GES4":
        fixing, _, month = detail.partition(":")
        cut = date.fromisoformat(fixing)
        issuer = output_id == 3091
        confidence = "issuer" if issuer else "estimated tender calendar"
        # EPİAŞ 5.245 supported solar totals can imply an earlier month, never a day.
        earliest = date.fromisoformat(f"{month}-01") if month else cut.replace(day=1)
        protect = cut if issuer else min(cut, earliest)
        return tuple(
            s
            for s in (
                Support(
                    start,
                    min(end, protect),
                    Pay.MARKET if issuer else Pay.UNKNOWN,
                    "GES-4 window",
                    confidence,
                ),
                Support(
                    max(protect, start),
                    min(end, cut),
                    Pay.PROTECTED,
                    "GES-4 uncertain start",
                    "EPİAŞ monthly output" if month else confidence,
                ),
                Support(max(cut, start), end, Pay.PROTECTED, "GES-4 fixed", confidence),
            )
            if s.start < s.until
        )
    if kind in ("fixed1", "fixed3", "floor"):
        return (Support(start, end, Pay.PROTECTED, f"YEKA {kind}", "tender"),)
    if kind == "expired":
        expiry, proof, row = detail.split(":")
        confirmed = (
            int(expiry) < year
            and row.startswith(f"{expiry}.")
            and proof in ("EIC", "licence", "transfer")
        )
        return (
            Support(
                start,
                end,
                Pay.MARKET if confirmed else Pay.BLOCKED,
                f"EPDK {row} through {expiry}",
                proof,
            ),
        )
    if output_id in (2913, 3246) or kind in ("disputed", "tentative"):
        return (Support(start, end, Pay.BLOCKED, f"EPDK {detail}", "unverified match"),)
    if kind in ("merchant", "unknown"):
        return (Support(start, end, Pay.MISSING, kind, "no verified support facts"),)
    if kind not in ("EIC", "licence", "transfer") or not detail.startswith(f"{year}."):
        raise ValueError("Invalid final list reference")
    return (Support(start, end, Pay.PROTECTED, f"EPDK {detail}", kind),)


REGISTER = Path(__file__).with_name("price_support.csv")


@cache
def public_units(path: Path = REGISTER) -> tuple[Unit, ...]:
    units = []
    seen: set[int] = set()
    with path.open(encoding="utf-8") as file:
        for row in csv.DictReader(file):
            number = int(row["output_id"])
            code = row["eic"]
            if number in seen or (code and not is_eic(code)):
                raise ValueError("Invalid public meter")
            seen.add(number)
            spells = tuple(s for y in range(2024, 2028) for s in _annual(number, y, row[str(y)]))
            units.append(Unit(number, code, spells))
    return tuple(units)


def match_support(output_id: int, eic: str) -> tuple[Support, ...] | None:
    matches = [u for u in public_units() if u.output_id == output_id or (eic and u.eic == eic)]
    if not matches:
        return ()
    if len(matches) != 1 or not eic or (matches[0].output_id, matches[0].eic) != (output_id, eic):
        return None
    return matches[0].spells
