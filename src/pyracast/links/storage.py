import json
import zlib
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import cast

from django.utils import timezone

from pyracast.encryption import secret_cipher
from pyracast.links.contract import Instrument, Reader, RefusalError, Row, Sample, Total
from pyracast.links.models import Device, DeviceDay, LinkedHour, SourceGrant, SourceReply
from pyracast.links.overview import WAIT
from pyracast.links.schedule import DAY, Task, route
from pyracast.solar import sun_degrees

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


def _inventory(
    grant: SourceGrant, instruments: list[Instrument], now: datetime, seen_serials: set[str]
) -> None:
    if len({item.address for item in instruments}) != len(instruments) or len(
        {item.serial for item in instruments}
    ) != len(instruments):
        raise RefusalError("schema")
    existing = {d.external_id: d for d in Device.objects.filter(grant=grant, retired_at=None)}
    previous_units = {(d.point, d.external_id, d.serial, d.rated_kw) for d in existing.values()}
    present_from = now if existing else None
    retained = []
    created = []
    for item in instruments:
        previous = existing.get(item.address)
        if (
            previous
            and previous.kind == item.kind
            and (item.serial in {previous.serial, item.address} or previous.serial == item.address)
        ):
            device = existing.pop(item.address)
            if item.serial != item.address:
                device.serial = item.serial
            retained.append(device)
        else:
            device = Device(
                grant=grant,
                external_id=item.address,
                serial=item.serial,
                first_seen=now,
                present_from=present_from,
                replaces=previous,
                kind=item.kind,
                point=item.point,
            )
            created.append(device)
        device.repair.pop("missing_since", None)
        device.last_seen = now
        device.model = item.model
        device.rated_kw = item.rated_kw
    # A move or swap identifies the successor. An omission alone needs a second local date.
    day = now.date().isoformat()
    addresses = {item.address for item in instruments}
    retired = []
    for device in existing.values():
        if (
            device.external_id not in addresses
            and device.point == "inverter"
            and device.serial not in seen_serials
            and device.repair.setdefault("missing_since", day) == day
        ):
            retained.append(device)
        else:
            retired.append(device.pk)
    Device.objects.filter(pk__in=retired).update(retired_at=now, fresh=False)
    Device.objects.bulk_update(retained, ["serial", "last_seen", "model", "rated_kw", "repair"])
    Device.objects.bulk_create(created)
    if previous_units and previous_units != {
        (d.point, d.external_id, d.serial, d.rated_kw) for d in (*retained, *created)
    }:
        grant.progress.setdefault("equipment_changed_at", now.isoformat())


def _present(device: Device, at: datetime) -> bool:
    return (not device.present_from or device.present_from <= at) and (
        not device.retired_at or device.retired_at > at
    )


def _daylight_hours(grant: SourceGrant, start: datetime) -> list[datetime]:
    region = grant.plant.region
    first = start.astimezone(UTC)
    length = int(((start + DAY).astimezone(UTC) - first).total_seconds() // 3600)
    return [
        at
        for i in range(length)
        if sun_degrees(
            region.latitude,
            region.longitude,
            (at := first + timedelta(hours=i)) + timedelta(minutes=30),
        )
        > 0
    ]


def _reporting(
    grant: SourceGrant, starts: list[datetime], step: int
) -> dict[datetime, tuple[int, int, bool]]:
    devices = list(Device.objects.filter(grant=grant, point__in=("inverter", "grid")))
    rows = {
        (pk, day): values
        for pk, day, values in DeviceDay.objects.filter(
            device__grant=grant,
            quantity="power_kw",
            step=step,
            day__in={at.date() for at in starts},
        ).values_list("device_id", "day", "values")
    }
    counts = {}
    for at in starts:
        present = [d for d in devices if _present(d, at)]
        expected = [d for d in present if d.point == "inverter"]
        first = at.hour * 60 // step
        reported = sum(
            1
            for d in expected
            if (values := rows.get((d.pk, at.date())))
            and None not in values[first : first + 60 // step]
        )
        counts[at] = reported, len(expected), any(d.point == "grid" for d in present)
    return counts


def _hours(
    grant: SourceGrant, totals: list[Total], now: datetime, step: int, start: datetime
) -> None:
    starts = [item.start for item in totals]
    if len(set(starts)) != len(starts):
        raise RefusalError("schema")
    reporting = _reporting(grant, starts, step)
    latest = {
        (h.start, h.basis): h
        for h in LinkedHour.objects.filter(grant=grant, minutes=60, start__in=starts)
        .order_by("start", "basis", "-revision")
        .distinct("start", "basis")
    }
    editions = []
    finished: set[datetime] = set()
    for item in totals:
        reported, expected, meter = reporting[item.start]
        if (
            expected
            and reported == expected
            and item.inverter_kwh is not None
            and (not meter or item.export_kwh is not None)
        ):
            finished.add(item.start)
        for basis, kwh, count, required in (
            ("export", item.export_kwh, int(meter and item.export_kwh is not None), 1),
            ("inverter", item.inverter_kwh, reported, expected),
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
    # The grant lock serializes this sequence through commit, even across backfills.
    for edition in editions:
        grant.hour_revision = (grant.hour_revision or 0) + 1
        edition.grant_revision = grant.hour_revision
    LinkedHour.objects.bulk_create(editions)
    if start + DAY <= now and set(_daylight_hours(grant, start)) <= finished:
        grant.progress["complete"] = sorted(
            set(grant.progress.get("complete", [])) | {start.date().isoformat()}
        )[-7:]


def _site_result(
    task: Task, answer: Answer, now: datetime, step: int
) -> tuple[dict[int, list[Row]], bool]:
    measured = False
    split: dict[int, list[Row]] = {}
    instruments: dict[str, list[Instrument]] = defaultdict(list)
    totals: dict[str, list[Total]] = defaultdict(list)
    for item in answer:
        if isinstance(item, Instrument):
            instruments[item.code].append(item)
        else:
            item = cast(Total, item)
            totals[item.code].append(item)
    seen_serials = {item.serial for g in task.grants for item in instruments[g.external_id]}
    for grant in task.grants:
        if task.endpoint == "inventory":
            devices = instruments[grant.external_id]
            if not devices:
                continue
            _inventory(grant, devices, now.astimezone(task.start.tzinfo), seen_serials)
            split[grant.pk] = [d.raw for d in devices]
        else:
            periods = [
                t
                for t in totals[grant.external_id]
                if task.start <= t.start < task.start + DAY
                and t.start.minute == t.start.second == t.start.microsecond == 0
                and t.start + timedelta(hours=1) <= now
            ]
            measured = measured or any(
                t.inverter_kwh is not None or t.export_kwh is not None for t in periods
            )
            split[grant.pk] = [t.raw for t in periods]
            _hours(grant, periods, now, step, start=task.start)
        grant.progress.pop("probe_" + task.endpoint, None)
        grant.progress["asked_" + task.endpoint] = now.timestamp()
        if task.endpoint == "gaps":
            offset = (datetime.fromisoformat(task.label).date() - task.start.date()).days
            grant.progress.setdefault("gaps", {})[str(offset)] = task.label
            previous = datetime.fromisoformat(grant.progress.get("past", task.label))
            if task.start.date() == previous.date() - DAY:
                grant.progress["past"] = task.start.isoformat()
        elif task.endpoint == "past":
            grant.progress["past"] = task.label
        else:
            grant.progress[task.endpoint] = task.label
    fields = ["progress"] if task.endpoint == "inventory" else ["progress", "hour_revision"]
    SourceGrant.objects.bulk_update(task.grants, fields)
    return split, measured


def _advanced(device: Device, item: Sample, values: dict[str, float | None]) -> bool:
    if item.at:
        return (device.last_data_at is None or item.at > device.last_data_at) and any(
            values.get(key) is not None for key in ("power_kw", "day_kwh", "total_kwh")
        )
    if not device.polled_at:
        return False
    for key in ("power_kw", "day_kwh", "total_kwh", "power_raw", "forward_raw", "reverse_raw"):
        value, previous = values.get(key), device.latest.get(key)
        if (
            value is not None
            and previous is not None
            and (value > previous or (key in {"power_kw", "power_raw"} and value < previous))
        ):
            return True
    return False


def _point(device: Device, item: Sample, now: datetime, live: bool) -> dict[str, float | None]:
    values = item.values.copy()
    kw = values.get("power_kw")
    if kw is not None and (kw < 0 or (device.rated_kw is not None and kw > 1.2 * device.rated_kw)):
        values["power_kw"] = None
    if live:
        device.fresh = values.get("connected") == 1 and (kw == 0 or _advanced(device, item, values))
        if item.open_time and item.open_time <= now:
            device.open_time = item.open_time
        if item.close_time and item.close_time <= now:
            device.close_time = item.close_time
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
        if row and row.unit != units[quantity]:
            raise RefusalError("schema")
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


def _mark_complete(
    task: Task,
    device: Device,
    updates: dict[tuple[int, date, str], dict[int, float | None]],
    step: int,
) -> None:
    start = task.start
    grant = next(g for g in task.grants if g.pk == device.grant_id)
    complete = set(device.repair.get("complete", []))
    quantity = "power_raw" if device.point == "grid" else "power_kw"
    while task.end and start < task.end:
        if all(
            updates.get((device.pk, at.date(), quantity), {}).get(at.hour * 60 // step + i)
            is not None
            for at in _daylight_hours(grant, start)
            for i in range(60 // step)
        ):
            complete.add(start.date().isoformat())
        start += DAY
    device.repair["complete"] = sorted(complete)[-7:]


def _finish_poll(device: Device, received: bool, now: datetime) -> None:
    if not received:
        device.fresh = False
        device.latest = {}
    if device.fresh:
        device.last_data_at = device.sample_at or now
        device.missed_since = None
    elif (
        not device.missed_since
        or not device.polled_at
        or (
            device.polled_at - device.missed_since < WAIT
            and now - device.polled_at > timedelta(hours=1)
        )
    ):
        device.missed_since = now
    device.polled_at = now


def _samples(task: Task, answer: Answer, now: datetime, adapter: Reader) -> dict[int, list[Row]]:
    live = task.endpoint == "live"
    step = 15 if live else adapter.history_step
    devices = {d.external_id: d for d in task.devices}
    codes = {g.pk: g.external_id for g in task.grants}
    split: dict[int, list[Row]] = defaultdict(list)
    updates: dict[tuple[int, date, str], dict[int, float | None]] = defaultdict(dict)
    seen = set()
    received: set[int] = set()
    for item in answer:
        if not isinstance(item, Sample) or (device := devices.get(item.address)) is None:
            continue
        if (item.serial and item.serial != device.serial) or (
            item.code is not None and item.code != codes[device.grant_id]
        ):
            continue
        at = (item.at or now).astimezone(UTC)
        if (
            at > now
            or (live and at < task.start - timedelta(minutes=15))
            or (live and device.last_data_at and at < device.last_data_at)
        ):
            continue
        if task.end and (
            not task.start <= at < task.end or at.minute % step or at.second or at.microsecond
        ):
            continue
        if not _present(device, at):
            continue
        split[device.grant_id].append(item.raw)
        index = (at.hour * 60 + at.minute) // step
        identity = (device.pk, at.date(), index)
        if identity in seen:
            raise RefusalError("schema")
        seen.add(identity)
        if live:
            received.add(device.pk)
        for quantity, value in _point(device, item, now, live).items():
            updates[device.pk, at.date(), quantity][index] = value
    _arrays(
        updates,
        step,
        adapter.units | {"time_stated": "flag", "fresh": "flag", "poll_second": "s UTC"},
        now,
    )
    for device in task.devices:
        if task.end:
            device.repair.update(
                through=task.start.isoformat(), day=task.label, asked=now.timestamp()
            )
            _mark_complete(task, device, updates, step)
        else:
            _finish_poll(device, device.pk in received, now)
    fields = [
        "polled_at",
        "sample_at",
        "fresh",
        "latest",
        "last_data_at",
        "missed_since",
        "open_time",
        "close_time",
    ]
    Device.objects.bulk_update(task.devices, fields if live else ["repair"])
    return split


def store(task: Task, answer: Answer, now: datetime, adapter: Reader) -> bool:
    if task.devices:
        if task.endpoint == "live":
            grants = {g.pk: g for g in task.grants}
            for device in task.devices:
                grant = grants[device.grant_id]
                if grant.denied_at or (
                    grant.repaired_at and device.polled_at and device.polled_at < grant.repaired_at
                ):
                    device.polled_at = device.sample_at = None
                    device.latest = {}
        split = _samples(task, answer, now, adapter)
        measured = task.endpoint == "live" and any(
            value is not None for device in task.devices for value in device.latest.values()
        )
    else:
        split, measured = _site_result(task, answer, now, adapter.history_step)
    restored = []
    for grant in task.grants:
        if (
            grant.denied_at
            and grant.progress.get("denied_endpoint") == route(task)
            and split.get(grant.pk)
        ):
            grant.denied_at = grant.last_data_at = grant.missed_since = grant.last_poll_at = None
            grant.data_since = None
            grant.repaired_at = now
            restored.append(grant)
    SourceGrant.objects.bulk_update(
        restored,
        ["denied_at", "repaired_at", "data_since", "last_data_at", "missed_since", "last_poll_at"],
    )
    _retain(task, split, now)
    return measured


def purge_replies(cutoff: datetime, limit: int) -> int:
    expired = (
        SourceReply.objects.filter(arrived_at__lt=cutoff)
        .order_by("arrived_at")
        .values("pk")[:limit]
    )
    replies = SourceReply.objects.filter(pk__in=expired)
    return replies._raw_delete(replies.db)
