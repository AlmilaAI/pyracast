from django.contrib.auth.models import User
from django.utils.translation import gettext

from pyracast.accounts.authorization import requires_admin_mfa


def shown_actor(user: User) -> str:
    """The name a customer sees for whoever acted; a platform account is never named."""
    if requires_admin_mfa(user):
        return gettext("Pyracast support")
    return user.get_full_name() or user.email or user.username
