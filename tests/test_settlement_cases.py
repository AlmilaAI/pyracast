import json
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pytest

from pyracast.epias import TIMEZONE
from pyracast.error_cost import (
    Direction,
    HourPrices,
    deviation_cost,
    imbalance_amount,
    imbalance_cost,
    imbalance_open,
)
from pyracast.market_rules.rates import day_rates
from pyracast.market_rules.register import Entry, history, timeline

CASES: list[dict[str, str]] = json.loads(
    (Path(__file__).parent / "fixtures" / "settlement_cases.json").read_text()
)["cases"]


def _priced(case: dict[str, str], lines: dict[str, list[Entry]]) -> dict[str, Decimal | str | bool]:
    day = datetime.fromisoformat(case["start"]).astimezone(TIMEZONE).date()
    rates = day_rates(lines, day)
    if rates.quarter_hour:
        return {"day": str(day), "reason": "quarter_hour"}
    if rates.imbalance_terms is None or rates.deviation_terms is None:
        return {"day": str(day), "reason": "rate_missing"}
    sold, plan, produced = (Decimal(case[name]) for name in ("sold", "plan", "produced"))
    prices = HourPrices(Decimal(case["ptf"]), Decimal(case["smf"]), Direction(case["direction"]))
    terms = rates.imbalance_terms[prices.direction]
    result: dict[str, Decimal | str | bool] = {"day": str(day)}
    if terms.limits.accepts(prices):
        result["kupst"] = deviation_cost(produced, plan, prices, rates.deviation_terms)
    settled = imbalance_amount(produced - sold, prices, terms)
    loss = imbalance_cost(produced, sold, prices, terms)
    if isinstance(settled, str):
        assert loss == settled
        return {**result, "reason": settled}
    if imbalance_open(produced - sold, prices, terms):
        result["open"] = True
    return {**result, "settled": settled, "loss": loss}


@pytest.mark.django_db
def test_every_shared_hour_costs_what_the_law_says() -> None:
    lines = timeline(history())
    assert [{"id": case["id"], **_priced(case, lines)} for case in CASES] == [
        {
            name: Decimal(case[name]) if name in ("settled", "loss", "kupst") else case[name]
            for name in ("id", "day", "settled", "loss", "kupst", "reason", "open")
            if name in case
        }
        for case in CASES
    ]
