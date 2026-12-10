from django.contrib.auth.models import User
from django.core.management.base import CommandError

from pyracast.accounts.authorization import is_platform_admin
from pyracast.plants.models import Plant


def operator(username: str) -> User:
    user = User.objects.filter(username=username).first()
    if user is None or not is_platform_admin(user):
        raise CommandError("An active platform administrator is required.", returncode=2)
    return user


def active_plant(plant_id: int) -> Plant:
    plant = Plant.objects.active().select_related("region").filter(pk=plant_id).first()
    if plant is None:
        raise CommandError(f"Active plant {plant_id} not found.", returncode=2)
    return plant
