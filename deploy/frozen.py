import dataclasses
import hashlib
import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path

from deploy import backup, operations_log, reset_database
from deploy.host import open_lock, try_lock
from deploy.reset_database import Host, RefusedError

# Serialize even with a server-side CREATE DATABASE that outlived its Docker client.
LOCK = "SELECT pg_advisory_lock(730112, 1);"
COPY = """
SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity
WHERE datname='pyracast' AND backend_type='client backend';
ALTER DATABASE pyracast RENAME TO pyracast_before;
CREATE DATABASE pyracast TEMPLATE pyracast_before STRATEGY FILE_COPY;
"""
# Readiness can leave a persistent read-only session. Discard it before opening the gate.
WRITABLE = """
ALTER ROLE pyracast_app IN DATABASE pyracast RESET default_transaction_read_only;
ALTER ROLE pyracast_links IN DATABASE pyracast RESET default_transaction_read_only;
SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity
WHERE datname='pyracast' AND usename IN ('pyracast_app', 'pyracast_links');
"""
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
# Only a durable proof permits an absent original (a kill after DROP).
RETIRE = r"""
SELECT 'DROP DATABASE pyracast_before'
WHERE EXISTS (
    SELECT FROM pg_database WHERE datname = 'pyracast_before' AND oid = :'original'::oid
)
\gexec
SELECT true AS retired WHERE NOT EXISTS (
    SELECT FROM pg_database WHERE datname = 'pyracast_before' OR oid = :'original'::oid
)
\gset
"""


@dataclasses.dataclass(frozen=True)
class Point:
    marker: str
    release: str
    target: str
    original: int
    started_at: str
    counts: dict[str, int] | None = None
    proved: bool = False
    generation: int = 0

    @property
    def name(self) -> str:
        stamp = datetime.fromisoformat(self.started_at).astimezone(UTC)
        suffix = f"-{self.generation}" if self.generation else ""
        return (
            f"postgres/{stamp:%Y/%m/%d/%Y%m%dT%H%M%SZ}-prerelease-{self.marker[:32]}{suffix}.dump"
        )

    def save(self, path: Path) -> None:
        backup.write_atomically(path, json.dumps(dataclasses.asdict(self)))
        backup.sync_directory(path.parent)


def read(host: Host, content: bytes | None = None) -> Point:
    path = host.frozen if content is not None else host.frozen_backup
    data = json.loads(path.read_text())
    if not isinstance(data, dict):
        raise ValueError("Invalid frozen database record.")
    fields = {field.name for field in dataclasses.fields(Point)}
    point = Point(**{key: value for key, value in data.items() if key in fields})
    if not (
        reset_database.MARKER_DIGEST.fullmatch(point.marker)
        and reset_database.RELEASE_NAME.fullmatch(point.release)
        and reset_database.RELEASE_NAME.fullmatch(point.target)
        and point.release != point.target
        and (content is None or host.release_name in (point.release, point.target))
        and type(point.original) is int
        and point.original > 0
        and datetime.fromisoformat(point.started_at).tzinfo is not None
        and type(point.generation) is int
        and point.generation >= 0
        and type(point.proved) is bool
        and (
            not point.proved
            or (isinstance(point.counts, dict) and point.counts.get("django_migrations", 0) > 0)
        )
        and (content is None or hashlib.sha256(content).hexdigest() == point.marker)
    ):
        raise ValueError("Frozen database does not match this maintenance.")
    return point


def opened_here(host: Host) -> bool:
    try:
        point = read(host)
        return (
            point.target == host.release_name
            and reset_database.current_session(host) is None
            and point.marker == hashlib.sha256(host.marker.read_bytes()).hexdigest()
        )
    except (OSError, ValueError, TypeError):
        return False


def create(host: Host, target: str) -> None:
    from deploy.release_record import held_session, installer_revision

    marker = host.marker.read_bytes()
    if (
        host.frozen.exists()
        or host.frozen_backup.exists()
        or held_session(host) is not None
        or installer_revision(marker.decode()) != target[:40]
        or not reset_database.RELEASE_NAME.fullmatch(target)
        or target == host.release_name
    ):
        raise RefusedError("The frozen database needs a fresh installer maintenance.")
    original = reset_database.psql(
        host,
        "postgres",
        "-At",
        "-c",
        "SELECT oid FROM pg_database WHERE datname='pyracast' AND NOT EXISTS "
        "(SELECT FROM pg_database WHERE datname IN ('pyracast_before', 'pyracast_discard'))",
    )
    point = Point(
        hashlib.sha256(marker).hexdigest(),
        host.release_name,
        target,
        int(original),
        datetime.now(UTC).isoformat(),
    )
    point.save(host.frozen)
    with (host.state / "frozen.reserve").open("xb") as reserve:
        os.posix_fallocate(reserve.fileno(), 0, backup.RECOVERY_RESERVE)
        os.fsync(reserve.fileno())
    backup.sync_directory(host.state)
    reset_database.psql(host, "postgres", script=LOCK + COPY)
    # PostgreSQL copies table statistics but omits database grants and ALTER DATABASE SET.
    reset_database.provision(host)


def enable_writes(host: Host) -> None:
    if host.frozen.exists():
        point = read(host, host.marker.read_bytes())
        if point.target != host.release_name:
            raise RefusedError("Only the promoted release may open the candidate.")
        reset_database.psql(host, "postgres", script=WRITABLE)
        (host.state / "frozen.reserve").unlink(missing_ok=True)
        # Hand the original to the independent backup timer before any workers start.
        host.frozen.replace(host.frozen_backup)
        backup.sync_directory(host.frozen.parent)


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


def rollback(host: Host) -> None:
    if not host.frozen.exists():
        return
    point = read(host, host.marker.read_bytes())
    if host.release_name != point.release or point.counts is not None or point.proved:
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
    leftover_files(host)
    host.frozen.unlink()
    backup.sync_directory(host.frozen.parent)


def prove(host: Host, point: Point) -> Point:
    archive = host.state / "frozen.dump"
    if not point.proved:
        original = reset_database.psql(
            host,
            "postgres",
            "-At",
            "-c",
            "SELECT oid FROM pg_database WHERE datname='pyracast_before'",
        )
        if original.strip() != str(point.original):
            raise ValueError("The frozen database is missing or was replaced.")
        if point.counts is not None and not archive.exists():
            # A previous upload may exist. Invalidate its counts before writing any new bytes.
            point = dataclasses.replace(point, counts=None, generation=point.generation + 1)
            point.save(host.frozen_backup)
        counts = point.counts
        if counts is None:
            # A killed client may still have the previous partial dump open.
            partial = archive.with_suffix(".partial")
            partial.unlink(missing_ok=True)
            counts = backup.dump_database(host.release, partial, frozen=True)
            with partial.open("rb") as stream:
                os.fsync(stream.fileno())
            partial.replace(archive)
            backup.sync_directory(host.state)
            point = dataclasses.replace(point, counts=counts)
            point.save(host.frozen_backup)
        backup.upload_backup(host.bucket, point.name, archive)
        restored = reset_database.verify_archive(host, archive, background=True)
        reset_database.require_equal_counts(counts, restored, "Frozen and restored")
        if not restored.get("django_migrations"):
            raise ValueError("The frozen database holds no applied migrations.")
        dataclasses.replace(point, proved=True).save(host.frozen_backup)
    reset_database.psql(host, "postgres", "-v", f"original={point.original}", script=LOCK + RETIRE)
    archive.unlink(missing_ok=True)
    host.frozen_backup.unlink()
    backup.sync_directory(host.frozen_backup.parent)
    return point


def finish_backup(host: Host) -> int:
    started = time.monotonic()
    try:
        with open_lock(host.state / "frozen.lock") as lock:
            if not try_lock(lock):
                return 0
            point = prove(host, read(host))
    except Exception as error:
        reset_database.print_safely(reset_database.outcome("Frozen backup", error), error=True)
        operations_log.report("pyracast_backup_failed", "ERROR", reason="frozen_backup")
        return 1
    reset_database.print_safely(f"Verified {point.name} in {time.monotonic() - started:.1f}s.")
    return 0
