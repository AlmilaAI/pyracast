from collections.abc import Collection, Mapping
from datetime import UTC, date, datetime, time, timedelta

from django.db import transaction
from django.db.models import QuerySet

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


def _days(point: Point, days: Collection[date]) -> QuerySet[SatelliteLightDay]:
    return SatelliteLightDay.objects.filter(
        latitude=coordinate_decimal(point.latitude),
        longitude=coordinate_decimal(point.longitude),
        utc_date__in=days,
    )


def light_days(point: Point, days: Collection[date]) -> dict[date, SatelliteLightDay]:
    return {row.utc_date: row for row in _days(point, days)}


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
    """Keep the wanted UTC days of the answer. An hour that a satellite saw once is never emptied,
    whichever answer is stored last."""
    record = light.record
    days = {}
    for index in range(len(next(iter(light.ghi_wm2.values()))) // HOURS_A_DAY):
        day = (light.start + timedelta(days=index)).date()
        if day in wanted:
            hours = slice(index * HOURS_A_DAY, (index + 1) * HOURS_A_DAY)
            days[day] = {model: values[hours] for model, values in light.ghi_wm2.items()}
    with transaction.atomic():
        rows = _locked_days(point, days, record.fetched_at)
        for row in rows:
            row.ghi_wm2 = {
                model: [
                    old if new is None else new
                    for new, old in zip(
                        said, row.ghi_wm2.get(model) or [None] * HOURS_A_DAY, strict=True
                    )
                ]
                for model, said in days[row.utc_date].items()
            }
            row.cell_latitude, row.cell_longitude = light.latitude, light.longitude
            row.request = {
                "host": record.host,
                "path": record.path,
                "params": [list(pair) for pair in record.params],
                "call_weight": record.call_weight,
            }
            row.fetched_at = record.fetched_at
        SatelliteLightDay.objects.bulk_update(
            rows, ("ghi_wm2", "cell_latitude", "cell_longitude", "request", "fetched_at")
        )


def note_refusal(point: Point, days: Collection[date], at: datetime) -> None:
    """The days keep their light and the time of their last answer."""
    with transaction.atomic():
        rows = _locked_days(point, days, at)
        for row in rows:
            row.request[_REFUSED_AT] = at.isoformat()
        SatelliteLightDay.objects.bulk_update(rows, ("request",))


def only_refused(row: SatelliteLightDay) -> bool:
    return not row.ghi_wm2 and _REFUSED_AT in row.request


def last_asked(row: SatelliteLightDay) -> datetime:
    refused = row.request.get(_REFUSED_AT)
    return datetime.fromisoformat(refused) if refused else row.fetched_at


def _locked_days(point: Point, days: Collection[date], at: datetime) -> list[SatelliteLightDay]:
    """The rows until the transaction ends; a day that had none gets one without any light."""
    SatelliteLightDay.objects.bulk_create(
        [
            SatelliteLightDay(
                latitude=coordinate_decimal(point.latitude),
                longitude=coordinate_decimal(point.longitude),
                utc_date=day,
                ghi_wm2={},
                cell_latitude=point.latitude,
                cell_longitude=point.longitude,
                request={},
                fetched_at=at,
            )
            for day in sorted(days)
        ],
        ignore_conflicts=True,
    )
    return list(_days(point, days).select_for_update().order_by("utc_date"))
