import dataclasses
import hashlib
import importlib
import json
import os
import runpy
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from deploy import backup, frozen, operations_log, release_record, release_recovery, reset_database
from deploy import host as host_files
from deploy.reset_database import Host
from tests.support.reset_host import (
    APPLICATION,
    BROKER_CASES,
    CANDIDATE_BROKER,
    CURRENT_BROKER,
    EDGE,
    RELEASE_FORWARD,
    SERVICE_LABELS,
    START_UNIT,
    SUPPORT,
    BrokerContainer,
    FakeCommands,
    arrange_broker,
    broker_one_off,
    broker_step,
    missing_service_step,
    moved_step,
    record_broker_openings,
    secrets_call,
)
from tests.support.reset_host import commands_fixture as commands_fixture
from tests.support.reset_host import host_fixture as host_fixture

ROOT = Path(__file__).resolve().parents[1]
RECOVERY = ROOT / "deploy/release_recovery.py"
REVISION = "b" * 40
ARCHIVE = "postgres/2026/12/08/20261208T100000Z-prerelease-0123456789abcdef.dump"
PRERESET_ARCHIVE = "postgres/2026/12/08/20261208T090000Z-prereset-0123456789abcdef.dump"
OLDER_RELEASE = "c" * 40 + "-fedcba987654"
IS_ACTIVE = ["systemctl", "is-active", "--quiet", "pyracast.service"]


RETRYING = (
    "Release recovery: start_failed. The host retries; see 'A release that fails during "
    "maintenance' in the deployment guide."
)


def installer_marker(revision: str = REVISION, hours: float = 2) -> str:
    began = datetime.now(UTC) - timedelta(hours=hours)
    record = {"revision": revision, "started_at": began.strftime("%Y-%m-%dT%H:%M:%SZ")}
    return json.dumps(record) + "\n"


def sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


class Recovery:
    """The host after an interrupted release, as the recovery timer finds it."""

    def __init__(self, host: Host, commands: FakeCommands, boot_id: Path) -> None:
        self.host = host
        self.commands = commands
        self.boot_id = boot_id
        self.events: list[tuple[str, str, dict[str, object]]] = []
        self.synced: list[Path] = []

    def report(self, event: str, severity: str, **details: object) -> bool:
        self.events.append((event, severity, details))
        return True

    def module(self) -> dict[str, Any]:
        return runpy.run_path(str(RECOVERY), run_name="release_recovery")

    def run(self) -> int:
        return int(self.module()["recover"](self.host))

    def main(self, *arguments: str) -> int:
        return int(self.module()["main"]([str(self.host.config), *arguments]))

    @property
    def record_path(self) -> Path:
        return self.host.marker.with_name("release-recovery.json")

    @property
    def broker_record(self) -> Path:
        return self.host.marker.with_name("broker-opened.json")

    def marker_hash(self) -> str:
        return sha256(self.host.marker.read_bytes())

    def record(self) -> dict[str, Any]:
        recorded: dict[str, Any] = json.loads(self.record_path.read_text())
        return recorded

    def write_record(self, **fields: object) -> None:
        values = {
            "boot_id": "boot-a",
            "release": self.host.release.name,
            "attempts": 0,
            "unit_starts": 0,
            "phase": "done",
        }
        self.record_path.write_text(json.dumps(values | fields))

    def session(self, **changes: object) -> None:
        values = {
            "marker": self.host.marker.read_text().strip(),
            "object": ARCHIVE,
            "release": self.host.release.name,
            "replaced": True,
            "restoring": False,
        }
        self.host.state.mkdir(parents=True, exist_ok=True)
        self.host.session.write_text(json.dumps(values | changes))

    def blocked(self) -> list[dict[str, object]]:
        return [details for event, _, details in self.events if event == "pyracast_release_blocked"]

    def clear(self) -> None:
        self.commands.calls.clear()
        self.commands.locked.clear()
        self.events.clear()


@pytest.fixture
def recovery(
    host: Host, commands: FakeCommands, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Recovery:
    boot_id = tmp_path / "boot_id"
    boot_id.write_text("boot-a\n")
    uptime = tmp_path / "uptime"
    uptime.write_text("1000.00 0.00\n")
    monkeypatch.setattr(host_files, "BOOT_ID", boot_id)
    monkeypatch.setattr(host_files, "UPTIME", uptime)
    monkeypatch.setattr(sys, "path", list(sys.path))
    host.marker.parent.mkdir(parents=True, exist_ok=True)
    host.marker.write_text(installer_marker())
    # A kill during the drain leaves the servers running; a reboot empties /run.
    commands.running = {"api", "web"} | EDGE | SUPPORT
    (host.environment / "runtime.env").unlink()
    recovery = Recovery(host, commands, boot_id)
    monkeypatch.setattr(operations_log, "report", recovery.report)
    monkeypatch.setattr(backup, "sync_directory", recovery.synced.append)
    return recovery


def shown(calls: list[list[str]]) -> list[list[str]]:
    return [["curl", call[-1]] if call[0] == "curl" else call for call in calls]


SWEEP = [
    ["docker", "ps", "--all", "--quiet", "--filter", "label=pyracast.reset"],
    ["docker", "volume", "ls", "--quiet", "--filter", "label=pyracast.reset"],
]


def assessment(host: Host) -> list[list[str]]:
    return [*SWEEP, *broker_checks(host)]


def broker_checks(host: Host) -> list[list[str]]:
    compose = reset_database.compose(host)
    return [
        [*compose, "config", "--format", "json", "--no-env-resolution"],
        [*compose, "ps", "--all", "--quiet", "rabbitmq"],
        ["docker", "inspect", "rabbitmq-container"],
        ["docker", "image", "inspect", "--format", "{{.Id}}", CURRENT_BROKER],
    ]


def stop_order(host: Host) -> list[list[str]]:
    compose = reset_database.compose(host)
    return [
        [*compose, "stop", "-t", "660", "dispatcher"],
        [*compose, "stop", "-t", "660", "worker", "background", "links", "notifications"],
        [*compose, "stop", "-t", "30", "web"],
        [*compose, "stop", "-t", "100", "api"],
        reset_database.status_command(host),
    ]


def served(host: Host) -> list[list[str]]:
    compose = reset_database.compose(host)
    secrets = host.environment / "releases" / host.release.resolve().name
    return [
        secrets_call(host),
        [*compose, "config", "--quiet"],
        *stop_order(host),
        [*compose, "up", "--detach", "--wait", "--wait-timeout", "180", "postgres", "rabbitmq"],
        [
            "python3",
            str(host.release / "deploy/bootstrap_database.py"),
            "switch-runtime",
            str(host.release),
            str(secrets),
        ],
        [*compose, "run", "--rm", "--no-deps", "api", "pyracast", "migrate", "--check"],
        [*compose, "up", "--detach", "--wait", "--wait-timeout", "180"],
        ["curl", "https://example.com:8443/health/ready/"],
        ["sync", "-f", str(host.marker.parent)],
        *START_UNIT,
    ]


def changing(calls: list[list[str]]) -> list[list[str]]:
    changes = {"up", "stop", "psql", "pg_restore", "purge_queue", "switch-runtime"}
    return [call for call in calls if call[0] == "systemctl" or changes & set(call)]


def assert_served(recovery: Recovery, revision: str = REVISION) -> None:
    assert shown(recovery.commands.calls) == [*assessment(recovery.host), *served(recovery.host)]
    assert not recovery.host.marker.exists()
    assert recovery.events == [
        (
            "pyracast_release_recovered",
            "WARNING",
            {"revision": revision, "recovery": "database_unchanged"},
        )
    ]
    assert recovery.record()["phase"] == "done"
    assert set(recovery.synced) == {recovery.record_path.parent}


def test_a_release_interrupted_before_its_recovery_point_serves_the_previous_release_once(
    recovery: Recovery, capsys: pytest.CaptureFixture[str]
) -> None:
    host, commands = recovery.host, recovery.commands

    assert recovery.run() == 0

    assert_served(recovery)
    assert commands.calls.index(secrets_call(host)) < commands.index(" stop ")
    assert commands.running & APPLICATION == APPLICATION
    assert (
        f"Release recovery: release {host.release_name} serves again on its unchanged database; "
        "the marker is removed."
    ) in capsys.readouterr().err
    recovery.clear()

    assert recovery.run() == 0

    assert commands.calls == []
    assert recovery.events == []


def test_interrupted_verification_is_removed_before_restarting_the_site(
    recovery: Recovery, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands = recovery.commands

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        result = commands(command, **kwargs)
        if command in SWEEP:
            result.stdout = "orphan" if command == SWEEP[0] else "orphan-data"
        return result

    monkeypatch.setattr(subprocess, "run", run)
    assert recovery.run() == 0
    assert commands.calls[:4] == [
        SWEEP[0],
        ["docker", "rm", "--force", "orphan"],
        SWEEP[1],
        ["docker", "volume", "rm", "orphan-data"],
    ]
    assert not recovery.host.marker.exists()


def test_failed_cleanup_warns_but_does_not_prevent_reopening(
    recovery: Recovery, capsys: pytest.CaptureFixture[str]
) -> None:
    recovery.commands.fail = "label=pyracast.reset"
    assert recovery.run() == 0
    assert not recovery.host.marker.exists()
    assert "Cleaning up the verification database" in capsys.readouterr().err


def test_the_command_line_runs_the_recovery_with_the_host_configuration(
    recovery: Recovery, monkeypatch: pytest.MonkeyPatch
) -> None:
    configs: list[Path] = []

    def load_host(config: Path) -> Host:
        configs.append(config)
        return recovery.host

    monkeypatch.setattr(reset_database, "load_host", load_host)

    assert recovery.main() == 0

    assert configs == [recovery.host.config]
    assert_served(recovery)


def test_the_command_line_refuses_unknown_arguments(recovery: Recovery) -> None:
    with pytest.raises(SystemExit) as refused:
        recovery.main("forward")

    assert refused.value.code == 2
    assert recovery.commands.calls == []


@pytest.mark.parametrize(
    "config", [None, "not json", "{}", "[]"], ids=["missing", "not_json", "no_bucket", "list"]
)
@pytest.mark.parametrize(
    "command",
    [(), ("advice",), ("opening-broker", CANDIDATE_BROKER)],
    ids=["timer", "advice", "opening_broker"],
)
def test_a_host_configuration_that_cannot_be_read_changes_nothing_and_fails(
    recovery: Recovery,
    capsys: pytest.CaptureFixture[str],
    config: str | None,
    command: tuple[str, ...],
) -> None:
    if config is not None:
        recovery.host.config.write_text(config)
    marker = recovery.host.marker.read_bytes()

    assert recovery.main(*command) == 1

    assert recovery.commands.calls == []
    assert recovery.events == []
    assert recovery.host.marker.read_bytes() == marker
    assert not recovery.broker_record.exists()
    assert f"Cannot read the host configuration {recovery.host.config}: " in (
        capsys.readouterr().err
    )


def test_run_by_its_path_the_recovery_imports_the_helpers_of_its_own_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.delitem(sys.modules, "deploy.release_recovery", raising=False)
    path = list(sys.path)

    imported = importlib.import_module("deploy.release_recovery")

    assert sys.path == path
    assert imported.reset_database is reset_database

    runpy.run_path(str(RECOVERY), run_name="release_recovery")

    assert sys.path == [str(ROOT), *path]


def replaced_session(recovery: Recovery) -> None:
    recovery.session()


def replaced_session_after_promotion(recovery: Recovery) -> None:
    (recovery.host.release.parent / OLDER_RELEASE / "deploy").mkdir(parents=True)
    recovery.session(release=OLDER_RELEASE)


def broker_on_another_image(recovery: Recovery) -> None:
    recovery.commands.broker_containers = [BrokerContainer(CANDIDATE_BROKER)]


def broker_missing(recovery: Recovery) -> None:
    recovery.commands.broker_containers = []


def broker_opened_by_the_candidate(recovery: Recovery) -> None:
    images = [CANDIDATE_BROKER, CURRENT_BROKER]
    recovery.broker_record.write_text(
        json.dumps({"marker": recovery.marker_hash(), "images": images})
    )


def broker_opened_under_current_by_the_candidate(recovery: Recovery) -> None:
    record_broker_openings(
        recovery.host, CANDIDATE_BROKER, CURRENT_BROKER, release=recovery.host.release.name
    )


def broker_record_corrupt(recovery: Recovery) -> None:
    recovery.broker_record.write_text("not json")


def broker_record_of_a_malformed_marker(recovery: Recovery) -> None:
    recovery.broker_record.write_text(json.dumps({"marker": "bad", "images": [CANDIDATE_BROKER]}))


def broker_record_without_a_list(recovery: Recovery) -> None:
    record = {"marker": recovery.marker_hash(), "images": CURRENT_BROKER}
    recovery.broker_record.write_text(json.dumps(record))


def broker_record_naming_no_reference(recovery: Recovery) -> None:
    record = {"marker": recovery.marker_hash(), "images": [CURRENT_BROKER, 7]}
    recovery.broker_record.write_text(json.dumps(record))


def broker_service_without_an_image(recovery: Recovery) -> None:
    recovery.commands.broker_image = None


def session_corrupt(recovery: Recovery) -> None:
    recovery.session()
    recovery.host.session.write_text("{not json")


def session_without_marker(recovery: Recovery) -> None:
    recovery.session(marker=None)


def session_replaced_as_text(recovery: Recovery) -> None:
    recovery.session(replaced="true")


def session_without_release(recovery: Recovery) -> None:
    recovery.session(release=None)


def session_naming_no_release_directory(recovery: Recovery) -> None:
    (recovery.host.release.parent / "old").mkdir()
    recovery.session(release="old")


def session_unreplaced(recovery: Recovery) -> None:
    recovery.session(replaced=False)


def compose_config_fails(recovery: Recovery) -> None:
    recovery.commands.fail = "--no-env-resolution"


def marker_without_revision(recovery: Recovery) -> None:
    began = json.loads(recovery.host.marker.read_text())["started_at"]
    recovery.host.marker.write_text(json.dumps({"started_at": began}))


def marker_by_hand(recovery: Recovery) -> None:
    recovery.host.marker.write_text("stopped by hand for a disk check\n")


def marker_not_text(recovery: Recovery) -> None:
    recovery.host.marker.write_bytes(b"\xff\n")


def marker_of_json_not_a_record(recovery: Recovery) -> None:
    recovery.host.marker.write_text("[]\n")


def marker_with_a_start_that_is_not_text(recovery: Recovery) -> None:
    recovery.host.marker.write_text(json.dumps({"revision": REVISION, "started_at": 7}))


@pytest.mark.parametrize(
    ("state", "hours", "arrange"),
    [
        ("migration_may_have_started", 2.0, replaced_session),
        ("migration_may_have_started", 2.0, replaced_session_after_promotion),
        ("support_changed", 2.0, broker_on_another_image),
        ("support_changed", 2.0, broker_missing),
        ("support_changed", 2.0, broker_opened_by_the_candidate),
        ("support_changed", 2.0, broker_opened_under_current_by_the_candidate),
        ("unreadable", 2.0, broker_record_corrupt),
        ("unreadable", 2.0, broker_record_of_a_malformed_marker),
        ("unreadable", 2.0, broker_record_without_a_list),
        ("unreadable", 2.0, broker_record_naming_no_reference),
        ("unreadable", 2.0, broker_service_without_an_image),
        ("unreadable", 2.0, session_corrupt),
        ("unreadable", 2.0, session_without_marker),
        ("unreadable", 2.0, session_replaced_as_text),
        ("unreadable", 2.0, session_without_release),
        ("unreadable", 2.0, session_naming_no_release_directory),
        ("unreadable", 2.0, session_unreplaced),
        ("unreadable", 2.0, compose_config_fails),
        ("unrecognized_marker", 2.0, marker_without_revision),
        ("unrecognized_marker", 0.0, marker_by_hand),
        ("unrecognized_marker", 0.0, marker_not_text),
        ("unrecognized_marker", 0.0, marker_of_json_not_a_record),
        ("unrecognized_marker", 0.0, marker_with_a_start_that_is_not_text),
    ],
)
def test_every_state_the_host_must_not_fix_stays_untouched_and_alarms_at_once(
    recovery: Recovery,
    capsys: pytest.CaptureFixture[str],
    state: str,
    hours: float,
    arrange: Callable[[Recovery], None],
) -> None:
    arrange(recovery)
    marker = recovery.host.marker.read_bytes()

    assert recovery.run() == 0

    assert changing(recovery.commands.calls) == []
    assert recovery.host.marker.read_bytes() == marker
    assert recovery.events == [
        ("pyracast_release_blocked", "WARNING", {"hours": hours, "recovery": state})
    ]
    assert (
        f"Release recovery: {state}. The site stays in maintenance; see 'A release that fails "
        "during maintenance' in the deployment guide."
    ) in capsys.readouterr().err


def broker_record_of_an_earlier_block(recovery: Recovery) -> None:
    recovery.broker_record.write_text(
        json.dumps({"marker": sha256(b"an earlier block"), "images": [CANDIDATE_BROKER]})
    )


def test_the_broker_record_of_an_earlier_maintenance_does_not_block_the_recovery(
    recovery: Recovery,
) -> None:
    broker_record_of_an_earlier_block(recovery)

    assert recovery.run() == 0

    assert_served(recovery)


def after_prepare(recovery: Recovery) -> None:
    recovery.host.marker.write_text("3f2a9c0d4e5b6a7f8091a2b3c4d5e6f7")
    recovery.session(object=PRERESET_ARCHIVE, replaced=False)


def empty_marker(recovery: Recovery) -> None:
    recovery.host.marker.write_text("")


def interrupted_restore(recovery: Recovery) -> None:
    recovery.session(restoring=True)


@pytest.mark.parametrize("arrange", [after_prepare, empty_marker, interrupted_restore])
def test_an_operators_maintenance_is_never_touched_and_never_reported(
    recovery: Recovery, arrange: Callable[[Recovery], None]
) -> None:
    arrange(recovery)
    marker = recovery.host.marker.read_bytes()

    assert recovery.run() == 0

    assert recovery.commands.calls == SWEEP
    assert recovery.events == []
    assert recovery.host.marker.read_bytes() == marker


def test_a_recovery_that_finds_the_release_lock_held_does_nothing(
    recovery: Recovery, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(reset_database, "importlib", importlib)
    recovery.host.lock.parent.mkdir(parents=True, exist_ok=True)
    holder = subprocess.Popen(  # noqa: S603 -- The interpreter and its script are fixed.
        [
            sys.executable,
            "-c",
            "import fcntl, sys\n"
            "lock = open(sys.argv[1], 'a')\n"
            "fcntl.flock(lock, fcntl.LOCK_EX)\n"
            "print('locked', flush=True)\n"
            "sys.stdin.read()\n",
            str(recovery.host.lock),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline() == "locked\n"

        assert recovery.run() == 0
    finally:
        holder.communicate("", timeout=10)

    assert recovery.commands.calls == []
    assert recovery.events == []
    assert recovery.host.marker.exists()


def test_every_command_of_a_recovery_runs_under_the_release_lock(recovery: Recovery) -> None:
    assert recovery.run() == 0

    assert len(recovery.commands.locked) == len(recovery.commands.calls)
    assert all(recovery.commands.locked)
    assert recovery.commands.calls[-1] == ["systemctl", "start", "pyracast.service"]


def test_failed_starts_are_journal_lines_until_the_spent_attempts_alarm(
    recovery: Recovery, capsys: pytest.CaptureFixture[str]
) -> None:
    host, commands = recovery.host, recovery.commands
    commands.ready = False
    marker = host.marker.read_bytes()

    for attempt in (1, 2, 3):
        recovery.clear()
        capsys.readouterr()

        assert recovery.run() == 1

        assert host.marker.read_bytes() == marker
        assert commands.running & APPLICATION == set()
        assert recovery.blocked() == []
        assert RETRYING in capsys.readouterr().err
        assert recovery.record() == {
            "marker": sha256(marker),
            "boot_id": "boot-a",
            "release": host.release.name,
            "attempts": attempt,
            "unit_starts": 0,
            "phase": "stopped",
        }
    recovery.clear()

    assert recovery.run() == 0

    assert shown(commands.calls) == assessment(host)
    assert recovery.events == [
        ("pyracast_release_blocked", "WARNING", {"hours": 2.0, "recovery": "attempts_spent"})
    ]


@pytest.mark.parametrize("renewal", ["boot", "marker"])
def test_a_new_boot_or_a_new_block_earns_new_attempts(recovery: Recovery, renewal: str) -> None:
    host, commands = recovery.host, recovery.commands
    recovery.write_record(marker=recovery.marker_hash(), attempts=3, phase="stopped")
    if renewal == "boot":
        recovery.boot_id.write_text("boot-b\n")
    else:
        host.marker.write_text(installer_marker("d" * 40))

    assert recovery.run() == 0

    assert_served(recovery, REVISION if renewal == "boot" else "d" * 40)
    assert recovery.record()["attempts"] == 1
    assert commands.running & APPLICATION == APPLICATION


@pytest.mark.parametrize("attempts", ["3", 3.0, True])
def test_a_progress_record_whose_count_is_not_a_number_counts_no_attempt(
    recovery: Recovery, attempts: object
) -> None:
    recovery.write_record(marker=recovery.marker_hash(), attempts=attempts, phase="stopped")

    assert recovery.run() == 0

    assert_served(recovery)
    assert recovery.record()["attempts"] == 1


def test_a_recovery_killed_during_its_last_cleanup_is_stopped_once_by_the_next_run(
    recovery: Recovery,
) -> None:
    host, commands = recovery.host, recovery.commands
    recovery.write_record(marker=recovery.marker_hash(), attempts=3, phase="starting")
    commands.running = {"api"} | EDGE | SUPPORT

    assert recovery.run() == 0

    assert shown(commands.calls) == [*assessment(host), *stop_order(host)]
    assert commands.running & APPLICATION == set()
    assert recovery.record()["phase"] == "stopped"
    assert recovery.blocked() == [{"hours": 2.0, "recovery": "attempts_spent"}]
    recovery.clear()

    assert recovery.run() == 0

    assert shown(commands.calls) == assessment(host)
    assert recovery.blocked() == [{"hours": 2.0, "recovery": "attempts_spent"}]


def test_a_cleanup_whose_stop_failed_is_stopped_again_until_nothing_runs(
    recovery: Recovery, monkeypatch: pytest.MonkeyPatch
) -> None:
    host, commands = recovery.host, recovery.commands
    recovery.write_record(marker=recovery.marker_hash(), attempts=2, phase="stopped")

    def unready(_host: Host, attempts: int) -> bool:
        commands.fail = "stop -t 100 api"
        return False

    monkeypatch.setattr(reset_database, "site_ready", unready)

    assert recovery.run() == 1

    assert recovery.blocked() == []
    assert recovery.record()["attempts"] == 3
    assert recovery.record()["phase"] == "starting"
    assert "api" in commands.running

    for _ in range(2):
        recovery.clear()

        assert recovery.run() == 0

        assert shown(commands.calls) == [*assessment(host), *stop_order(host)[:4]]
        assert recovery.record()["phase"] == "starting"
        assert recovery.blocked() == [{"hours": 2.0, "recovery": "attempts_spent"}]
    commands.fail = None
    recovery.clear()

    assert recovery.run() == 0

    assert shown(commands.calls) == [*assessment(host), *stop_order(host)]
    assert recovery.record()["phase"] == "stopped"
    recovery.clear()

    assert recovery.run() == 0

    assert shown(commands.calls) == assessment(host)


def test_an_attempt_that_cannot_be_recorded_stops_nothing_and_alarms(recovery: Recovery) -> None:
    recovery.record_path.mkdir()
    marker = recovery.host.marker.read_bytes()

    assert recovery.run() == 0

    assert changing(recovery.commands.calls) == []
    assert recovery.host.marker.read_bytes() == marker
    assert recovery.blocked() == [{"hours": 2.0, "recovery": "unreadable"}]


@pytest.mark.parametrize(
    ("fault", "phase"),
    [("unservable", "stopped"), ("switch-runtime", "starting"), ("stop -t 660", "starting")],
)
def test_a_previous_release_that_does_not_start_keeps_the_marker_for_the_next_try(
    recovery: Recovery, fault: str, phase: str, capsys: pytest.CaptureFixture[str]
) -> None:
    if fault == "unservable":
        recovery.commands.unservable = True
    else:
        recovery.commands.fail = fault
    marker = recovery.host.marker.read_bytes()

    assert recovery.run() == 1

    assert recovery.host.marker.read_bytes() == marker
    assert recovery.blocked() == []
    assert RETRYING in capsys.readouterr().err
    assert (recovery.record()["attempts"], recovery.record()["phase"]) == (1, phase)


@pytest.mark.parametrize("ready", [False, True])
def test_an_outcome_that_cannot_be_recorded_is_still_reported(
    recovery: Recovery,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    ready: bool,
) -> None:
    recovery.commands.ready = ready
    write = backup.write_atomically
    saved: list[Path] = []

    def disk_full_after_the_attempt(path: Path, content: str) -> None:
        if path == recovery.record_path and saved:
            raise OSError(28, "No space left on device")
        saved.append(path)
        write(path, content)

    monkeypatch.setattr(backup, "write_atomically", disk_full_after_the_attempt)

    assert recovery.run() == (0 if ready else 1)

    assert (recovery.record()["attempts"], recovery.record()["phase"]) == (1, "starting")
    reported = (
        [("pyracast_release_recovered", {"revision": REVISION, "recovery": "database_unchanged"})]
        if ready
        else []
    )
    assert [(event, details) for event, _, details in recovery.events] == reported
    errors = capsys.readouterr().err
    assert "No space left on device" in errors
    assert (RETRYING in errors) is not ready


def unit_start_pending(recovery: Recovery) -> None:
    recovery.host.marker.unlink()
    recovery.write_record(marker=sha256(b"removed"), attempts=3, unit_starts=0, phase="starting")


def test_a_recovery_killed_after_removing_the_marker_starts_the_unit(
    recovery: Recovery, capsys: pytest.CaptureFixture[str]
) -> None:
    unit_start_pending(recovery)

    assert recovery.run() == 0

    assert recovery.commands.calls == [IS_ACTIVE, *START_UNIT]
    assert recovery.record()["phase"] == "done"
    assert recovery.record()["unit_starts"] == 1
    assert recovery.events == [
        (
            "pyracast_release_recovered",
            "WARNING",
            {"revision": None, "recovery": "unit_start_unfinished"},
        )
    ]
    assert (
        "Release recovery: pyracast.service was not started after the marker was removed; "
        "it is started now."
    ) in capsys.readouterr().err
    recovery.clear()

    assert recovery.run() == 0

    assert recovery.commands.calls == []
    assert recovery.events == []


def test_a_unit_that_already_started_is_marked_done_without_a_start_or_a_line(
    recovery: Recovery,
) -> None:
    unit_start_pending(recovery)
    recovery.commands.unit_active = True

    assert recovery.run() == 0

    assert recovery.commands.calls == [IS_ACTIVE]
    assert recovery.record()["phase"] == "done"
    assert recovery.events == []


@pytest.mark.parametrize("unit_starts", ["0", 0.5])
def test_a_removed_marker_with_an_unreadable_progress_record_starts_no_unit(
    recovery: Recovery, unit_starts: object
) -> None:
    recovery.host.marker.unlink()
    recovery.write_record(marker=sha256(b"removed"), unit_starts=unit_starts, phase="starting")

    assert recovery.run() == 0

    assert recovery.commands.calls == []
    assert recovery.events == []


def test_a_unit_that_does_not_start_is_tried_three_times_in_a_boot(
    recovery: Recovery, capsys: pytest.CaptureFixture[str]
) -> None:
    unit_start_pending(recovery)
    recovery.commands.fail = "systemctl start"

    for starts in (1, 2, 3):
        recovery.clear()

        assert recovery.run() == 1

        assert recovery.commands.calls == [IS_ACTIVE, *START_UNIT]
        assert recovery.record()["unit_starts"] == starts
        assert recovery.record()["phase"] == "starting"
        assert (
            "Release recovery: unit_start_failed. pyracast.service did not start; "
            "see journalctl -u pyracast.service."
        ) in capsys.readouterr().err
    recovery.clear()

    assert recovery.run() == 0

    assert recovery.commands.calls == []
    assert recovery.events == []


def test_the_recovery_reads_a_session_that_a_newer_installer_wrote(recovery: Recovery) -> None:
    (recovery.host.release.parent / OLDER_RELEASE).mkdir()
    recovery.session(target=OLDER_RELEASE, later={"field": 1})

    assert recovery.run() == 0

    assert changing(recovery.commands.calls) == []
    assert recovery.blocked() == [{"hours": 2.0, "recovery": "migration_may_have_started"}]
    assert recovery.host.marker.exists()


@pytest.mark.parametrize("failing", ["runtime_secrets.py", "config --quiet"])
def test_restart_inputs_are_staged_before_anything_stops(recovery: Recovery, failing: str) -> None:
    host, commands = recovery.host, recovery.commands
    commands.fail = failing
    marker = host.marker.read_bytes()

    assert recovery.run() == 1

    staged = served(host)[: 1 if failing == "runtime_secrets.py" else 2]
    assert shown(commands.calls) == [*assessment(host), *staged]
    assert not recovery.record_path.exists()
    assert host.marker.read_bytes() == marker
    assert commands.running & {"api", "web"} == {"api", "web"}
    assert recovery.events == [
        (
            "pyracast_release_blocked",
            "WARNING",
            {"hours": 2.0, "recovery": "restart_inputs_unavailable"},
        )
    ]
    commands.fail = None
    recovery.clear()

    assert recovery.run() == 0

    assert_served(recovery)


@pytest.mark.parametrize(
    ("change", "refusal"),
    [
        ("marker_removed", "does not exist; abort runs only during maintenance."),
        ("database_changed", "the database changed in this maintenance;"),
    ],
)
def test_a_last_check_that_refuses_the_restart_alarms_and_changes_nothing(
    recovery: Recovery,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    change: str,
    refusal: str,
) -> None:
    host, commands = recovery.host, recovery.commands
    last_assessed = assessment(host)[-1]

    # A writer outside the release lock changes the maintenance after the assessment.
    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        completed = commands(command, **kwargs)
        if command == last_assessed:
            if change == "marker_removed":
                host.marker.unlink()
            else:
                recovery.session()
        return completed

    monkeypatch.setattr(subprocess, "run", run)

    assert recovery.run() == 1

    # The refusal of a changed database reads the broker evidence again to name the next step.
    reread = broker_checks(host) if change == "database_changed" else []
    assert shown(commands.calls) == [*assessment(host), *reread]
    assert not recovery.record_path.exists()
    assert commands.running & {"api", "web"} == {"api", "web"}
    assert [details["recovery"] for details in recovery.blocked()] == ["restart_inputs_unavailable"]
    refused = [line for line in capsys.readouterr().err.splitlines() if refusal in line]
    assert len(refused) == 1
    assert refused[0].startswith("Release recovery refused: ")


def broker_record(recovery: Recovery) -> dict[str, Any]:
    record: dict[str, Any] = json.loads(recovery.broker_record.read_text())
    return record


def test_the_installer_records_each_broker_image_under_the_release_in_current(
    recovery: Recovery, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(reset_database, "load_host", lambda _config: recovery.host)

    for image in (CANDIDATE_BROKER, CURRENT_BROKER, CANDIDATE_BROKER):
        assert recovery.main("opening-broker", image) == 0

    assert broker_record(recovery) == {
        "marker": recovery.marker_hash(),
        "release": recovery.host.release.name,
        "images": [CANDIDATE_BROKER, CURRENT_BROKER],
    }
    assert recovery.commands.calls == []


def test_an_opening_after_current_moved_starts_the_record_of_that_release(
    recovery: Recovery, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(reset_database, "load_host", lambda _config: recovery.host)
    for image in (CANDIDATE_BROKER, CURRENT_BROKER):
        assert recovery.main("opening-broker", image) == 0
    moved = recovery.host.release.parent / ANOTHER_RELEASE
    moved.mkdir()
    monkeypatch.setattr(
        reset_database,
        "load_host",
        lambda _config: dataclasses.replace(recovery.host, release=moved),
    )

    assert recovery.main("opening-broker", CANDIDATE_BROKER) == 0

    assert broker_record(recovery) == {
        "marker": recovery.marker_hash(),
        "release": ANOTHER_RELEASE,
        "images": [CANDIDATE_BROKER],
    }


def test_a_first_installation_records_its_broker_for_every_release_and_the_next_one_opens(
    recovery: Recovery, monkeypatch: pytest.MonkeyPatch
) -> None:
    fresh = dataclasses.replace(recovery.host, release=recovery.host.release.parent / "current")
    monkeypatch.setattr(reset_database, "load_host", lambda _config: fresh)

    assert recovery.main("opening-broker", CANDIDATE_BROKER) == 0

    assert broker_record(recovery) == {
        "marker": recovery.marker_hash(),
        "images": [CANDIDATE_BROKER],
    }
    recovery.host.marker.write_text("next-maintenance\n")
    monkeypatch.setattr(reset_database, "load_host", lambda _config: recovery.host)

    assert recovery.main("opening-broker", CURRENT_BROKER) == 0

    assert broker_record(recovery) == {
        "marker": recovery.marker_hash(),
        "release": recovery.host.release.name,
        "images": [CURRENT_BROKER],
    }


def test_an_opening_without_a_release_in_current_keeps_every_image_of_its_maintenance(
    recovery: Recovery, monkeypatch: pytest.MonkeyPatch
) -> None:
    record_broker_openings(recovery.host, CURRENT_BROKER, release=recovery.host.release.name)
    fresh = dataclasses.replace(recovery.host, release=recovery.host.release.parent / "current")
    monkeypatch.setattr(reset_database, "load_host", lambda _config: fresh)

    assert recovery.main("opening-broker", CANDIDATE_BROKER) == 0

    assert broker_record(recovery) == {
        "marker": recovery.marker_hash(),
        "images": [CURRENT_BROKER, CANDIDATE_BROKER],
    }


@pytest.mark.parametrize(
    ("image", "images"),
    [
        (CURRENT_BROKER, [CANDIDATE_BROKER, CURRENT_BROKER]),
        (CANDIDATE_BROKER, [CANDIDATE_BROKER]),
    ],
)
def test_an_opening_carries_the_unkeyed_record_of_its_maintenance_into_a_keyed_one(
    recovery: Recovery, monkeypatch: pytest.MonkeyPatch, image: str, images: list[str]
) -> None:
    monkeypatch.setattr(reset_database, "load_host", lambda _config: recovery.host)
    record_broker_openings(recovery.host, CANDIDATE_BROKER)

    assert recovery.main("opening-broker", image) == 0

    assert broker_record(recovery) == {
        "marker": recovery.marker_hash(),
        "release": recovery.host.release.name,
        "images": images,
    }


def test_a_new_block_starts_a_new_broker_record(
    recovery: Recovery, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(reset_database, "load_host", lambda _config: recovery.host)
    broker_record_of_an_earlier_block(recovery)

    assert recovery.main("opening-broker", CURRENT_BROKER) == 0

    assert broker_record(recovery) == {
        "marker": recovery.marker_hash(),
        "release": recovery.host.release.name,
        "images": [CURRENT_BROKER],
    }


@pytest.mark.parametrize("fault", ["marker_missing", "record_unreadable"])
def test_the_broker_is_not_opened_when_its_image_cannot_be_recorded(
    recovery: Recovery, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    monkeypatch.setattr(reset_database, "load_host", lambda _config: recovery.host)
    if fault == "marker_missing":
        recovery.host.marker.unlink()
    else:
        broker_record_corrupt(recovery)
    before = recovery.broker_record.read_bytes() if recovery.broker_record.exists() else None

    assert recovery.main("opening-broker", CANDIDATE_BROKER) == 1

    after = recovery.broker_record.read_bytes() if recovery.broker_record.exists() else None
    assert after == before


def printed_recovery(
    recovery: Recovery, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> str:
    monkeypatch.setattr(reset_database, "load_host", lambda _config: recovery.host)
    assert recovery.main("advice") == 0
    assert changing(recovery.commands.calls) == []
    return capsys.readouterr().out


@pytest.mark.parametrize("session", [False, True])
@pytest.mark.parametrize("arrange", [broker_on_another_image, broker_opened_by_the_candidate])
def test_once_another_broker_opened_its_data_the_printed_recovery_is_a_release(
    recovery: Recovery,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    session: bool,
    arrange: Callable[[Recovery], None],
) -> None:
    if session:
        replaced_session(recovery)
    arrange(recovery)

    printed = printed_recovery(recovery, monkeypatch, capsys)

    assert "Release the same revision or a forward fix." in printed
    assert "reset_database.py" not in printed


@pytest.mark.parametrize("session", [False, True])
def test_with_the_broker_unchanged_the_printed_recovery_is_the_sessions(
    recovery: Recovery,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    session: bool,
) -> None:
    if session:
        replaced_session(recovery)
    command = f"restore --confirm {ARCHIVE}" if session else "abort"

    printed = printed_recovery(recovery, monkeypatch, capsys)

    assert recovery.host.command(command) in printed
    assert printed.count("reset_database.py") == 1


@pytest.mark.parametrize(
    "arrange",
    [
        broker_record_corrupt,
        broker_record_without_a_list,
        broker_record_naming_no_reference,
        broker_service_without_an_image,
        compose_config_fails,
    ],
)
def test_a_broker_history_that_cannot_be_read_prints_no_helper_command(
    recovery: Recovery,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    arrange: Callable[[Recovery], None],
) -> None:
    arrange(recovery)

    printed = printed_recovery(recovery, monkeypatch, capsys)

    assert "cannot be read" in printed
    assert "reset_database.py" not in printed


def only_a_one_off_broker(recovery: Recovery) -> None:
    recovery.commands.broker_containers = [broker_one_off(CURRENT_BROKER)]


def broker_without_the_one_off_label(recovery: Recovery) -> None:
    labels = {"com.docker.compose.service": "rabbitmq"}
    recovery.commands.broker_containers = [BrokerContainer(CURRENT_BROKER, labels)]


def broker_with_a_lowercase_one_off_label(recovery: Recovery) -> None:
    labels = SERVICE_LABELS | {"com.docker.compose.oneoff": "false"}
    recovery.commands.broker_containers = [BrokerContainer(CURRENT_BROKER, labels)]


def broker_of_another_service(recovery: Recovery) -> None:
    labels = SERVICE_LABELS | {"com.docker.compose.service": "rabbitmq-old"}
    recovery.commands.broker_containers = [BrokerContainer(CURRENT_BROKER, labels)]


@pytest.mark.parametrize(
    "arrange",
    [
        only_a_one_off_broker,
        broker_without_the_one_off_label,
        broker_with_a_lowercase_one_off_label,
        broker_of_another_service,
        broker_missing,
    ],
)
def test_without_a_labelled_broker_service_container_the_host_alarms_and_names_no_command(
    recovery: Recovery,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    arrange: Callable[[Recovery], None],
) -> None:
    arrange(recovery)
    marker = recovery.host.marker.read_bytes()

    assert recovery.run() == 0

    assert changing(recovery.commands.calls) == []
    assert recovery.host.marker.read_bytes() == marker
    assert recovery.blocked() == [{"hours": 2.0, "recovery": "support_changed"}]
    recovery.clear()
    capsys.readouterr()
    assert printed_recovery(recovery, monkeypatch, capsys) == (
        missing_service_step(recovery.host) + "\n"
    )


def test_a_one_off_on_another_image_beside_the_service_container_keeps_the_previous_broker_off(
    recovery: Recovery, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    recovery.commands.broker_containers = [
        BrokerContainer(CURRENT_BROKER),
        broker_one_off(CANDIDATE_BROKER),
    ]

    assert recovery.run() == 0

    assert changing(recovery.commands.calls) == []
    assert recovery.blocked() == [{"hours": 2.0, "recovery": "support_changed"}]
    capsys.readouterr()
    assert printed_recovery(recovery, monkeypatch, capsys) == RELEASE_FORWARD + "\n"


def test_a_one_off_on_currents_image_beside_the_service_container_leaves_the_broker_unchanged(
    recovery: Recovery,
) -> None:
    recovery.commands.broker_containers = [
        BrokerContainer(CURRENT_BROKER),
        broker_one_off(CURRENT_BROKER),
    ]

    assert recovery.run() == 0

    assert recovery.events == [
        (
            "pyracast_release_recovered",
            "WARNING",
            {"revision": REVISION, "recovery": "database_unchanged"},
        )
    ]
    assert not recovery.host.marker.exists()


@pytest.mark.parametrize("claimed", [True, False])
@pytest.mark.parametrize("case", BROKER_CASES)
def test_the_printed_recovery_names_only_the_step_the_broker_evidence_allows(
    recovery: Recovery,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: str,
    claimed: bool,
) -> None:
    recovery.session(restoring=claimed)
    arrange_broker(case, recovery.host, recovery.commands)

    printed = printed_recovery(recovery, monkeypatch, capsys)

    assert printed == broker_step(case, recovery.host, claimed=claimed) + "\n"


@pytest.mark.parametrize(
    "hung", ["ps --all --quiet rabbitmq", "docker inspect", "docker image inspect"]
)
def test_a_docker_that_does_not_answer_is_unreadable_broker_evidence_within_thirty_seconds(
    recovery: Recovery,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    hung: str,
) -> None:
    recovery.session()
    recovery.commands.hung = hung

    printed = printed_recovery(recovery, monkeypatch, capsys)

    assert printed.startswith("Which broker images opened the broker data in this maintenance")
    assert "timed out after 30 seconds" in printed
    assert "reset_database.py" not in printed


@pytest.mark.parametrize("quiet", [True, False])
def test_under_a_claim_with_the_broker_unchanged_the_printed_recovery_is_only_its_restore(
    recovery: Recovery,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    quiet: bool,
) -> None:
    recovery.session(restoring=True, quiet_since_dump=quiet)

    printed = printed_recovery(recovery, monkeypatch, capsys)

    restore = recovery.host.command(f"restore --confirm {ARCHIVE}")
    claimed = (
        f"An interrupted restore of {ARCHIVE} holds this maintenance, so no release is accepted. "
        f"Recover with: {restore}"
    )
    assert printed == (claimed if quiet else f"{claimed}\n{release_record.HOLD_ADVICE}") + "\n"


def test_a_restoring_session_that_does_not_say_replaced_is_still_recovered_by_its_restore(
    recovery: Recovery, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    recovery.session(restoring=True, replaced=False, quiet_since_dump=True)

    printed = printed_recovery(recovery, monkeypatch, capsys)

    restore = recovery.host.command(f"restore --confirm {ARCHIVE}")
    assert printed == (
        f"An interrupted restore of {ARCHIVE} holds this maintenance, so no release is accepted. "
        f"Recover with: {restore}\n"
    )


ANOTHER_RELEASE = "d" * 40 + "-0123456789ab"
LOCK_REFUSED = "The release lock is not held through descriptor 9; nothing was changed."


def promoted(recovery: Recovery, target: str | None = None) -> None:
    """The release in current was promoted over OLDER_RELEASE before its maintenance ended."""
    for name in (OLDER_RELEASE, ANOTHER_RELEASE):
        (recovery.host.release.parent / name).mkdir(exist_ok=True)
    recovery.session(release=OLDER_RELEASE, target=target or recovery.host.release.name)


@pytest.mark.parametrize("target", [None, ANOTHER_RELEASE])
def test_once_current_moved_the_printed_recovery_names_no_helper_command(
    recovery: Recovery,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    target: str | None,
) -> None:
    promoted(recovery, target)

    printed = printed_recovery(recovery, monkeypatch, capsys)

    assert printed == moved_step(recovery.host, OLDER_RELEASE, ARCHIVE) + "\n"


def units_installed(host: Host) -> list[str]:
    return ["bash", str(host.release / "deploy/install-units.sh"), "install", str(host.release)]


def finished(host: Host) -> list[list[str]]:
    compose = reset_database.compose(host)
    return [
        units_installed(host),
        secrets_call(host),
        [*compose, "up", "--detach", "--wait", "--wait-timeout", "180", "postgres", "rabbitmq"],
        [*compose, "run", "--rm", "--no-deps", "api", "pyracast", "migrate", "--check"],
        [*compose, "up", "--detach", "--wait", "--wait-timeout", "180"],
        ["curl", "https://example.com:8443/health/ready/"],
        ["sync", "-f", str(host.marker.parent)],
        *START_UNIT,
    ]


def stops(calls: list[list[str]]) -> list[list[str]]:
    return [call for call in calls if "stop" in call]


def test_a_promoted_release_whose_maintenance_was_interrupted_is_finished_once(
    recovery: Recovery, capsys: pytest.CaptureFixture[str]
) -> None:
    host, commands = recovery.host, recovery.commands
    promoted(recovery)

    assert recovery.run() == 0

    assert shown(commands.calls) == [*assessment(host), *finished(host)]
    assert not host.marker.exists()
    assert not host.session.exists()
    assert recovery.events == [
        (
            "pyracast_release_recovered",
            "WARNING",
            {"revision": host.release.name[:40], "recovery": "promoted"},
        )
    ]
    assert recovery.record()["phase"] == "done"
    assert "Release recovery: the promoted release serves" in capsys.readouterr().err
    recovery.clear()

    assert recovery.run() == 0

    assert commands.calls == []
    assert recovery.events == []


def test_the_promoted_event_names_the_release_that_moved_current_not_the_marker(
    recovery: Recovery,
) -> None:
    recovery.host.marker.write_text(installer_marker("9" * 40))
    promoted(recovery)

    assert recovery.run() == 0

    assert recovery.events[0][2] == {"revision": "a" * 40, "recovery": "promoted"}


def broker_opened_by_two_images(recovery: Recovery) -> None:
    promoted(recovery)
    images = [CANDIDATE_BROKER, CURRENT_BROKER]
    recovery.broker_record.write_text(
        json.dumps({"marker": recovery.marker_hash(), "images": images})
    )


def promoted_on_another_broker(recovery: Recovery) -> None:
    promoted(recovery)
    recovery.commands.broker_containers = [BrokerContainer(CANDIDATE_BROKER)]


def a_later_release_killed_in_its_migration(recovery: Recovery) -> None:
    promoted(recovery, target=ANOTHER_RELEASE)


def no_target(recovery: Recovery) -> None:
    promoted(recovery)
    recovery.session(release=OLDER_RELEASE)


def target_outside_the_releases(recovery: Recovery) -> None:
    promoted(recovery, target="5" * 40 + "-666666666666")


def target_not_a_release_name(recovery: Recovery) -> None:
    promoted(recovery, target="current")


def session_path_is_a_directory(recovery: Recovery) -> None:
    recovery.host.session.mkdir(parents=True)


@pytest.mark.parametrize(
    ("state", "arrange"),
    [
        ("support_changed", broker_opened_by_two_images),
        ("support_changed", promoted_on_another_broker),
        ("migration_may_have_started", a_later_release_killed_in_its_migration),
        ("migration_may_have_started", no_target),
        ("unreadable", target_outside_the_releases),
        ("unreadable", target_not_a_release_name),
        ("unreadable", session_path_is_a_directory),
    ],
)
def test_a_promotion_is_finished_only_for_the_release_that_moved_current(
    recovery: Recovery, state: str, arrange: Callable[[Recovery], None]
) -> None:
    arrange(recovery)
    marker = recovery.host.marker.read_bytes()

    assert recovery.run() == 0

    assert changing(recovery.commands.calls) == []
    assert recovery.host.marker.read_bytes() == marker
    assert recovery.blocked() == [{"hours": 2.0, "recovery": state}]


def promoted_after_current_opened_another_image(recovery: Recovery) -> None:
    promoted(recovery)
    record_broker_openings(recovery.host, CANDIDATE_BROKER, release=recovery.host.release.name)


def test_a_promotion_after_an_earlier_try_opened_the_broker_data_with_another_image_is_finished(
    recovery: Recovery,
) -> None:
    host = recovery.host
    promoted(recovery)
    record_broker_openings(host, CANDIDATE_BROKER, CURRENT_BROKER, release=OLDER_RELEASE)

    assert recovery.run() == 0

    assert recovery.events == [
        (
            "pyracast_release_recovered",
            "WARNING",
            {"revision": host.release.name[:40], "recovery": "promoted"},
        )
    ]
    assert shown(recovery.commands.calls) == [*assessment(host), *finished(host)]
    assert not host.marker.exists()


def test_an_image_that_opened_the_broker_data_since_current_moved_blocks_the_promotion(
    recovery: Recovery,
) -> None:
    promoted_after_current_opened_another_image(recovery)
    marker = recovery.host.marker.read_bytes()

    assert recovery.run() == 0

    assert changing(recovery.commands.calls) == []
    assert recovery.host.marker.read_bytes() == marker
    assert recovery.blocked() == [{"hours": 2.0, "recovery": "support_changed"}]


@pytest.mark.parametrize("release", [7, "", "../x"])
def test_a_broker_record_that_names_no_release_directory_is_unreadable_evidence(
    recovery: Recovery, release: object
) -> None:
    promoted(recovery)
    record_broker_openings(recovery.host, CURRENT_BROKER, release=release)
    marker = recovery.host.marker.read_bytes()

    assert recovery.run() == 0

    assert changing(recovery.commands.calls) == []
    assert recovery.host.marker.read_bytes() == marker
    assert recovery.blocked() == [{"hours": 2.0, "recovery": "unreadable"}]


def test_a_failed_unit_install_after_promotion_stops_nothing_and_counts_an_attempt(
    recovery: Recovery,
) -> None:
    host, commands = recovery.host, recovery.commands
    promoted(recovery)
    commands.fail = "install-units.sh"
    marker = host.marker.read_bytes()

    for attempt in (1, 2, 3):
        recovery.clear()

        assert recovery.run() == 1

        assert shown(commands.calls) == [*assessment(host), units_installed(host)]
        assert host.marker.read_bytes() == marker
        assert recovery.blocked() == []
        assert (recovery.record()["attempts"], recovery.record()["phase"]) == (attempt, "stopped")
    recovery.clear()

    assert recovery.run() == 0

    assert shown(commands.calls) == assessment(host)
    assert recovery.blocked() == [{"hours": 2.0, "recovery": "attempts_spent"}]


class PhaseWatch:
    """Reads the attempt record whenever a command matching a fragment runs."""

    def __init__(self, recovery: Recovery, monkeypatch: pytest.MonkeyPatch) -> None:
        self.recovery = recovery
        self.seen: list[tuple[str, int, str]] = []
        self.timeouts = False
        monkeypatch.setattr(subprocess, "run", self.run)

    def run(self, command: list[str], **options: Any) -> subprocess.CompletedProcess[Any]:
        joined = " ".join(command)
        for fragment in ("install-units.sh", "runtime_secrets.py", "postgres rabbitmq", "--check"):
            if fragment in joined:
                record = self.recovery.record()
                self.seen.append((fragment, record["attempts"], record["phase"]))
        result = self.recovery.commands(command, **options)
        if self.timeouts and "--check" in joined:
            raise subprocess.TimeoutExpired(command, 300)
        return result


@pytest.mark.parametrize("failing", ["runtime_secrets.py", "postgres rabbitmq", "migrate --check"])
def test_the_cap_never_stops_a_promoted_release_that_serves(
    recovery: Recovery, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    host, commands = recovery.host, recovery.commands
    promoted(recovery)
    serving = set(commands.running)
    watch = PhaseWatch(recovery, monkeypatch)
    if failing == "migrate --check":
        watch.timeouts = True
    else:
        commands.fail = failing

    for attempt in (1, 2, 3):
        recovery.clear()
        watch.seen.clear()

        assert recovery.run() == 1

        assert recovery.blocked() == []
        assert (recovery.record()["attempts"], recovery.record()["phase"]) == (attempt, "stopped")
        before_the_start = [seen for seen in watch.seen if seen[0] != "--check"]
        assert {phase for _, _, phase in before_the_start} == {"stopped"}
        assert {count for _, count, _ in watch.seen} == {attempt}
        assert [phase for fragment, _, phase in watch.seen if fragment == "--check"] == (
            ["starting"] if failing == "migrate --check" else []
        )
    recovery.clear()

    assert recovery.run() == 0

    assert stops(commands.calls) == []
    assert recovery.blocked() == [{"hours": 2.0, "recovery": "attempts_spent"}]
    assert commands.running == serving
    assert host.marker.exists()


def test_a_promotion_whose_start_cannot_be_recorded_starts_nothing(
    recovery: Recovery, monkeypatch: pytest.MonkeyPatch
) -> None:
    host, commands = recovery.host, recovery.commands
    promoted(recovery)
    write = backup.write_atomically

    def refuse_starting(path: Path, content: str) -> None:
        if path == recovery.record_path and '"starting"' in content:
            raise OSError(28, "No space left on device")
        write(path, content)

    monkeypatch.setattr(backup, "write_atomically", refuse_starting)

    assert recovery.run() == 0

    assert recovery.blocked() == [{"hours": 2.0, "recovery": "unreadable"}]
    assert (recovery.record()["attempts"], recovery.record()["phase"]) == (1, "stopped")
    assert [call for call in commands.calls if "up" in call and call[-1] == "180"] == []
    assert host.marker.exists()


def test_a_promotion_whose_start_failed_with_containers_running_is_stopped_at_the_cap(
    recovery: Recovery,
) -> None:
    host, commands = recovery.host, recovery.commands
    promoted(recovery)
    commands.ready = False
    commands.stuck = {"api"}

    for attempt in (1, 2, 3):
        recovery.clear()

        assert recovery.run() == 1

        assert (recovery.record()["attempts"], recovery.record()["phase"]) == (attempt, "starting")
    commands.stuck = set()
    recovery.clear()

    assert recovery.run() == 0

    assert shown(commands.calls) == [*assessment(host), *stop_order(host)]
    assert recovery.record()["phase"] == "stopped"
    assert recovery.blocked() == [{"hours": 2.0, "recovery": "attempts_spent"}]


def test_a_later_attempt_that_fails_before_its_start_ends_an_earlier_pending_stop(
    recovery: Recovery,
) -> None:
    commands = recovery.commands
    promoted(recovery)
    commands.ready = False
    commands.stuck = {"api"}

    assert recovery.run() == 1

    assert recovery.record()["phase"] == "starting"
    commands.ready = True
    commands.fail = "install-units.sh"
    for _ in range(2):
        recovery.clear()

        assert recovery.run() == 1

        assert recovery.record()["phase"] == "stopped"
    recovery.clear()

    assert recovery.run() == 0

    assert stops(commands.calls) == []
    assert recovery.blocked() == [{"hours": 2.0, "recovery": "attempts_spent"}]


@pytest.mark.parametrize("named", [True, False])
def test_a_spent_record_of_another_release_does_not_count_against_the_promotion(
    recovery: Recovery, named: bool
) -> None:
    host, commands = recovery.host, recovery.commands
    promoted(recovery)
    recovery.write_record(
        marker=recovery.marker_hash(), attempts=3, phase="starting", release=OLDER_RELEASE
    )
    if not named:
        record = recovery.record()
        del record["release"]
        recovery.record_path.write_text(json.dumps(record))

    assert recovery.run() == 0

    assert shown(commands.calls) == [*assessment(host), *finished(host)]
    assert recovery.events[0][2] == {"revision": host.release.name[:40], "recovery": "promoted"}
    assert (recovery.record()["attempts"], recovery.record()["release"]) == (1, host.release.name)


def test_a_recovery_with_a_lock_descriptor_that_does_not_hold_the_lock_does_nothing(
    recovery: Recovery, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(reset_database, "load_host", lambda config: recovery.host)
    monkeypatch.setattr(host_files, "holds_release_lock", lambda descriptor: False)
    promoted(recovery)

    assert recovery.main("--lock-fd", "9") == 2
    assert recovery.main("--lock-fd", "9", "finish-maintenance") == 2

    assert recovery.commands.calls == []
    assert recovery.events == []
    assert recovery.host.marker.exists()
    assert capsys.readouterr().err == f"{LOCK_REFUSED}\n{LOCK_REFUSED}\n"


def test_a_recovery_under_the_installers_lock_finishes_the_promotion_without_taking_it(
    recovery: Recovery, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(reset_database, "load_host", lambda config: recovery.host)
    held: list[int] = []

    def holds(descriptor: int) -> bool:
        held.append(descriptor)
        return True

    monkeypatch.setattr(host_files, "holds_release_lock", holds)
    promoted(recovery)

    assert recovery.main("--lock-fd", "9") == 0

    assert held == [9]
    assert not any(recovery.commands.locked)
    assert shown(recovery.commands.calls) == [*assessment(recovery.host), *finished(recovery.host)]


class Finish:
    """finish-maintenance as the installer runs it after the promotion, under its lock."""

    def __init__(self, recovery: Recovery, monkeypatch: pytest.MonkeyPatch) -> None:
        self.recovery = recovery
        self.at_unlink: list[dict[str, Any]] = []
        monkeypatch.setattr(reset_database, "load_host", lambda config: recovery.host)
        monkeypatch.setattr(host_files, "holds_release_lock", lambda descriptor: True)
        unlink = Path.unlink

        def watched(path: Path, missing_ok: bool = False) -> None:
            if path == recovery.host.marker:
                self.at_unlink.append(recovery.record())
            unlink(path, missing_ok=missing_ok)

        monkeypatch.setattr(Path, "unlink", watched)

    def run(self) -> int:
        return self.recovery.main("--lock-fd", "9", "finish-maintenance")


def test_finishing_the_maintenance_records_the_unit_start_before_the_marker_goes(
    recovery: Recovery, monkeypatch: pytest.MonkeyPatch
) -> None:
    host, commands = recovery.host, recovery.commands
    finish = Finish(recovery, monkeypatch)
    marker = recovery.marker_hash()

    assert finish.run() == 0

    assert finish.at_unlink == [
        {
            "marker": marker,
            "boot_id": "boot-a",
            "release": host.release.name,
            "attempts": 0,
            "unit_starts": 0,
            "phase": "starting",
        }
    ]
    assert commands.calls == [["sync", "-f", str(host.marker.parent)], *START_UNIT]
    assert not host.marker.exists()
    assert recovery.record()["phase"] == "done"
    assert recovery.events == []


def test_a_unit_start_that_fails_after_the_marker_went_is_left_to_the_host(
    recovery: Recovery, monkeypatch: pytest.MonkeyPatch
) -> None:
    finish = Finish(recovery, monkeypatch)
    recovery.commands.fail = "systemctl start"

    assert finish.run() == 1

    assert not recovery.host.marker.exists()
    assert recovery.record()["phase"] == "starting"
    recovery.commands.fail = None
    recovery.clear()

    assert recovery.run() == 0

    assert recovery.commands.calls == [IS_ACTIVE, *START_UNIT]
    assert recovery.events == [
        (
            "pyracast_release_recovered",
            "WARNING",
            {"revision": None, "recovery": "unit_start_unfinished"},
        )
    ]


def test_a_finished_maintenance_whose_outcome_cannot_be_recorded_still_succeeds(
    recovery: Recovery, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    finish = Finish(recovery, monkeypatch)
    write = backup.write_atomically

    def refuse_done(path: Path, content: str) -> None:
        if '"done"' in content:
            raise OSError(28, "No space left on device")
        write(path, content)

    monkeypatch.setattr(backup, "write_atomically", refuse_done)

    assert finish.run() == 0

    assert recovery.record()["phase"] == "starting"
    assert "No space left on device" in capsys.readouterr().err


def test_a_record_that_names_no_release_as_text_counts_no_attempt(recovery: Recovery) -> None:
    recovery.write_record(marker=recovery.marker_hash(), attempts=3, phase="stopped", release=7)

    assert recovery.run() == 0

    assert recovery.events[0][2]["recovery"] == "database_unchanged"
    assert recovery.record()["attempts"] == 1


def test_finishing_the_maintenance_needs_the_installers_lock_descriptor(
    recovery: Recovery, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(reset_database, "load_host", lambda config: recovery.host)

    with pytest.raises(SystemExit) as refused:
        recovery.main("finish-maintenance")

    assert refused.value.code == 2
    assert recovery.commands.calls == []
    assert recovery.host.marker.exists()


def test_a_maintenance_whose_unit_start_cannot_be_recorded_keeps_its_marker(
    recovery: Recovery, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    finish = Finish(recovery, monkeypatch)

    def refuse(path: Path, content: str) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(backup, "write_atomically", refuse)

    assert finish.run() == 1

    assert recovery.host.marker.exists()
    assert recovery.commands.calls == []
    assert "No space left on device" in capsys.readouterr().err


def test_a_recovery_record_is_flushed_with_its_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    flushed: list[Path] = []
    fsync = os.fsync

    def flush(descriptor: int) -> None:
        flushed.append(Path(os.readlink(f"/proc/self/fd/{descriptor}")))
        fsync(descriptor)

    monkeypatch.setattr(os, "fsync", flush)

    release_recovery.write_record(tmp_path / "record.json", {"phase": "done"})

    assert flushed[-1] == tmp_path
    assert json.loads((tmp_path / "record.json").read_text()) == {"phase": "done"}


@pytest.mark.parametrize("record", ["{}", "null"])
def test_a_frozen_release_never_restarts_on_an_unidentified_database(
    recovery: Recovery, record: str
) -> None:
    host = recovery.host
    host.frozen.write_text(record)

    assert recovery.run() == 0
    assert host.marker.exists()
    assert recovery.blocked()[0]["recovery"] == "unreadable"
    assert not recovery.commands.unit_active
    assert release_record.admit(host, release_record.Admission()) == 75


def frozen_point(recovery: Recovery, *, promoted: bool = False) -> frozen.Point:
    host = recovery.host
    host.state.mkdir(exist_ok=True)
    point = frozen.Point(
        marker=recovery.marker_hash(),
        release=OLDER_RELEASE if promoted else host.release_name,
        target=host.release_name if promoted else OLDER_RELEASE,
        original=42,
        started_at="2027-01-01T20:30:00+00:00",
    )
    point.save(host.frozen)
    return point


def test_the_frozen_database_excludes_every_competing_recovery(recovery: Recovery) -> None:
    host = recovery.host
    point = frozen_point(recovery)
    assert "pyracast-release-recovery.service" in release_recovery.advice(host)
    for command in (reset_database.abort, reset_database.prepare):
        with pytest.raises(reset_database.RefusedError, match="frozen"):
            command(host)

    recovery.session()
    assert recovery.run() == 0
    assert recovery.blocked()[0]["recovery"] == "unreadable"
    host.session.unlink()
    dataclasses.replace(point, marker="0" * 64).save(host.frozen)
    assert recovery.run() == 0
    assert len(recovery.blocked()) == 2
    assert host.marker.exists()
    assert not recovery.commands.unit_active


def test_recovery_waits_for_a_stranded_migration_before_returning_the_original(
    recovery: Recovery,
) -> None:
    host, commands = recovery.host, recovery.commands
    point = frozen_point(recovery)
    host.frozen.write_text(json.dumps(dataclasses.asdict(point) | {"future": 1}))
    reserve = host.state / "frozen.reserve"
    reserve.touch()
    commands.listed_one_offs = "abc api\n123 migrate"
    commands.fail = "docker wait 123"
    assert recovery.run() == 1
    assert host.frozen.exists()
    assert host.marker.exists()
    assert not reserve.exists()
    assert not any("original=42" in command for command in commands.calls)
    commands.fail = None
    commands.listed_one_offs = ""
    assert recovery.run() == 0
    assert not host.frozen.exists()
    assert not host.marker.exists()
    assert commands.unit_active
    assert commands.index("stop -t 100 api") < commands.index("original=42")
    assert commands.index("RENAME TO pyracast;") < commands.index("switch-runtime")
    assert commands.index("switch-runtime") < commands.index("migrate --check")


def test_a_promoted_copy_is_never_rolled_back(recovery: Recovery) -> None:
    host = recovery.host
    frozen_point(recovery, promoted=True)
    with pytest.raises(reset_database.RefusedError, match="served"):
        frozen.rollback(host)
    assert recovery.run() == 0
    assert host.frozen_backup.exists()
    assert not host.frozen.exists()
    assert not host.marker.exists()
    assert recovery.commands.unit_active
    assert recovery.events[0][2]["recovery"] == "promoted"
    assert not any("RENAME TO" in command for command in recovery.commands.inputs)


@pytest.mark.parametrize(
    "failure", ["missing", "release", "incomplete", "upload", "lost", "counts", "empty", "drop"]
)
def test_only_a_proven_frozen_database_can_be_retired(
    recovery: Recovery, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    host, commands = recovery.host, recovery.commands
    point = frozen_point(recovery, promoted=True)
    frozen.enable_writes(host)
    host.marker.unlink()
    (host.environment / "runtime.env").touch()
    calls: list[str] = []
    counts = {"django_migrations": 0 if failure == "empty" else 7, "accounts_tenant": 3}
    original_psql = commands.psql

    def query(command: list[str]) -> str:
        if "FROM pg_database" in command[-1]:
            return "" if failure == "missing" else "42"
        if "original=42" in command:
            calls.append("retire")
            assert frozen.read(host).proved
            if failure == "drop" and calls.count("retire") == 1:
                raise OSError("interrupted after drop")
        return original_psql(command)

    def dump(command: list[str], **options: Any) -> None:
        assert command[-1] == "pyracast_before"
        assert "nice" in command
        assert b"\\setenv PGDATABASE :DBNAME" in options["stdin"].read()
        calls.append("dump")
        assert not (host.state / "frozen.dump").exists()
        options["stdout"].write(json.dumps(counts).encode())
        options["stderr"].write(b"pyracast-counts " + json.dumps(counts).encode())

    def upload(bucket: str, name: str, archive: Path) -> None:
        assert host.bucket == bucket
        assert name.startswith("postgres/2027/01/01/20270101T203000Z-prerelease-")
        assert (name != point.name) == (failure == "lost" and "upload" in calls)
        assert json.loads(archive.read_bytes()) == counts
        assert frozen.read(host).counts == counts
        calls.append("upload")
        if failure in ("lost", "upload") and calls.count("upload") == 1:
            if failure == "lost":
                archive.unlink()
            raise OSError("no response")

    monkeypatch.setattr(commands, "psql", query)
    monkeypatch.setattr(backup, "bounded_run", dump)
    monkeypatch.setattr(backup, "upload_backup", upload)
    if failure == "release":
        dataclasses.replace(point, release=point.target).save(host.frozen_backup)
    if failure == "incomplete":
        dataclasses.replace(point, proved=True).save(host.frozen_backup)
    if failure == "counts":
        commands.verification_counts = counts | {"accounts_tenant": 2}
    monkeypatch.setattr(reset_database, "load_host", lambda config: host)
    assert recovery.run() == 0
    assert not calls
    assert recovery.main("prove-frozen") == 1
    assert recovery.events == [("pyracast_backup_failed", "ERROR", {"reason": "frozen_backup"})]
    assert host.frozen_backup.exists()
    assert not host.marker.exists()
    assert ("retire" in calls) == (failure == "drop")
    if failure in ("missing", "release", "incomplete", "empty"):
        return
    commands.verification_counts = None
    # A newer release can be holding the lock throughout a retry.
    with reset_database.release_lock(host):
        assert recovery.main("prove-frozen") == 0
    assert not host.frozen_backup.exists()
    assert not (host.state / "frozen.dump").exists()
    assert calls.count("dump") == (2 if failure == "lost" else 1)
    assert calls.count("upload") == (1 if failure == "drop" else 2)
    assert calls[-1] == "retire"
    assert commands.index("--cpus=1") < commands.index("--jobs=2")
    assert commands.index("--jobs=2") < commands.index("DROP DATABASE pyracast_before")


def test_an_interrupted_copy_with_orphan_files_alerts_without_blocking_service(
    recovery: Recovery, monkeypatch: pytest.MonkeyPatch
) -> None:
    frozen_point(recovery)
    original = recovery.commands.psql

    def query(command: list[str]) -> str:
        return "119209\n" if "pg_ls_dir" in command[-1] else original(command)

    monkeypatch.setattr(recovery.commands, "psql", query)
    assert recovery.run() == 0
    assert recovery.commands.unit_active
    assert recovery.events[0] == (
        "pyracast_backup_failed",
        "ERROR",
        {"reason": "unregistered_database"},
    )


def test_the_installer_preserves_the_drained_database_before_creating_the_candidate(
    recovery: Recovery, monkeypatch: pytest.MonkeyPatch
) -> None:
    host, commands = recovery.host, recovery.commands
    host.state.mkdir()
    host.marker.write_text(installer_marker(OLDER_RELEASE[:40]))
    monkeypatch.setattr(reset_database, "load_host", lambda config: host)
    monkeypatch.setattr(host_files, "holds_release_lock", lambda number: number == 9)
    original = commands.psql

    def query(command: list[str]) -> str:
        if "SELECT oid FROM pg_database" in command[-1]:
            return "42"
        return original(command)

    monkeypatch.setattr(commands, "psql", query)
    assert recovery.main("--lock-fd", "9", "freeze", OLDER_RELEASE) == 0
    point = frozen.read(host, host.marker.read_bytes())
    assert point.original == 42
    assert point.target == OLDER_RELEASE
    assert point.release == host.release_name
    assert (host.state / "frozen.reserve").stat().st_size > 0
    statement = next(script for script in commands.inputs if "FILE_COPY" in script)
    assert statement.index("RENAME TO pyracast_before") < statement.index("CREATE DATABASE")
    assert "TEMPLATE pyracast_before" in statement
    assert commands.index("FILE_COPY") < commands.index("ALTER DEFAULT PRIVILEGES")

    with pytest.raises(reset_database.RefusedError, match="fresh installer"):
        recovery.main("--lock-fd", "9", "freeze", OLDER_RELEASE)
    with pytest.raises(reset_database.RefusedError, match="promoted"):
        recovery.main("--lock-fd", "9", "enable-writes")
    dataclasses.replace(point, release=point.target, target=point.release).save(host.frozen)
    assert recovery.main("--lock-fd", "9", "enable-writes") == 0
    assert any("RESET default_transaction_read_only" in text for text in commands.inputs)


def test_a_worker_failure_after_opening_allows_a_forward_repair(recovery: Recovery) -> None:
    host = recovery.host
    point = frozen_point(recovery, promoted=True)
    host.frozen.write_text(json.dumps(dataclasses.asdict(point) | {"future": 1}))
    assert release_record.admit(host, release_record.Admission()) == 75
    frozen.enable_writes(host)
    recovery.write_record(marker=point.marker, attempts=3, phase="stopped")
    assert recovery.run() == 0
    assert recovery.blocked()[0]["recovery"] == "attempts_spent"
    automatic = release_record.Admission(release=OLDER_RELEASE)
    assert release_record.admit(host, automatic) == 0
    recovery.session()
    assert release_record.admit(host, automatic) == 3
    recovery.session(marker="previous maintenance")
    assert release_record.admit(host, automatic) == 0
    host.marker.write_text(installer_marker(OLDER_RELEASE[:40]))
    assert release_record.admit(host, release_record.Admission(release=OLDER_RELEASE)) == 3
    assert release_record.admit(host, release_record.Admission()) == 0


def test_a_second_frozen_proof_quietly_leaves_the_first_alone(
    recovery: Recovery, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    host = recovery.host
    frozen_point(recovery, promoted=True)
    frozen.enable_writes(host)
    host.marker.unlink()
    calls: list[frozen.Point] = []

    def prove(machine: Host, point: frozen.Point) -> frozen.Point:
        calls.append(point)
        if len(calls) == 1:
            assert frozen.finish_backup(machine) == 0
            assert capsys.readouterr() == ("", "")
        return point

    monkeypatch.setattr(frozen, "prove", prove)
    capsys.readouterr()
    assert frozen.finish_backup(host) == 0
    assert len(calls) == 1
    assert not recovery.events
