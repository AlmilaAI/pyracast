import re
from dataclasses import InitVar, dataclass, field
from enum import StrEnum

from django.conf import settings
from django.views.decorators.debug import sensitive_variables as sensitive_variables


class Mode(StrEnum):
    PAID = "paid"
    FREE = "free"


@dataclass(frozen=True, kw_only=True)
class Access:
    key: str = field(repr=False)
    production: InitVar[bool]
    mode: Mode = field(init=False)

    @sensitive_variables()
    def __post_init__(self, production: bool) -> None:
        key = self.key.strip()
        if problem := _access_problem(key, production=production):
            from .client import OpenMeteoError

            raise OpenMeteoError(problem[0], retryable=False)
        object.__setattr__(self, "key", key)
        object.__setattr__(self, "mode", Mode.PAID if key else Mode.FREE)


def _access_problem(key: str, *, production: bool) -> tuple[str, str] | None:
    if re.fullmatch(r"[A-Za-z0-9._~-]*", key) is None:
        return (
            "invalid_api_key",
            "PYRACAST_OPENMETEO_API_KEY must contain only unreserved URL characters "
            "(A-Z a-z 0-9 - . _ ~).",
        )
    if production and not key:
        return "paid_mode_required", "PYRACAST_OPENMETEO_API_KEY is required in production."
    return None


def paid_mode_problem(*, key: str, production: bool) -> str | None:
    problem = _access_problem(key.strip(), production=production)
    return problem[1] if problem else None


def access_for(key: str, *, production: bool) -> Access:
    return Access(key=key, production=production)


def configured_access() -> Access:
    return access_for(settings.PYRACAST_OPENMETEO_API_KEY, production=not settings.DEBUG)
