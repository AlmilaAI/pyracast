"""The faults of the health report with their beginning and end, and what the operator is mailed of
them. Only the host watchdog's report writes here, so that a page never starts or ends a fault."""

from collections.abc import Collection, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import NamedTuple

from django.db import connection, transaction
from django.db.models import Count, F, Min, Q, QuerySet

from pyracast.orchestration.models import HealthFault

REPORT_LOCK = 0x50595256
# Outlasts the longest symptom a heal, a release or a reboot leaves behind.
LASTING = timedelta(minutes=20)
RETURNS_WITHIN = timedelta(days=1)
RETURNS_TOLD = 3
# More of one fault is gathered for an hour; the cloud sends 20 mails a day per policy at most.
GATHERED = timedelta(hours=1)
STILL_NEWS = timedelta(days=1)
KEPT = timedelta(days=30)
LOST_EMAIL = ("failed_notifications", "missed_notifications")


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
    # Keys whose threshold already waited (such as weather silence / decision deadlines), and
    # keys tracked independently per detail so two silent sources begin and end separately.
    immediate: Collection[str] = ()
    by_detail: Collection[str] = ()


@dataclass(frozen=True)
class Notice:
    """One mail. Its number stays the same until the log took its line, so that the cloud never
    mails one twice."""

    number: int
    ended: bool
    # How many plants each fault concerns; 0 for a fault of no plant.
    faults: dict[str, int]


def standing_since_with_details() -> tuple[dict[str, datetime], dict[tuple[str, str], datetime]]:
    standing = HealthFault.objects.filter(ended_at__isnull=True).order_by()
    by_key: dict[str, datetime] = {}
    by_detail: dict[tuple[str, str], datetime] = {}
    for key, detail, began_at in standing.values_list("key", "detail").annotate(
        since=Min("began_at")
    ):
        by_key[key] = min(by_key.get(key, began_at), began_at)
        if detail:
            by_detail[(key, detail)] = began_at
    return by_key, by_detail


def standing_since() -> dict[str, datetime]:
    return standing_since_with_details()[0]


@contextmanager
def only_report() -> Iterator[None]:
    """Held from the moment a report is read until it is recorded, so that an older one never
    undoes a newer. It outlives the transactions within it and ends with the connection."""
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SET LOCAL lock_timeout = '10s'")
        cursor.execute("SELECT pg_advisory_lock(%s)", [REPORT_LOCK])
    try:
        yield
    finally:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock(%s)", [REPORT_LOCK])


@transaction.atomic
def record(seen: Observation, now: datetime) -> list[Notice]:
    HealthFault.objects.filter(ended_at__lt=now - KEPT).delete()
    _follow_states(seen, now)
    _write_events(seen.events, now)
    _number_beginnings(seen, now)
    _number_ends(seen, now)
    return [*_untold(ended=False), *_untold(ended=True)]


def _write_events(events: Collection[Event], now: datetime) -> None:
    # An email whose sending was cut off may be found missed later: still the same lost email.
    known = set(
        HealthFault.objects.filter(
            key__in=LOST_EMAIL, delivery_id__in=[event.delivery_id for event in events]
        ).values_list("delivery_id", flat=True)
    )
    HealthFault.objects.bulk_create(
        (
            HealthFault(
                key=event.key,
                region_id=event.region_id,
                delivery_id=event.delivery_id,
                began_at=now,
                ended_at=now,
            )
            for event in events
            if event.key not in LOST_EMAIL or event.delivery_id not in known
        ),
        ignore_conflicts=True,
    )


def _follow_states(seen: Observation, now: datetime) -> None:
    open_rows = {
        State(row.key, row.region_id, row.detail): row
        for row in HealthFault.objects.filter(ended_at__isnull=True)
    }
    states = set(seen.states)
    # Reconcile legacy empty-detail rows (such as pre-source-detail weather silence) in place
    # so an upgrade or restore never emits a false recovery alongside a duplicate beginning.
    for state in list(open_rows):
        if state.key not in seen.by_detail or state.detail or state.key in seen.unread:
            continue
        candidates = sorted(
            candidate
            for candidate in states - open_rows.keys()
            if candidate.key == state.key
            and candidate.region_id == state.region_id
            and candidate.detail
        )
        if candidates:
            adopted = candidates[0]
            row = open_rows.pop(state)
            row.detail = adopted.detail
            row.save(update_fields=("detail",))
            open_rows[adopted] = row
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


def _blocked_query(
    pairs: Collection[tuple[str, str]],
    by_detail: Collection[str],
    unread: Collection[str] = (),
) -> Q | None:
    parts: list[Q] = []
    blocked_keys = {key for key, _ in pairs if key not in by_detail} | set(unread)
    if blocked_keys:
        parts.append(Q(key__in=blocked_keys))
    for key, detail in sorted({(key, detail) for key, detail in pairs if key in by_detail}):
        parts.append(Q(key=key, detail=detail))
    return Q(*parts, _connector=Q.OR) if parts else None


def _owed(
    told: Collection[str], now: datetime, immediate: Collection[str] = ()
) -> QuerySet[HealthFault]:
    """What the operator is to hear of and no notice tells yet, also when it is over by now."""
    lasted = Q(ended_at__isnull=True, began_at__lte=now - LASTING) | Q(
        ended_at__gt=F("began_at") + LASTING
    )
    news = Q(ended_at__isnull=True) | Q(ended_at__gt=now - STILL_NEWS)
    untold = HealthFault.objects.filter(news, key__in=told, began_notice__isnull=True)
    returning = [
        row.pk
        for row in untold.filter(ended_at__isnull=True, began_at__gt=now - LASTING)
        .exclude(key__in=immediate)
        .select_related("region")
        if _keeps_returning(row, now)
    ]
    return untold.filter(
        lasted | Q(delivery__isnull=False) | Q(key__in=immediate) | Q(pk__in=returning)
    )


def _number_beginnings(seen: Observation, now: datetime) -> None:
    if HealthFault.objects.filter(began_notice__isnull=False, told_at__isnull=True).exists():
        # One at a time: the cloud drops the third new mail of a minute.
        return
    recent = list(
        HealthFault.objects.filter(
            key__in=seen.told, told_at__gt=now - GATHERED, began_notice__isnull=False
        ).values_list("key", "detail")
    )
    due = _owed(seen.told, now, seen.immediate)
    if blocked := _blocked_query(recent, seen.by_detail):
        due = due.exclude(blocked)
    _number(due, "began_notice")


def _number(rows: QuerySet[HealthFault], field: str) -> None:
    due = list(rows.values_list("pk", flat=True))
    if due:
        HealthFault.objects.filter(pk__in=due).update(**{field: max(due)})


def _keeps_returning(fault: HealthFault, now: datetime) -> bool:
    appearances = HealthFault.objects.filter(
        key=fault.key,
        region=fault.region,
        detail=fault.detail,
        delivery__isnull=True,
        began_at__gt=now - RETURNS_WITHIN,
    ).aggregate(seen=Count("pk"), told=Count("pk", filter=Q(began_notice__isnull=False)))
    return appearances["seen"] >= RETURNS_TOLD and not appearances["told"]


def _number_ends(seen: Observation, now: datetime) -> None:
    open_pairs = list(
        HealthFault.objects.filter(ended_at__isnull=True).values_list("key", "detail")
    )
    offered = HealthFault.objects.filter(ended_notice__isnull=False, end_told_at__isnull=True)
    # The log did not take the line, and meanwhile a fault it calls over is back.
    if active := _blocked_query(open_pairs, seen.by_detail, seen.unread):
        refuted = list(offered.filter(active).values_list("ended_notice", flat=True))
        offered.filter(ended_notice__in=refuted).update(ended_notice=None)
    if offered.exists():
        return
    states = HealthFault.objects.filter(delivery__isnull=True)
    just_over = list(
        states.filter(began_notice__isnull=False, ended_at__gt=now - LASTING)
        .exclude(key__in=seen.immediate)
        .values_list("key", "detail")
    )
    beginning_untold = list(
        HealthFault.objects.filter(began_notice__isnull=False, told_at__isnull=True).values_list(
            "key", "detail"
        )
    )
    owed_pairs = list(_owed(seen.told, now, seen.immediate).values_list("key", "detail"))
    candidates = states.filter(
        key__in=seen.told_ended,
        told_at__isnull=False,
        ended_at__isnull=False,
        ended_notice__isnull=True,
    )
    if blocked := _blocked_query(
        [*open_pairs, *just_over, *beginning_untold, *owed_pairs], seen.by_detail, seen.unread
    ):
        candidates = candidates.exclude(blocked)
    _number(candidates, "ended_notice")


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
