import hashlib
import os
import subprocess
import tempfile
import uuid
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from deploy import backup, reset_database

OLD_MAJOR = 18
NEW_MAJOR = 19
POSTGRES_UID = 70
POSTGRES_GID = 70
POSTGRES_MOUNT = "/var/lib/postgresql"
RESTORE_TIMEOUT = 1200
CANDIDATE_LABEL = "pyracast.pg19-stage"
EXTENSION_CHECK = """
SELECT count(*) FROM pg_available_extensions
 WHERE name IN ('btree_gist', 'pg_stat_statements') AND installed_version = default_version
"""


def cluster_version(directory: Path) -> int | None:
    version = directory / "docker/PG_VERSION"
    if not directory.exists() and not directory.is_symlink():
        return None
    if directory.is_symlink() or version.parent.is_symlink() or version.is_symlink():
        raise ValueError(f"Unexpected symlink in PostgreSQL cluster path: {directory}")
    value = version.read_text(encoding="ascii").strip()
    return int(value)


def server_major(query: list[str]) -> int:
    version = reset_database.capture([*query, "-At", "-c", "SHOW server_version_num"], timeout=30)
    return int(version.strip()) // 10000


def sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def candidate_label(root: Path) -> str:
    digest = hashlib.sha256(os.fsencode(root.resolve())).hexdigest()
    return f"{CANDIDATE_LABEL}={digest}"


@contextmanager
def stage_container(image: str, data: Path) -> Iterator[str]:
    container = f"pyracast-pg19-{uuid.uuid4().hex}"
    reset_database.capture(["chown", f"{POSTGRES_UID}:{POSTGRES_GID}", str(data)], timeout=30)
    command = [
        "docker",
        "run",
        "--detach",
        "--name",
        container,
        "--label",
        candidate_label(data.parent),
        "--network",
        "none",
        "--user",
        f"{POSTGRES_UID}:{POSTGRES_GID}",
        "--memory",
        "768m",
        "--pids-limit",
        "100",
        "--security-opt",
        "no-new-privileges:true",
        "--env",
        "POSTGRES_HOST_AUTH_METHOD=trust",
        "--env",
        "POSTGRES_DB=pyracast",
        "--env",
        "POSTGRES_INITDB_ARGS=--data-checksums",
        "--volume",
        f"{data}:{POSTGRES_MOUNT}",
        image,
        "postgres",
        "-c",
        "shared_buffers=128MB",
        "-c",
        "max_connections=40",
        "-c",
        "shared_preload_libraries=pg_stat_statements",
    ]
    try:
        reset_database.capture(command, timeout=90)
        reset_database.wait_until_ready(container)
        yield container
        reset_database.capture(["docker", "stop", "--time", "120", container], timeout=135)
        status = reset_database.capture(
            ["docker", "inspect", "--format", "{{.State.ExitCode}}", container], timeout=30
        )
        if status.strip() != "0":
            raise RuntimeError("The upgrade database did not shut down cleanly.")
    finally:
        with suppress(subprocess.CalledProcessError):
            reset_database.capture(["docker", "rm", "--force", container], timeout=135)


def restore_candidate(
    container: str, bootstrap: Path, archive: Path, counts: dict[str, int], disk: Path
) -> None:
    login = ["-U", "postgres", "-d", "pyracast"]
    query = ["docker", "exec", "-i", container, "psql", "-X", "-v", "ON_ERROR_STOP=1", *login]
    if server_major(query) != NEW_MAJOR:
        raise ValueError("The upgrade image did not start PostgreSQL 19.")
    bootstrap_sql = bootstrap.read_text(encoding="utf-8")
    reset_database.capture([*query, "--single-transaction"], script=bootstrap_sql)
    with archive.open("rb") as stream:
        command = ["docker", "exec", "-i", container, "pg_restore", *login]
        backup.bounded_run(
            [*command, "--single-transaction", "--exit-on-error"],
            stdin=stream,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=RESTORE_TIMEOUT,
            disk=disk,
        )
    reset_database.capture([*query, "--single-transaction"], script=bootstrap_sql)
    reset_database.capture(query, script=reset_database.ROLE_CHECK_SQL)
    if reset_database.capture([*query, "-At", "-c", EXTENSION_CHECK]).strip() != "2":
        raise ValueError("The restored PostgreSQL extensions are not at the image defaults.")
    actual = reset_database.parse_counts(
        reset_database.capture([*query, "-At", "-c", reset_database.COUNT_SQL])
    )
    reset_database.require_equal_counts(counts, actual, "Dumped and restored")


def stage_cluster(
    postgres_root: Path, image: str, bootstrap: Path, archive: Path, counts: dict[str, int]
) -> None:
    if cluster_version(postgres_root / str(OLD_MAJOR)) != OLD_MAJOR:
        raise ValueError("The PostgreSQL 18 data directory is missing or invalid.")
    destination = postgres_root / str(NEW_MAJOR)
    if destination.exists() or destination.is_symlink():
        raise ValueError("The PostgreSQL 19 destination already exists.")
    with tempfile.TemporaryDirectory(prefix=".pyracast-pg19-", dir=postgres_root) as temporary:
        data = Path(temporary)
        with stage_container(image, data) as container:
            restore_candidate(container, bootstrap, archive, counts, postgres_root)
        stage = data / str(NEW_MAJOR)
        if cluster_version(stage) != NEW_MAJOR:
            raise ValueError("The restored directory does not contain PostgreSQL 19.")
        stage.rename(destination)
        sync_directory(postgres_root)
