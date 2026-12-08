# ruff: noqa: S603, S607 -- Fixed docker, python3 and systemctl executables with argument lists.
import argparse
import dataclasses
import hashlib
import json
import re
import subprocess
import sys
import time
from contextlib import ExitStack
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deploy import (
    backup,
    operations_log,
    postgres_cutover,
    postgres_upgrade,
    release_record,
    reset_database,
)
from deploy import host as host_files
from deploy.reset_database import Host, RefusedError, Session, StartFailedError, print_safely

# The reset helper's marker is uuid4().hex; the installer's is {"revision", "started_at"}.
HELPER_MARKER = re.compile(r"[0-9a-f]{32}")
REVISION = re.compile(r"[0-9a-f]{40}")
# install-release.sh names a release directory <commit>-<image digest prefix>.
RELEASE_NAME = re.compile(r"[0-9a-f]{40}-[0-9a-f]{12}")
MARKER_DIGEST = re.compile(r"[0-9a-f]{64}")
UNREADABLE_EVIDENCE = (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError)
ATTEMPTS_PER_BOOT = 3
UNIT = "pyracast.service"

type Phase = Literal["starting", "stopped", "done"]


class RecoveryState(StrEnum):
    UNIT_START_UNFINISHED = "unit_start_unfinished"
    OPERATOR_MAINTENANCE = "operator_maintenance"
    UNRECOGNIZED_MARKER = "unrecognized_marker"
    UNREADABLE = "unreadable"
    POSTGRES_UPGRADE = "postgres_upgrade"
    MIGRATION_MAY_HAVE_STARTED = "migration_may_have_started"
    SUPPORT_CHANGED = "support_changed"
    ATTEMPTS_SPENT = "attempts_spent"
    DATABASE_UNCHANGED = "database_unchanged"
    START_FAILED = "start_failed"
    RESTART_INPUTS_UNAVAILABLE = "restart_inputs_unavailable"


@dataclasses.dataclass(frozen=True)
class Progress:
    """What the host attempted for one maintenance marker in one boot."""

    marker: str
    boot_id: str
    attempts: int = 0
    unit_starts: int = 0
    phase: Phase = "done"


def progress_path(host: Host) -> Path:
    return host.marker.with_name("release-recovery.json")


def broker_path(host: Host) -> Path:
    return host.marker.with_name("broker-opened.json")


def digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def write_record(path: Path, record: dict[str, object]) -> None:
    backup.write_atomically(path, json.dumps(record))
    postgres_upgrade.sync_directory(path.parent)


def read_progress(host: Host) -> Progress | None:
    try:
        data = json.loads(progress_path(host).read_text())
        progress = Progress(
            marker=data["marker"],
            boot_id=data["boot_id"],
            attempts=data["attempts"],
            unit_starts=data["unit_starts"],
            phase=data["phase"],
        )
    except (OSError, ValueError, KeyError, TypeError):
        return None
    texts = (progress.marker, progress.boot_id)
    counts = (progress.attempts, progress.unit_starts)
    if not all(isinstance(text, str) for text in texts) or not all(
        type(count) is int for count in counts
    ):
        return None
    return progress if progress.phase in ("starting", "stopped", "done") else None


def progress_of(host: Host, marker: str, boot: str) -> Progress:
    # A record of another marker or boot, or one that cannot be read, counts no attempt.
    progress = read_progress(host)
    if progress is None or (progress.marker, progress.boot_id) != (marker, boot):
        return Progress(marker=marker, boot_id=boot)
    return progress


def save_progress(host: Host, progress: Progress) -> Progress:
    write_record(progress_path(host), dataclasses.asdict(progress))
    return progress


def unit_start_pending(host: Host, boot: str) -> Progress | None:
    progress = read_progress(host)
    if progress is None or progress.boot_id != boot or progress.phase != "starting":
        return None
    return progress


def installer_revision(marker: str) -> str | None:
    try:
        record = json.loads(marker)
    except ValueError:
        return None
    if not isinstance(record, dict) or not isinstance(record.get("started_at"), str):
        return None
    revision = record.get("revision")
    return revision if isinstance(revision, str) and REVISION.fullmatch(revision) else None


def valid_session(host: Host) -> Session | None:
    session = release_record.held_session(host)
    if session is None:
        return None
    releases = host.release.resolve().parent
    if not (
        isinstance(session.marker, str)
        and session.replaced is True
        and type(session.restoring) is bool
        and isinstance(session.release, str)
        and RELEASE_NAME.fullmatch(session.release)
        and (releases / session.release).is_dir()
    ):
        raise ValueError("the session does not name a replaced database of a release directory")
    return session


def broker_record(host: Host) -> tuple[str, list[str]] | None:
    path = broker_path(host)
    if not path.exists():
        return None
    data = json.loads(path.read_text())
    marker, images = data["marker"], data["images"]
    if not isinstance(marker, str) or not MARKER_DIGEST.fullmatch(marker):
        raise ValueError("the broker record names no marker digest")
    if not isinstance(images, list):
        raise ValueError("the broker record lists no images")
    if not all(isinstance(image, str) for image in images):
        raise ValueError("the broker record lists an image that is not a reference")
    return marker, images


def broker_image(configuration: dict[str, Any]) -> str:
    broker = configuration["services"]["rabbitmq"]["image"]
    if not isinstance(broker, str):
        raise TypeError("the rabbitmq service names no image reference")
    return broker


def broker_changed(host: Host, image: str, marker: str) -> bool:
    # RabbitMQ does not guarantee downgrades: an image other than current's that opened the
    # broker data in this maintenance, or another broker container, keeps the previous release off.
    record = broker_record(host)
    if record is not None and record[0] == marker and any(item != image for item in record[1]):
        return True
    compose = reset_database.compose(host)
    containers = reset_database.capture([*compose, "ps", "--all", "--quiet", "rabbitmq"]).split()
    if not containers:
        return True
    running = {
        reset_database.capture(["docker", "inspect", "--format", "{{.Image}}", container]).strip()
        for container in containers
    }
    expected = reset_database.capture(["docker", "image", "inspect", "--format", "{{.Id}}", image])
    return running != {expected.strip()}


def assess(host: Host, content: bytes) -> RecoveryState:
    """The caller holds the release lock and found the marker with this content."""
    text = content.decode(errors="replace").strip()
    if not text or HELPER_MARKER.fullmatch(text):
        return RecoveryState.OPERATOR_MAINTENANCE
    if installer_revision(text) is None:
        return RecoveryState.UNRECOGNIZED_MARKER
    try:
        session = valid_session(host)
    except (OSError, ValueError, TypeError):
        return RecoveryState.UNREADABLE
    if session is not None and session.restoring:
        return RecoveryState.OPERATOR_MAINTENANCE
    marker = digest(content)
    try:
        configuration = postgres_cutover.deployment_configuration(host.release)
        root, _ = postgres_cutover.postgres_data(configuration)
        _, block = postgres_cutover.read_checkpoint(root)
        broker = broker_image(configuration)
    except UNREADABLE_EVIDENCE:
        return RecoveryState.UNREADABLE
    if block == marker:
        return RecoveryState.POSTGRES_UPGRADE
    if session is not None:
        return RecoveryState.MIGRATION_MAY_HAVE_STARTED
    try:
        changed = broker_changed(host, broker, marker)
    except UNREADABLE_EVIDENCE:
        return RecoveryState.UNREADABLE
    if changed:
        return RecoveryState.SUPPORT_CHANGED
    return RecoveryState.DATABASE_UNCHANGED


def advice(host: Host) -> str:
    """The recovery an operator may run for the maintenance a failed installer leaves."""
    try:
        configuration = postgres_cutover.deployment_configuration(host.release)
        marker = digest(host.marker.read_bytes())
        changed = broker_changed(host, broker_image(configuration), marker)
    except UNREADABLE_EVIDENCE as error:
        return (
            f"Which broker images opened the broker data in this maintenance cannot be read "
            f"({error}); run neither abort nor restore until {broker_path(host)} and the "
            "rabbitmq container are checked."
        )
    if changed:
        return (
            "A broker image other than the previous release's opened the broker data in this "
            "maintenance, and RabbitMQ does not guarantee downgrades: abort and restore would "
            "start the previous broker on that data. Release the same revision or a forward fix."
        )
    return release_record.recovery(host)


def alarm(host: Host, state: RecoveryState) -> None:
    began = host_files.release_blocked_since(host.marker)
    hours = 0.0 if began is None else round(max(time.time() - began, 0) / 3600, 1)
    operations_log.report("pyracast_release_blocked", "WARNING", hours=hours, recovery=state.value)
    print_safely(
        f"Release recovery: {state.value}. The site stays in maintenance; see 'A release that "
        "fails during maintenance' in the deployment guide.",
        error=True,
    )


def recovered(revision: str | None, state: RecoveryState) -> None:
    operations_log.report(
        "pyracast_release_recovered", "WARNING", revision=revision, recovery=state.value
    )


def stage_restart_inputs(host: Host) -> None:
    reset_database.write_runtime_secrets(host)
    subprocess.run(
        [*reset_database.compose(host), "config", "--quiet"],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )


def switch_runtime_of_current(host: Host) -> None:
    reset_database.step("Setting the runtime role's password to the configured runtime secret")
    secrets = host.environment / "releases" / host.release.resolve().name
    subprocess.run(
        [
            "python3",
            str(host.release / "deploy/bootstrap_database.py"),
            "switch-runtime",
            str(host.release),
            str(secrets),
        ],
        check=True,
        timeout=300,
    )


def record_phase(host: Host, progress: Progress, phase: Phase) -> None:
    # The outcome is reported even when the data disk cannot record it.
    try:
        save_progress(host, dataclasses.replace(progress, phase=phase))
    except OSError as error:
        print_safely(reset_database.outcome("Recording the recovery's outcome", error), error=True)


def rerun(host: Host) -> str:
    return f"python3 {host.release}/deploy/release_recovery.py {host.config}"


def serve_previous_release(host: Host, progress: Progress, revision: str | None) -> int:
    """The caller holds the release lock and assessed the database unchanged."""
    try:
        reset_database.require_unchanged_database(host)
    except RefusedError as error:
        print_safely(f"Release recovery refused: {error}", error=True)
        alarm(host, RecoveryState.RESTART_INPUTS_UNAVAILABLE)
        return 1
    try:
        stage_restart_inputs(host)
    except Exception as error:
        print_safely(reset_database.outcome("Staging the restart inputs", error), error=True)
        alarm(host, RecoveryState.RESTART_INPUTS_UNAVAILABLE)
        return 1
    try:
        progress = save_progress(
            host,
            dataclasses.replace(progress, attempts=progress.attempts + 1, phase="starting"),
        )
    except OSError as error:
        print_safely(reset_database.outcome("Recording the attempt", error), error=True)
        alarm(host, RecoveryState.UNREADABLE)
        return 0
    try:
        reset_database.stop_application(host)
        reset_database.start_support(host)
        switch_runtime_of_current(host)
        reset_database.serve_current_release(host)
    except StartFailedError as error:
        try:
            reset_database.print_failed_start(host, "Release recovery", rerun(host), error)
        finally:
            reset_database.restore_signals(error.handlers, error.signals)
        # Only a cleanup that wrote the marker back and saw nothing running has stopped.
        if error.marker == "held" and error.running == set():
            record_phase(host, progress, "stopped")
        alarm(host, RecoveryState.START_FAILED)
        return 1
    except RefusedError as error:
        print_safely(f"Release recovery refused: {error}", error=True)
        record_phase(host, progress, "stopped")
        alarm(host, RecoveryState.START_FAILED)
        return 1
    except Exception as error:
        print_safely(reset_database.outcome("Release recovery", error), error=True)
        alarm(host, RecoveryState.START_FAILED)
        return 1
    record_phase(host, progress, "done")
    recovered(revision, RecoveryState.DATABASE_UNCHANGED)
    print_safely(
        "Release recovery: the previous release serves again on its unchanged database; "
        "the marker is removed.",
        error=True,
    )
    return 0


def finish_unfinished_stop(host: Host, progress: Progress) -> None:
    """The last attempt was killed, or returned, before its stop was confirmed."""
    try:
        reset_database.stop_application(host)
        save_progress(host, dataclasses.replace(progress, phase="stopped"))
    except Exception as error:
        print_safely(reset_database.outcome("Stopping the application", error), error=True)


def finish_unit_start(host: Host, progress: Progress) -> int:
    """An attempt removed the marker and was killed before the unit started."""
    if progress.unit_starts >= ATTEMPTS_PER_BOOT:
        return 0
    active = subprocess.run(
        ["systemctl", "is-active", "--quiet", UNIT], check=False, timeout=60
    ).returncode
    if active == 0:
        save_progress(host, dataclasses.replace(progress, phase="done"))
        return 0
    progress = save_progress(
        host, dataclasses.replace(progress, unit_starts=progress.unit_starts + 1)
    )
    try:
        subprocess.run(["systemctl", "reset-failed", UNIT], check=True, timeout=60)
        subprocess.run(["systemctl", "start", UNIT], check=True, timeout=600)
    except (OSError, subprocess.SubprocessError):
        print_safely(
            f"Release recovery: unit_start_failed. {UNIT} did not start; see journalctl -u {UNIT}.",
            error=True,
        )
        return 1
    save_progress(host, dataclasses.replace(progress, phase="done"))
    recovered(None, RecoveryState.UNIT_START_UNFINISHED)
    print_safely(
        f"Release recovery: {UNIT} was not started after the marker was removed; "
        "it is started now.",
        error=True,
    )
    return 0


def recover_marker(host: Host, content: bytes, boot: str) -> int:
    state = assess(host, content)
    if state is RecoveryState.OPERATOR_MAINTENANCE:
        return 0
    if state is not RecoveryState.DATABASE_UNCHANGED:
        alarm(host, state)
        return 0
    progress = progress_of(host, digest(content), boot)
    if progress.attempts >= ATTEMPTS_PER_BOOT:
        if progress.phase == "starting":
            finish_unfinished_stop(host, progress)
        alarm(host, RecoveryState.ATTEMPTS_SPENT)
        return 0
    revision = installer_revision(content.decode(errors="replace").strip())
    return serve_previous_release(host, progress, revision)


def recover(host: Host) -> int:
    boot = host_files.boot_clock()[0]
    if not host.marker.exists() and unit_start_pending(host, boot) is None:
        return 0
    with ExitStack() as held:
        try:
            held.enter_context(reset_database.release_lock(host))
        except RefusedError:
            # A release, the reset helper, a backup or the watchdog is at work.
            return 0
        try:
            content = host.marker.read_bytes()
        except FileNotFoundError:
            pending = unit_start_pending(host, boot)
            return 0 if pending is None else finish_unit_start(host, pending)
        return recover_marker(host, content, boot)


def open_broker(host: Host, image: str) -> int:
    """The installer names each broker image before it starts it on the broker data."""
    path = broker_path(host)
    try:
        marker = digest(host.marker.read_bytes())
        record = broker_record(host)
        images = record[1] if record is not None and record[0] == marker else []
        if image not in images:
            write_record(path, {"marker": marker, "images": [*images, image]})
    except (OSError, ValueError, KeyError, TypeError) as error:
        print_safely(f"The broker image {image} was not recorded in {path}: {error}", error=True)
        return 1
    return 0


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Serve the previous release again after an interrupted release, or alarm."
    )
    parser.add_argument("host_config", type=Path)
    commands = parser.add_subparsers(dest="command")
    commands.add_parser(
        "opening-broker", help="record a broker image before it opens the broker data"
    ).add_argument("image")
    commands.add_parser("advice", help="print the recovery an operator may run")
    options = parser.parse_args(arguments)
    try:
        host = reset_database.load_host(options.host_config)
    except (OSError, ValueError, KeyError, TypeError) as error:
        print_safely(
            f"Cannot read the host configuration {options.host_config}: {error!r}", error=True
        )
        return 1
    if options.command == "advice":
        print_safely(advice(host))
        return 0
    return recover(host) if options.command is None else open_broker(host, options.image)


if __name__ == "__main__":
    raise SystemExit(main())
