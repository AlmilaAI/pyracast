from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal

from pyracast.market_rules.register import Entry, active
from pyracast.plants.models import GridLevel

# What a licensed producer pays for each MWh it feeds in, in TL, by grid level.
type GridFees = Mapping[str, Decimal]

FEE = "grid.fee."


def grid_fees(entries: Sequence[Entry], day: date) -> GridFees:
    """The final fees in force on a day."""
    found = {}
    begun = [
        entry
        for entry in active(list(entries))
        if entry.decision.is_final and entry.decision.first_day <= day
    ]
    for level in GridLevel.values:
        versions = [entry for entry in begun if FEE + level in entry.values]
        newest = max(versions, key=lambda entry: entry.decision.first_day, default=None)
        fee = newest.values[FEE + level] if newest else None
        if isinstance(fee, Decimal):
            found[level] = fee
    return found


def fee_at(fees: GridFees, level: str | None) -> Decimal | None:
    """Where the level or its fee is unknown, the lower one that is known."""
    return fees.get(level or "", min(fees.values(), default=None))
