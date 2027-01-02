from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings

from pyracast.links.accounts import active_grants
from pyracast.links.contract import Row
from pyracast.links.models import Device, DeviceDay
from pyracast.links.overview import WAIT, Monitored, monitored
from pyracast.solar import sun_degrees

RATED_SHARE = 0.1
UNRATED_KW = 5.0

type Series = dict[tuple[int, str], list[float | None]]


@dataclass(frozen=True)
class Inverters:
    devices: list[Device]
    missing: set[int]
    idle: set[int]
    quarter: datetime | None
    power_kw: float | None
    idle_kw: float | None
    powers: dict[int, float]
    daylight: bool
    grants: dict[int, Monitored]

    @property
    def observed(self) -> int:
        return len(self.powers)


def quarter_start(at: datetime) -> datetime:
    return at.replace(minute=at.minute // 15 * 15, second=0, microsecond=0)


def _clear_output(devices: list[Device], powers: dict[int, float]) -> bool:
    # Above 10° require two thirds of the other units at ≥10% rated (5 kW if unknown).
    # The sole peer counts on a pair. Use the whole field so one sunny patch cannot
    # trigger a warning. A passing cloud cannot clear an uninterrupted connected zero.
    strong = sum(
        powers.get(d.pk, 0) >= (d.rated_kw * RATED_SHARE if d.rated_kw else UNRATED_KW)
        for d in devices
    )
    return strong * 3 >= (len(devices) - 1) * 2


def _history(devices: list[Device], quarter: datetime) -> Series:
    rows = DeviceDay.objects.filter(
        device_id__in=[d.pk for d in devices],
        day=quarter.date(),
        step=15,
        quantity__in=("power_kw", "fresh"),
    ).values_list("device_id", "quantity", "values")
    return {(pk, key): values for pk, key, values in rows}


def _earlier_powers(
    devices: list[Device],
    grants: dict[int, Monitored],
    quarter: datetime,
    series: Series | None = None,
) -> Iterator[dict[int, float]]:
    if series is None:
        series = _history(devices, quarter)
    region = next(iter(grants.values())).plant.region
    index = quarter.hour * 4 + quarter.minute // 15
    at = quarter - timedelta(minutes=15)
    while index and sun_degrees(region.latitude, region.longitude, at) > 10:
        index -= 1
        powers = {}
        for device in devices:
            flags = series.get((device.pk, "fresh"))
            values = series.get((device.pk, "power_kw"))
            repair = grants[device.grant_id].repaired_at
            if (
                flags
                and flags[index]
                and values
                and not (repair and repair > at)
                and (kw := values[index]) is not None
            ):
                powers[device.pk] = kw
        yield powers
        at -= timedelta(minutes=15)


def _idle(
    devices: list[Device], powers: dict[int, float], earlier: Iterator[dict[int, float]]
) -> set[int]:
    zeros = {pk for pk, power in powers.items() if power == 0}
    if not zeros or _clear_output(devices, powers):
        return zeros
    for previous in earlier:
        zeros = {pk for pk in zeros if previous.get(pk) == 0}
        if not zeros or _clear_output(devices, previous):
            return zeros
    return set()


def snapshot(
    devices: list[Device], grants: dict[int, Monitored], now: datetime, series: Series | None = None
) -> Inverters:
    region = next(iter(grants.values())).plant.region
    quarter = max((quarter_start(d.polled_at) for d in devices if d.polled_at), default=None)
    sun = sun_degrees(region.latitude, region.longitude, now)
    missing: set[int] = set()
    powers: dict[int, float] = {}
    for device in devices:
        grant = grants[device.grant_id]
        at = device.polled_at
        if (
            grant.account.lost_at
            or grant.denied_at
            or not at
            or at < now - timedelta(hours=1)
            or (grant.repaired_at and at < grant.repaired_at)
        ):
            continue
        if (
            device.missed_since
            and (not grant.repaired_at or device.missed_since >= grant.repaired_at)
            and at - device.missed_since >= WAIT
            and not grant.stopped
            and sun > 0
        ):
            missing.add(device.pk)
        kw = device.latest.get("power_kw")
        if (
            device.fresh
            and kw is not None
            and device.last_data_at
            and quarter_start(device.last_data_at) == quarter
        ):
            powers[device.pk] = kw
    inventory = {d.grant_id for d in devices} == grants.keys() and len(
        {d.serial for d in devices}
    ) == len(devices)
    complete = inventory and len(powers) == len(devices)
    idle: set[int] = set()
    if (
        quarter
        and inventory
        and sun > 10
        and any(powers.values())
        and not any(g.stopped for g in grants.values())
        and all(d.polled_at and quarter_start(d.polled_at) == quarter for d in devices)
    ):
        idle = _idle(devices, powers, _earlier_powers(devices, grants, quarter, series))
    ratings = [d.rated_kw for d in devices if d.pk in idle]
    return Inverters(
        devices,
        missing,
        idle,
        quarter,
        sum(powers.values()) if complete else None,
        None if None in ratings else sum(v for v in ratings if v is not None),
        powers,
        sun > 0,
        grants,
    )


def plant_readings(
    tenant: int, plant: int, now: datetime, *, region: int | None = None
) -> Inverters | None:
    if not settings.PYRACAST_PLANT_LINKS:
        return None
    scoped = active_grants().filter(plant__region__tenant_id=tenant, plant_id=plant)
    if region is not None:
        scoped = scoped.filter(plant__region_id=region)
    grants = monitored(
        scoped.select_related("plant__region", "account").only(
            "station_name",
            "plant__region__timezone",
            "denied_at",
            "repaired_at",
            "account__lost_at",
            "plant__region__latitude",
            "plant__region__longitude",
        ),
        now,
    )
    if not grants:
        return None
    devices = list(
        Device.objects.filter(grant__in=grants, retired_at=None, point="inverter")
        .defer("repair")
        .order_by("serial", "pk")
    )
    return snapshot(devices, {g.pk: g for g in grants}, now)


def _first_zeros(readings: Inverters) -> dict[int, datetime]:
    quarter = readings.quarter
    if not quarter or not readings.idle:
        return {}
    devices = [d for d in readings.devices if d.pk in readings.idle]
    first = {d.pk: d.last_data_at for d in devices if d.last_data_at}
    continuous = readings.idle
    for previous in _earlier_powers(devices, readings.grants, quarter):
        continuous = {pk for pk in continuous if previous.get(pk) == 0}
        if not continuous:
            break
        quarter -= timedelta(minutes=15)
        first.update(dict.fromkeys(continuous, quarter))
    return first


def _night_energy(readings: Inverters, now: datetime) -> dict[int, float | None]:
    # A missed final poll clears latest. Keep the counter at the last supported slot.
    slots = {
        d.pk: d.last_data_at.hour * 4 + d.last_data_at.minute // 15
        for d in readings.devices
        if d.last_data_at and d.last_data_at.date() == now.date()
    }
    rows = DeviceDay.objects.filter(
        device_id__in=slots, day=now.date(), step=15, quantity__in=("day_kwh", "fresh")
    ).values_list("device_id", "quantity", "values")
    values = {(pk, key): series[slots[pk]] for pk, key, series in rows}
    return {pk: values.get((pk, "day_kwh")) for pk in slots if values.get((pk, "fresh"))}


def inverter_report(readings: Inverters, now: datetime) -> Row:
    first = _first_zeros(readings)
    local = ZoneInfo(next(iter(readings.grants.values())).plant.region.timezone)
    counters = {} if readings.daylight else _night_energy(readings, now)
    today = now.astimezone(local).date()
    devices = []
    for unit in readings.devices:
        last = unit.last_data_at
        grant = readings.grants[unit.grant_id]
        current = readings.daylight and unit.pk in readings.powers
        # An omitted or frozen reply cannot date the contents of latest.
        supported = unit.fresh and last and (not grant.repaired_at or last >= grant.repaired_at)
        devices.append(
            {
                "id": unit.pk,
                "serial": unit.serial,
                "address": unit.serial == unit.external_id,
                "station": grant.station_name if len(readings.grants) > 1 else "",
                "last": last,
                "idle": unit.pk in readings.idle,
                "missing": unit.pk in readings.missing,
                "since": first.get(unit.pk),
                "power_kw": unit.latest.get("power_kw") if supported else None,
                "current": current,
                "day_kwh": counters.get(unit.pk)
                if last and last.astimezone(local).date() == today
                else None,
            }
        )
    return {
        "as_of": now,
        "daylight": readings.daylight,
        "quarter": readings.quarter if readings.daylight and readings.observed else None,
        "observed": readings.observed if readings.daylight else 0,
        "power_kw": readings.power_kw if readings.daylight else None,
        "idle_kw": readings.idle_kw if readings.idle else None,
        "devices": devices,
    }
