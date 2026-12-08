import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deploy import backup, host, release_record, reset_database
from deploy.postgres_upgrade import (
    NEW_MAJOR,
    OLD_MAJOR,
    POSTGRES_MOUNT,
    candidate_label,
    cluster_version,
    server_major,
    stage_cluster,
    sync_directory,
)

WRITE_STATE = ".pyracast-pg19-writes"
SUPPORT_SERVICES = frozenset({"postgres", "rabbitmq", "maintenance", "gateway"})
SOURCE_CHECK = """
SELECT pg_database_size('pyracast') WHERE
  NOT EXISTS (
    SELECT FROM pg_database WHERE NOT datistemplate AND datname NOT IN ('postgres', 'pyracast')
  )
  AND NOT EXISTS (
    SELECT FROM pg_roles WHERE left(rolname, 3) <> 'pg_'
      AND rolname NOT IN ('postgres', 'pyracast_app', 'pyracast_owner')
  )
"""


def image_major(image: str) -> int:
    version = reset_database.capture(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--entrypoint",
            "postgres",
            image,
            "--version",
        ],
        timeout=60,
    ).strip()
    return int(version.split()[-1].split(".")[0])


def deployment_configuration(release: Path) -> dict[str, Any]:
    configuration: dict[str, Any] = json.loads(
        reset_database.capture(
            [*backup.compose_command(release), "config", "--format", "json", "--no-env-resolution"],
            timeout=30,
        )
    )
    return configuration


def deployment_postgres(release: Path) -> tuple[Path, str]:
    return postgres_data(deployment_configuration(release))


def postgres_data(configuration: dict[str, Any]) -> tuple[Path, str]:
    postgres = configuration["services"]["postgres"]
    volumes = postgres["volumes"]
    matches = [volume for volume in volumes if volume["target"] == POSTGRES_MOUNT]
    if len(matches) != 1 or matches[0]["type"] != "bind":
        raise ValueError("The release has no single PostgreSQL data bind mount.")
    source = Path(matches[0]["source"])
    if not source.is_absolute():
        raise ValueError("The PostgreSQL data bind mount is not an absolute host path.")
    return source.resolve(), postgres["image"]


def maintenance_block() -> str:
    try:
        return hashlib.sha256(host.RELEASE_BLOCKED.read_bytes()).hexdigest()
    except FileNotFoundError:
        return ""


def read_checkpoint(root: Path) -> tuple[str, str]:
    marker = root / WRITE_STATE
    if marker.is_symlink():
        raise ValueError("The PostgreSQL upgrade checkpoint is a symlink.")
    if not marker.exists():
        return "", ""
    state, _, block = marker.read_text(encoding="ascii").strip().partition(" ")
    if state not in {"preparing", "accepted"} or not block:
        raise ValueError("The PostgreSQL upgrade checkpoint is invalid.")
    return state, block


def plan(root: Path, target_major: int, previous_major: int | None, block: str) -> str:
    if (root / "PG_VERSION").exists() or (root / "data/PG_VERSION").exists():
        raise ValueError("The PostgreSQL data uses an unsupported legacy directory layout.")
    old = cluster_version(root / str(OLD_MAJOR))
    new = cluster_version(root / str(NEW_MAJOR))
    state, owner = read_checkpoint(root)
    if old not in (None, OLD_MAJOR) or new not in (None, NEW_MAJOR):
        raise ValueError("The PostgreSQL directories do not match their major versions.")
    if target_major == OLD_MAJOR:
        if new is not None or state == "accepted":
            raise ValueError("A PostgreSQL 18 release cannot replace the PostgreSQL 19 cluster.")
        return "same"
    if target_major != NEW_MAJOR:
        raise ValueError(f"Unsupported PostgreSQL version for this release: {target_major}.")
    if state == "accepted" and new is None:
        raise ValueError("The PostgreSQL 19 cluster is missing after its write checkpoint.")
    if state == "accepted":
        if block == owner:
            return "resume-19"
        if previous_major == NEW_MAJOR:
            return "same"
        raise ValueError(
            "The PostgreSQL write checkpoint is missing its matching maintenance block."
        )
    if old is None:
        return "same"
    if previous_major != OLD_MAJOR:
        raise ValueError("The PostgreSQL 18 cluster has no current release to drain and restore.")
    if block:
        if state == "preparing" and block == owner:
            return "retry-upgrade"
        raise ValueError("Resolve the existing maintenance before upgrading PostgreSQL.")
    if new is None:
        return "upgrade"
    raise ValueError("Both PostgreSQL directories exist without a protected upgrade in progress.")


def app_is_stopped(release: Path) -> None:
    running = reset_database.capture(
        [
            *backup.compose_command(release),
            "ps",
            "--services",
            "--all",
            "--status",
            "running",
            "--status",
            "restarting",
            "--status",
            "paused",
        ],
        timeout=30,
    )
    if set(running.split()) - SUPPORT_SERVICES or not host.RELEASE_BLOCKED.is_file():
        raise ValueError("The PostgreSQL upgrade requires a maintenance block and stopped writers.")


def preparing_this_upgrade(root: Path) -> bool:
    state, owner = read_checkpoint(root)
    return state == "preparing" and owner == maintenance_block()


def move_aside(release: Path, root: Path) -> None:
    if not preparing_this_upgrade(root):
        raise ValueError("There is no unpublished PostgreSQL 19 upgrade.")
    if cluster_version(root / str(OLD_MAJOR)) != OLD_MAJOR:
        raise ValueError("No PostgreSQL 18 data is available to resume.")
    app_is_stopped(release)
    orphaned = reset_database.capture(
        ["docker", "ps", "--all", "--quiet", "--filter", f"label={candidate_label(root)}"],
        timeout=30,
    ).split()
    if orphaned:
        reset_database.capture(["docker", "rm", "--force", *orphaned], timeout=135)
    stage = root / str(NEW_MAJOR)
    version = cluster_version(stage)
    if version is None:
        return
    if version != NEW_MAJOR:
        raise ValueError("The unpublished PostgreSQL directory has an unexpected version.")
    reset_database.capture(
        [*backup.compose_command(release), "stop", "-t", "120", "postgres"], timeout=135
    )
    saved = root / f"pg19-unpublished-{uuid.uuid4().hex}"
    stage.rename(saved)
    sync_directory(root)
    print(f"Retained the unpublished PostgreSQL 19 cluster at {saved}.")


def set_write_state(root: Path, value: str) -> None:
    backup.write_atomically(root / WRITE_STATE, f"{value} {maintenance_block()}\n")
    sync_directory(root)


def run(action: str, release: Path, image: str, previous: Path | None) -> None:
    root, configured_image = deployment_postgres(release)
    if configured_image != image:
        raise ValueError("The PostgreSQL image does not match the release configuration.")
    compose = backup.compose_command(release)
    query = [
        *compose,
        "exec",
        "-T",
        "postgres",
        "psql",
        "-X",
        "-v",
        "ON_ERROR_STOP=1",
        "-U",
        "postgres",
        "-d",
        "pyracast",
    ]
    if action == "plan":
        target_major = image_major(image)
        previous_major = None
        if previous is not None:
            previous_root, previous_image = deployment_postgres(previous)
            if previous_root != root:
                raise ValueError("The release would change the existing PostgreSQL bind mount.")
            previous_major = (
                target_major if previous_image == image else image_major(previous_image)
            )
        decision = plan(root, target_major, previous_major, maintenance_block())
        if decision in {"upgrade", "retry-upgrade"}:
            session = host.RECOVERY_STATE / "session.json"
            if session.exists() or session.is_symlink():
                raise ValueError("Resolve the existing database recovery session before upgrading.")
        print(decision)
    elif action == "begin":
        if not host.RELEASE_BLOCKED.is_file() or read_checkpoint(root)[0] not in {"", "preparing"}:
            raise ValueError("A pre-write PostgreSQL upgrade requires its maintenance block.")
        set_write_state(root, "preparing")
    elif action == "ensure-stopped":
        app_is_stopped(release)
    elif action == "move-aside":
        move_aside(release, root)
    elif action == "source":
        if server_major(query) != OLD_MAJOR:
            raise ValueError("The serving database is not PostgreSQL 18.")
        answer = reset_database.capture([*query, "-At", "-c", SOURCE_CHECK], timeout=60).strip()
        if not answer:
            raise ValueError("Unexpected databases or roles require a separate upgrade procedure.")
        usage = shutil.disk_usage(root)
        if usage.free < int(answer) + usage.total * backup.FREE_FLOOR_FRACTION:
            raise backup.CapacityError(
                "The data disk lacks space for a side-by-side PostgreSQL restore."
            )
    elif action == "stage":
        app_is_stopped(release)
        if not preparing_this_upgrade(root):
            raise ValueError("The PostgreSQL 19 restore requires a pre-write upgrade checkpoint.")
        dumped = release_record.dumped_backup(release / host.PRERELEASE_RECORD)
        if dumped is None or not dumped[1].get("django_migrations"):
            raise ValueError("A counted prerelease backup of PostgreSQL 18 is required.")
        name, counts = dumped
        archive = host.RECOVERY_STATE / name.rsplit("/", 1)[-1]
        if not archive.is_file() or archive.is_symlink():
            raise ValueError("The prerelease archive is not available on the host.")
        stage_cluster(root, image, release / "deploy/bootstrap.sql", archive, counts)
    elif action == "verify":
        if server_major(query) != image_major(image):
            raise ValueError("The release database major version does not match its image.")
    else:
        if not preparing_this_upgrade(root) or server_major(query) != NEW_MAJOR:
            raise ValueError("The PostgreSQL 19 write checkpoint cannot advance.")
        app_is_stopped(release)
        set_write_state(root, "accepted")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Preserve and upgrade the release PostgreSQL cluster."
    )
    parser.add_argument(
        "action",
        choices=(
            "plan",
            "begin",
            "ensure-stopped",
            "source",
            "stage",
            "verify",
            "accept",
            "move-aside",
        ),
    )
    parser.add_argument("release", type=Path)
    parser.add_argument("image")
    parser.add_argument("--previous", type=Path)
    parser.add_argument("--lock-fd", type=int, required=True)
    options = parser.parse_args()
    if not host.holds_release_lock(options.lock_fd):
        parser.error("The PostgreSQL upgrade requires the release lock.")
    try:
        run(options.action, options.release, options.image, options.previous)
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"PostgreSQL upgrade {options.action} failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
