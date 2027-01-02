from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, TypedDict

from django.conf import settings
from django.db.models import OuterRef, Subquery

from pyracast.links.accounts import active_grants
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
    devices: list[Device]
    missing: set[int]
    idle: set[int]
    observed: int
    quarter: datetime | None
    power_kw: float | None
    idle_kw: float | None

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


def _snapshot(devices: list[Unit], grants: dict[int, Monitored], now: datetime) -> Inverters:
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
    if (
        not first.stopped
        and any(any(group.values()) for group in slots.values())
        and sun_degrees(region.latitude, region.longitude, now) > 10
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
        list(devices),
        missing,
        idle,
        len(latest),
        quarter,
        sum(latest.values()) if latest else None,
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
    day = DeviceDay.objects.filter(
        device_id=OuterRef("pk"), day=now.astimezone(UTC).date(), step=15
    )
    devices: list[Unit] = list(
        Device.objects.filter(grant__in=grants, retired_at=None, point="inverter")
        .annotate(
            powers=Subquery(day.filter(quantity="power_kw").values("values")),
            connected=Subquery(day.filter(quantity="fresh").values("values")),
        )
        .defer("repair")
        .order_by("serial", "pk")
    )
    return _snapshot(devices, {g.pk: g for g in grants}, now)
