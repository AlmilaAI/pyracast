from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.epias import TIMEZONE
from pyracast.market_rules.models import MarketDecision
from pyracast.market_rules.register import Entry, record, revision
from pyracast.metering.market_price_models import MarketPrice, PriceSeries
from pyracast.plants.capacity import Values
from pyracast.plants.models import Plant
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.production_changes import ObservationInput
from pyracast.plants.regime import InitialRegime
from tests.support.domain import System, make_system
from tests.support.metering import connect

DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
MONDAY = datetime(2026, 12, 14, tzinfo=TIMEZONE)


def grid_fee(
    first_day: date,
    recorded_at: datetime,
    *,
    transmission: str | None = None,
    distribution: str | None = None,
    is_final: bool = True,
    undoes: MarketDecision | None = None,
) -> MarketDecision:
    """An entry of grid fees in TL/MWh as the console records it; without a fee it takes back the
    entry that it `undoes`."""
    decision = MarketDecision(
        first_day=first_day,
        is_final=is_final,
        read_on=first_day,
        recorded_at=recorded_at,
        title="Grid fee",
        undoes=undoes,
    )
    fees = {"transmission": transmission, "distribution": distribution}
    values: dict[str, Decimal | str | None] = {
        f"grid.fee.{level}": Decimal(fee) for level, fee in fees.items() if fee is not None
    }
    assert record(Entry(decision, values), revision())
    return decision


@pytest.fixture(name="market")
def market_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    """Price limits alone: the register's own grid fees were recorded when the test ran."""
    for seeded in MarketDecision.objects.filter(rates__code__startswith="grid.fee."):
        grid_fee(seeded.first_day, MONDAY - 20 * DAY, undoes=seeded)
    monkeypatch.setattr(timezone, "now", lambda: MONDAY - 10 * DAY)
    decision = MarketDecision(
        first_day=date(2026, 1, 1),
        is_final=True,
        read_on=MONDAY.date(),
        recorded_at=MONDAY - 20 * DAY,
        title="Price bounds",
    )
    assert record(
        Entry(decision, {"market.priceFloor": Decimal(0), "market.priceCeiling": Decimal(4500)}),
        revision(),
    )


def site(
    label: str, scheme: str | None = "market", basis: str = "net_export"
) -> tuple[System, Plant]:
    system = make_system(approved=True, label=label)
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(name="Site", production_start=date(2026, 10, 1), measurement_basis=basis),
        Values(8, 12, inverter_capacity_mw=10),
        regime=InitialRegime("licensed", "self", scheme=scheme),
    )
    connect(plant, system.admin)
    plant.refresh_from_db()
    return system, plant


def meter(offset: int, value: str = "0", hour: int = 12) -> ObservationInput:
    start = MONDAY + offset * DAY + hour * HOUR
    return ObservationInput(start, start + HOUR, Decimal(value))


def prices(offset: int, seen: datetime, publication: int = 1, **values: str) -> None:
    entries = (
        {int(k): v for k, v in values.items()}
        if values
        else {h: "0" if h == 12 else "500" for h in range(24)}
    )
    MarketPrice.objects.bulk_create(
        MarketPrice(
            series=PriceSeries.DAY_AHEAD,
            starts_at=MONDAY + offset * DAY + h * HOUR,
            publication=publication,
            price=Decimal(v),
            first_seen_at=seen,
        )
        for h, v in entries.items()
    )
