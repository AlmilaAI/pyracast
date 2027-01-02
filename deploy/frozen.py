import dataclasses
import hashlib
import json

from deploy import backup, operations_log, reset_database
from deploy.reset_database import Host, RefusedError

# Serialize even with a server-side CREATE DATABASE that outlived its Docker client.
LOCK = "SELECT pg_advisory_lock(730112, 1);"
ROLLBACK = r"""
BEGIN;
SELECT datname = 'pyracast_before' AS swap
FROM pg_database WHERE oid = :'original'::oid AND datname IN ('pyracast', 'pyracast_before')
\gset
\if :swap
    SELECT 'ALTER DATABASE pyracast RENAME TO pyracast_discard'
    WHERE EXISTS (SELECT FROM pg_database WHERE datname = 'pyracast')
    \gexec
    ALTER DATABASE pyracast_before RENAME TO pyracast;
\endif
COMMIT;
DROP DATABASE IF EXISTS pyracast_discard;
"""


@dataclasses.dataclass(frozen=True)
class Point:
    marker: str
    release: str
    target: str
    original: int

    def save(self, host: Host) -> None:
        backup.write_atomically(host.frozen, json.dumps(dataclasses.asdict(self)))
        backup.sync_directory(host.frozen.parent)


def read(host: Host, content: bytes) -> Point:
    data = json.loads(host.frozen.read_text())
    if not isinstance(data, dict):
        raise ValueError("Invalid frozen database record.")
    fields = {field.name for field in dataclasses.fields(Point)}
    point = Point(**{key: value for key, value in data.items() if key in fields})
    if not (
        reset_database.MARKER_DIGEST.fullmatch(point.marker)
        and reset_database.RELEASE_NAME.fullmatch(point.release)
        and reset_database.RELEASE_NAME.fullmatch(point.target)
        and point.release != point.target
        and host.release_name in (point.release, point.target)
        and type(point.original) is int
        and point.original > 0
        and hashlib.sha256(content).hexdigest() == point.marker
    ):
        raise ValueError("Frozen database does not match this maintenance.")
    return point


def leftover_files(host: Host) -> bool:
    # A crash inside FILE_COPY can leave a directory with no catalogue entry to DROP.
    result = reset_database.psql(
        host,
        "postgres",
        "-At",
        "-c",
        "SELECT name FROM pg_ls_dir('base') AS name WHERE name ~ '^[0-9]+$' "
        "AND NOT EXISTS (SELECT FROM pg_database WHERE oid::text = name)",
    )
    if not result.strip():
        return False
    operations_log.report("pyracast_backup_failed", "ERROR", reason="unregistered_database")
    return True


def forget(host: Host) -> None:
    leftover_files(host)
    host.frozen.unlink()
    backup.sync_directory(host.frozen.parent)


def rollback(host: Host) -> None:
    if not host.frozen.exists():
        return
    point = read(host, host.marker.read_bytes())
    if host.release_name != point.release:
        raise RefusedError("The release may have served. Do not rewind it.")
    # A migration can outlive its Compose client and reconnect after the rename.
    running = reset_database.capture(
        [
            "docker",
            "ps",
            "--format",
            '{{.ID}} {{.Label "com.docker.compose.service"}}',
            "--filter",
            "label=com.docker.compose.project=pyracast",
            "--filter",
            "label=com.docker.compose.oneoff=True",
        ]
    )
    for row in running.splitlines():
        container, service = row.split()
        if service in ("migrate", "dispatcher"):
            reset_database.capture(["docker", "wait", container])
    reset_database.psql(
        host, "postgres", "-v", f"original={point.original}", script=LOCK + ROLLBACK
    )
    forget(host)
