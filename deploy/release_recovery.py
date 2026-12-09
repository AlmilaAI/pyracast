# ruff: noqa: S603, S607 -- Fixed docker, python3 and systemctl executables with argument lists.
import argparse
import dataclasses
import hashlib
import json
import re
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import ExitStack
from enum import StrEnum
from functools import partial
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
from deploy.release_record import HELPER_MARKER, installer_revision, valid_session
from deploy.reset_database import Host, RefusedError, StartFailedError, print_safely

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
    PROMOTED = "promoted"
    START_FAILED = "start_failed"
    RESTART_INPUTS_UNAVAILABLE = "restart_inputs_unavailable"


@dataclasses.dataclass(frozen=True)
class Progress:
    """What the host attempted for one maintenance marker, boot and release in current."""

    marker: str
    boot_id: str
    release: str | None = None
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
            release=data.get("release"),
            attempts=data["attempts"],
            unit_starts=data["unit_starts"],
            phase=data["phase"],
        )
    except (OSError, ValueError, KeyError, TypeError):
        return None
    texts = (progress.marker, progress.boot_id)
    counts = (progress.attempts, progress.unit_starts)
    if (
        not all(isinstance(text, str) for text in texts)
        or not all(type(count) is int for count in counts)
        or not isinstance(progress.release, str | None)
    ):
        return None
    return progress if progress.phase in ("starting", "stopped", "done") else None


def progress_of(host: Host, marker: str, boot: str) -> Progress:
    # A record of another marker, boot or release, or one that cannot be read, counts no attempt:
    # a forward fix under the same marker never inherits the spent attempts of the release before.
    release = host.release.resolve().name
    progress = read_progress(host)
    if progress is None or (progress.marker, progress.boot_id, progress.release) != (
        marker,
        boot,
        release,
    ):
        return Progress(marker=marker, boot_id=boot, release=release)
    return progress


def save_progress(host: Host, progress: Progress) -> Progress:
    write_record(progress_path(host), dataclasses.asdict(progress))
    return progress


def unit_start_pending(host: Host, boot: str) -> Progress | None:
    progress = read_progress(host)
    if progress is None or progress.boot_id != boot or progress.phase != "starting":
        return None
    return progress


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
    # Only the attempt that recorded target moves current to it under the marker.
    promoted = session is not None and (
        session.target is not None
        and host.release.resolve().name == session.target != session.release
    )
    if session is not None and not promoted:
        return RecoveryState.MIGRATION_MAY_HAVE_STARTED
    try:
        changed = broker_changed(host, broker, marker)
    except UNREADABLE_EVIDENCE:
        return RecoveryState.UNREADABLE
    if changed:
        return RecoveryState.SUPPORT_CHANGED
    return RecoveryState.PROMOTED if promoted else RecoveryState.DATABASE_UNCHANGED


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


def retrying() -> None:
    # The next run retries; once the tries are spent it alarms attempts_spent.
    print_safely(
        f"Release recovery: {RecoveryState.START_FAILED.value}. The host retries; see 'A release "
        "that fails during maintenance' in the deployment guide.",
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


def install_units_of_current(host: Host) -> None:
    reset_database.step(f"Installing the units of the release in {host.release}")
    subprocess.run(
        ["bash", str(host.release / "deploy/install-units.sh"), "install", str(host.release)],
        check=True,
        timeout=600,
    )


@dataclasses.dataclass(frozen=True)
class Attempt:
    steps: tuple[Callable[[], object], ...]
    recorded_phase: Phase
    failed_phase: Phase | None
    revision: str | None
    recovered: RecoveryState
    outcome: str
    # Steps that stop and start nothing; starting is recorded after them, before the start.
    preparation: tuple[Callable[[], object], ...] = ()


def run_attempt(host: Host, progress: Progress, attempt: Attempt) -> int:
    """The caller holds the release lock."""
    try:
        progress = save_progress(
            host,
            dataclasses.replace(
                progress, attempts=progress.attempts + 1, phase=attempt.recorded_phase
            ),
        )
    except OSError as error:
        print_safely(reset_database.outcome("Recording the attempt", error), error=True)
        alarm(host, RecoveryState.UNREADABLE)
        return 0
    try:
        for step in attempt.preparation:
            step()
        if attempt.recorded_phase != "starting":
            try:
                progress = save_progress(host, dataclasses.replace(progress, phase="starting"))
            except OSError as error:
                print_safely(reset_database.outcome("Recording the start", error), error=True)
                alarm(host, RecoveryState.UNREADABLE)
                return 0
        for step in attempt.steps:
            step()
    except StartFailedError as error:
        try:
            reset_database.print_failed_start(host, "Release recovery", rerun(host), error)
        finally:
            reset_database.restore_signals(error.handlers, error.signals)
        # Only a cleanup that wrote the marker back and saw nothing running has stopped.
        if error.marker == "held" and error.running == set():
            record_phase(host, progress, "stopped")
        retrying()
        return 1
    except RefusedError as error:
        print_safely(f"Release recovery refused: {error}", error=True)
        record_phase(host, progress, "stopped")
        retrying()
        return 1
    except Exception as error:
        print_safely(reset_database.outcome("Release recovery", error), error=True)
        if attempt.failed_phase is not None:
            record_phase(host, progress, attempt.failed_phase)
        retrying()
        return 1
    record_phase(host, progress, "done")
    recovered(attempt.revision, attempt.recovered)
    print_safely(attempt.outcome, error=True)
    return 0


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
    return run_attempt(
        host,
        progress,
        Attempt(
            steps=(
                partial(reset_database.stop_application, host),
                partial(reset_database.start_support, host),
                partial(switch_runtime_of_current, host),
                partial(reset_database.serve_current_release, host),
            ),
            recorded_phase="starting",
            failed_phase=None,
            revision=revision,
            recovered=RecoveryState.DATABASE_UNCHANGED,
            outcome=(
                "Release recovery: the previous release serves again on its unchanged database; "
                "the marker is removed."
            ),
        ),
    )


def finish_promotion(host: Host, progress: Progress, revision: str) -> int:
    """The caller holds the release lock; the release in current was promoted and may serve.

    Nothing here stops it: a failure before its start records stopped, so a spent cap alarms.
    """
    return run_attempt(
        host,
        progress,
        Attempt(
            preparation=(
                partial(install_units_of_current, host),
                partial(reset_database.start_support_of_current, host),
            ),
            steps=(partial(reset_database.serve_current_release, host),),
            recorded_phase="stopped",
            failed_phase="stopped",
            revision=revision,
            recovered=RecoveryState.PROMOTED,
            outcome=(
                "Release recovery: the promoted release serves with its units installed; the "
                "marker is removed."
            ),
        ),
    )


def finish_maintenance(host: Host) -> int:
    """The installer's last step after a promotion; the caller holds the release lock.

    The record goes first, so the host's recovery starts the unit if this start fails.
    """
    try:
        progress = save_progress(
            host,
            Progress(
                marker=digest(host.marker.read_bytes()),
                boot_id=host_files.boot_clock()[0],
                release=host.release.resolve().name,
                phase="starting",
            ),
        )
        host.marker.unlink()
        reset_database.sync(host.marker.parent)
    except (OSError, subprocess.SubprocessError) as error:
        print_safely(reset_database.outcome("Ending the maintenance", error), error=True)
        return 1
    try:
        subprocess.run(["systemctl", "reset-failed", UNIT], check=True, timeout=60)
        subprocess.run(["systemctl", "start", UNIT], check=True, timeout=600)
    except (OSError, subprocess.SubprocessError):
        print_safely(
            f"{UNIT} did not start; the host's recovery starts it at its next run. See "
            f"journalctl -u {UNIT}.",
            error=True,
        )
        return 1
    record_phase(host, progress, "done")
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
    if state not in (RecoveryState.DATABASE_UNCHANGED, RecoveryState.PROMOTED):
        alarm(host, state)
        return 0
    progress = progress_of(host, digest(content), boot)
    if progress.attempts >= ATTEMPTS_PER_BOOT:
        if progress.phase == "starting":
            finish_unfinished_stop(host, progress)
        alarm(host, RecoveryState.ATTEMPTS_SPENT)
        return 0
    if state is RecoveryState.PROMOTED:
        # The release that moved current, not an earlier one of this maintenance the marker names.
        return finish_promotion(host, progress, host.release.resolve().name[:40])
    revision = installer_revision(content.decode(errors="replace").strip())
    return serve_previous_release(host, progress, revision)


def recover(host: Host, *, lock_held: bool = False) -> int:
    boot = host_files.boot_clock()[0]
    if not host.marker.exists() and unit_start_pending(host, boot) is None:
        return 0
    with ExitStack() as held:
        try:
            if not lock_held:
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
    parser.add_argument(
        "--lock-fd",
        type=int,
        metavar="N",
        help="work under the release lock the caller holds through descriptor N",
    )
    commands = parser.add_subparsers(dest="command")
    commands.add_parser(
        "opening-broker", help="record a broker image before it opens the broker data"
    ).add_argument("image")
    commands.add_parser("advice", help="print the recovery an operator may run")
    commands.add_parser(
        "finish-maintenance", help="end the maintenance of a promoted release (needs --lock-fd)"
    )
    options = parser.parse_args(arguments)
    if options.command == "finish-maintenance" and options.lock_fd is None:
        parser.error("finish-maintenance runs only under the release lock; pass --lock-fd N")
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
    if options.lock_fd is not None and not host_files.holds_release_lock(options.lock_fd):
        print_safely(
            f"The release lock is not held through descriptor {options.lock_fd}; nothing was "
            "changed.",
            error=True,
        )
        return 2
    if options.command == "finish-maintenance":
        return finish_maintenance(host)
    if options.command is None:
        return recover(host, lock_held=options.lock_fd is not None)
    return open_broker(host, options.image)


if __name__ == "__main__":
    raise SystemExit(main())
