import re
from collections.abc import Mapping
from copy import copy
from dataclasses import InitVar, dataclass, field
from enum import StrEnum

from django.conf import settings
from django.views.decorators.debug import sensitive_variables as sensitive_variables


class Mode(StrEnum):
    PAID = "paid"
    FREE = "free"


class Road(StrEnum):
    PAID = "paid"
    DWD = "dwd"
    STORE = "store"
    FREE = "free"


# The services that give the weather of each mode, in the order they are asked. All of them hold
# the same product, model, run and grid; what a run is stored as does not depend on the road.
# None is always first with a new run: the services had ICON minutes before the store, GFS after it.
# The provider's public store holds named runs only (HOSTS in client.py). The run of the German
# weather service comes from its own files, read once for all points before the first look.
ROADS: Mapping[Mode, tuple[Road, ...]] = {
    Mode.PAID: (Road.PAID, Road.DWD, Road.STORE, Road.FREE),
    Mode.FREE: (Road.FREE,),
}
# Public files, which count against no allowance.
OPEN_FILES = (Road.DWD, Road.STORE)


@dataclass(frozen=True, kw_only=True)
class Access:
    key: str = field(repr=False)
    production: InitVar[bool]
    mode: Mode = field(init=False)
    road: Road = field(init=False)

    @sensitive_variables()
    def __post_init__(self, production: bool) -> None:
        key = self.key.strip()
        if problem := _access_problem(key, production=production):
            from .client import OpenMeteoError

            raise OpenMeteoError(problem[0], retryable=False)
        object.__setattr__(self, "key", key)
        object.__setattr__(self, "mode", Mode.PAID if key else Mode.FREE)
        object.__setattr__(self, "road", Road(self.mode))

    @sensitive_variables()
    def by(self, road: Road) -> Access:
        """The same weather over another road; only the paid one is given the key."""
        access = copy(self)
        object.__setattr__(access, "road", road)
        object.__setattr__(access, "key", self.key if road == Road.PAID else "")
        return access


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
