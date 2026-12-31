"""The console's first past day, moved as a platform administrator does."""

from datetime import date

from django.contrib.auth.models import User

from pyracast.plants.past_start import latest_start, record_first_day


def administrator() -> User:
    user, _ = User.objects.get_or_create(username="platform", is_staff=True, is_superuser=True)
    return user


def moved_to(first: date) -> None:
    latest = latest_start()
    assert record_first_day(administrator(), first, expected=0 if latest is None else latest.pk)
