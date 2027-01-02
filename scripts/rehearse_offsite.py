# ruff: noqa: S603, S607 -- Fixed local executables, no shell. Build only a trusted commit.
import argparse
import json
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from deploy import host, offsite, rehearsal, reset_database, runtime_secrets

LABEL = "pyracast.offsite-drill"
CONTEXTS = {
    "backend": ".",
    "web": "web",
    "gateway": "deploy/gateway",
    "postgres": "deploy/postgres",
    "rabbitmq": "deploy/rabbitmq",
}
# Count even the tables pg_dump omits. The source's expected zero must be measured here.
COUNTS = """
SELECT c.relname || ' ' || (xpath('/row/n/text()', query_to_xml(
    format('SELECT count(*) AS n FROM public.%I', c.relname), false, true, '')))[1]::text
FROM pg_class c JOIN pg_namespace s ON s.oid = c.relnamespace
WHERE s.nspname = 'public' AND c.relkind = 'r' ORDER BY c.relname
"""
PROBE = """
import django
django.setup()
from django.core.management import call_command
from django.utils import timezone
from pyracast.orchestration.restore_hold import hold_after_restore, standing_hold
from pyracast.plants.models import FiledPlanConfirmationHour, PlantProductionPlanHour

call_command("migrate", check_unapplied=True, interactive=False)
call_command("check_secrets")
held = hold_after_restore("offsite-rehearsal", timezone.now())
if standing_hold() != held.hold:
    raise RuntimeError("Mail hold missing.")
filed = FiledPlanConfirmationHour.objects.order_by("-starts_at").first()
if filed:
    plan = filed.confirmation
    hours = plan.hours.all()
else:
    plan = PlantProductionPlanHour.objects.latest("starts_at").plan
    hours = PlantProductionPlanHour.objects.filter(plan=plan)
if not plan.plant.pk or not list(hours.values_list("starts_at", "energy_mwh")):
    raise RuntimeError("No readable plant plan.")
"""


def require_recent(snapshot: float) -> None:
    if not 0 <= time.time() - snapshot <= offsite.MAX_AGE:
        raise ValueError("Offsite snapshot outside the last 36 hours.")


def fetch(client: Any, bucket: str, identity: Path, directory: Path) -> dict[str, Any]:
    if identity.stat().st_mode & 0o077:
        raise ValueError("Restrict the identity to its owner.")
    prefix = max(offsite.complete(offsite.copies(client, bucket)))
    key = prefix + ".json.age"
    decrypt = ["age", "-d", "-i", str(identity)]
    data = bytearray()
    for block in offsite.read_object(client, bucket, key):
        data.extend(block)
        if len(data) > 1024 * 1024:
            raise ValueError("Oversized recovery manifest.")
    manifest: dict[str, Any] = json.loads(
        subprocess.run(decrypt, input=bytes(data), check=True, capture_output=True).stdout
    )
    require_recent(manifest["snapshot"])
    dump = prefix + ".dump.age"
    if not reset_database.RELEASE_NAME.fullmatch(manifest["release"]) or (
        Path(manifest["object"]).name + ".age" != Path(dump).name
    ):
        raise ValueError("Release or archive mismatch.")
    with (
        (directory / "database.dump").open("wb") as output,
        subprocess.Popen(decrypt, stdin=subprocess.PIPE, stdout=output) as age,
    ):
        if age.stdin is None:
            raise RuntimeError("Missing input stream.")
        with age.stdin:
            offsite.verify(client, bucket, dump, manifest["size"], manifest["sha256"], age.stdin)
        if age.wait():
            raise ValueError("Archive decryption failed.")
    return manifest


@contextmanager
def rebuild(source: Path, manifest: dict[str, Any]) -> Iterator[dict[str, str]]:
    revision = manifest["release"][:40]
    subprocess.run(["git", "merge-base", "--is-ancestor", revision, "HEAD"], check=True)
    source.mkdir()
    with tempfile.TemporaryFile() as archive:
        subprocess.run(["git", "archive", revision], stdout=archive, check=True)
        archive.seek(0)
        subprocess.run(["tar", "-xf", "-", "-C", str(source)], stdin=archive, check=True)
    prefix = f"offsite-{uuid.uuid4().hex}"
    images = {}
    try:
        for service, context in CONTEXTS.items():
            image = f"{prefix}-{service}:local"
            subprocess.run(
                [
                    "docker",
                    "build",
                    "--quiet",
                    "--label",
                    f"{LABEL}=true",
                    "-t",
                    image,
                    str(source / context),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                timeout=1800,
            )
            images[service] = image
        yield images
    finally:
        if images:
            subprocess.run(
                ["docker", "image", "rm", *images.values()],
                check=True,
                stdout=subprocess.DEVNULL,
                timeout=120,
            )


def cleanup(database: rehearsal.Throwaway) -> None:
    rehearsal.remove(database)
    # The host rehearsal tolerates leftovers for its next sweep. The workstation cannot.
    for command in (["ps", "-aq"], ["volume", "ls", "-q"]):
        if reset_database.capture(
            ["docker", *command, "--filter", f"name={database.container}"], timeout=60
        ).strip():
            raise RuntimeError("Offsite database cleanup incomplete.")


def restore(directory: Path, images: dict[str, str], manifest: dict[str, Any]) -> None:
    helper = reset_database.Host(directory, directory / "source", "", "")
    database = rehearsal.Throwaway(helper)
    database.docker_root = directory
    runtime = runtime_secrets.environment_values(manifest["runtime"])
    keys = {name: runtime[name] for name in offsite.KEYS if name in runtime}
    if not keys.get(offsite.KEYS[0]):
        raise ValueError("Invalid key set.")
    runtime_secrets.write_environment(directory / "runtime", keys)
    try:
        rehearsal.start(database, images["postgres"], label=LABEL)
        rehearsal.restore(database, directory / "database.dump")
        database.psql(script=reset_database.ROLE_CHECK_SQL)
        actual = reset_database.parse_counts(database.psql("-At", "-c", COUNTS))
        reset_database.require_equal_counts(manifest["counts"], actual, "Offsite")
        output = database.capture(
            [
                "docker",
                "run",
                "--rm",
                "--label",
                LABEL,
                "--name",
                database.probe,
                "--network",
                f"container:{database.container}",
                "--read-only",
                "--cap-drop=ALL",
                "--tmpfs",
                "/tmp:rw,noexec,nosuid,size=32m",  # noqa: S108 -- Private container tmpfs.
                "--env-file",
                str(directory / "runtime"),
                "-e",
                "PGHOST=127.0.0.1",
                "-e",
                "PGUSER=pyracast_app",
                "-e",
                "PGDATABASE=pyracast",
                "-e",
                "PYRACAST_PUBLIC_ORIGIN=https://restore.invalid",
                images["backend"],
                "python",
                "-c",
                PROBE,
            ]
        )
        print(
            f"{len(actual)} tables, {sum(actual.values())} rows, "
            f"{rehearsal.decrypted(output)} secrets, plan read, mail held."
        )
    finally:
        cleanup(database)


def sweep(root: Path) -> None:
    rehearsal.sweep(LABEL)
    images = reset_database.capture(
        ["docker", "image", "ls", "-q", "--filter", f"label={LABEL}"], timeout=60
    ).split()
    if images:
        reset_database.capture(["docker", "image", "rm", *images], timeout=120)
    for old in root.glob(f"{LABEL}-*"):
        shutil.rmtree(old)


def drill(client: Any, bucket: str, identity: Path, root: Path) -> None:
    sweep(root)
    with tempfile.TemporaryDirectory(dir=root, prefix=f"{LABEL}-") as temporary:
        directory = Path(temporary)
        with rehearsal.stage("download and decrypt"):
            manifest = fetch(client, bucket, identity, directory)
        print(f"Rebuilding {manifest['release']} for {manifest['object']}", flush=True)
        with (
            rebuild(directory / "source", manifest) as images,
            rehearsal.stage("restore and probe"),
        ):
            restore(directory, images, manifest)


def main() -> None:
    parser = argparse.ArgumentParser(description="Rebuild and rehearse the newest offsite backup.")
    parser.add_argument("settings", type=Path)
    parser.add_argument("identity", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, rehearsal.terminate)
    started = time.monotonic()
    config = offsite.settings(args.settings)
    client = offsite.storage(config)
    bucket = config["BUCKET"]
    root = args.settings.parent
    with host.open_lock(root / "drill.lock") as lock:
        if not host.try_lock(lock):
            raise RuntimeError("A rehearsal is already running.")
        try:
            drill(client, bucket, args.identity, root)
        except BaseException:
            client.put_object(Bucket=bucket, Key="drill/failed", Body=b"")
            raise
        client.put_object(Bucket=bucket, Key="drill/passed", Body=b"")
    print(f"Offsite recovery and cleanup took {(time.monotonic() - started) / 60:.2f} minutes.")


if __name__ == "__main__":
    try:
        main()
    except rehearsal.StepFailedError as error:
        sys.exit(f"Offsite rehearsal failed during {error.step} ({error.error}).")
    except Exception as error:
        sys.exit(
            f"Offsite rehearsal failed during setup, build or cleanup ({type(error).__name__})."
        )
