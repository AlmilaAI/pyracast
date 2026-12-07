import hashlib
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import BinaryIO

import pytest

from deploy import backup, host, reset_database
from deploy import postgres_cutover as cutover
from deploy import postgres_upgrade as upgrade

COUNTS = {"django_migrations": 10, "plants_plant": 4}
IMAGE = "postgres@sha256:new"
OLD_IMAGE = "postgres@sha256:old"
BLOCK_FINGERPRINT = hashlib.sha256(b"").hexdigest()


def create_cluster(root: Path, directory: int, version: int | None = None) -> Path:
    data = root / str(directory) / "docker"
    data.mkdir(parents=True)
    (data / "PG_VERSION").write_text(str(version if version is not None else directory))
    return data


def checkpoint(root: Path, value: str) -> None:
    (root / cutover.WRITE_STATE).write_text(f"{value} {BLOCK_FINGERPRINT}")


@pytest.mark.parametrize(
    ("old", "new", "state", "previous", "blocked", "target", "outcome"),
    [
        (False, False, "", None, False, 19, "same"),
        (False, True, "", 19, False, 19, "same"),
        (True, False, "", 18, False, 19, "upgrade"),
        (True, False, "preparing", 18, False, 19, "upgrade"),
        (True, False, "preparing", 18, True, 19, "retry-upgrade"),
        (True, True, "preparing", 18, True, 19, "retry-upgrade"),
        (True, True, "accepted", 18, True, 19, "resume-19"),
        (True, True, "accepted", 19, True, 19, "resume-19"),
        (True, True, "accepted", 19, False, 19, "same"),
        (True, False, "", 18, False, 18, "same"),
        (True, False, "accepted", 18, True, 18, "!cannot replace"),
        (True, True, "accepted", 19, False, 18, "!cannot replace"),
        (True, True, "accepted", 18, False, 19, "!maintenance block"),
        (True, False, "accepted", 18, True, 19, "!cluster is missing"),
        (True, True, "", 18, False, 19, "!Both PostgreSQL directories"),
        (True, False, "", 18, True, 19, "!existing maintenance"),
        (True, False, "", None, False, 19, "!no current release"),
        (False, False, "", None, False, 20, "!Unsupported PostgreSQL"),
    ],
)
def test_cutover_plan(
    tmp_path: Path,
    old: bool,
    new: bool,
    state: str,
    previous: int | None,
    blocked: bool,
    target: int,
    outcome: str,
) -> None:
    if old:
        create_cluster(tmp_path, 18)
    if new:
        create_cluster(tmp_path, 19)
    if state:
        checkpoint(tmp_path, state)
    block = BLOCK_FINGERPRINT if blocked else ""
    if outcome.startswith("!"):
        with pytest.raises(ValueError, match=outcome[1:]):
            cutover.plan(tmp_path, target, previous, block)
    else:
        assert cutover.plan(tmp_path, target, previous, block) == outcome


@pytest.mark.parametrize("location", ["PG_VERSION", "data/PG_VERSION", "19/docker/PG_VERSION"])
def test_unknown_data_layout_is_never_initialized(tmp_path: Path, location: str) -> None:
    marker = tmp_path / location
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("16")
    with pytest.raises(ValueError, match=r"legacy directory layout|do not match"):
        cutover.plan(tmp_path, 19, None, "")


@pytest.mark.parametrize("error", ["", "interrupted", "wrong version"])
def test_stage_does_not_publish_an_invalid_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: str
) -> None:
    original = create_cluster(tmp_path, 18)

    @contextmanager
    def isolated(image: str, destination: Path) -> Iterator[str]:
        assert image == IMAGE
        assert destination.parent == tmp_path
        create_cluster(destination, 19, 18 if error == "wrong version" else 19)
        yield "candidate"

    def restore(
        container: str, bootstrap: Path, archive: Path, counts: dict[str, int], disk: Path
    ) -> None:
        assert (container, bootstrap, archive, counts, disk) == (
            "candidate",
            tmp_path / "bootstrap.sql",
            tmp_path / "dump",
            COUNTS,
            tmp_path,
        )
        assert not (tmp_path / "19").exists()
        if error == "interrupted":
            raise RuntimeError("restore interrupted")

    monkeypatch.setattr(upgrade, "stage_container", isolated)
    monkeypatch.setattr(upgrade, "restore_candidate", restore)
    synced: list[Path] = []
    monkeypatch.setattr(upgrade, "sync_directory", synced.append)
    inputs = (tmp_path, IMAGE, tmp_path / "bootstrap.sql", tmp_path / "dump", COUNTS)
    if error:
        with pytest.raises(
            (RuntimeError, ValueError), match=r"interrupted|does not contain PostgreSQL 19"
        ):
            upgrade.stage_cluster(*inputs)
        assert not (tmp_path / "19").exists()
        assert synced == []
    else:
        upgrade.stage_cluster(*inputs)
        assert upgrade.cluster_version(tmp_path / "19") == 19
        assert synced == [tmp_path]
        with pytest.raises(ValueError, match="destination already exists"):
            upgrade.stage_cluster(*inputs)
    assert (original / "PG_VERSION").read_text() == "18"
    assert list(tmp_path.glob(".pyracast-pg19-*")) == []


def test_stage_requires_the_existing_source_cluster(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="PostgreSQL 18 data directory"):
        upgrade.stage_cluster(
            tmp_path, IMAGE, tmp_path / "bootstrap.sql", tmp_path / "dump", COUNTS
        )


@pytest.mark.parametrize(("status", "removed"), [("0", True), ("137", True), ("137", False)])
def test_isolated_candidate_stops_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str, removed: bool
) -> None:
    commands: list[list[str]] = []

    def capture(command: list[str], *, timeout: int) -> str:
        commands.append(command)
        if command[1] == "inspect":
            return status
        if command[1] == "rm" and not removed:
            raise subprocess.CalledProcessError(1, command)
        return ""

    ready: list[str] = []

    monkeypatch.setattr(reset_database, "capture", capture)
    monkeypatch.setattr(reset_database, "wait_until_ready", ready.append)
    data = tmp_path / "scratch"
    data.mkdir()
    if status == "0":
        with upgrade.stage_container(IMAGE, data) as container:
            assert ready == [container]
    else:
        with (
            pytest.raises(RuntimeError, match="shut down cleanly"),
            upgrade.stage_container(IMAGE, data),
        ):
            pass
    chown, run, stop, inspect, remove = commands
    assert chown == ["chown", "70:70", str(data)]
    assert "--publish" not in run
    assert run[run.index("--network") + 1] == "none"
    assert run[run.index("--label") + 1] == upgrade.candidate_label(tmp_path)
    assert stop[-1] == inspect[-1] == remove[-1] == ready[0]


@pytest.mark.parametrize(
    ("server", "extensions", "rows", "failure"),
    [
        ("190000", "2", "django_migrations 10\nplants_plant 4\n", ""),
        ("180000", "2", "", "did not start PostgreSQL 19"),
        ("190000", "1", "", "extensions"),
        ("190000", "2", "django_migrations 10\nplants_plant 3\n", "row counts differ"),
    ],
)
def test_restore_validates_database_invariants(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    server: str,
    extensions: str,
    rows: str,
    failure: str,
) -> None:
    scripts: list[str] = []
    restores: list[list[str]] = []

    def capture(command: list[str], *, script: str = "", timeout: int = 30) -> str:
        if script:
            scripts.append(script)
        return {
            "SHOW server_version_num": server,
            upgrade.EXTENSION_CHECK: extensions,
            reset_database.COUNT_SQL: rows,
        }.get(command[-1], "")

    def restore(
        command: list[str], *, stdin: BinaryIO, stdout: int, stderr: int, timeout: int, disk: Path
    ) -> None:
        restores.append(command)
        assert stdin.read() == b"archive"
        assert (stdout, stderr, timeout, disk) == (
            subprocess.DEVNULL,
            subprocess.DEVNULL,
            upgrade.RESTORE_TIMEOUT,
            tmp_path,
        )

    monkeypatch.setattr(reset_database, "capture", capture)
    monkeypatch.setattr(backup, "bounded_run", restore)
    archive, bootstrap = tmp_path / "dump", tmp_path / "bootstrap.sql"
    archive.write_bytes(b"archive")
    bootstrap.write_text("SELECT 1;")
    if failure:
        with pytest.raises((RuntimeError, ValueError), match=failure):
            upgrade.restore_candidate("candidate", bootstrap, archive, COUNTS, tmp_path)
    else:
        upgrade.restore_candidate("candidate", bootstrap, archive, COUNTS, tmp_path)
    if server == "190000":
        assert restores[0][-2:] == ["--single-transaction", "--exit-on-error"]
        assert scripts == ["SELECT 1;", "SELECT 1;", reset_database.ROLE_CHECK_SQL]
    else:
        assert restores == []
        assert scripts == []


@pytest.fixture
def local_deployment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    release = tmp_path / "target"
    previous = tmp_path / "previous"
    data = tmp_path / "data"
    for directory in (release, previous, data):
        directory.mkdir()
    monkeypatch.setattr(host, "RELEASE_BLOCKED", tmp_path / "blocked")
    monkeypatch.setattr(host, "RECOVERY_STATE", tmp_path)
    monkeypatch.setattr(cutover, "sync_directory", lambda path: None)
    monkeypatch.setattr(cutover, "image_major", lambda image: 19 if image == IMAGE else 18)
    monkeypatch.setattr(
        cutover,
        "deployment_postgres",
        lambda directory: (data, IMAGE if directory == release else OLD_IMAGE),
    )
    return release, previous, data


def test_retries_do_not_inherit_postgresql_18_recovery(
    local_deployment: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    release, previous, data = local_deployment
    create_cluster(data, 18)
    held_session = host.RECOVERY_STATE / "session.json"
    held_session.touch()
    with pytest.raises(ValueError, match="existing database recovery session"):
        cutover.run("plan", release, IMAGE, previous)
    held_session.unlink()
    cutover.run("plan", release, IMAGE, previous)
    assert capsys.readouterr().out.strip() == "upgrade"
    host.RELEASE_BLOCKED.touch()
    cutover.run("begin", release, IMAGE, previous)
    assert cutover.read_checkpoint(data) == ("preparing", BLOCK_FINGERPRINT)
    create_cluster(data, 19)
    cutover.run("plan", release, IMAGE, previous)
    assert capsys.readouterr().out.strip() == "retry-upgrade"
    monkeypatch.setattr(cutover, "server_major", lambda query: 19)
    monkeypatch.setattr(reset_database, "capture", lambda command, *, timeout: "")
    cutover.run("accept", release, IMAGE, previous)
    assert cutover.read_checkpoint(data) == ("accepted", BLOCK_FINGERPRINT)
    with pytest.raises(ValueError, match="unpublished PostgreSQL 19 upgrade"):
        cutover.run("move-aside", release, IMAGE, previous)
    cutover.run("plan", release, IMAGE, previous)
    assert capsys.readouterr().out.strip() == "resume-19"
    cutover.run("plan", release, IMAGE, release)
    assert capsys.readouterr().out.strip() == "resume-19"
    host.RELEASE_BLOCKED.write_text("a later maintenance")
    cutover.run("plan", release, IMAGE, release)
    assert capsys.readouterr().out.strip() == "same"
    with pytest.raises(ValueError, match="matching maintenance block"):
        cutover.run("plan", release, IMAGE, previous)
    host.RELEASE_BLOCKED.unlink()
    cutover.run("plan", release, IMAGE, release)
    assert capsys.readouterr().out.strip() == "same"


@pytest.mark.parametrize(
    "services", ["api\npostgres\n", "dispatcher\n", "unexpected\n", "postgres\n", ""]
)
def test_only_an_unpublished_cluster_can_be_moved_aside_with_writers_stopped(
    local_deployment: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch, services: str
) -> None:
    release, _, data = local_deployment
    create_cluster(data, 18)
    create_cluster(data, 19)
    checkpoint(data, "preparing")
    host.RELEASE_BLOCKED.touch()
    commands: list[list[str]] = []

    def capture(command: list[str], *, timeout: int) -> str:
        commands.append(command)
        if command[:2] == ["docker", "ps"]:
            assert command[-1] == f"label={upgrade.candidate_label(data)}"
            return "fixture-id\n"
        return services if "--services" in command else ""

    monkeypatch.setattr(reset_database, "capture", capture)
    if services.startswith(("api", "dispatcher", "unexpected")):
        with pytest.raises(ValueError, match="stopped writers"):
            cutover.move_aside(release, data)
        assert (data / "19").is_dir()
    else:
        cutover.move_aside(release, data)
        assert not (data / "19").exists()
        assert len(list(data.glob("pg19-unpublished-*"))) == 1
        assert ["docker", "rm", "--force", "fixture-id"] in commands
        assert commands[-1][-4:] == ["stop", "-t", "120", "postgres"]
        cutover.move_aside(release, data)
    assert (data / "18").is_dir()
    assert "--all" in commands[0]
    assert "paused" in commands[0]
    assert "restarting" in commands[0]


@pytest.mark.parametrize(
    ("mount", "target", "kind", "expected"),
    [
        ("absolute", upgrade.POSTGRES_MOUNT, "bind", ""),
        ("absolute", "/elsewhere", "bind", "no single PostgreSQL data bind mount"),
        ("absolute", upgrade.POSTGRES_MOUNT, "volume", "no single PostgreSQL data bind mount"),
        ("relative", upgrade.POSTGRES_MOUNT, "bind", "not an absolute host path"),
    ],
)
def test_compose_must_bind_the_postgresql_data_in_release(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mount: str,
    target: str,
    kind: str,
    expected: str,
) -> None:
    def capture(command: list[str], *, timeout: int) -> str:
        assert command[-4:] == ["config", "--format", "json", "--no-env-resolution"]
        return json.dumps(
            {
                "services": {
                    "postgres": {
                        "image": IMAGE,
                        "volumes": [
                            {
                                "type": kind,
                                "source": str(tmp_path) if mount == "absolute" else "relative",
                                "target": target,
                            }
                        ],
                    }
                }
            }
        )

    monkeypatch.setattr(reset_database, "capture", capture)
    if expected:
        with pytest.raises(ValueError, match=expected):
            cutover.deployment_postgres(tmp_path)
    else:
        assert cutover.deployment_postgres(tmp_path) == (tmp_path.resolve(), IMAGE)


def test_major_reads_the_selected_image_binary(monkeypatch: pytest.MonkeyPatch) -> None:
    def capture(command: list[str], *, timeout: int) -> str:
        assert command == [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--entrypoint",
            "postgres",
            IMAGE,
            "--version",
        ]
        assert timeout == 60
        return "postgres (PostgreSQL) 19.0\n"

    monkeypatch.setattr(reset_database, "capture", capture)
    assert cutover.image_major(IMAGE) == 19


@pytest.mark.parametrize("server", [18, 19])
def test_verified_serving_version_must_agree_with_the_image(
    local_deployment: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch, server: int
) -> None:
    release, previous, _ = local_deployment

    def serving_major(arguments: list[str]) -> int:
        assert arguments[-5:] == ["ON_ERROR_STOP=1", "-U", "postgres", "-d", "pyracast"]
        assert "exec" in arguments
        return server

    monkeypatch.setattr(cutover, "server_major", serving_major)
    if server == 18:
        with pytest.raises(ValueError, match="major version does not match"):
            cutover.run("verify", release, IMAGE, previous)
    else:
        cutover.run("verify", release, IMAGE, previous)


@pytest.mark.parametrize(
    ("server", "size", "free", "failure"),
    [
        (18, "5", 80, ""),
        (19, "5", 80, "serving database is not PostgreSQL 18"),
        (18, "", 80, "Unexpected databases or roles"),
        (18, "50", 55, "lacks space"),
    ],
)
def test_source_is_the_running_18_database_and_fits_a_second_cluster(
    local_deployment: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    server: int,
    size: str,
    free: int,
    failure: str,
) -> None:
    release, previous, data = local_deployment
    monkeypatch.setattr(cutover, "server_major", lambda arguments: server)

    def capture(command: list[str], *, timeout: int) -> str:
        assert command[-2:] == ["-c", cutover.SOURCE_CHECK]
        return size

    monkeypatch.setattr(reset_database, "capture", capture)

    def disk_usage(path: Path) -> SimpleNamespace:
        assert path == data
        return SimpleNamespace(total=1_000, free=free)

    monkeypatch.setattr(shutil, "disk_usage", disk_usage)
    if failure:
        with pytest.raises((ValueError, backup.CapacityError), match=failure):
            cutover.run("source", release, IMAGE, previous)
    else:
        cutover.run("source", release, IMAGE, previous)


def test_stage_needs_maintenance_checkpoint_and_the_counted_local_archive(
    local_deployment: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    release, previous, data = local_deployment
    monkeypatch.setattr(reset_database, "capture", lambda command, *, timeout: "")
    with pytest.raises(ValueError, match="maintenance block and stopped writers"):
        cutover.run("ensure-stopped", release, IMAGE, previous)
    with pytest.raises(ValueError, match="pre-write PostgreSQL upgrade requires"):
        cutover.run("begin", release, IMAGE, previous)
    host.RELEASE_BLOCKED.touch()
    cutover.run("ensure-stopped", release, IMAGE, previous)
    with pytest.raises(ValueError, match="restore requires a pre-write"):
        cutover.run("stage", release, IMAGE, previous)
    cutover.run("begin", release, IMAGE, previous)
    record = release / host.PRERELEASE_RECORD
    name = "postgres/2026/12/01/20261201T100000Z-prerelease-01234.dump"
    with pytest.raises(ValueError, match="counted prerelease backup"):
        cutover.run("stage", release, IMAGE, previous)
    record.write_text(json.dumps({"object": name, "counts": {"plants_plant": 10}}))
    with pytest.raises(ValueError, match="counted prerelease backup"):
        cutover.run("stage", release, IMAGE, previous)
    record.write_text(json.dumps({"object": name, "counts": COUNTS}))
    with pytest.raises(ValueError, match="archive is not available"):
        cutover.run("stage", release, IMAGE, previous)
    archive = host.RECOVERY_STATE / name.rsplit("/", 1)[-1]
    archive.write_bytes(b"archive")

    def stage(root: Path, image: str, bootstrap: Path, dump: Path, counts: dict[str, int]) -> None:
        assert (root, image, bootstrap, dump, counts) == (
            data,
            IMAGE,
            release / "deploy/bootstrap.sql",
            archive,
            COUNTS,
        )

    monkeypatch.setattr(cutover, "stage_cluster", stage)
    cutover.run("stage", release, IMAGE, previous)


def test_staged_18_data_can_never_be_reused_as_the_19_service(
    local_deployment: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    release, previous, data = local_deployment
    host.RELEASE_BLOCKED.touch()
    with pytest.raises(ValueError, match="does not match the release configuration"):
        cutover.run("plan", release, OLD_IMAGE, previous)

    monkeypatch.setattr(
        cutover,
        "deployment_postgres",
        lambda directory: (data, IMAGE) if directory == release else (previous, OLD_IMAGE),
    )
    with pytest.raises(ValueError, match="change the existing PostgreSQL bind mount"):
        cutover.run("plan", release, IMAGE, previous)
    with pytest.raises(ValueError, match="checkpoint cannot advance"):
        cutover.run("accept", release, IMAGE, previous)
    checkpoint(data, "preparing")
    monkeypatch.setattr(cutover, "server_major", lambda query: 18)
    with pytest.raises(ValueError, match="checkpoint cannot advance"):
        cutover.run("accept", release, IMAGE, previous)
    with pytest.raises(ValueError, match="No PostgreSQL 18 data"):
        cutover.move_aside(release, data)
    create_cluster(data, 18)
    create_cluster(data, 19, 18)
    monkeypatch.setattr(reset_database, "capture", lambda command, *, timeout: "")
    with pytest.raises(ValueError, match="directory has an unexpected version"):
        cutover.move_aside(release, data)
    assert (data / "19/docker/PG_VERSION").read_text() == "18"
    checkpoint(data, "corrupt")
    with pytest.raises(ValueError, match="checkpoint is invalid"):
        cutover.read_checkpoint(data)
    (data / cutover.WRITE_STATE).write_text("preparing")
    with pytest.raises(ValueError, match="checkpoint is invalid"):
        cutover.read_checkpoint(data)


def test_main_requires_the_held_release_lock_and_handles_expected_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        sys, "argv", ["postgres_cutover.py", "plan", str(tmp_path), IMAGE, "--lock-fd", "9"]
    )
    monkeypatch.setattr(host, "holds_release_lock", lambda fd: False)
    with pytest.raises(SystemExit, match="2"):
        cutover.main()
    assert "requires the release lock" in capsys.readouterr().err
    monkeypatch.setattr(host, "holds_release_lock", lambda fd: fd == 9)

    def failed(action: str, release: Path, image: str, previous: Path | None) -> None:
        raise ValueError("invalid cluster boundary")

    monkeypatch.setattr(cutover, "run", failed)
    assert cutover.main() == 1
    assert "PostgreSQL upgrade plan failed: invalid cluster boundary" in capsys.readouterr().err

    def successful(action: str, release: Path, image: str, previous: Path | None) -> None:
        assert (action, release, image, previous) == ("plan", tmp_path, IMAGE, None)

    monkeypatch.setattr(cutover, "run", successful)
    assert cutover.main() == 0


def test_data_directory_and_its_checkpoint_must_not_follow_symbolic_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = create_cluster(tmp_path, 18)
    marker = data / "PG_VERSION"
    state = tmp_path / cutover.WRITE_STATE
    checkpoint(tmp_path, "preparing")
    monkeypatch.setattr(Path, "is_symlink", lambda path: path in {marker, state})
    with pytest.raises(ValueError, match="Unexpected symlink"):
        upgrade.cluster_version(tmp_path / "18")
    with pytest.raises(ValueError, match="checkpoint is a symlink"):
        cutover.read_checkpoint(tmp_path)


def test_terminal_publish_flushes_the_parent_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, Path | int]] = []

    def open_directory(path: Path, flags: int) -> int:
        assert flags == os.O_RDONLY
        calls.append(("open", path))
        return 9

    monkeypatch.setattr(os, "open", open_directory)
    monkeypatch.setattr(os, "fsync", lambda fd: calls.append(("fsync", fd)))
    monkeypatch.setattr(os, "close", lambda fd: calls.append(("close", fd)))
    upgrade.sync_directory(tmp_path)
    assert calls == [("open", tmp_path), ("fsync", 9), ("close", 9)]


def test_fresh_plan_ignores_an_unrelated_recovery_file(
    local_deployment: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    release, _, _ = local_deployment
    (host.RECOVERY_STATE / "session.json").touch()
    cutover.run("plan", release, IMAGE, None)
    assert capsys.readouterr().out.strip() == "same"


def test_a_foreign_maintenance_cannot_retry_or_roll_back_an_unpublished_cluster(
    local_deployment: tuple[Path, Path, Path],
) -> None:
    release, previous, data = local_deployment
    create_cluster(data, 18)
    create_cluster(data, 19)
    checkpoint(data, "preparing")
    host.RELEASE_BLOCKED.write_text("an unrelated maintenance")
    with pytest.raises(ValueError, match="existing maintenance"):
        cutover.run("plan", release, IMAGE, previous)
    with pytest.raises(ValueError, match="no unpublished PostgreSQL"):
        cutover.move_aside(release, data)
    assert (data / "19").exists()
