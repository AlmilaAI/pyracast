from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from pyracast.energy import quantize_energy_mwh


@dataclass(frozen=True, slots=True)
class ProviderReading:
    start: datetime
    end: datetime
    energy_mwh: Decimal


def decode_provider_reading(value: object) -> ProviderReading | None:
    if not isinstance(value, dict):
        return None
    total = value.get("total_mwh")
    if (
        total is None
        or isinstance(total, bool)
        or not isinstance(total, str | int | float | Decimal)
        or value.get("reported") is False
    ):
        return None
    try:
        start = datetime.fromisoformat(value["period_start"])
        end = datetime.fromisoformat(value["period_end"])
        energy = quantize_energy_mwh(Decimal(str(total)))
    except InvalidOperation, KeyError, TypeError, ValueError:
        return None
    return ProviderReading(start, end, energy)


def decode_provider_hour(value: object, day: date, zone: ZoneInfo) -> ProviderReading | None:
    """A stored reading of exactly one whole hour of ``day`` in ``zone``."""
    reading = decode_provider_reading(value)
    if reading is None or reading.start.utcoffset() is None or reading.end.utcoffset() is None:
        return None
    local_start = reading.start.astimezone(zone)
    if (
        reading.end - reading.start != timedelta(hours=1)
        or local_start.date() != day
        or any((local_start.minute, local_start.second, local_start.microsecond))
    ):
        return None
    return reading
