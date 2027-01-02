import json
import os
import re
import signal
import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Any

import pytest

from deploy import backup, host, release_record, reset_database

COUNTS = {"django_migrations": 40, "plants_plant": 3}


class BackupHost:
    def __init__(self, root: Path) -> None:
        self.release = root / "release"
        self.release.mkdir()
        self.directory = root / "work"
        self.directory.mkdir()
        self.kept = root / "reset"
        self.blocked = root / "release-blocked"
        self.last_backup = root / "last-backup.json"
        self.boot_id = root / "boot_id"
        self.boot_id.write_text("boot-a\n")
        self.uptime = root / "uptime"
        self.uptime.write_text("5000.00 9000.00\n")
        self.granted = True
        self.held = False
        self.on_lock: Callable[[], None] = lambda: None
        self.waits: list[float] = []
        self.dumps: list[tuple[list[str], bool]] = []
        self.commands: list[list[str]] = []
        self.uploads: list[tuple[str, bool]] = []
        self.dump_error: BaseException | None = None
        self.events: list[tuple[str, str, dict[str, object]]] = []
        self.handlers: dict[int, Callable[[int, object], None]] = {}
        self.replaced: list[tuple[str, bool]] = []
        self.lock_holder: int | None = 9
        self.checked: list[int] = []

    @contextmanager
    def release_lock(self, wait_seconds: float) -> Iterator[bool]:
        self.waits.append(wait_seconds)
        if not self.granted:
            yield False
            return
        self.held = True
        self.on_lock()
        try:
            yield True
        finally:
            self.held = False

    def holds_release_lock(self, descriptor: int) -> bool:
        self.checked.append(descriptor)
        return descriptor == self.lock_holder

    def run(self, command: list[str], **_options: Any) -> subprocess.CompletedProcess[bytes]:
        self.commands.append(command)
        return subprocess.CompletedProcess(command, 0, b"", b"")

    def bounded_run(
        self, command: list[str], *, stdout: IO[bytes], stderr: IO[bytes], **_options: Any
    ) -> None:
        self.commands.append(command)
        self.dumps.append((command, self.held))
        if self.dump_error is not None:
            raise self.dump_error
        stdout.write(b"PGDMP")
        stderr.write(f"pyracast-counts {json.dumps(COUNTS)}\n".encode())

    def upload(self, _bucket: str, name: str, archive: Path) -> None:
        assert archive.read_bytes() == b"PGDMP"
        self.uploads.append((name, self.held))

    def report(self, event: str, severity: str, **details: object) -> None:
        self.events.append((event, severity, details))


@pytest.fixture
def backup_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> BackupHost:
    fake = BackupHost(tmp_path)
    monkeypatch.setattr(host, "RELEASE_BLOCKED", fake.blocked)
    monkeypatch.setattr(host, "LAST_BACKUP", fake.last_backup)
    monkeypatch.setattr(host, "RECOVERY_STATE", fake.kept)
    monkeypatch.setattr(host, "BOOT_ID", fake.boot_id)
    monkeypatch.setattr(host, "UPTIME", fake.uptime)
    monkeypatch.setattr(host, "release_lock", fake.release_lock)
    monkeypatch.setattr(host, "holds_release_lock", fake.holds_release_lock)
    monkeypatch.setattr(backup, "upload_backup", fake.upload)
    monkeypatch.setattr(backup, "report", fake.report)
    monkeypatch.setattr(backup, "bounded_run", fake.bounded_run)
    monkeypatch.setattr(subprocess, "run", fake.run)
    monkeypatch.setattr(signal, "signal", fake.handlers.__setitem__)
    replace = Path.replace

    def replace_watched(source: Path, target: Path) -> Path:
        fake.replaced.append((target.name, fake.held))
        return replace(source, target)

    monkeypatch.setattr(Path, "replace", replace_watched)
    return fake


def test_hourly_backup_holds_the_release_lock_until_the_pointer_names_its_upload(
    backup_host: BackupHost,
) -> None:
    name = backup.create_backup(
        backup_host.release, "private-backups", "hourly", backup_host.directory
    )

    assert backup_host.waits == [backup.HOURLY_LOCK_WAIT_SECONDS]
    assert [held for _, held in backup_host.dumps] == [True]
    assert backup_host.uploads == [(name, True)]
    assert backup_host.replaced[-1] == ("last-backup.json", True)
    assert all(held for _, held in backup_host.replaced)
    assert name is not None
    assert re.fullmatch(r"postgres/\d{4}/\d{2}/\d{2}/\d{8}T\d{6}Z-hourly-[0-9a-f]{32}\.dump", name)
    marker = json.loads(backup_host.last_backup.read_text())
    assert marker["object"] == name
    assert "largest_tables" not in marker
    assert isinstance(marker["dump_seconds"], float)
    ((event, severity, details),) = backup_host.events
    assert (event, severity) == ("pyracast_backup_succeeded", "INFO")
    assert details["object"] == name
    assert details["size"] == 5
    assert isinstance(details["duration_seconds"], float)


def test_hourly_backup_reports_a_skip_when_the_lock_stays_busy(
    backup_host: BackupHost,
) -> None:
    backup_host.granted = False

    assert (
        backup.create_backup(
            backup_host.release, "private-backups", "hourly", backup_host.directory
        )
        is None
    )
    assert backup_host.dumps == []
    assert backup_host.uploads == []
    assert not backup_host.last_backup.exists()
    assert backup_host.events == [
        ("pyracast_backup_skipped", "WARNING", {"reason": "lock_timeout"})
    ]


def test_hourly_backup_skips_a_release_that_began_while_it_waited(
    backup_host: BackupHost,
) -> None:
    backup_host.on_lock = backup_host.blocked.touch

    assert (
        backup.create_backup(
            backup_host.release, "private-backups", "hourly", backup_host.directory
        )
        is None
    )
    assert backup_host.dumps == []
    assert backup_host.events == [
        ("pyracast_backup_skipped", "WARNING", {"reason": "release_blocked"})
    ]


def test_hourly_backup_started_during_a_release_dumps_once_the_release_finishes(
    backup_host: BackupHost,
) -> None:
    backup_host.blocked.touch()
    backup_host.on_lock = backup_host.blocked.unlink

    name = backup.create_backup(
        backup_host.release, "private-backups", "hourly", backup_host.directory
    )

    assert name is not None
    assert [held for _, held in backup_host.dumps] == [True]
    assert [event for event, _, _ in backup_host.events] == ["pyracast_backup_succeeded"]


def test_prerelease_backup_after_an_hourly_one_leaves_the_pointer_on_the_prerelease_archive(
    backup_host: BackupHost,
) -> None:
    hourly = backup.create_backup(
        backup_host.release, "private-backups", "hourly", backup_host.directory
    )
    prerelease = backup.create_backup(
        backup_host.release, "private-backups", "prerelease", backup_host.directory, 9
    )

    assert hourly is not None
    assert prerelease is not None
    pointer = json.loads(backup_host.last_backup.read_text())
    assert pointer.keys() == {
        "object",
        "kind",
        "size",
        "dump_seconds",
        "counts",
        "mark",
    }
    assert pointer["object"] == prerelease
    assert pointer["kind"] == "prerelease"


@pytest.mark.parametrize("kind", ["hourly", "prerelease"])
def test_the_pointer_names_the_dump_its_counts_and_an_uptime_mark_but_no_wall_clock_time(
    backup_host: BackupHost, kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def slow_upload(bucket: str, name: str, archive: Path) -> None:
        backup_host.uptime.write_text("9000.00 9900.00")
        backup_host.upload(bucket, name, archive)

    monkeypatch.setattr(backup, "upload_backup", slow_upload)
    name = backup.create_backup(
        backup_host.release, "private-backups", kind, backup_host.directory, 9
    )

    pointer = json.loads(backup_host.last_backup.read_text())
    dump_seconds = pointer.pop("dump_seconds")
    assert isinstance(dump_seconds, float)
    assert pointer == {
        "object": name,
        "kind": kind,
        "size": 5,
        "counts": COUNTS,
        "mark": {"boot_id": "boot-a", "uptime_seconds": 5000.0},
    }


def test_prerelease_backup_records_its_object_in_the_release_directory(
    backup_host: BackupHost,
) -> None:
    name = backup.create_backup(
        backup_host.release, "private-backups", "prerelease", backup_host.directory, 9
    )

    record = backup_host.release / host.PRERELEASE_RECORD
    assert json.loads(record.read_text()) == {"object": name, "counts": COUNTS}
    assert [path.name for path in backup_host.release.iterdir()] == [record.name]


def test_prerelease_backup_keeps_its_dump_where_the_recovery_helper_looks(
    backup_host: BackupHost,
) -> None:
    name = backup.create_backup(
        backup_host.release, "private-backups", "prerelease", backup_host.directory, 9
    )

    assert name is not None
    kept = backup_host.kept / name.rsplit("/", 1)[-1]
    assert kept.read_bytes() == b"PGDMP"
    assert sorted(path.name for path in backup_host.kept.iterdir()) == [kept.name]
    assert list(backup_host.directory.iterdir()) == []


def test_a_prerelease_backup_keeps_no_daily_copy_inside_the_maintenance(
    backup_host: BackupHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    def copied(_bucket: str, _name: str) -> str:
        raise AssertionError("A maintenance never waits for the daily copy.")

    monkeypatch.setattr(backup, "copy_daily", copied)

    name = backup.create_backup(
        backup_host.release, "private-backups", "prerelease", backup_host.directory, 9, daily=True
    )

    assert name is not None
    assert [event for event, _, _ in backup_host.events] == ["pyracast_backup_succeeded"]


def test_an_hourly_dump_stays_in_its_temporary_directory(backup_host: BackupHost) -> None:
    backup.create_backup(backup_host.release, "private-backups", "hourly", backup_host.directory)

    assert not backup_host.kept.exists()


def test_a_prerelease_dump_that_cannot_be_kept_fails_before_anything_is_uploaded(
    backup_host: BackupHost,
) -> None:
    backup_host.kept.write_text("not a directory")

    with pytest.raises((FileExistsError, NotADirectoryError)):
        backup.create_backup(
            backup_host.release, "private-backups", "prerelease", backup_host.directory, 9
        )

    assert backup_host.uploads == []
    assert not backup_host.last_backup.exists()
    assert list(backup_host.release.iterdir()) == []


@pytest.mark.parametrize(("size", "docker"), [("100", ""), ("0", "/var/lib/docker")])
def test_a_missing_disk_or_database_measurement_refuses_the_release(
    backup_host: BackupHost,
    monkeypatch: pytest.MonkeyPatch,
    size: str,
    docker: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(command, 0, stdout=docker if "info" in command else size)

    monkeypatch.setattr(subprocess, "run", run)
    assert backup.run(["unused", "--check-room"]) == 1
    assert "Cannot establish" in capsys.readouterr().err
    assert backup_host.dumps == []
    assert backup_host.events == [("pyracast_backup_failed", "ERROR", {})]


def test_a_failed_dump_leaves_no_partial_or_recovery_point(backup_host: BackupHost) -> None:
    backup_host.dump_error = subprocess.CalledProcessError(3, ["psql"])
    with pytest.raises(subprocess.CalledProcessError):
        backup.create_backup(
            backup_host.release, "private-backups", "prerelease", backup_host.directory, 9
        )
    assert list(backup_host.kept.iterdir()) == []
    assert not backup_host.last_backup.exists()


@pytest.mark.parametrize("failure", [OSError("upload refused"), SystemExit(143)])
def test_unverified_upload_survives_cleanup_and_retries_under_its_original_name(
    backup_host: BackupHost, monkeypatch: pytest.MonkeyPatch, failure: BaseException
) -> None:
    helper = reset_database.Host(
        config=backup_host.release / "host.json",
        release=backup_host.release,
        bucket="private-backups",
        runtime_version="1",
        marker=backup_host.blocked,
        state=backup_host.kept,
    )

    def refused(bucket: str, name: str, archive: Path) -> None:
        backup_host.upload(bucket, name, archive)
        raise failure

    monkeypatch.setattr(backup, "upload_backup", refused)
    with pytest.raises(type(failure)):
        backup.create_backup(
            backup_host.release, "private-backups", "prerelease", backup_host.directory, 9
        )
    assert release_record.discard_unnamed(helper) == 0
    assert release_record.end(helper) == 0
    (pending,) = backup_host.kept.rglob("*.dump")
    assert pending.read_bytes() == b"PGDMP"
    assert not backup_host.last_backup.exists()
    assert not (backup_host.release / host.PRERELEASE_RECORD).exists()
    monkeypatch.setattr(backup, "upload_backup", backup_host.upload)
    backup.create_backup(backup_host.release, "private-backups", "hourly", backup_host.directory)
    assert not pending.exists()
    (original, _), (hourly, _), (retried, locked) = backup_host.uploads
    assert locked
    assert original == retried
    assert json.loads(backup_host.last_backup.read_text())["object"] == hourly


@pytest.mark.parametrize("fail_on", [1, 2])
def test_a_failed_file_or_directory_sync_stops_the_release_before_upload(
    backup_host: BackupHost, monkeypatch: pytest.MonkeyPatch, fail_on: int
) -> None:
    synced: list[os.stat_result] = []

    def fail(descriptor: int) -> None:
        if not synced:
            assert not list(backup_host.kept.glob("*-pending-*.dump"))
        synced.append(os.fstat(descriptor))
        if len(synced) == fail_on:
            raise OSError("cannot sync")

    monkeypatch.setattr(os, "fsync", fail)
    with pytest.raises(OSError, match="cannot sync"):
        backup.create_backup(
            backup_host.release, "private-backups", "prerelease", backup_host.directory, 9
        )
    if fail_on == 1:
        assert not list(backup_host.kept.iterdir())
        backup.retry_pending_upload("private-backups")
    else:
        (pending,) = backup_host.kept.glob("*-pending-*.dump")
        assert os.path.samestat(synced[0], pending.stat())
        assert os.path.samestat(synced[1], backup_host.kept.stat())
    assert backup_host.uploads == []
    assert not backup_host.last_backup.exists()


@pytest.mark.parametrize("failure", ["rename", "sync"])
def test_verified_upload_without_a_durable_recovery_name_never_authorizes_migration(
    backup_host: BackupHost, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    def uploaded(bucket: str, name: str, archive: Path) -> None:
        backup_host.upload(bucket, name, archive)

        def fail(*args: object) -> None:
            raise OSError("cannot publish")

        if failure == "rename":
            monkeypatch.setattr(Path, "replace", fail)
        else:
            monkeypatch.setattr(backup, "sync_directory", fail)

    monkeypatch.setattr(backup, "upload_backup", uploaded)
    with pytest.raises(OSError, match="cannot publish"):
        backup.create_backup(
            backup_host.release, "private-backups", "prerelease", backup_host.directory, 9
        )
    assert not backup_host.last_backup.exists()
    assert not (backup_host.release / host.PRERELEASE_RECORD).exists()
    assert not list(backup_host.kept.glob("*-prerelease-*"))


def test_a_pending_upload_failure_keeps_both_the_dump_and_new_hourly_backup(
    backup_host: BackupHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unavailable(bucket: str, name: str, archive: Path) -> None:
        if "-prerelease-" in name:
            raise OSError("unavailable")
        backup_host.upload(bucket, name, archive)

    monkeypatch.setattr(backup, "upload_backup", unavailable)
    with pytest.raises(OSError, match="unavailable"):
        backup.create_backup(
            backup_host.release, "private-backups", "prerelease", backup_host.directory, 9
        )
    hourly = backup.create_backup(
        backup_host.release, "private-backups", "hourly", backup_host.directory
    )
    (pending,) = backup_host.kept.glob("*.dump")
    assert pending.read_bytes() == b"PGDMP"
    assert json.loads(backup_host.last_backup.read_text())["object"] == hourly
    assert backup_host.events[0] == (
        "pyracast_backup_failed",
        "ERROR",
        {"reason": "pending_upload", "error": "OSError"},
    )


def test_hourly_backup_writes_no_release_record(backup_host: BackupHost) -> None:
    backup.create_backup(backup_host.release, "private-backups", "hourly", backup_host.directory)

    assert list(backup_host.release.iterdir()) == []


def test_prerelease_backup_never_waits_for_the_lock_its_installer_holds(
    backup_host: BackupHost,
) -> None:
    name = backup.create_backup(
        backup_host.release, "private-backups", "prerelease", backup_host.directory, 9
    )

    assert backup_host.waits == []
    assert backup_host.checked == [9]
    assert len(backup_host.dumps) == 1
    assert name is not None
    assert "-prerelease-" in name


@pytest.mark.parametrize("descriptor", [None, 7])
def test_prerelease_backup_refuses_unless_its_caller_holds_the_release_lock(
    backup_host: BackupHost, descriptor: int | None
) -> None:
    with pytest.raises(backup.ReleaseLockNotHeldError):
        backup.create_backup(
            backup_host.release, "private-backups", "prerelease", backup_host.directory, descriptor
        )

    assert backup_host.dumps == []
    assert backup_host.uploads == []
    assert not backup_host.last_backup.exists()
    assert list(backup_host.release.iterdir()) == []
    assert backup_host.events == []


@pytest.mark.parametrize("descriptor", [[], ["--lock-fd", "7"]])
def test_a_prerelease_run_outside_a_release_is_refused_and_changes_nothing(
    backup_host: BackupHost,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    descriptor: list[str],
) -> None:
    configuration = tmp_path / "host.json"
    configuration.write_text(json.dumps({"backup_bucket": "private-backups"}))

    status = backup.run(
        [
            str(configuration),
            "--release-dir",
            str(backup_host.release),
            *descriptor,
            "--kind",
            "prerelease",
        ]
    )

    assert status == 2
    assert capsys.readouterr().err == (
        "Refused: a prerelease backup runs only inside a release, which passes the release "
        "lock it holds with --lock-fd. Nothing was dumped.\n"
    )
    assert backup_host.dumps == []
    assert not backup_host.last_backup.exists()
    assert backup_host.events == []


def test_a_prerelease_run_under_the_release_lock_succeeds(
    backup_host: BackupHost, tmp_path: Path
) -> None:
    configuration = tmp_path / "host.json"
    configuration.write_text(json.dumps({"backup_bucket": "private-backups"}))
    arguments = [
        "--release-dir",
        str(backup_host.release),
        "--lock-fd",
        "9",
        "--kind",
        "prerelease",
    ]

    assert backup.run([str(configuration), *arguments]) == 0
    assert backup_host.checked == [9]
    assert (backup_host.release / host.PRERELEASE_RECORD).exists()


def test_dump_names_its_session_and_ends_it_when_the_dump_times_out(
    backup_host: BackupHost,
) -> None:
    backup_host.dump_error = subprocess.TimeoutExpired(["pg_dump"], backup.DUMP_TIMEOUT_SECONDS)

    with pytest.raises(subprocess.TimeoutExpired):
        backup.dump_database(backup_host.release, backup_host.directory / "database.dump")

    dump, terminate = backup_host.commands
    assert dump[dump.index("exec") : dump.index("postgres")] == [
        "exec",
        "-T",
        "--env",
        "PGAPPNAME=pyracast-backup",
    ]
    assert terminate[terminate.index("exec") + 2] == "postgres"
    assert "psql" in terminate
    assert any(
        "pg_terminate_backend" in argument and "'pyracast-backup'" in argument
        for argument in terminate
    )


def test_skipped_hourly_backup_exits_with_a_temporary_failure(
    backup_host: BackupHost, tmp_path: Path
) -> None:
    backup_host.granted = False
    configuration = tmp_path / "host.json"
    configuration.write_text(json.dumps({"backup_bucket": "private-backups"}))

    assert backup.run([str(configuration), "--release-dir", str(backup_host.release)]) == 75
    assert [event for event, _, _ in backup_host.events] == ["pyracast_backup_skipped"]


def test_successful_backup_exits_cleanly(backup_host: BackupHost, tmp_path: Path) -> None:
    configuration = tmp_path / "host.json"
    configuration.write_text(json.dumps({"backup_bucket": "private-backups"}))

    assert backup.run([str(configuration), "--release-dir", str(backup_host.release)]) == 0
    assert [event for event, _, _ in backup_host.events] == ["pyracast_backup_succeeded"]


def test_terminated_backup_reports_its_failure(
    backup_host: BackupHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupted(_arguments: list[str] | None) -> int:
        backup_host.handlers[signal.SIGTERM](signal.SIGTERM, None)
        return 0

    monkeypatch.setattr(backup, "main", interrupted)
    with pytest.raises(SystemExit) as stopped:
        backup.run([])
    assert stopped.value.code == 143
    assert backup_host.events == [("pyracast_backup_failed", "ERROR", {"reason": "terminated"})]


def test_unexpected_backup_failure_is_reported_without_its_detail(
    backup_host: BackupHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failed(_arguments: list[str] | None) -> int:
        raise RuntimeError("private-failure-detail")

    monkeypatch.setattr(backup, "main", failed)
    assert backup.run([]) == 1
    assert backup_host.events == [("pyracast_backup_failed", "ERROR", {})]


VALID = "postgres/2026/11/18/20261118T010203Z-prerelease-0123456789abcdef.dump"


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (json.dumps({"object": VALID, "counts": COUNTS}), (VALID, COUNTS)),
        (json.dumps({"object": VALID, "counts": {}}), (VALID, {})),
        (json.dumps({"object": VALID}), None),
        (json.dumps({"object": VALID, "counts": []}), None),
        (json.dumps({"object": VALID, "counts": {"x": "many"}}), None),
        (json.dumps({"object": VALID.replace("prerelease", "prereset"), "counts": {}}), None),
        (json.dumps({"object": VALID + "\n", "counts": {}}), None),
        (json.dumps({"object": "postgres/x-prerelease-\u0000.dump", "counts": {}}), None),
        (json.dumps({"object": "postgres/../x-prerelease-.dump", "counts": {}}), None),
        (json.dumps({"object": "postgres/./x-prerelease-.dump", "counts": {}}), None),
        (json.dumps({"object": "postgres/x-prerelease-.dump; touch /tmp/x", "counts": {}}), None),
        (json.dumps({"object": 123, "counts": {}}), None),
        (json.dumps({"object": ["postgres/x-prerelease-.dump"], "counts": {}}), None),
        (json.dumps({}), None),
        (json.dumps(["postgres/x-prerelease-.dump"]), None),
        ("not json", None),
        (None, None),
    ],
)
def test_the_release_record_yields_only_a_valid_pre_release_object_with_its_counts(
    tmp_path: Path, content: str | None, expected: tuple[str, dict[str, int]] | None
) -> None:
    record = tmp_path / host.PRERELEASE_RECORD
    if content is not None:
        record.write_text(content, encoding="utf-8")

    assert release_record.dumped_backup(record) == expected
