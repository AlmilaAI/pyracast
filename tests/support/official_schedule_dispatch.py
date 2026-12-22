from datetime import datetime

from dramatiq import Actor

from pyracast.metering.market_admission import reserve
from pyracast.metering.official_schedule_discovery import DISCOVERY_ACTOR, enqueue_discovery
from pyracast.metering.official_schedule_knowledge import reconcile_official_schedule_availability
from pyracast.metering.official_schedule_runtime import ACTOR
from pyracast.metering.official_schedule_scheduler import enqueue_official_schedule_jobs


def _reserved(kind: str, now: datetime) -> list[int]:
    chosen = reserve(now, kind)
    return [chosen[1]] if chosen else []


def _send(actor: Actor[[int], None], identifiers: list[int]) -> int:
    for identifier in identifiers:
        actor.send(identifier)
    return len(identifiers)


def reserve_official_schedule_jobs(now: datetime) -> list[int]:
    return _reserved(ACTOR, now)


def dispatch_official_schedule(actor: Actor[[int], None], *, now: datetime) -> int:
    enqueue_official_schedule_jobs(now)
    return _send(actor, reserve_official_schedule_jobs(now))


def dispatch_official_schedule_discovery(actor: Actor[[int], None], *, now: datetime) -> int:
    reconcile_official_schedule_availability()
    enqueue_discovery(now)
    return _send(actor, _reserved(DISCOVERY_ACTOR, now))
