from django.conf import settings
from django.core.checks import Error

from pyracast.openmeteo.access import paid_mode_problem


def check_paid_key(**_kwargs: object) -> list[Error]:
    problem = paid_mode_problem(
        key=settings.PYRACAST_OPENMETEO_API_KEY, production=not settings.DEBUG
    )
    return [Error(problem, id="hosted_weather.E001")] if problem else []
