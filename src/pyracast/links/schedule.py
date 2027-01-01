from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import batched, groupby
from zoneinfo import ZoneInfo

from pyracast.links.contract import Reader
from pyracast.links.models import Device, SourceGrant
from pyracast.solar import sun_degrees

DAY = timedelta(days=1)


@dataclass(frozen=True)
class Task:
    endpoint: str
    grants: tuple[SourceGrant, ...]
    start: datetime
    label: str
    devices: tuple[Device, ...] = ()
    end: datetime | None = None


def _site_work(
    grant: SourceGrant, now: datetime, adapter: Reader
) -> Iterator[tuple[str, datetime, str]]:
    local = now.astimezone(ZoneInfo(grant.plant.region.timezone))
    today = local.replace(hour=0, minute=0, second=0, microsecond=0)
    progress = grant.progress
    inventory = (local - timedelta(hours=2, minutes=30)).date().isoformat()
    if progress.get("inventory") != inventory:
        yield "inventory", today, inventory
    slot = (local - timedelta(minutes=12)).replace(minute=0, second=0, microsecond=0)
    if (
        slot.hour in adapter.current_hours
        and slot.date() == today.date()
        and progress.get("hourly") != slot.isoformat()
    ):
        yield "hourly", today, slot.isoformat()
    month = today.replace(day=1)
    if progress.get("daily") != today.isoformat():
        yield "daily", month, today.isoformat()
    if 90 <= local.hour * 60 + local.minute < 360:
        for offset in range(1, 8):
            start = today - offset * DAY
            if progress.get("gaps", {}).get(str(offset)) != today.isoformat():
                yield "gaps", start, today.isoformat()
    past = datetime.fromisoformat(progress.get("past", today.isoformat())) - DAY
    if (
        past >= today - adapter.lookback_days * DAY
        and progress.get("backfilled") != today.date().isoformat()
    ):
        yield "past", past, past.isoformat()
    earlier = (datetime.fromisoformat(progress.get("months", month.isoformat())) - DAY).replace(
        day=1
    )
    if earlier >= today - adapter.lookback_days * DAY:
        yield "months", earlier, earlier.isoformat()


def _devices(
    devices: list[Device], grants: dict[int, SourceGrant], now: datetime, adapter: Reader
) -> Iterator[Task]:
    slot = now.replace(minute=now.minute // 15 * 15, second=0, microsecond=0)
    live = set()
    history: dict[tuple[str, datetime, datetime, str], list[Device]] = {}
    for grant in grants.values():
        region = grant.plant.region
        if sun_degrees(region.latitude, region.longitude, now) > 0:
            live.add(grant.pk)
    eligible = [
        d
        for d in devices
        if d.point != "inventory"
        and not d.repair.get("unsupported")
        and d.last_seen.isoformat() == grants[d.grant_id].progress.get("seen")
    ]
    due = [
        d for d in eligible if d.grant_id in live and (d.polled_at is None or d.polled_at < slot)
    ]
    for _, group in groupby(sorted(due, key=lambda d: d.kind), key=lambda d: d.kind):
        for batch in batched(group, adapter.live_limit, strict=False):
            yield Task(
                "live",
                tuple(grants[i] for i in sorted({d.grant_id for d in batch})),
                slot,
                "",
                batch,
            )
    for device in eligible:
        grant = grants[device.grant_id]
        local = now.astimezone(ZoneInfo(grant.plant.region.timezone))
        if 90 <= local.hour * 60 + local.minute < 360:
            today = local.replace(hour=0, minute=0, second=0, microsecond=0)
            # Only the seven recent days may consume device history calls.
            end = (
                today
                if device.repair.get("day") != today.isoformat()
                else datetime.fromisoformat(device.repair["through"])
            )
            if end > today - 7 * DAY:
                start = max(end - adapter.history_days * DAY, today - 7 * DAY)
                history.setdefault((device.kind, start, end, today.isoformat()), []).append(device)
    for (_, start, end, label), group_devices in history.items():
        for batch in batched(group_devices, adapter.history_limit, strict=False):
            yield Task(
                "history",
                tuple(grants[i] for i in sorted({d.grant_id for d in batch})),
                start,
                label,
                batch,
                end,
            )


def pending(
    grants: list[SourceGrant], devices: list[Device], now: datetime, adapter: Reader
) -> Iterator[Task]:
    sites: dict[tuple[str, datetime, str], list[SourceGrant]] = {}
    for grant in grants:
        for key in _site_work(grant, now, adapter):
            sites.setdefault(key, []).append(grant)

    def work() -> Iterator[Task]:
        for (endpoint, start, label), group in sites.items():
            for batch in batched(group, adapter.site_limit, strict=False):
                yield Task(endpoint, batch, start, label)
        yield from _devices(devices, {g.pk: g for g in grants}, now.astimezone(UTC), adapter)

    order = ["inventory", "live", "hourly", "daily", "history", "gaps", "past", "months"]
    yield from sorted(
        work(), key=lambda task: (order.index(task.endpoint), -task.start.timestamp())
    )


def route(task: Task) -> str:
    return {"past": "hourly", "gaps": "hourly", "months": "daily"}.get(task.endpoint, task.endpoint)
