"""Only a gap or a code change in this connection's revisions breaks a code run."""

from pyracast.metering.models import EpiasConnection, EpiasConnectionRevision


def next_code_run_start(previous: EpiasConnectionRevision | None, eic: str, revision: int) -> int:
    if previous is None or previous.revision != revision - 1 or previous.eic != eic:
        return revision
    return previous.code_run_start


def code_run_start(connection: EpiasConnection) -> int:
    start = (
        EpiasConnectionRevision.objects.filter(connection=connection, revision=connection.revision)
        .values_list("code_run_start", flat=True)
        .first()
    )
    return connection.revision if start is None else start
