from django.contrib.auth.models import User

from pyracast.errors import CONTACT_EMAIL
from tests.support.domain import System


def only_pyracast_looks(system: System) -> None:
    User.objects.filter(pk=system.member.pk).update(email=CONTACT_EMAIL)
