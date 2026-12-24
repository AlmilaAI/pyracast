from datetime import date

from pyracast.metering.official_schedules import official_schedule_spans
from pyracast.plants.models import Plant
from pyracast.plants.plan_source import is_plan_day
from pyracast.plants.regime import plant_regime


def reads_plan(plant: Plant | None, day: date) -> bool:
    """Whether a mail may speak of the plant's KGÜP; of a typed plant nothing is recorded."""
    if plant is None:
        return False
    _revision, rows = plant_regime(plant) or (0, ())
    return is_plan_day(plant.region.timezone, rows, official_schedule_spans(plant), day)
