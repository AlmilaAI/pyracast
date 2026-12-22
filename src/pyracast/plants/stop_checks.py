from datetime import datetime
from functools import partial

from django.db import transaction
from django.db.models import DateTimeField, F, QuerySet, Value
from django.db.models.functions import Coalesce, Least
from django.dispatch import Signal

from pyracast.plants.models import Plant

# Sent with `plant_id` after the commit of a write that can end the plant's open full stop.
open_stop_check_due = Signal()


def open_stop_recorded(plant_id: int, now: datetime) -> None:
    _request_check(Plant.objects.filter(pk=plant_id), plant_id, now)


def readings_arrived(plant_id: int, since: datetime, now: datetime) -> None:
    """Readings from `since` on may end an open stop, or show one that nobody recorded."""
    request_stop_judgement(plant_id, since, now)
    _request_check(
        Plant.objects.filter(pk=plant_id, next_stop_check_at__isnull=False), plant_id, now
    )


def request_stop_judgement(plant_id: int, since: datetime, now: datetime) -> None:
    """Record in the caller's transaction that stops from `since` on are to be looked for again."""
    first = Value(since, output_field=DateTimeField())
    Plant.objects.filter(pk=plant_id).update(
        stops_unjudged_since=Least(Coalesce(F("stops_unjudged_since"), first), first),
        stop_judgement_due_at=now,
    )


def _request_check(plant: QuerySet[Plant], plant_id: int, now: datetime) -> None:
    """Record the check in the caller's transaction; the dispatcher repeats one still due."""
    if plant.update(next_stop_check_at=now):
        transaction.on_commit(partial(open_stop_check_due.send, Plant, plant_id=plant_id))
