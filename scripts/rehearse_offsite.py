# ruff: noqa: S603, S607 -- Fixed local executables, no shell. Build only a trusted commit.
import argparse
import json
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

from deploy import offsite, rehearsal, reset_database, runtime_secrets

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


def fetch(settings: Path, identity: Path, directory: Path) -> dict[str, Any]:
    if any(path.stat().st_mode & 0o077 for path in (settings, identity)):
        raise ValueError("Restrict the identity and reader settings to their owner.")
    config = json.loads(settings.read_text())
    client = offsite.storage(config)
    bucket = config["BUCKET"]
    prefix = max(offsite.verified(offsite.copies(client, bucket)))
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
    if (source / "deploy/bootstrap.sql").read_text() != manifest["bootstrap"]:
        raise ValueError("Bootstrap differs from the release.")
    prefix = f"offsite-{uuid.uuid4().hex}"
    images = {}
    try:
        for service, context in CONTEXTS.items():
            image = f"{prefix}-{service}:local"
            subprocess.run(
                ["docker", "build", "--quiet", "-t", image, str(source / context)],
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
    keys = runtime_secrets.environment_values(manifest["keys"])
    if not keys.get(offsite.KEYS[0]) or set(keys) - set(offsite.KEYS):
        raise ValueError("Invalid key set.")
    runtime_secrets.write_environment(directory / "runtime", keys)
    try:
        rehearsal.start(database, images["postgres"])
        rehearsal.restore(database, directory / "database.dump")
        database.psql(script=reset_database.ROLE_CHECK_SQL)
        actual = reset_database.parse_counts(database.psql("-At", "-c", COUNTS))
        reset_database.require_equal_counts(manifest["counts"], actual, "Offsite")
        output = database.capture(
            [
                "docker",
                "run",
                "--rm",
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


def main() -> None:
    parser = argparse.ArgumentParser(description="Rebuild and rehearse the newest offsite backup.")
    parser.add_argument("settings", type=Path)
    parser.add_argument("identity", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, rehearsal.terminate)
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="offsite-") as temporary:
        directory = Path(temporary)
        with rehearsal.stage("download and decrypt"):
            manifest = fetch(args.settings, args.identity, directory)
        print(f"Rebuilding {manifest['release']} for {manifest['object']}", flush=True)
        with (
            rebuild(directory / "source", manifest) as images,
            rehearsal.stage("restore and probe"),
        ):
            restore(directory, images, manifest)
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
