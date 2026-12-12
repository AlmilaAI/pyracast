"""A code run is the unbroken stretch of revisions of one connection with the same market code
and no other connection holding that code in between. Renumbering a realtime or settlement id
continues the code run; another code, A -> B -> A, and a handover through another plant each
start a new one."""

from pyracast.metering.meter_periods import held_since
from pyracast.metering.models import EpiasConnection, EpiasConnectionRevision


def next_code_run_start(previous: EpiasConnectionRevision | None, eic: str, revision: int) -> int:
    if (
        previous is None
        or previous.revision != revision - 1
        or previous.eic != eic
        or held_since(previous)
    ):
        return revision
    return previous.code_run_start


def code_run_start(connection: EpiasConnection) -> int:
    start = (
        EpiasConnectionRevision.objects.filter(connection=connection, revision=connection.revision)
        .values_list("code_run_start", flat=True)
        .first()
    )
    return connection.revision if start is None else start
