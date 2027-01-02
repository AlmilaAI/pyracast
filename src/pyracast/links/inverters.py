from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta

from django.conf import settings

from pyracast.links.accounts import active_grants
from pyracast.links.models import Device, DeviceDay
from pyracast.links.overview import WAIT, Monitored, monitored
from pyracast.solar import sun_degrees


@dataclass(frozen=True)
class Inverters:
    devices: list[Device]
    missing: set[int]
    idle: set[int]
    observed: int
    quarter: datetime | None
    power_kw: float | None
    idle_kw: float | None


def _quarter(at: datetime) -> datetime:
    return at.replace(minute=at.minute // 15 * 15, second=0, microsecond=0)


def _clear_output(devices: list[Device], powers: dict[int, float]) -> bool:
    # Above 10° require two thirds of the other units at ≥10% rated (5 kW if unknown).
    # The sole peer counts on a pair. Use the whole field so one sunny patch cannot
    # trigger a warning. A passing cloud cannot clear an uninterrupted connected zero.
    strong = sum(powers.get(d.pk, 0) >= (d.rated_kw * 0.1 if d.rated_kw else 5) for d in devices)
    return strong * 3 >= (len(devices) - 1) * 2


def _earlier_powers(
    devices: list[Device], grants: dict[int, Monitored], quarter: datetime
) -> Iterator[dict[int, float]]:
    rows = DeviceDay.objects.filter(
        device_id__in=[d.pk for d in devices],
        day=quarter.date(),
        step=15,
        quantity__in=("power_kw", "fresh"),
    ).values_list("device_id", "quantity", "values")
    series = {(pk, key): values for pk, key, values in rows}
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


def _snapshot(devices: list[Device], grants: dict[int, Monitored], now: datetime) -> Inverters:
    region = next(iter(grants.values())).plant.region
    quarter = max((_quarter(d.polled_at) for d in devices if d.polled_at), default=None)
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
            and _quarter(device.last_data_at) == quarter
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
        and all(d.polled_at and _quarter(d.polled_at) == quarter for d in devices)
    ):
        idle = _idle(devices, powers, _earlier_powers(devices, grants, quarter))
    ratings = [d.rated_kw for d in devices if d.pk in idle]
    return Inverters(
        devices,
        missing,
        idle,
        len(powers),
        quarter,
        sum(powers.values()) if complete else None,
        None if None in ratings else sum(v for v in ratings if v is not None),
    )


def plant_readings(tenant: int, plant: int, now: datetime) -> Inverters | None:
    if not settings.PYRACAST_PLANT_LINKS:
        return None
    grants = monitored(
        active_grants()
        .filter(plant__region__tenant_id=tenant, plant_id=plant)
        .select_related("plant__region", "account")
        .only(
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
    return _snapshot(devices, {g.pk: g for g in grants}, now)
