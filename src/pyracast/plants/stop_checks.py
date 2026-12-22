from datetime import datetime
from functools import partial

from django.db import transaction
from django.db.models import QuerySet
from django.dispatch import Signal

from pyracast.plants.models import Plant

# Sent with `plant_id` after the commit of a write that can end the plant's open full stop.
open_stop_check_due = Signal()


def open_stop_recorded(plant_id: int, now: datetime) -> None:
    _request_check(Plant.objects.filter(pk=plant_id), plant_id, now)


def readings_arrived(plant_id: int, now: datetime) -> None:
    _request_check(
        Plant.objects.filter(pk=plant_id, next_stop_check_at__isnull=False), plant_id, now
    )


def _request_check(plant: QuerySet[Plant], plant_id: int, now: datetime) -> None:
    """Record the check in the caller's transaction; the dispatcher repeats one still due."""
    if plant.update(next_stop_check_at=now):
        transaction.on_commit(partial(open_stop_check_due.send, Plant, plant_id=plant_id))
