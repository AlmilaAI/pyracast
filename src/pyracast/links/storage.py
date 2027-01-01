import json
import struct
import zlib
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from django.utils import timezone

from pyracast.encryption import secret_cipher
from pyracast.links.contract import Instrument, Reader, RefusalError, Row, Sample, Total
from pyracast.links.models import Device, DeviceDay, LinkedHour, SourceGrant, SourceReply
from pyracast.links.schedule import DAY, Task, route

type Answer = list[Sample] | list[Instrument] | list[Total]


def _retain(task: Task, split: dict[int, list[Row]], now: datetime) -> None:
    cipher = secret_cipher(b"link-reply")
    SourceReply.objects.bulk_create(
        [
            SourceReply(
                grant_id=pk,
                endpoint=route(task),
                arrived_at=now,
                payload=cipher.encrypt(
                    zlib.compress(json.dumps(rows, separators=(",", ":")).encode())
                ),
            )
            for pk, rows in split.items()
        ]
    )


def _inventory(grant: SourceGrant, instruments: list[Instrument], now: datetime) -> None:
    existing = {d.serial: d for d in Device.objects.filter(grant=grant)}
    batch = []
    addresses = {d.external_id: d.serial for d in existing.values()}
    for item in instruments:
        if addresses.get(item.address, item.serial) != item.serial:
            raise RefusalError("inventory_changed")
        device = existing.get(item.serial) or Device(
            grant=grant, serial=item.serial, first_seen=now
        )
        device.last_seen = now
        device.kind = item.kind
        device.point = item.point
        device.external_id = item.address
        device.model = item.model
        device.rated_kw = item.rated_kw
        batch.append(device)
    if len({d.external_id for d in batch}) != len(batch) or len({d.serial for d in batch}) != len(
        batch
    ):
        raise RefusalError("schema")
    Device.objects.bulk_create(
        batch,
        update_conflicts=True,
        unique_fields=["grant", "serial"],
        update_fields=["last_seen", "kind", "point", "external_id", "model", "rated_kw"],
    )


def _reporting(grant: SourceGrant, starts: list[datetime], step: int) -> dict[datetime, int]:
    # Samples establish participation only. The maker supplies the interval energy.
    counts = dict.fromkeys(starts, 0)
    for day, values in DeviceDay.objects.filter(
        device__grant=grant,
        device__point="inverter",
        quantity="power_kw",
        step=step,
        day__in={at.date() for at in starts},
    ).values_list("day", "values"):
        for at in starts:
            first = at.hour * 60 // step
            if at.date() == day and None not in values[first : first + 60 // step]:
                counts[at] += 1
    return counts


def _hours(grant: SourceGrant, totals: list[Total], now: datetime, step: int) -> None:
    starts = [item.start for item in totals]
    if len(set(starts)) != len(starts):
        raise RefusalError("schema")
    expected = Device.objects.filter(grant=grant, point="inverter").count()
    reporting = _reporting(grant, starts, step)
    latest = {
        (h.start, h.basis): h
        for h in LinkedHour.objects.filter(grant=grant, start__in=starts)
        .order_by("start", "basis", "-revision")
        .distinct("start", "basis")
    }
    editions = []
    for item in totals:
        for basis, kwh, count, required in (
            ("export", item.export_kwh, int(item.export_kwh is not None), 1),
            ("inverter", item.inverter_kwh, reporting[item.start], expected),
        ):
            previous = latest.get((item.start, basis))
            if kwh is not None:
                kwh = kwh.quantize(Decimal("0.000001"))
            complete = required > 0 and count == required and kwh is not None
            mwh = (
                (kwh / 1000).quantize(Decimal("0.000000001"))
                if complete and kwh is not None
                else None
            )
            if previous and (previous.stated_kwh, previous.reported, previous.expected) == (
                kwh,
                count,
                required,
            ):
                continue
            available = timezone.now()
            editions.append(
                LinkedHour(
                    grant=grant,
                    basis=basis,
                    start=item.start,
                    stated_kwh=kwh,
                    mwh=mwh,
                    reported=count,
                    expected=required,
                    quality="complete" if mwh is not None else "incomplete",
                    revision=previous.revision + 1 if previous else 1,
                    arrived_at=now,
                    available_at=available,
                    withdrawn_at=available
                    if previous and previous.mwh is not None and mwh is None
                    else None,
                )
            )
    LinkedHour.objects.bulk_create(editions)


def _site_result(task: Task, answer: Answer, now: datetime, step: int) -> dict[int, list[Row]]:
    split: dict[int, list[Row]] = {}
    for grant in task.grants:
        if task.endpoint == "inventory":
            devices = [
                d for d in answer if isinstance(d, Instrument) and d.code == grant.external_id
            ]
            _inventory(grant, devices, now)
            grant.progress["seen"] = now.isoformat()
            split[grant.pk] = [d.raw for d in devices]
        else:
            periods = [t for t in answer if isinstance(t, Total) and t.code == grant.external_id]
            split[grant.pk] = [t.raw for t in periods]
            if route(task) == "hourly":
                _hours(
                    grant,
                    [
                        t
                        for t in periods
                        if task.start <= t.start < task.start + DAY
                        and t.start.minute == t.start.second == t.start.microsecond == 0
                        and t.start + timedelta(hours=1) <= now
                    ],
                    now,
                    step,
                )
        if task.endpoint == "gaps":
            offset = (datetime.fromisoformat(task.label) - task.start).days
            grant.progress.setdefault("gaps", {})[str(offset)] = task.label
            previous = datetime.fromisoformat(grant.progress.get("past", task.label))
            if task.start == previous - DAY:
                grant.progress["past"] = task.start.isoformat()
        elif task.endpoint == "past":
            grant.progress["backfilled"] = now.astimezone(task.start.tzinfo).date().isoformat()
            grant.progress["past"] = task.label
        else:
            grant.progress[task.endpoint] = task.label
    SourceGrant.objects.bulk_update(task.grants, ["progress"])
    return split


def _point(device: Device, item: Sample, now: datetime, live: bool) -> dict[str, float | None]:
    values = item.values.copy()
    kw = values.get("power_kw")
    if kw is not None and (kw < 0 or (device.rated_kw is not None and kw > 1.2 * device.rated_kw)):
        values["power_kw"] = None
    if live:
        device.fresh = any(
            v is not None and device.latest.get(key) is not None and device.latest[key] != v
            for key, v in values.items()
            if key
            in {"power_kw", "day_kwh", "total_kwh", "power_raw", "forward_raw", "reverse_raw"}
        )
        device.polled_at = now
        device.sample_at = item.at
        device.latest = values.copy()
        values["time_stated"] = float(item.at is not None)
        values["fresh"] = float(device.fresh)
        values["poll_second"] = float(now.hour * 3600 + now.minute * 60 + now.second)
    return values


def _arrays(
    updates: dict[tuple[int, date, str], dict[int, float | None]],
    step: int,
    units: dict[str, str],
    now: datetime,
) -> None:
    current = {
        (row.device_id, row.day, row.quantity): row
        for row in DeviceDay.objects.filter(
            device_id__in={key[0] for key in updates},
            day__in={key[1] for key in updates},
            step=step,
        )
    }
    changed = []
    for key, points in updates.items():
        pk, day, quantity = key
        row = current.get(key)
        slots: list[float | None] = list(row.values) if row else [None] * (1440 // step)
        for index, value in points.items():
            slots[index] = value
        if row and slots == row.values:
            continue
        changed.append(
            DeviceDay(
                device_id=pk,
                day=day,
                quantity=quantity,
                unit=units[quantity],
                step=step,
                values=slots,
                arrived_at=now,
                revision=row.revision + 1 if row else 1,
            )
        )
    DeviceDay.objects.bulk_create(
        changed,
        update_conflicts=True,
        unique_fields=["device", "day", "step", "quantity"],
        update_fields=["values", "revision", "arrived_at"],
    )


def _samples(task: Task, answer: Answer, now: datetime, adapter: Reader) -> dict[int, list[Row]]:
    live = task.endpoint == "live"
    step = 15 if live else adapter.history_step
    devices = {d.external_id: d for d in task.devices}
    codes = {g.pk: g.external_id for g in task.grants}
    split: dict[int, list[Row]] = defaultdict(list)
    updates: dict[tuple[int, date, str], dict[int, float | None]] = defaultdict(dict)
    seen = set()
    for item in answer:
        if not isinstance(item, Sample) or (device := devices.get(item.address)) is None:
            continue
        if (item.serial and item.serial != device.serial) or (
            item.code is not None and item.code != codes[device.grant_id]
        ):
            continue
        split[device.grant_id].append(item.raw)
        at = (item.at or now).astimezone(UTC)
        if at > now or (live and at < task.start - timedelta(minutes=15)):
            continue
        if task.end and (
            not task.start <= at < task.end or at.minute % step or at.second or at.microsecond
        ):
            continue
        index = (at.hour * 60 + at.minute) // step
        identity = (device.pk, at.date(), index)
        if identity in seen:
            raise RefusalError("schema")
        seen.add(identity)
        for quantity, value in _point(device, item, now, live).items():
            updates[device.pk, at.date(), quantity][index] = (
                None if value is None else struct.unpack("f", struct.pack("f", value))[0]
            )
    _arrays(
        updates,
        step,
        adapter.units | {"time_stated": "flag", "fresh": "flag", "poll_second": "s UTC"},
        now,
    )
    for device in task.devices:
        if not live:
            device.repair = {"through": task.start.isoformat(), "day": task.label}
        elif device.polled_at != now:
            device.fresh = False
            device.polled_at = now
            device.sample_at = None
            device.latest = {}
    Device.objects.bulk_update(
        task.devices, ["polled_at", "sample_at", "fresh", "latest", "repair"]
    )
    return split


def store(task: Task, answer: Answer, now: datetime, adapter: Reader) -> None:
    split = (
        _samples(task, answer, now, adapter)
        if task.devices
        else _site_result(task, answer, now, adapter.history_step)
    )
    _retain(task, split, now)


def purge_replies(cutoff: datetime, limit: int) -> int:
    expired = (
        SourceReply.objects.filter(arrived_at__lt=cutoff)
        .order_by("arrived_at")
        .values("pk")[:limit]
    )
    return SourceReply.objects.filter(pk__in=expired).delete()[0]
