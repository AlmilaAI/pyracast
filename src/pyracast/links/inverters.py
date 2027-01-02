from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, TypedDict
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db.models import OuterRef, QuerySet, Subquery

from pyracast.links.accounts import active_grants
from pyracast.links.contract import Row
from pyracast.links.models import Device, DeviceDay
from pyracast.links.overview import WAIT, Monitored, monitored
from pyracast.solar import sun_degrees

if TYPE_CHECKING:
    from django_stubs_ext import WithAnnotations


class Samples(TypedDict):
    powers: list[float | None] | None
    connected: list[float | None] | None


type Unit = WithAnnotations[Device, Samples]
STEP = timedelta(minutes=15)


@dataclass(frozen=True)
class Inverters:
    devices: list[Unit]
    missing: set[int]
    idle: set[int]
    current: set[int]
    grants: dict[int, Monitored]
    daylight: bool
    quarter: datetime | None
    power_kw: float | None
    idle_kw: float | None

    @property
    def observed(self) -> int:
        return len(self.current)

    @property
    def expected(self) -> int:
        return len(self.devices)


def _quarter(at: datetime) -> datetime:
    return at.replace(minute=at.minute // 15 * 15, second=0, microsecond=0)


def _clear_output(devices: list[Unit], powers: dict[int, float]) -> bool:
    # Above 10° require two thirds of nonzero peers at ≥10% rated (5 kW if unknown).
    # Two strong peers rule out a lone sunny patch, except on fields of two or three.
    # Excluding zeros keeps a large outage from hiding its own evidence.
    producing = sum(kw > 0 for kw in powers.values())
    strong = sum(powers.get(d.pk, 0) >= (d.rated_kw * 0.1 if d.rated_kw else 5) for d in devices)
    return strong >= (1 if len(devices) <= 3 else 2) and strong * 3 >= producing * 2


def _powers_at(devices: list[Unit], grants: dict[int, Monitored], at: datetime) -> dict[int, float]:
    index = at.hour * 4 + at.minute // 15
    powers = {}
    for device in devices:
        grant = grants[device.grant_id]
        if (
            device.connected
            and device.connected[index]
            and device.powers
            and not grant.account.lost_at
            and not grant.denied_at
            and not (grant.repaired_at and grant.repaired_at > at)
            and (kw := device.powers[index]) is not None
        ):
            powers[device.pk] = kw
    return powers


def _idle(
    devices: list[Unit], grants: dict[int, Monitored], at: datetime, zeros: set[int]
) -> set[int]:
    grant = next(iter(grants.values()))
    region = grant.plant.region
    powers = _powers_at(devices, grants, at)
    # Two consecutive live zeros after a restart. Keep a proven run through passing clouds.
    while (
        zeros and any(powers.values()) and sun_degrees(region.latitude, region.longitude, at) > 10
    ):
        at -= STEP
        if grant.last_stop and at < grant.last_stop:
            break
        previous = _powers_at(devices, grants, at)
        zeros = {pk for pk in zeros if previous.get(pk) == 0}
        if _clear_output(devices, powers):
            return zeros
        powers = previous
    return set()


def snapshot(devices: list[Unit], grants: dict[int, Monitored], now: datetime) -> Inverters:
    first = next(iter(grants.values()))
    region = first.plant.region
    missing: set[int] = set()
    slots: dict[datetime, dict[int, float]] = defaultdict(dict)
    for device in devices:
        grant = grants[device.grant_id]
        if grant.account.lost_at or grant.denied_at:
            continue
        if (
            device.missed_since
            and device.polled_at
            and device.polled_at - device.missed_since >= WAIT
            and not (grant.repaired_at and device.polled_at < grant.repaired_at)
            and not grant.stopped
        ):
            missing.add(device.pk)
        at = device.last_data_at
        kw = device.latest.get("power_kw")
        if (
            device.fresh
            and kw is not None
            and at
            and at >= now - 3 * STEP
            and not (grant.repaired_at and at < grant.repaired_at)
        ):
            slots[_quarter(at)][device.pk] = kw
    quarter = max(slots, default=None)
    latest = slots[quarter] if quarter else {}
    idle: set[int] = set()
    sun = sun_degrees(region.latitude, region.longitude, now)
    if (
        not first.stopped
        and any(any(group.values()) for group in slots.values())
        and sun > 10
        and len({d.serial for d in devices}) == len(devices)
    ):
        for slot, powers in slots.items():
            zeros = {pk for pk, kw in powers.items() if kw == 0}
            if zeros:
                idle.update(_idle(devices, grants, slot, zeros))
    covered = sum(g.covered for g in grants.values())
    if covered:
        idle = set(sorted(idle)[max(0, covered - len(missing)) :])
        missing = set(sorted(missing)[covered:])
    ratings = [d.rated_kw for d in devices if d.pk in idle]
    return Inverters(
        devices,
        missing,
        idle,
        set(latest),
        grants,
        sun > 0,
        quarter,
        sum(latest.values()) if latest else None,
        None if None in ratings else sum(v for v in ratings if v is not None),
    )


def with_samples(devices: QuerySet[Device], now: datetime) -> QuerySet[Unit]:
    day = DeviceDay.objects.filter(
        device_id=OuterRef("pk"), day=now.astimezone(UTC).date(), step=15
    )
    return devices.annotate(
        powers=Subquery(day.filter(quantity="power_kw").values("values")),
        connected=Subquery(day.filter(quantity="fresh").values("values")),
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
    devices = Device.objects.filter(grant__in=grants, retired_at=None, point="inverter")
    units = with_samples(devices, now).defer("repair").order_by("serial", "pk")
    return snapshot(list(units), {g.pk: g for g in grants}, now)


def _first_zero(unit: Unit, grant: Monitored, last: datetime) -> datetime:
    region = grant.plant.region
    at = _quarter(last) - STEP
    while (
        not (grant.last_stop and at < grant.last_stop)
        and sun_degrees(region.latitude, region.longitude, at) > 10
    ):
        if _powers_at([unit], {unit.grant_id: grant}, at).get(unit.pk) != 0:
            break
        last = at
        at -= STEP
    return last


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
    local = ZoneInfo(next(iter(readings.grants.values())).plant.region.timezone)
    counters = {} if readings.daylight else _night_energy(readings, now)
    today = now.astimezone(local).date()
    devices = []
    for unit in readings.devices:
        last = unit.last_data_at
        grant = readings.grants[unit.grant_id]
        current = readings.daylight and unit.pk in readings.current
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
                "since": _first_zero(unit, grant, last)
                if last and unit.pk in readings.idle
                else None,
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
