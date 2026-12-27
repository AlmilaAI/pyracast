"""The faults of the health report with their beginning and end, and what the operator is mailed of
them. Only the host watchdog's report writes here, so that a page never starts or ends a fault."""

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import NamedTuple

from django.db import connection, transaction
from django.db.models import Count, Min, Q

from pyracast.orchestration.models import HealthFault

RECORD_LOCK = 0x50595256
# Outlasts the longest symptom a heal, a release or a reboot leaves behind.
LASTING = timedelta(minutes=20)
RETURNS_WITHIN = timedelta(days=1)
RETURNS_TOLD = 3
# More of one fault is gathered for an hour; the cloud sends 20 mails a day per policy at most.
GATHERED = timedelta(hours=1)
EVENT_IS_NEWS = timedelta(days=1)
KEPT = timedelta(days=30)


class State(NamedTuple):
    key: str
    region_id: int | None = None
    detail: str = ""


class Event(NamedTuple):
    key: str
    region_id: int
    delivery_id: int


@dataclass(frozen=True)
class Observation:
    states: Collection[State]
    events: Collection[Event]
    # Keys whose state this report could not read: not seen is not over.
    unread: Collection[str]
    # What is mailed when it begins, and also when it ends.
    told: Collection[str]
    told_ended: Collection[str]


@dataclass(frozen=True)
class Notice:
    """One mail. Its number stays the same until the log took its line, so that the cloud never
    mails one twice."""

    number: int
    ended: bool
    # How many plants each fault concerns; 0 for a fault of no plant.
    faults: dict[str, int]


def standing_since() -> dict[str, datetime]:
    standing = HealthFault.objects.filter(ended_at__isnull=True).order_by()
    return dict(standing.values_list("key").annotate(since=Min("began_at")))


@transaction.atomic
def record(seen: Observation, now: datetime) -> list[Notice]:
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [RECORD_LOCK])
    HealthFault.objects.filter(ended_at__lt=now - KEPT).delete()
    _follow_states(seen, now)
    HealthFault.objects.bulk_create(
        (
            HealthFault(
                key=event.key,
                region_id=event.region_id,
                delivery_id=event.delivery_id,
                began_at=now,
                ended_at=now,
            )
            for event in seen.events
        ),
        ignore_conflicts=True,
    )
    _number_beginnings(seen.told, now)
    _number_ends(seen.told_ended, now)
    return [*_untold(ended=False), *_untold(ended=True)]


def _follow_states(seen: Observation, now: datetime) -> None:
    open_rows = {
        State(row.key, row.region_id, row.detail): row
        for row in HealthFault.objects.filter(ended_at__isnull=True)
    }
    states = set(seen.states)
    over = [
        row.pk
        for state, row in open_rows.items()
        if state not in states and state.key not in seen.unread
    ]
    HealthFault.objects.filter(pk__in=over).update(ended_at=now)
    for state in states - open_rows.keys():
        # Back before its end was told: the same fault goes on.
        resumed = (
            HealthFault.objects.filter(
                **state._asdict(),
                delivery__isnull=True,
                began_notice__isnull=False,
                ended_notice__isnull=True,
                ended_at__gte=now - LASTING,
            )
            .order_by("-pk")
            .first()
        )
        if resumed is None:
            HealthFault.objects.create(**state._asdict(), began_at=now)
        else:
            resumed.ended_at = None
            resumed.save(update_fields=("ended_at",))


def _number_beginnings(told: Collection[str], now: datetime) -> None:
    gathering = HealthFault.objects.filter(
        Q(told_at__isnull=True) | Q(told_at__gt=now - GATHERED),
        key__in=told,
        began_notice__isnull=False,
    ).values("key")
    untold = HealthFault.objects.filter(key__in=told, began_notice__isnull=True).exclude(
        key__in=gathering
    )
    due = [
        row.pk
        for row in untold.filter(ended_at__isnull=True).select_related("region")
        if row.began_at <= now - LASTING or _keeps_returning(row, now)
    ]
    news = untold.filter(delivery__isnull=False, began_at__gt=now - EVENT_IS_NEWS)
    due += news.values_list("pk", flat=True)
    if due:
        HealthFault.objects.filter(pk__in=due).update(began_notice=min(due))


def _keeps_returning(fault: HealthFault, now: datetime) -> bool:
    appearances = HealthFault.objects.filter(
        key=fault.key,
        region=fault.region,
        detail=fault.detail,
        delivery__isnull=True,
        began_at__gt=now - RETURNS_WITHIN,
    ).aggregate(seen=Count("pk"), told=Count("pk", filter=Q(began_notice__isnull=False)))
    return appearances["seen"] >= RETURNS_TOLD and not appearances["told"]


def _number_ends(told: Collection[str], now: datetime) -> None:
    standing = HealthFault.objects.filter(ended_at__isnull=True).values("key")
    just_over = HealthFault.objects.filter(
        ended_at__gt=now - LASTING, delivery__isnull=True, began_notice__isnull=False
    ).values("key")
    due = list(
        HealthFault.objects.filter(
            key__in=told,
            delivery__isnull=True,
            told_at__isnull=False,
            ended_at__isnull=False,
            ended_notice__isnull=True,
        )
        .exclude(key__in=standing)
        .exclude(key__in=just_over)
        .values_list("pk", flat=True)
    )
    if due:
        HealthFault.objects.filter(pk__in=due).update(ended_notice=min(due))


def _untold(*, ended: bool) -> list[Notice]:
    number, told = ("ended_notice", "end_told_at") if ended else ("began_notice", "told_at")
    rows = (
        HealthFault.objects.filter(**{f"{number}__isnull": False, f"{told}__isnull": True})
        .order_by(number, "key")
        .values_list(number, "key")
        .annotate(plants=Count("region", distinct=True))
    )
    faults: dict[int, dict[str, int]] = {}
    for notice, key, plants in rows:
        faults.setdefault(notice, {})[key] = plants
    return [Notice(notice, ended, found) for notice, found in faults.items()]


def acknowledge(number: int, now: datetime, *, ended: bool) -> None:
    """The log took the notice's line."""
    if ended:
        HealthFault.objects.filter(ended_notice=number, end_told_at=None).update(end_told_at=now)
    else:
        HealthFault.objects.filter(began_notice=number, told_at=None).update(told_at=now)
