from datetime import datetime
from functools import partial

from django.db import transaction
from django.db.models import DateTimeField, F, Q, QuerySet, Value
from django.db.models.functions import Coalesce, Least
from django.dispatch import Signal

from pyracast.plants.models import Plant

# Sent with `plant_id` after the commit of a write that can end or contradict an open loss.
open_stop_check_due = Signal()
# Sent with `plant_id` after a judgement of the plant's stops while older ones still lack light.
late_stops_due = Signal()


def open_loss_changed(plant_id: int, now: datetime) -> None:
    _request_check(Plant.objects.filter(pk=plant_id), plant_id, now)


def check_open_losses_again(plant_id: int, now: datetime) -> None:
    """For a change of what the readings are compared with; nothing where no loss is watched."""
    _request_check(
        Plant.objects.filter(pk=plant_id, next_stop_check_at__isnull=False), plant_id, now
    )


def readings_arrived(plant_id: int, since: datetime, now: datetime) -> None:
    """Readings from `since` on may end an open stop, contradict a partial loss, or show a stop."""
    stop_evidence_changed(plant_id, since, now)


def request_stop_judgement(plant_id: int, since: datetime, now: datetime) -> None:
    """Record in the caller's transaction that stops from `since` on are to be looked for again."""
    Plant.objects.filter(pk=plant_id).update(
        stops_unjudged_since=_no_later_than(since, "stops_unjudged_since"),
        stop_judgement_due_at=now,
    )


def stop_evidence_changed(plant_id: int, since: datetime, now: datetime) -> None:
    """Hold the questions about stops after `since` back until a judgement has seen the change."""
    request_stop_judgement(plant_id, since, now)
    Plant.objects.filter(pk=plant_id).update(
        stop_evidence_changed_since=_no_later_than(since, "stop_evidence_changed_since")
    )
    check_open_losses_again(plant_id, now)


def on_seen_evidence(end: str) -> Q:
    """The rows of a plant whose hours, up to the field `end`, changed in no way since judged."""
    changed_since = "plant__stop_evidence_changed_since"
    return Q(**{f"{changed_since}__isnull": True}) | Q(**{f"{end}__lte": F(changed_since)})


def _no_later_than(since: datetime, field: str) -> Least:
    first = Value(since, output_field=DateTimeField())
    return Least(Coalesce(F(field), first), first)


def _request_check(plant: QuerySet[Plant], plant_id: int, now: datetime) -> None:
    """Record the check in the caller's transaction; the dispatcher repeats one still due."""
    if plant.update(next_stop_check_at=now):
        transaction.on_commit(partial(open_stop_check_due.send, Plant, plant_id=plant_id))
