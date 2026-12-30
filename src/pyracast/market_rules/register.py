from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from django.db import connection, transaction

from pyracast.market_rules.models import MarketDecision, MarketRuleValue


@dataclass(frozen=True)
class Entry:
    decision: MarketDecision
    values: dict[str, Decimal | str | None]


def history() -> list[Entry]:
    return [
        Entry(
            row, {v.code: v.choice if v.choice is not None else v.number for v in row.rates.all()}
        )
        for row in MarketDecision.objects.order_by("-pk")
        .select_related("recorded_by")
        .prefetch_related("rates")
    ]


def active(entries: list[Entry]) -> list[Entry]:
    # Newest first. A move stands for its target and all the target stood for; undoing it
    # brings back only what its target had replaced.
    targets = {entry.decision.pk: entry.decision.undoes_id for entry in entries}
    skipped = set[int]()
    result = []
    for entry in entries:
        if entry.decision.pk in skipped:
            continue
        target = entry.decision.undoes_id
        while target:
            skipped.add(target)
            target = targets[target] if entry.values else None
        if entry.values:
            result.append(entry)
    return result


def timeline(entries: list[Entry]) -> dict[str, list[Entry]]:
    dates: dict[str, dict[date, Entry]] = {}
    for entry in active(entries):
        for code in entry.values:
            dates.setdefault(code, {}).setdefault(entry.decision.first_day, entry)
    return {code: [rows[day] for day in sorted(rows)] for code, rows in dates.items()}


def on_day(lines: dict[str, list[Entry]], day: date) -> dict[str, Entry]:
    return {
        code: current
        for code, versions in lines.items()
        if (current := next((v for v in reversed(versions) if v.decision.first_day <= day), None))
        and current.values[code] is not None
    }


def revision() -> int:
    return MarketDecision.objects.order_by("-pk").values_list("pk", flat=True).first() or 0


@transaction.atomic
def record(entry: Entry, expected: int) -> bool:
    # Serialize even the first insert. Read the revision in a new statement after waiting.
    with connection.cursor() as cursor:
        cursor.execute("LOCK TABLE market_rules_marketdecision IN SHARE ROW EXCLUSIVE MODE")
    if revision() != expected:
        return False
    entry.decision.save(force_insert=True)
    MarketRuleValue.objects.bulk_create(
        [
            MarketRuleValue(
                decision=entry.decision,
                code=code,
                number=value if isinstance(value, Decimal) else None,
                choice=value if isinstance(value, str) else None,
            )
            for code, value in entry.values.items()
        ]
    )
    return True


def valid_prices(entries: list[Entry]) -> bool:
    lines = timeline(entries)
    floor = "market.priceFloor"
    ceilings = ("market.priceCeiling", "market.balancingPriceCeiling")
    days = {row.decision.first_day for code in (floor, *ceilings) for row in lines.get(code, [])}
    for day in days:
        rates = on_day(lines, day)
        low = rates[floor].values[floor] if floor in rates else None
        for code in ceilings:
            high = rates[code].values[code] if code in rates else None
            if isinstance(low, Decimal) and isinstance(high, Decimal) and low >= high:
                return False
    return True
