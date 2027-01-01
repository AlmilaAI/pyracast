"""What one health report says about the faults that are followed from beginning to end."""

from collections.abc import Collection, Iterator
from typing import Any

from django.db.models import Q, QuerySet

from pyracast.orchestration import waiting_steps
from pyracast.orchestration.delivery_health import (
    CHECKS,
    SILENT,
    Check,
    HealthReport,
    Scope,
    Told,
    Window,
    listed,
)
from pyracast.orchestration.standing_faults import STILL_NEWS, Event, Observation, State

# Faults of the machinery itself, which no check counts.
QUEUE_FAULTS = ("missing_queues", "unconsumed_queues", "dead_letters")
MACHINERY: dict[str, Told] = {
    "plant_link": Told.BOTH_ENDS,
    "dispatch": Told.BOTH_ENDS,
    "broker": Told.BOTH_ENDS,
    "missing_queues": Told.BOTH_ENDS,
    "unconsumed_queues": Told.BOTH_ENDS,
    "restore_hold": Told.BOTH_ENDS,
    "dead_letters": Told.NOTHING,
    "heavy_statement": Told.NOTHING,
}
_REGION: dict[Scope, str] = {
    "plants": "pk",
    "sites": "pk",
    "deliveries": "schedule__region_id",
}
# Listed by its emails, but the one mail account sends for every plant.
_OF_NO_PLANT = "mail_authentication_failures"
# Rows that are asked again by themselves stand in the console and are no news.
_HEALS = {"official_schedule_incidents": Q(kind="collection_failed")}


def observation(report: HealthReport, window: Window) -> Observation:
    counted = [item for item in CHECKS if report.counts[item.key]]
    told = {item.key: item.told for item in CHECKS} | MACHINERY
    return Observation(
        states=[
            *_machinery(report),
            *(State("plant_link", detail=str(pk)) for pk in report.link_issues),
            *(
                state
                for item in counted
                if not item.event
                for state in _states(item, window, report)
            ),
        ],
        events=[
            Event(item.key, region_id, delivery_id)
            for item in counted
            if item.event
            # The console lists them for longer than one is news.
            for region_id, delivery_id in listed(item, window)
            .filter(scheduled_for__gte=window.now - STILL_NEWS)
            .values_list("schedule__region_id", "pk")
        ],
        unread=_unread(report),
        told=[key for key, ends in told.items() if ends is not Told.NOTHING],
        told_ended=[key for key, ends in told.items() if ends is Told.BOTH_ENDS],
        immediate=("weather_centre_silent", "plant_link"),
        by_detail=("weather_centre_silent", "plant_link"),
    )


def _machinery(report: HealthReport) -> Iterator[State]:
    standing = {
        "dispatch": report.unhealthy_phases,
        "broker": report.broker_unreachable,
        "missing_queues": report.missing_queues,
        "unconsumed_queues": report.unconsumed_queues,
        "restore_hold": report.restore_hold,
        "dead_letters": report.dead_letters,
        "heavy_statement": report.heavy_statement,
    }
    return (State(key) for key, found in standing.items() if found)


def _unread(report: HealthReport) -> Collection[str]:
    unread: list[str] = []
    if report.broker is None or not report.broker.reachable:
        unread += QUEUE_FAULTS
    if report.restore_hold is not None:
        # Nothing is planned while it stands, so the check looks away.
        unread.append("regular_mail_not_planned")
    return unread


def _seen(item: Check, window: Window) -> QuerySet[Any]:
    """The rows of plants the operator is mailed of."""
    rows = listed(item, window)
    if item.customers_only:
        rows = rows.exclude(SILENT[item.scope](window.customers))
    return rows


def _states(item: Check, window: Window, report: HealthReport) -> Iterator[State]:
    """One for each plant where the operator is mailed of it, otherwise one for them all."""
    if item.scope == "weather_centres":
        for source in report.silent_weather_sources:
            yield State(item.key, detail=source.name.lower())
        return
    path = _REGION.get(item.scope)
    if item.told is Told.NOTHING or path is None or item.key == _OF_NO_PLANT:
        if item.key not in _HEALS or _seen(item, window).exclude(_HEALS[item.key]).exists():
            yield State(item.key)
        return
    rows = _seen(item, window)
    for region_id in set(rows.values_list(path, flat=True)):
        if item.key == waiting_steps.CHECK_KEY:
            # Each step waits for an answer of its own.
            yield from (State(item.key, region_id, step) for step in window.waiting[region_id])
        else:
            yield State(item.key, region_id)
