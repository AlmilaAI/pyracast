from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import batched
from math import ceil
from zoneinfo import ZoneInfo

from pyracast.links.contract import Reader, Row
from pyracast.links.models import Device, SourceAccount, SourceGrant
from pyracast.regions.zones import ISTANBUL_ZONE
from pyracast.solar import sun_degrees

DAY = timedelta(days=1)
ZONE = ZoneInfo(ISTANBUL_ZONE)


@dataclass(frozen=True)
class Task:
    endpoint: str
    grants: tuple[SourceGrant, ...]
    start: datetime
    label: str
    devices: tuple[Device, ...] = ()
    end: datetime | None = None


def route(task: Task) -> str:
    return "hourly" if task.endpoint in {"past", "gaps"} else task.endpoint


def _midnight(grant: SourceGrant, now: datetime) -> datetime:
    return now.astimezone(ZoneInfo(grant.plant.region.timezone)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )


def _repair(device: Device, today: datetime, adapter: Reader) -> tuple[datetime, datetime] | None:
    completed = device.repair.get("complete", [])
    end = today
    if device.repair.get("day") == today.isoformat():
        end = datetime.fromisoformat(device.repair["through"]).astimezone(today.tzinfo)
    while end > today - 7 * DAY and (end - DAY).date().isoformat() in completed:
        end -= DAY
    start = end
    while start > today - 7 * DAY and (start - DAY).date().isoformat() not in completed:
        earlier = start - DAY
        if end.astimezone(UTC) - earlier.astimezone(UTC) > adapter.history_days * DAY or (
            device.present_from and start <= device.present_from
        ):
            break
        start = earlier
    return (start, end) if start < end else None


def _devices(
    devices: list[Device], grants: dict[int, SourceGrant], now: datetime, adapter: Reader
) -> Iterator[Task]:
    slot = now.replace(minute=now.minute // 15 * 15, second=0, microsecond=0)
    daylight = {
        pk
        for pk, g in grants.items()
        if sun_degrees(g.plant.region.latitude, g.plant.region.longitude, now) > 0
    }
    groups: dict[tuple[str, str, datetime, datetime | None, str, str], list[Device]] = defaultdict(
        list
    )
    addresses = Counter(d.external_id for d in devices)
    for d in devices:
        if d.point == "inventory" or addresses[d.external_id] > 1:
            continue
        g = grants[d.grant_id]
        if (
            d.grant_id in daylight
            and not d.repair.get("live")
            and (not d.polled_at or d.polled_at < slot)
        ):
            groups["live", d.kind, slot, None, "", g.progress.get("probe_live", "")].append(d)
        today = _midnight(g, now)
        if not d.repair.get("history") and timedelta(minutes=90) <= now.astimezone(
            today.tzinfo
        ) - today < timedelta(hours=6):
            span = _repair(d, today, adapter)
            if span:
                groups[
                    "history", d.kind, *span, today.isoformat(), g.progress.get("probe_history", "")
                ].append(d)
    for (endpoint, _, start, end, label, _), group in groups.items():
        size = adapter.live_limit if end is None else adapter.history_limit
        group.sort(
            key=lambda d: (
                (d.polled_at.timestamp() if d.polled_at else 0)
                if end is None
                else d.repair.get("asked", 0)
            )
        )
        for batch in batched(group, size, strict=False):
            yield Task(
                endpoint,
                tuple(grants[i] for i in sorted({d.grant_id for d in batch})),
                start,
                label,
                batch,
                end,
            )


def _site_work(
    grant: SourceGrant, now: datetime, adapter: Reader, waiting: set[tuple[int, datetime]]
) -> Iterator[tuple[str, datetime, str]]:
    today = _midnight(grant, now)
    local = now.astimezone(today.tzinfo)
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
    if 90 <= local.hour * 60 + local.minute < 360:
        for offset in range(1, 8):
            start = today - offset * DAY
            if (grant.pk, start) in waiting or start.date().isoformat() in progress.get(
                "complete", []
            ):
                continue
            if progress.get("gaps", {}).get(str(offset)) != today.isoformat():
                yield "gaps", start, today.isoformat()
    past = (
        datetime.fromisoformat(progress.get("past", today.isoformat())).astimezone(today.tzinfo)
        - DAY
    )
    if (
        past >= today - adapter.lookback_days * DAY
        and past < today
        and (grant.pk, past) not in waiting
    ):
        yield "past", past, past.isoformat()


def _priority(task: Task) -> tuple[int, float, float]:
    order = ("inventory", "hourly", "live", "history", "gaps", "past")
    if task.devices:
        d = task.devices[0]
        age = (
            (d.polled_at.timestamp() if d.polled_at else 0)
            if task.endpoint == "live"
            else d.repair.get("asked", 0)
        )
    else:
        age = task.grants[0].progress.get("asked_" + task.endpoint, 0)
    return order.index(task.endpoint), age, -task.start.timestamp()


def pending(
    grants: list[SourceGrant],
    devices: list[Device],
    now: datetime,
    adapter: Reader,
    *,
    wait_for_history: bool = True,
) -> Iterator[Task]:
    tasks = list(_devices(devices, {g.pk: g for g in grants}, now.astimezone(UTC), adapter))
    waiting = set()
    for task in tasks:
        if task.end and wait_for_history:
            for grant in task.grants:
                for offset in range(1, 8):
                    day = _midnight(grant, now) - offset * DAY
                    if day < task.end:
                        waiting.add((grant.pk, day))
    sites: dict[tuple[str, datetime, str, str], list[SourceGrant]] = defaultdict(list)
    for grant in grants:
        for key in _site_work(grant, now, adapter, waiting):
            sites[*key, grant.progress.get("probe_" + key[0], "")].append(grant)
    for (endpoint, start, label, _), group in sites.items():
        group.sort(key=lambda g: g.progress.get("asked_" + endpoint, 0))
        for batch in batched(group, adapter.site_limit, strict=False):
            tasks.append(Task(endpoint, batch, start, label))
    yield from sorted(tasks, key=_priority)


def budget(previous: Row, now: datetime, endpoint: str, limit: int) -> Row:
    day = now.astimezone(ZONE).date().isoformat()
    state = previous.copy()
    if state.get("day") != day:
        if "cap" in state and state.get("used") and not state.get("reason"):
            state["cap"] = min(limit, state["cap"] + 1)
        state.update(day=day, used=0)
    if endpoint == "live":
        recent = [at for at in state.get("recent", []) if at > now.timestamp() - 300]
        state.update(used=len(recent), recent=recent)
    state["limit"] = min(limit, state.get("cap", limit))
    return state


def _fits(task: Task, state: Row, now: datetime, batches: int, adapter: Reader) -> bool:
    limit, used = int(state["limit"]), int(state["used"])
    if used >= limit or state.get("until", 0) > now.timestamp():
        return False
    if route(task) != "hourly":
        return True
    # Leave later slots their share even if every station is waiting at sunrise.
    slot = now.astimezone(task.start.tzinfo) - timedelta(minutes=12)
    elapsed = (
        sum(hour <= slot.hour for hour in adapter.current_hours)
        if slot.date() == now.astimezone(task.start.tzinfo).date()
        else 0
    )
    slots = len(adapter.current_hours)
    if task.endpoint == "hourly":
        return used < limit - ((slots - elapsed) * min(limit, slots * batches) // slots)
    # Even a large fleet needs one pass over yesterday to confirm inverter participation.
    if task.endpoint == "gaps" and used < min(batches, limit - 1):
        return True
    if task.endpoint == "past" and state.get("past") == state["day"]:
        return False
    return limit - used > (slots - elapsed) * batches


def plan(
    account: SourceAccount,
    grants: list[SourceGrant],
    devices: list[Device],
    now: datetime,
    adapter: Reader,
) -> Task | None:
    counts = Counter(d.kind for d in devices if d.point != "inventory")
    batches = ceil(len(grants) / adapter.site_limit)
    for entry in account.pace.values():
        entry.pop("waiting", None)
    history = budget(
        account.pace.get("history", {}),
        now,
        "history",
        adapter.allowance("history", len(grants), counts),
    )
    wait = history["used"] < history["limit"] and not (
        history.get("reason") in {"permission", "daily_cap"}
        and history.get("until", 0) > now.timestamp()
    )
    for task in pending(grants, devices, now, adapter, wait_for_history=wait):
        endpoint = route(task)
        limit = adapter.allowance(endpoint, len(grants), counts)
        state = budget(account.pace.get(endpoint, {}), now, endpoint, limit)
        account.pace[endpoint] = state
        if _fits(task, state, now, batches, adapter):
            return task
        if state["used"] >= state["limit"] or (
            endpoint == "hourly" and batches * len(adapter.current_hours) > state["limit"]
        ):
            state["waiting"] = state.get("waiting", 0) + 1
    return None
