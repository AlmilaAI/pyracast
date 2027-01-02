import json
from decimal import Decimal
from pathlib import Path

import pytest

from pyracast.error_cost import Direction, HourPrices, support_loss

CASES = json.loads(
    Path(__file__).with_name("fixtures").joinpath("support_loss_cases.json").read_text(),
    parse_float=Decimal,
    parse_int=Decimal,
)


@pytest.mark.parametrize(
    ("ptf", "smf", "direction", "price", "output", "plan", "mwh", "tl"),
    [case[1:] for case in CASES],
    ids=[case[0] for case in CASES],
)
def test_support_above_final_plan(
    ptf: Decimal,
    smf: Decimal,
    direction: str,
    price: Decimal,
    output: Decimal,
    plan: Decimal,
    mwh: Decimal,
    tl: str,
) -> None:
    prices = HourPrices(ptf, smf, Direction(direction))
    excess, loss = support_loss(output, plan, prices, price, Decimal(100), Decimal("0.98"))
    assert excess == mwh
    assert loss is not None
    assert loss.quantize(Decimal("0.01")) == Decimal(tl)
