from datetime import datetime, time, timedelta
from decimal import Decimal

from django.db import transaction

from pyracast.accounts.authorization import Member
from pyracast.epias import TIMEZONE
from pyracast.incidents.models import PlantIncident
from pyracast.incidents.operations import create_incidents, settle_price_calls
from pyracast.incidents.price_calls import PriceCall
from pyracast.local_time import local_day_bounds
from pyracast.plants.models import MethodIssue, Plant
from tests.support.invariants import stored_again
from tests.support.method_email import TODAY, TOMORROW, issue
from tests.support.updated_forecast_mail import Morning

HOUR = timedelta(hours=1)
MIDNIGHT = local_day_bounds(TOMORROW, "Europe/Istanbul")[0]
PRODUCING = range(7, 18)


def at(clock: str) -> datetime:
    return datetime.combine(TODAY, time.fromisoformat(clock), TIMEZONE)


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


def call_stop(plant: Morning, clock: str, *periods: tuple[int, int]) -> None:
    """The system's stop at zero prices tomorrow in these hours, or none any more."""
    plant.at(at(clock))
    hours = [hour for first, last in periods for hour in range(first, last)]
    call = PriceCall(
        "rule",
        Decimal(50),
        {"scheme": "market"},
        tuple((MIDNIGHT + hour * HOUR, Decimal(0)) for hour in hours),
    )
    with transaction.atomic():
        row = Plant.objects.select_related("region").get(pk=plant.facts.plant_id)
        settle_price_calls(row, (MIDNIGHT, MIDNIGHT + 24 * HOUR), call if hours else None)
