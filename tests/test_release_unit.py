import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from deploy import release_unit

SHA = "c" * 40
STAGE = f"/run/pyracast-release-{SHA}-123-2-1"
IMAGES = [
    "us-docker.pkg.dev/project/repo/backend@sha256:" + "0" * 64,
    "us-docker.pkg.dev/project/repo/web@sha256:" + "1" * 64,
    "us-docker.pkg.dev/project/repo/gateway@sha256:" + "2" * 64,
    "us-docker.pkg.dev/project/repo/postgres@sha256:" + "3" * 64,
    "us-docker.pkg.dev/project/repo/rabbitmq@sha256:" + "4" * 64,
]


BOOT_WAIT = ["systemctl", "is-system-running", "--wait"]


class Host:
    def __init__(self, stage: Path) -> None:
        self.stage = stage
        self.commands: list[list[str]] = []
        self.options: list[dict[str, Any]] = []
        self.states: list[str] = []
        self.exit_status: str | None = None
        self.installer_status = 0
        self.state_status = 0
        self.boot_wait: BaseException | None = None
        self.sleeps: list[float] = []

    def run(self, command: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        self.commands.append(command)
        self.options.append(options)
        if command == BOOT_WAIT:
            if self.boot_wait is not None:
                raise self.boot_wait
            return subprocess.CompletedProcess(command, 1, "", "")
        if command[:2] == ["systemctl", "show"]:
            state = self.states.pop(0) if self.states else "inactive"
            if state in {"inactive", "failed"} and self.exit_status is not None:
                (self.stage / release_unit.STATUS).write_text(self.exit_status)
            return subprocess.CompletedProcess(command, self.state_status, f"{state}\n", "")
        if command[0] == "bash":
            return subprocess.CompletedProcess(command, self.installer_status)
        return subprocess.CompletedProcess(command, 0)

    def journal_reads(self) -> list[list[str]]:
        return [command for command in self.commands if command[0] == "journalctl"]

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Host:
    stage = tmp_path / f"pyracast-release-{SHA}-123-2-1"
    stage.mkdir()
    fake = Host(stage)
    monkeypatch.setattr(subprocess, "run", fake.run)
    monkeypatch.setattr(time, "sleep", fake.sleep)
    return fake


@pytest.mark.parametrize(
    "value",
    [
        STAGE,
        f"/run/pyracast-release-{SHA}-1-1-2",
    ],
)
def test_a_release_stage_names_its_commit_run_attempt_and_try(value: str) -> None:
    assert release_unit.stage_directory(value) == Path(value)


@pytest.mark.parametrize(
    "value",
    [
        "/run/pyracast-release",
        f"/run/pyracast-release-{SHA}-123",
        f"/run/pyracast-release-{SHA}-123-2",
        f"/run/pyracast-release-{SHA}-123-2-0",
        f"/run/pyracast-release-{SHA}-123-2-01",
        f"/run/pyracast-release-{SHA.upper()}-1-1-1",
        f"/srv/pyracast-release-{SHA}-1-1-1",
        f"/run/pyracast-release-{SHA}-1-1-1/../x",
        f"/run/pyracast-release-{SHA}-1-1-1 ",
    ],
)
def test_any_other_stage_is_refused(value: str) -> None:
    with pytest.raises(ValueError, match="release stage"):
        release_unit.stage_directory(value)


def test_the_unit_is_named_after_its_stage() -> None:
    assert release_unit.unit_name(Path(STAGE)) == f"pyracast-release-{SHA}-123-2-1.service"


def test_start_runs_the_installer_in_a_transient_unit_and_follows_it(host: Host) -> None:
    host.exit_status = "0\n"

    assert release_unit.start(host.stage, [SHA, *IMAGES]) == 0

    unit = release_unit.unit_name(host.stage)
    waited, started, *followed = host.commands
    assert waited == BOOT_WAIT
    assert host.options[0] == {"check": False, "timeout": 900}
    assert started == [
        "systemd-run",
        f"--unit={unit}",
        "--service-type=exec",
        f"--description=Pyracast release {SHA}",
        "--quiet",
        "--",
        sys.executable,
        str(host.stage / "bundle" / "deploy" / "release_unit.py"),
        "run",
        str(host.stage),
        SHA,
        *IMAGES,
    ]
    assert followed[0] == ["systemctl", "show", "--property=ActiveState", "--value", "--", unit]
    assert followed[1] == [
        "journalctl",
        f"--unit={unit}",
        f"--cursor-file={host.stage / release_unit.CURSOR}",
        "--output=cat",
        "--no-pager",
        "--quiet",
    ]


@pytest.mark.parametrize("automatic", [True, False])
def test_only_an_automatic_start_tells_the_installer_it_is_automatic(
    host: Host, monkeypatch: pytest.MonkeyPatch, automatic: bool
) -> None:
    host.exit_status = "0\n"
    monkeypatch.setattr(release_unit, "stage_directory", lambda value: Path(value))
    options = ["--automatic"] if automatic else []

    assert release_unit.main(["start", *options, str(host.stage), SHA, *IMAGES]) == 0

    started = host.commands[1]
    options_before_command = started[: started.index("--")]
    assert started[0] == "systemd-run"
    assert [option for option in started if option.startswith("--setenv")] == (
        ["--setenv=RELEASE_AUTOMATIC=1"] if automatic else []
    )
    assert ("--setenv=RELEASE_AUTOMATIC=1" in options_before_command) is automatic


def test_start_waits_until_the_host_has_booted_before_it_starts_the_release(
    host: Host, capsys: pytest.CaptureFixture[str]
) -> None:
    host.boot_wait = subprocess.TimeoutExpired(BOOT_WAIT, 900)

    assert release_unit.start(host.stage, [SHA, *IMAGES]) == release_unit.RETRY_RELEASE == 75

    assert host.commands == [BOOT_WAIT]
    assert capsys.readouterr().err == "The host is still starting; the release did not start.\n"


def test_run_executes_the_bundled_installer_and_records_its_status(host: Host) -> None:
    host.installer_status = 45

    assert release_unit.run(host.stage, [SHA, *IMAGES]) == 45

    (command,) = host.commands
    assert command == [
        "bash",
        str(host.stage / "bundle" / "deploy" / "install-release.sh"),
        SHA,
        *IMAGES,
        str(host.stage / "bundle"),
        str(host.stage / "migration.json"),
    ]
    assert (host.stage / release_unit.STATUS).read_text() == "45\n"
    assert [path.name for path in host.stage.iterdir()] == [release_unit.STATUS]


def test_run_tells_the_installer_its_run_and_try(
    tmp_path: Path, host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", "/usr/bin")
    stage = tmp_path / f"pyracast-release-{SHA}-123-2-3"
    stage.mkdir()

    release_unit.run(stage, [SHA, *IMAGES])

    environment = host.options[0]["env"]
    assert environment["PYRACAST_RELEASE_TRY"] == "3"
    assert environment["PYRACAST_RELEASE_RUN"] == f"{SHA}-123-2"
    assert environment["PATH"] == "/usr/bin"


def test_run_refuses_a_directory_that_is_not_a_release_stage(tmp_path: Path, host: Host) -> None:
    stage = tmp_path / f"pyracast-release-{SHA}-123-2"
    stage.mkdir()

    with pytest.raises(ValueError, match="Not a release stage"):
        release_unit.run(stage, [SHA, *IMAGES])

    assert host.commands == []


@pytest.mark.parametrize("signal_status", [-9, -15])
def test_run_records_a_killed_installer_as_a_release_to_try_again(
    host: Host, signal_status: int
) -> None:
    host.installer_status = signal_status

    assert release_unit.run(host.stage, [SHA, *IMAGES]) == 75
    assert (host.stage / release_unit.STATUS).read_text() == "75\n"


def test_run_records_a_signal_the_installer_reported_itself(host: Host) -> None:
    host.installer_status = 137

    assert release_unit.run(host.stage, [SHA, *IMAGES]) == 137
    assert (host.stage / release_unit.STATUS).read_text() == "137\n"


def test_follow_streams_the_journal_until_the_installer_status_appears(host: Host) -> None:
    host.states = ["active", "active", "inactive"]
    host.exit_status = "43\n"

    assert release_unit.follow(host.stage) == 43
    assert len(host.journal_reads()) == 3
    assert host.sleeps == [release_unit.POLL_SECONDS, release_unit.POLL_SECONDS]


def test_follow_never_returns_the_status_the_workflow_reads_as_a_lost_connection(
    host: Host,
) -> None:
    host.exit_status = "255\n"

    assert release_unit.follow(host.stage) == 1


def test_follow_passes_an_installer_status_that_asks_for_another_try(host: Host) -> None:
    host.exit_status = "75\n"

    assert release_unit.follow(host.stage) == 75


@pytest.mark.parametrize("ended", ["inactive", "failed"])
def test_follow_asks_for_another_try_when_the_unit_ended_without_a_status(
    host: Host, capsys: pytest.CaptureFixture[str], ended: str
) -> None:
    host.states = ["active", ended]

    assert release_unit.follow(host.stage) == release_unit.RETRY_RELEASE == 75
    assert "recorded no status" in capsys.readouterr().err
    assert host.sleeps == [release_unit.POLL_SECONDS]


@pytest.mark.parametrize("running", ["deactivating", "activating", "reloading", "unknown-state"])
def test_follow_keeps_following_a_unit_that_has_not_ended(host: Host, running: str) -> None:
    host.states = [running, running, "inactive"]
    host.exit_status = "0\n"

    assert release_unit.follow(host.stage) == 0
    assert host.sleeps == [release_unit.POLL_SECONDS, release_unit.POLL_SECONDS]


def test_follow_stops_when_the_state_of_the_unit_cannot_be_read(
    host: Host, capsys: pytest.CaptureFixture[str]
) -> None:
    host.state_status = 1

    assert release_unit.follow(host.stage) == 1
    unit = release_unit.unit_name(host.stage)
    assert capsys.readouterr().err == (
        f"The state of the release unit {unit} could not be read; see the deployment guide.\n"
    )


@pytest.mark.parametrize("content", ["", "x\n", "-1\n", "256\n"])
def test_follow_refuses_a_status_file_it_cannot_read(host: Host, content: str) -> None:
    (host.stage / release_unit.STATUS).write_text(content)

    with pytest.raises(ValueError, match="status"):
        release_unit.follow(host.stage)


def test_main_dispatches_each_subcommand(
    host: Host, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[tuple[str, Path, list[str]]] = []

    def recorder(name: str, status: int) -> Any:
        def record(stage: Path, values: list[str] | None = None, **_options: object) -> int:
            calls.append((name, stage, values or []))
            return status

        return record

    monkeypatch.setattr(release_unit, "stage_directory", lambda value: Path(value))
    monkeypatch.setattr(release_unit, "start", recorder("start", 3))
    monkeypatch.setattr(release_unit, "run", recorder("run", 4))
    monkeypatch.setattr(release_unit, "follow", recorder("follow", 5))
    stage = str(host.stage)

    assert release_unit.main(["start", stage, SHA, *IMAGES]) == 3
    assert release_unit.main(["run", stage, SHA, *IMAGES]) == 4
    assert release_unit.main(["follow", stage]) == 5
    assert calls == [
        ("start", host.stage, [SHA, *IMAGES]),
        ("run", host.stage, [SHA, *IMAGES]),
        ("follow", host.stage, []),
    ]


@pytest.mark.parametrize("command", ["start", "run"])
def test_main_refuses_a_release_that_does_not_name_every_image(
    monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    def installed(*_arguments: object) -> int:
        raise AssertionError("The installer must not start.")

    monkeypatch.setattr(release_unit, command, installed)

    with pytest.raises(SystemExit) as refused:
        release_unit.main([command, STAGE, SHA, *IMAGES[:4]])
    assert refused.value.code == 2


def test_main_refuses_an_invalid_stage(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as refused:
        release_unit.main(["follow", "/srv/elsewhere"])
    assert refused.value.code == 2
    assert "release stage" in capsys.readouterr().err
