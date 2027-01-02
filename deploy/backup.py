# ruff: noqa: S603 -- Fixed Docker executables with argument lists; no shell interpolation.
import argparse
import base64
import datetime
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from http.client import HTTPException
from pathlib import Path
from typing import IO, Any
from urllib.error import HTTPError
from urllib.parse import quote, urlencode

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deploy import host, offsite
from deploy.operations_log import access_token, report

HOURLY_LOCK_WAIT_SECONDS = 600
DUMP_TIMEOUT_SECONDS = 1200
SKIPPED_EXIT_STATUS = 75
REFUSED_EXIT_STATUS = 2
# A dump or restore stops before its file system has less than this share free; the watchdog
# warns at 15 percent.
FREE_FLOOR_FRACTION = 0.05
RECOVERY_RESERVE = 64 * 1024 * 1024
DAILY_PREFIX = "daily/"
# Within one location and storage class Cloud Storage finishes a rewrite in its first call.
REWRITE_CALLS = 10
COUNTS_LINE = "pyracast-counts "
APPLIED_MIGRATIONS = "SELECT count(*) FROM public.django_migrations"
EXCLUDED_DATA = (
    "method_forecasts_keptpast",
    "links_sourcereply",
    "django_session",
    "usersessions_usersession",
)
DUMP_OPTIONS = (
    "--format=custom",
    "--compress=zstd:1",
    *(f"--exclude-table-data=public.{table}" for table in EXCLUDED_DATA),
)
ROW_COUNT = (
    "(xpath('/row/n/text()', query_to_xml("
    "format('SELECT count(*) AS n FROM public.%I', c.relname), false, true, '')))[1]::text"
)
DUMP_COUNT = f"CASE WHEN c.relname IN {EXCLUDED_DATA} THEN 0 ELSE {ROW_COUNT}::bigint END"
DUMP_COUNTS_SQL = (
    f"SELECT coalesce(json_object_agg(c.relname, {DUMP_COUNT} "  # noqa: S608 -- Fixed query.
    "ORDER BY c.relname), '{}') "
    "AS counts "
    "FROM pg_class c JOIN pg_namespace s ON s.oid = c.relnamespace "
    "WHERE s.nspname = 'public' AND c.relkind = 'r'"
)
# One REPEATABLE READ transaction counts every table and exports its snapshot to pg_dump, so the
# counts describe exactly the rows the archive holds. psql -q prints no command tags, and \gset
# and \warn print nothing to stdout, which carries only the archive.
DUMP_SCRIPT = (
    "BEGIN ISOLATION LEVEL REPEATABLE READ, READ ONLY;\n"
    "SELECT pg_export_snapshot() AS snapshot \\gset\n"
    f"{DUMP_COUNTS_SQL} \\gset\n"
    "\\warn pyracast-counts :counts\n"
    "\\setenv PYRACAST_SNAPSHOT :snapshot\n"
    "\\setenv PGDATABASE :DBNAME\n"
    f"\\! pg_dump -U postgres {' '.join(DUMP_OPTIONS)} "
    '--snapshot="$PYRACAST_SNAPSHOT"\n'
    "\\if :SHELL_ERROR\n"
    "DO $$ BEGIN RAISE EXCEPTION 'pg_dump failed'; END $$;\n"
    "\\endif\n"
    "COMMIT;\n"
)


class ReleaseLockNotHeldError(Exception):
    pass


class CapacityError(RuntimeError):
    pass


def compose_command(release: Path) -> list[str]:
    return [
        "docker",
        "compose",
        "--env-file",
        str(release / "deploy/release.env"),
        "-f",
        str(release / "deploy/compose.yaml"),
    ]


def retryable(status: int) -> bool:
    return status in (408, 429) or status >= 500


@contextmanager
def storage_response(request: urllib.request.Request, timeout: float) -> Iterator[IO[bytes]]:
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
        yield response


def storage_json(request: urllib.request.Request, timeout: float) -> Any:
    with storage_response(request, timeout) as response:
        return json.load(response)


def object_metadata(bucket: str, name: str) -> dict[str, Any]:
    request = urllib.request.Request(
        f"https://storage.googleapis.com/storage/v1/b/{bucket}/o/{quote(name, safe='')}",
        headers={"Authorization": f"Bearer {access_token()}"},
    )
    result = storage_json(request, 30)
    return result if isinstance(result, dict) else {}


def matches(result: dict[str, Any], checksum: str, size: int) -> bool:
    return result.get("md5Hash") == checksum and result.get("size") == str(size)


def upload_backup(bucket: str, name: str, archive: Path) -> None:
    query = urlencode({"uploadType": "media", "name": name, "ifGenerationMatch": "0"})
    url = f"https://storage.googleapis.com/upload/storage/v1/b/{bucket}/o?{query}"
    with archive.open("rb") as stream:
        expected = base64.b64encode(hashlib.file_digest(stream, "md5").digest()).decode()
    size = archive.stat().st_size
    attempt = 0
    while True:
        try:
            try:
                with archive.open("rb") as stream:
                    request = urllib.request.Request(
                        url,
                        data=stream,
                        method="POST",
                        headers={
                            "Authorization": f"Bearer {access_token()}",
                            "Content-Type": "application/octet-stream",
                            "Content-Length": str(size),
                            "X-Goog-Hash": f"md5={expected}",
                        },
                    )
                    result = storage_json(request, 180)
            except HTTPError as error:
                error.close()
                if error.code != 412:
                    raise
                if not matches(object_metadata(bucket, name), expected, size):
                    raise ValueError("Existing backup checksum does not match.") from None
                return
            if not isinstance(result, dict) or not matches(result, expected, size):
                raise ValueError("Uploaded backup checksum does not match.")
            return
        except HTTPError as error:
            error.close()
            if attempt == 2 or not retryable(error.code):
                raise
        except (OSError, ValueError, HTTPException):
            if attempt == 2:
                raise
        time.sleep(2**attempt)
        attempt += 1


def wait_within(
    process: subprocess.Popen[bytes],
    command: list[str],
    timeout: float,
    deadline: float,
    disk: Path,
    floor: float,
) -> int:
    while True:
        try:
            return process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            if shutil.disk_usage(disk).free < floor:
                raise CapacityError(f"{disk} fell below {FREE_FLOOR_FRACTION:.0%} free.") from None
            if time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(command, timeout) from None


def bounded_run(
    command: list[str],
    *,
    stdin: IO[bytes] | None,
    stdout: IO[bytes] | int | None,
    stderr: IO[bytes] | int | None,
    timeout: float,
    disk: Path,
) -> None:
    deadline = time.monotonic() + timeout
    usage = shutil.disk_usage(disk)
    floor = usage.total * FREE_FLOOR_FRACTION
    if usage.free < floor:
        raise CapacityError(f"{disk} has less than {FREE_FLOOR_FRACTION:.0%} free.")
    with subprocess.Popen(command, stdin=stdin, stdout=stdout, stderr=stderr) as process:
        try:
            status = wait_within(process, command, timeout, deadline, disk, floor)
        except BaseException:
            # Popen.__exit__ kills only on KeyboardInterrupt and otherwise waits for the child.
            process.kill()
            raise
    if status:
        raise subprocess.CalledProcessError(status, command)


def dumped_counts(errors: str) -> dict[str, int]:
    lines = [line for line in errors.splitlines() if line.startswith(COUNTS_LINE)]
    try:
        counts = json.loads(lines[0].removeprefix(COUNTS_LINE))
    except (IndexError, ValueError):
        counts = None
    if not isinstance(counts, dict):
        raise ValueError("The dump reported no table counts.")
    return {str(table): int(count) for table, count in counts.items()}


def dump_database(release: Path, archive: Path, *, frozen: bool = False) -> dict[str, int]:
    compose = compose_command(release)
    database = "pyracast_before" if frozen else "pyracast"
    session = [
        *compose,
        "exec",
        "-T",
        "--env",
        "PGAPPNAME=pyracast-backup",
        "postgres",
        *(["nice", "-n", "15"] if frozen else []),
        "psql",
        "-X",
        "-q",
        "-At",
        "-v",
        "ON_ERROR_STOP=1",
        "-U",
        "postgres",
        "-d",
        database,
    ]
    with (
        tempfile.TemporaryFile() as script,
        tempfile.TemporaryFile() as errors,
        archive.open("wb") as stream,
    ):
        script.write(DUMP_SCRIPT.encode())
        script.seek(0)
        try:
            bounded_run(
                session,
                stdin=script,
                stdout=stream,
                stderr=errors,
                timeout=DUMP_TIMEOUT_SECONDS,
                disk=archive.parent,
            )
        except subprocess.CalledProcessError:
            raise
        except BaseException:
            # Killing the Compose client leaves pg_dump and its snapshot running in the container.
            subprocess.run(
                [
                    *compose,
                    "exec",
                    "-T",
                    "postgres",
                    "psql",
                    "-U",
                    "postgres",
                    "-d",
                    database,
                    "-c",
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE application_name = 'pyracast-backup' AND datname = current_database()",
                ],
                capture_output=True,
                check=False,
                timeout=30,
            )
            raise
        finally:
            errors.seek(0)
            output = errors.read().decode(errors="replace")
            journal = [line for line in output.splitlines() if not line.startswith(COUNTS_LINE)]
            if journal:
                print("\n".join(journal), file=sys.stderr, flush=True)
    return dumped_counts(output)


def write_atomically(path: Path, content: str) -> None:
    temporary = path.with_name(f"{path.name}.{uuid.uuid4().hex}")
    try:
        with temporary.open("w") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def stage_prerelease(partial: Path, archive: Path) -> Path:
    # Hourly retries trust every pending file, even after a power cut.
    with partial.open("rb") as stream:
        os.fsync(stream.fileno())
    pending = partial.replace(archive.with_name(archive.name.replace("-prerelease-", "-pending-")))
    sync_directory(pending.parent)
    return pending


def retry_pending_upload(bucket: str) -> None:
    # One retry per hourly run, after its own pointer is safe. Never advance it to an older dump.
    for pending in sorted(host.RECOVERY_STATE.glob("*-pending-*.dump")):
        filename = pending.name.replace("-pending-", "-prerelease-")
        day = datetime.datetime.strptime(filename[:8], "%Y%m%d")
        upload_backup(bucket, f"postgres/{day:%Y/%m/%d}/{filename}", pending)
        pending.unlink()
        break


def store_backup(release: Path, bucket: str, kind: str, directory: Path) -> tuple[str, Path]:
    mark = host.clock_mark()
    stamp = datetime.datetime.now(datetime.UTC).strftime("%Y/%m/%d/%Y%m%dT%H%M%SZ")
    name = f"postgres/{stamp}-{kind}-{uuid.uuid4().hex}.dump"
    archive = directory / name.rsplit("/", 1)[-1]
    partial = archive.with_suffix(".partial")
    try:
        dump_started = time.monotonic()
        counts = dump_database(release, partial)
        dump_seconds = round(time.monotonic() - dump_started, 1)
        if kind == "prerelease":
            # Even an older installer's cleanup only removes files named *-prerelease-*.
            pending = stage_prerelease(partial, archive)
            upload_backup(bucket, name, pending)
            pending.replace(archive)
            sync_directory(directory)
            record = {"object": name, "counts": counts}
            write_atomically(release / host.PRERELEASE_RECORD, json.dumps(record))
        else:
            partial.replace(archive)
            upload_backup(bucket, name, archive)
        pointer = {
            "object": name,
            "kind": kind,
            "size": archive.stat().st_size,
            "dump_seconds": dump_seconds,
            "counts": counts,
            "mark": mark,
        }
        write_atomically(host.LAST_BACKUP, json.dumps(pointer))
    except BaseException:
        partial.unlink(missing_ok=True)
        archive.unlink(missing_ok=True)
        raise
    return name, archive


def database_integer(release: Path, statement: str) -> int:
    query = [*compose_command(release), "exec", "-T", "postgres", "psql", "-X", "-At"]
    query += ["-U", "postgres", "-d", "pyracast", "-c", statement]
    listed = subprocess.run(query, check=True, capture_output=True, text=True, timeout=60)
    return int(listed.stdout)


def require_room(path: Path, needed: int) -> None:
    usage = shutil.disk_usage(path)
    if usage.free - usage.total * FREE_FLOOR_FRACTION < needed:
        raise CapacityError(f"{path} lacks {needed} bytes above its free-space floor.")


def require_release_room(
    release: Path, *, restore: bool, copy: bool = False, pending: bool = False
) -> bool:
    size = database_integer(release, "SELECT pg_database_size(current_database())")
    if size <= 0:
        raise CapacityError("Cannot establish the database size.")
    local = host.RECOVERY_STATE
    local.mkdir(mode=0o700, parents=True, exist_ok=True)
    frozen_size = 0
    if pending:
        frozen_size = database_integer(
            release,
            "SELECT COALESCE((SELECT pg_database_size(oid) FROM pg_database "
            "WHERE datname='pyracast_before'), 0)",
        )
    dumps = size if (local / "frozen.dump").exists() else size + frozen_size
    require_room(local, dumps)
    if not restore:
        return False
    command = ["docker", "info", "--format", "{{.DockerRootDir}}"]
    root = subprocess.run(command, check=True, capture_output=True, text=True, timeout=30)
    docker = Path(root.stdout.strip())
    if not docker.is_absolute():
        raise CapacityError("Cannot establish the Docker directory.")
    # Each concurrent restore needs its own disposable cluster and WAL.
    shared = local.stat().st_dev == docker.stat().st_dev
    require_room(docker, 2 * (size + frozen_size) + (dumps if shared else 0))
    if pending or not copy:
        return False
    try:
        require_room(local, (4 if shared else 2) * size + RECOVERY_RESERVE)
    except CapacityError:
        return False
    return True


def recent_backup_age(release: Path, within: float) -> float | None:
    """Seconds since the last verified backup, if this boot knows it to be younger than `within`
    and it holds the schema that serves now: a dump from before a migration cannot be restored."""
    try:
        pointer = json.loads(host.LAST_BACKUP.read_text())
        age = host.known_age(pointer["mark"])
        dumped = pointer["counts"]["django_migrations"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if age is None or age >= within or dumped != database_integer(release, APPLIED_MIGRATIONS):
        return None
    return age


def copy_daily(bucket: str, name: str) -> str | None:
    target = DAILY_PREFIX + datetime.datetime.now(datetime.UTC).strftime("%Y/%m/%d") + ".dump"
    path = f"{bucket}/o/{quote(name, safe='')}/rewriteTo/b/{bucket}/o/{quote(target, safe='')}"
    query = {"ifGenerationMatch": "0"}
    for _call in range(REWRITE_CALLS):
        request = urllib.request.Request(
            f"https://storage.googleapis.com/storage/v1/b/{path}?{urlencode(query)}",
            data=b"{}",
            method="POST",
            headers={
                "Authorization": f"Bearer {access_token()}",
                "Content-Type": "application/json",
            },
        )
        try:
            result = storage_json(request, 180)
        except HTTPError as error:
            error.close()
            if error.code == 412:
                return None
            raise
        if result.get("done"):
            return target
        query["rewriteToken"] = str(result["rewriteToken"])
    raise RuntimeError("The daily copy did not finish.")


def keep_daily(bucket: str, name: str) -> None:
    try:
        copied = copy_daily(bucket, name)
    except Exception as error:
        report("pyracast_backup_daily_copy_failed", "WARNING", error=type(error).__name__)
        return
    if copied is not None:
        report("pyracast_backup_daily_copied", "INFO", object=copied)


def _store_hourly_backup(
    release: Path, bucket: str, kind: str, directory: Path
) -> tuple[str, Path, dict[str, Any] | None] | None:
    # Dump, upload and pointer stay under one lock, so the pointer always names the newest dump.
    with host.release_lock(HOURLY_LOCK_WAIT_SECONDS) as locked:
        if not locked:
            report("pyracast_backup_skipped", "WARNING", reason="lock_timeout")
            return None
        if host.RELEASE_BLOCKED.exists():
            report("pyracast_backup_skipped", "WARNING", reason="release_blocked")
            return None
        name, archive = store_backup(release, bucket, kind, directory)
        try:
            retry_pending_upload(bucket)
        except Exception as error:
            report(
                "pyracast_backup_failed",
                "ERROR",
                reason="pending_upload",
                error=type(error).__name__,
            )
        return name, archive, offsite.prepare(release, name)


def send_offsite(archive: Path, manifest: dict[str, Any], started: float) -> None:
    # Reserve cleanup time inside the backup unit's 2400 s limit. Only stdin carries secrets.
    try:
        with archive.open("rb") as dump:
            result = subprocess.run(
                [sys.executable, "-m", "deploy.offsite", str(dump.fileno())],
                pass_fds=(dump.fileno(),),
                cwd=Path(__file__).resolve().parents[1],
                input=json.dumps(manifest).encode(),
                capture_output=True,
                check=True,
                timeout=min(1200, 2300 - (time.monotonic() - started)),
            )
        record = {"snapshot": manifest["snapshot"], "drill": json.loads(result.stdout)}
        write_atomically(offsite.LAST, json.dumps(record))
    except (Exception, SystemExit) as error:
        # SIGTERM during the optional transfer cannot undo a completed hourly backup.
        print(f"Offsite transfer failed: {type(error).__name__}", file=sys.stderr)


def create_backup(
    release: Path,
    bucket: str,
    kind: str,
    directory: Path,
    lock_descriptor: int | None = None,
    *,
    daily: bool = False,
) -> str | None:
    started = time.monotonic()
    manifest = None
    if kind == "prerelease":
        # The installer holds the release lock and passes it; a second request would wait forever.
        if lock_descriptor is None or not host.holds_release_lock(lock_descriptor):
            raise ReleaseLockNotHeldError
        # The recovery helper restores this copy without the bucket until a release succeeds.
        host.RECOVERY_STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
        name, archive = store_backup(release, bucket, kind, host.RECOVERY_STATE)
    else:
        stored = _store_hourly_backup(release, bucket, kind, directory)
        if stored is None:
            return None
        name, archive, manifest = stored
    report(
        "pyracast_backup_succeeded",
        "INFO",
        object=name,
        size=archive.stat().st_size,
        duration_seconds=round(time.monotonic() - started, 1),
    )
    if daily and kind == "hourly":
        keep_daily(bucket, name)
    if manifest is not None:
        send_offsite(archive, manifest, started)
    return name


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("host_config", type=Path)
    parser.add_argument("--release-dir", type=Path, default=host.CURRENT_RELEASE)
    parser.add_argument("--kind", choices=("hourly", "prerelease"), default="hourly")
    parser.add_argument("--lock-fd", type=int)
    parser.add_argument("--unless-verified-within", type=int, metavar="SECONDS")
    parser.add_argument("--check-room", action="store_true")
    parser.add_argument("--allow-copy", action="store_true")
    options = parser.parse_args(arguments)
    if options.check_room:
        from deploy import frozen
        from deploy.release_record import admission_host, held_session

        machine = admission_host(options.host_config)
        if require_release_room(
            options.release_dir,
            restore=held_session(machine) is None,
            copy=options.allow_copy,
            pending=machine.frozen_backup.exists(),
        ) and not frozen.leftover_files(machine):
            print("frozen")
        return 0
    if options.unless_verified_within is not None:
        age = recent_backup_age(options.release_dir, options.unless_verified_within)
        if age is not None:
            print(f"The last verified backup is {age // 60:.0f} minutes old; no dump now.")
            return 0
    config = json.loads(options.host_config.read_text())
    bucket = config["backup_bucket"]
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]", bucket):
        raise ValueError("Invalid backup bucket.")
    # Read outside host_contract.load(), so a bad unrelated setting never stops hourly backups.
    daily = config.get("daily_backups", False)
    with tempfile.TemporaryDirectory(prefix="pyracast-backup-") as temporary:
        try:
            name = create_backup(
                options.release_dir,
                bucket,
                options.kind,
                Path(temporary),
                options.lock_fd,
                daily=daily is True,
            )
        except ReleaseLockNotHeldError:
            print(
                "Refused: a prerelease backup runs only inside a release, which passes the "
                "release lock it holds with --lock-fd. Nothing was dumped.",
                file=sys.stderr,
            )
            return REFUSED_EXIT_STATUS
        if not isinstance(daily, bool):
            report("pyracast_backup_setting_invalid", "ERROR", setting="daily_backups")
            # Only an hourly run reads the daily tier; failing a pre-release backup would stop
            # a release inside maintenance over a setting it does not use.
            if options.kind != "hourly":
                print(
                    f"WARNING: the daily_backups setting of {options.host_config} is neither "
                    "true nor false; the pre-release backup does not use it.",
                    file=sys.stderr,
                )
                return 0
            outcome = (
                "this run took no backup, and no daily copy is made until it is fixed"
                if name is None
                else "the hourly backup was kept, but no daily copy was made"
            )
            print(
                f"The daily_backups setting of {options.host_config} is neither true nor false; "
                f"{outcome}.",
                file=sys.stderr,
            )
            return 1
        if name is None:
            return SKIPPED_EXIT_STATUS
    return 0


def terminate(_signal: int, _frame: object) -> None:
    raise SystemExit(143)


def run(arguments: list[str] | None = None) -> int:
    # systemd stops a unit with SIGTERM; unwinding runs the temporary directory cleanup.
    signal.signal(signal.SIGTERM, terminate)
    try:
        return main(arguments)
    except SystemExit as stopped:
        if stopped.code == 143:
            report("pyracast_backup_failed", "ERROR", reason="terminated")
        raise
    except Exception as error:
        if isinstance(error, CapacityError):
            print(error, file=sys.stderr)
        report("pyracast_backup_failed", "ERROR")
        return 1


if __name__ == "__main__":
    raise SystemExit(run())
