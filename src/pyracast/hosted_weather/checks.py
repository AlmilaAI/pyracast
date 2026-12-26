from django.conf import settings
from django.core.checks import Error

from pyracast.openmeteo.access import key_problem


def check_paid_key(**_kwargs: object) -> list[Error]:
    problem = key_problem(settings.PYRACAST_OPENMETEO_API_KEY)
    return [Error(problem, id="hosted_weather.E001")] if problem else []
