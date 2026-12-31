from collections.abc import Collection, Mapping
from datetime import UTC, date, datetime, time, timedelta

from pyracast.openmeteo.satellite import HOUR, LIGHT_MODELS, SatelliteLight
from pyracast.openmeteo.series import Point
from pyracast.outage_engine.stops import DAYLIGHT_DEGREES
from pyracast.solar import sun_degrees

from .models import SatelliteLightDay
from .points import coordinate_decimal

HOURS_A_DAY = 24
_REFUSED_AT = "refused_at"

type LightHours = Mapping[datetime, tuple[float | None, ...]]


def _start_of(day: date) -> datetime:
    return datetime.combine(day, time(), UTC)


def light_days(point: Point, days: Collection[date]) -> dict[date, SatelliteLightDay]:
    rows = SatelliteLightDay.objects.filter(
        latitude=coordinate_decimal(point.latitude),
        longitude=coordinate_decimal(point.longitude),
        utc_date__in=days,
    )
    return {row.utc_date: row for row in rows}


def light_hours(row: SatelliteLightDay) -> LightHours:
    """Each hour of the day to what every satellite of LIGHT_MODELS saw in it."""
    seen = [row.ghi_wm2.get(model) or [None] * HOURS_A_DAY for model in LIGHT_MODELS]
    start = _start_of(row.utc_date)
    return {start + index * HOUR: values for index, values in enumerate(zip(*seen, strict=True))}


def every_satellite_answered(row: SatelliteLightDay) -> bool:
    """Whether no satellite is silent in an hour that another one or the sun's height shows lit."""
    place = float(row.latitude), float(row.longitude)
    lit = [
        values
        for start, values in light_hours(row).items()
        if any(values) or sun_degrees(*place, start + HOUR / 2) >= DAYLIGHT_DEGREES
    ]
    return bool(lit) and not any(None in values for values in lit)


def store_light(point: Point, light: SatelliteLight, wanted: Collection[date]) -> None:
    """Keep the wanted UTC days of the answer; an hour that it is silent about keeps what an
    earlier answer said."""
    record = light.record
    days = len(next(iter(light.ghi_wm2.values()))) // HOURS_A_DAY
    held = light_days(point, wanted)

    def hours(model: str, index: int) -> list[float | None]:
        row = held.get((light.start + timedelta(days=index)).date())
        before = (row and row.ghi_wm2.get(model)) or [None] * HOURS_A_DAY
        said = light.ghi_wm2[model][index * HOURS_A_DAY : (index + 1) * HOURS_A_DAY]
        return [old if new is None else new for new, old in zip(said, before, strict=True)]

    SatelliteLightDay.objects.bulk_create(
        [
            SatelliteLightDay(
                latitude=coordinate_decimal(point.latitude),
                longitude=coordinate_decimal(point.longitude),
                utc_date=(light.start + timedelta(days=index)).date(),
                ghi_wm2={model: hours(model, index) for model in light.ghi_wm2},
                cell_latitude=light.latitude,
                cell_longitude=light.longitude,
                request={
                    "host": record.host,
                    "path": record.path,
                    "params": [list(pair) for pair in record.params],
                    "call_weight": record.call_weight,
                },
                fetched_at=record.fetched_at,
            )
            for index in range(days)
            if (light.start + timedelta(days=index)).date() in wanted
        ],
        update_conflicts=True,
        unique_fields=("latitude", "longitude", "utc_date"),
        update_fields=("ghi_wm2", "cell_latitude", "cell_longitude", "request", "fetched_at"),
    )


def note_refusal(row: SatelliteLightDay, at: datetime) -> None:
    """The row keeps the light and the time of its last answer."""
    row.request[_REFUSED_AT] = at.isoformat()
    row.save(update_fields=("request",))


def last_asked(row: SatelliteLightDay) -> datetime:
    refused = row.request.get(_REFUSED_AT)
    return datetime.fromisoformat(refused) if refused else row.fetched_at
