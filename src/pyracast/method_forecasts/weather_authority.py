from datetime import datetime

from django.contrib.auth.models import User

from pyracast.accounts.authorization import Platform, lock_platform_operator
from pyracast.accounts.support import has_live_support_visit
from pyracast.errors import ErrorCode, ForbiddenError


def lock_weather_operator(access: Platform | User, now: datetime) -> User:
    user = access.user if isinstance(access, Platform) else access
    if (
        not isinstance(user, User)
        or not (actor := lock_platform_operator(user.pk))
        or has_live_support_visit(actor.pk, now=now)
    ):
        raise ForbiddenError(ErrorCode.PLATFORM_ADMIN_REQUIRED)
    return actor
