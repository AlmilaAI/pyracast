from functools import partial

from django.db import transaction
from django.dispatch import Signal

from pyracast.plants.models import Plant

# Sent with `plant_id` after commit of a person's entry (or a morning issue published behind one).
forecast_update_due = Signal()
# Sent after a forward update settles or yields a superseded state, so waiting work starts at once.
forward_forecast_update_ready = Signal()


def request_forward_forecast_update(plant_id: int) -> None:
    transaction.on_commit(partial(forecast_update_due.send, Plant, plant_id=plant_id))


def wake_next_forward_forecast_update() -> None:
    forward_forecast_update_ready.send(Plant)
