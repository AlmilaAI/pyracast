from collections.abc import Collection
from datetime import datetime, time, timedelta
from decimal import Decimal

from pyracast.accounts.authorization import Member
from pyracast.epias import TIMEZONE
from pyracast.incidents.models import PlantIncident
from pyracast.incidents.operations import create_incidents
from pyracast.local_time import local_day_bounds
from pyracast.metering.models import MarketPrice, PriceSeries
from pyracast.plants.models import MethodIssue
from tests.support.invariants import stored_again
from tests.support.method_email import TODAY, TOMORROW, issue
from tests.support.updated_forecast_mail import Morning

HOUR = timedelta(hours=1)
MIDNIGHT = local_day_bounds(TOMORROW, "Europe/Istanbul")[0]
PRODUCING = range(7, 18)
LUNCH_PAID = frozenset({9, 10, 11, 13, 14, 15, 16, 17})


def at(clock: str) -> datetime:
    return datetime.combine(TODAY, time.fromisoformat(clock), TIMEZONE)


def publish_prices(
    zero_priced: Collection[int], *, publication: int = 1, other: int = 2500
) -> None:
    MarketPrice.objects.bulk_create(
        MarketPrice(
            series=PriceSeries.DAY_AHEAD,
            starts_at=MIDNIGHT + hour * HOUR,
            publication=publication,
            price=Decimal(0 if hour in zero_priced else other),
            first_seen_at=at("14:02"),
        )
        for hour in range(24)
    )


def publish_forecast(
    morning: Morning,
    moment: datetime,
    power: float = 50,
    *,
    hourly_rise: float = 0,
    reference: datetime | None = None,
) -> MethodIssue:
    row = issue(
        morning.facts, TOMORROW, moment, power, continuous_daylight=True, reference=reference
    )
    assert row.payloads
    assert row.steps
    payload = row.payloads["60"]
    day = [power + hourly_rise * hour if hour in PRODUCING else 0.0 for hour in range(24)]
    for hour, energy in enumerate(day):
        payload["intervals"][hour]["energy_mwh"] = row.steps[hour]["power_mw"] = energy
    payload["energy_mwh"] = payload["daylight"]["energy_mwh"] = sum(day)
    return stored_again(row)


def plan_stop(
    plant: Morning, clock: str, *periods: tuple[int, int], kind: str = "price"
) -> list[PlantIncident]:
    plant.at(at(clock))
    return create_incidents(
        Member(plant.system.member),
        plant.system.tenant.pk,
        plant.system.region.pk,
        plant.facts.plant_id,
        periods=[(MIDNIGHT + first * HOUR, MIDNIGHT + last * HOUR) for first, last in periods],
        kind=kind,
        title="",
        notes="",
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )
