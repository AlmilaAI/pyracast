from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from pyracast.accounts.authorization import Platform
from pyracast.market_rules.models import DollarRate
from pyracast.market_rules.support_prices import NoSupportPrice, support_prices
from pyracast.plants.capacity import Values
from pyracast.plants.models import Plant, RegimeOrigin
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.regime import (
    RegimeRow,
    build_row_sources,
    record_regime,
    with_latest_regime,
)
from tests.support.domain import System, make_system

pytestmark = pytest.mark.django_db(transaction=True)

DAY = timedelta(days=1)
FRIDAY = date(2026, 11, 13)
READ_AT = datetime(2026, 11, 20, tzinfo=UTC)


def paid(*rows: dict[str, Any], system: System | None = None) -> Plant:
    """A plant whose pay rows begin on the days given."""
    system = system or make_system()
    plant = create_plant(
        Platform(system.admin),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(name="Plant", production_start=date(2026, 1, 1)),
        Values(10.0, 12.0),
    )
    if rows:
        regime = [
            RegimeRow(**{"entry": entry, "licence_kind": "licensed", "seller": "self", **row})
            for entry, row in enumerate(rows, start=1)
        ]
        record_regime(
            plant,
            [RegimeRow(**{**vars(row), "field_sources": build_row_sources(row)}) for row in regime],
            actor=system.admin,
            origin=RegimeOrigin.PLATFORM,
            revision=1,
            recorded_at=READ_AT,
        )
    return plant


def dollars(first_day: date, cents: str = "13.3", **values: Any) -> dict[str, Any]:
    return {
        "first_day": first_day,
        "scheme": "yekdem",
        "support_price": Decimal(cents),
        "support_price_unit": "us_cent_kwh",
        **values,
    }


def rate(day: date, buying: str | None) -> None:
    earlier = DollarRate.objects.exclude(bulletin=None).count()
    DollarRate.objects.create(
        day=day,
        buying=buying and Decimal(buying),
        bulletin=buying and f"2026/{earlier + 1}",
        read_at=READ_AT,
    )


def test_cents_become_lira_at_the_rate_of_the_delivery_day() -> None:
    rate(FRIDAY, "50.00")
    for weekend in (1, 2):
        rate(FRIDAY + weekend * DAY, None)
    rate(FRIDAY + 3 * DAY, "50.1234")
    prices = support_prices(paid(dollars(date(2026, 1, 1))), FRIDAY, FRIDAY + 4 * DAY)

    assert prices.on(FRIDAY) == 6650
    assert prices.on(FRIDAY + DAY) == prices.on(FRIDAY + 2 * DAY) == 6650
    assert prices.on(FRIDAY + 3 * DAY) == Decimal("6666.41220")
    assert prices.on(FRIDAY + 4 * DAY) is NoSupportPrice.RATE_NOT_THERE
    # The day of an hour is the one in Istanbul.
    assert prices.at(datetime(2026, 11, 15, 20, tzinfo=UTC)) == 6650
    assert prices.at(datetime(2026, 11, 15, 21, tzinfo=UTC)) == Decimal("6666.41220")


def test_a_tender_price_in_lira_needs_no_rate_and_holds_until_the_next_row() -> None:
    lira = {"scheme": "yeka", "support_price_unit": "tl_mwh"}
    plant = paid(
        {**lira, "first_day": date(2026, 10, 1), "support_price": Decimal("1100.25")},
        {**lira, "first_day": date(2026, 11, 14), "support_price": Decimal(1180)},
    )
    prices = support_prices(plant, FRIDAY, FRIDAY + DAY)
    assert prices.on(FRIDAY) == Decimal("1100.25")
    assert prices.on(FRIDAY + DAY) == 1180


def test_support_that_ends_inside_a_month_is_paid_through_its_last_day() -> None:
    for day in range(4):
        rate(FRIDAY + day * DAY, "50.00")
    plant = paid(dollars(date(2026, 1, 1), scheme_ends_on=FRIDAY + DAY))
    prices = support_prices(plant, FRIDAY, FRIDAY + 3 * DAY)
    assert [prices.on(FRIDAY + day * DAY) for day in range(4)] == [
        6650,
        6650,
        NoSupportPrice.NOT_SUPPORTED,
        NoSupportPrice.NOT_SUPPORTED,
    ]


@pytest.mark.parametrize(
    ("row", "reason"),
    [
        ({"scheme": "yekdem"}, NoSupportPrice.NOT_ENTERED),
        ({"scheme": "yeka"}, NoSupportPrice.NOT_ENTERED),
        ({"scheme": "market"}, NoSupportPrice.NOT_SUPPORTED),
        ({"scheme": "other"}, NoSupportPrice.PAY_NOT_KNOWN),
        ({"scheme": None}, NoSupportPrice.PAY_NOT_KNOWN),
        (
            {
                "licence_kind": "unlicensed",
                "seller": "incumbent_supplier",
                "scheme": "unlicensed_purchase",
            },
            NoSupportPrice.NOT_SUPPORTED,
        ),
        ({"licence_kind": "unlicensed", "seller": "none"}, NoSupportPrice.NOT_SUPPORTED),
        ({"first_day": FRIDAY + DAY, "scheme": "yekdem"}, NoSupportPrice.PAY_NOT_KNOWN),
        (None, NoSupportPrice.PAY_NOT_KNOWN),
    ],
)
def test_a_price_that_is_not_there_says_why(
    row: dict[str, Any] | None, reason: NoSupportPrice
) -> None:
    rate(FRIDAY, "50.00")
    plant = paid(*([] if row is None else [{"first_day": date(2026, 1, 1), **row}]))
    assert support_prices(plant, FRIDAY, FRIDAY).on(FRIDAY) is reason
    annotated = with_latest_regime(Plant.objects.all()).get(pk=plant.pk)
    assert support_prices(annotated, FRIDAY, FRIDAY).on(FRIDAY) is reason


def test_two_workspaces_with_one_plant_each_have_their_own_price() -> None:
    rate(FRIDAY, "50.00")
    ours = paid(dollars(date(2026, 1, 1)))
    theirs = paid(dollars(date(2026, 1, 1), "15.2"), system=make_system(label="other"))
    assert support_prices(ours, FRIDAY, FRIDAY).on(FRIDAY) == 6650
    assert support_prices(theirs, FRIDAY, FRIDAY).on(FRIDAY) == 7600
