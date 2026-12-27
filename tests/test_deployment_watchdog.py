import datetime
import functools
import importlib
import json
import os
import shutil
import socket
import ssl
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NamedTuple, cast
from unittest.mock import ANY

import pytest
import yaml
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from deploy import backup, host, probe_origin_pull, watchdog
from pyracast.background import deadlines

HEALTHY = dict.fromkeys(watchdog.SERVICES, "running")
PING = ["rabbitmq-diagnostics", "-q", "ping", "--timeout", "15"]

DAY = 86400
UPTIME = 30 * DAY
# A mail counted longer than this belongs to a sender past its contract, or to one that is gone.
MAIL_BUSY_SECONDS = int(
    max(
        deadlines.ACTORS[actor].longest_run
        for actor in ("send_forecast_reminder", "send_outbound_mail")
    ).total_seconds()
    + deadlines.WORKER_LIVENESS_SLACK.total_seconds()
)


def states(**changes: str) -> dict[str, str]:
    return {**HEALTHY, **changes}


@functools.cache
def compose_checks() -> dict[str, list[str]]:
    services = yaml.safe_load((Path(watchdog.__file__).parent / "compose.yaml").read_text())
    return {
        service: definition["healthcheck"]["test"]
        for service, definition in services["services"].items()
        if "healthcheck" in definition
    }


def liveness_check(service: str) -> list[str]:
    return compose_checks()[service][1:]


def container(
    service: str, state: str, check: list[str] | None = None, *, one_off: bool = False
) -> dict[str, object]:
    # The Engine marks every stopped container that has a health check unhealthy.
    status: dict[str, object] = {"Status": state, "ExitCode": 0}
    if state in ("healthy", "unhealthy", "starting"):
        status = {"Status": "running", "ExitCode": 0, "Health": {"Status": state}}
    elif state not in ("running", "created"):
        exit_code = 1 if state == "exited" else 0
        status = {"Status": state, "ExitCode": exit_code, "Health": {"Status": "unhealthy"}}
    # As Compose labels them: `compose run` writes "True", `up` writes "False".
    labels = {
        "com.docker.compose.service": service,
        "com.docker.compose.oneoff": "True" if one_off else "False",
    }
    configuration: dict[str, object] = {"Labels": labels}
    if check is None and service in compose_checks():
        check = compose_checks()[service]
    if check is not None:
        configuration["Healthcheck"] = {"Test": check}
    return {"Config": configuration, "State": status}


class Usage(NamedTuple):
    total: int
    used: int
    free: int


class Host:
    def __init__(self, root: Path) -> None:
        self.release = root / "release"
        (self.release / "deploy").mkdir(parents=True)
        (self.release / "deploy/release.env").write_text("SITE_ADDRESS=example.com\n")
        self.blocked = root / "release-blocked"
        self.boot_id = root / "boot_id"
        self.boot_id.write_text("boot-a\n")
        self.uptime = root / "uptime"
        self.uptime.write_text(f"{UPTIME:.2f} 0.00\n")
        self.last_backup = root / "last-backup.json"
        self.backed_up(age=60)
        self.last_rehearsal = root / "last-rehearsal.json"
        self.rehearsed("passed", age=DAY)
        self.content_state = root / "content-state.json"
        self.content_checked(age=30)
        self.content_timer = "active"
        self.delivery_checked = root / "delivery-checked"
        self.delivery_failures = root / "delivery-failures.json"
        self.last_release_block = root / "last-release-block.json"
        self.meminfo = root / "meminfo"
        self.meminfo.write_text("MemTotal: 100 kB\nMemAvailable: 50 kB\n")
        self.reboot_required = root / "reboot-required"
        self.free = {"/": 50, "/var/lib/pyracast": 50}
        self.unit = "active"
        self.retries = 0
        self.snapshots = [HEALTHY]
        self.one_offs: dict[str, str] = {}
        self.delivery: int | BaseException = 0
        self.delivery_output = json.dumps({"notices": []})
        self.lock_free = True
        self.held = False
        self.on_lock: Callable[[], None] = lambda: None
        self.ping: int | BaseException = 1
        self.liveness: dict[str, int | BaseException] = {
            "worker": 1,
            "background": 1,
            "notifications": 1,
        }
        self.checks: dict[str, list[str]] = {}
        self.transmitting: tuple[int, str] | BaseException = in_flight(0)
        self.budget = root / "restart-budget.json"
        self.budgets: list[str | None] = []
        self.commands: list[list[str]] = []
        self.locked: list[list[str]] = []
        self.timeouts: list[float] = []
        self.events: list[tuple[str, str, dict[str, object]]] = []

    def backed_up(self, *, age: float, boot: str = "boot-a") -> None:
        mark = {"boot_id": boot, "uptime_seconds": UPTIME - age}
        self.last_backup.write_text(json.dumps({"object": "postgres/x.dump", "mark": mark}))

    def rehearsed(self, status: str, *, age: float, boot: str = "boot-a") -> None:
        mark = {"boot_id": boot, "uptime_seconds": UPTIME - age}
        self.last_rehearsal.write_text(
            json.dumps({"status": status, "step": "counts", "mark": mark})
        )

    def content_checked(self, *, age: float, boot: str = "boot-a") -> None:
        mark = {"boot_id": boot, "uptime_seconds": UPTIME - age}
        self.content_state.write_text(json.dumps({"last_succeeded": {"mark": mark}}))

    def run(self, command: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        self.commands.append(command)
        if self.held:
            self.locked.append(command)
        self.timeouts.append(options["timeout"])
        self.budgets.append(self.budget.read_text() if self.budget.exists() else None)
        if "rabbitmq-diagnostics" in command:
            return answered(command, self.ping)
        if "pyracast.background.liveness" in command:
            return answered(command, self.liveness[command[command.index("-T") + 1]])
        if "transmitting_mail" in command:
            return answered(command, self.transmitting)
        if command[:3] == ["systemctl", "show", "--property=NRestarts"]:
            return subprocess.CompletedProcess(command, 0, f"{self.retries}\n", "")
        if command[0] == "systemctl":
            state = self.content_timer if "pyracast-content.timer" in command else self.unit
            code = 0 if state == "active" else 3
            return subprocess.CompletedProcess(command, code, f"{state}\n", "")
        if command[-3:] == ["ps", "--all", "--quiet"]:
            return subprocess.CompletedProcess(command, 0, "container\n", "")
        if command[:2] == ["docker", "inspect"]:
            current = self.snapshots.pop(0) if len(self.snapshots) > 1 else self.snapshots[0]
            containers = [
                container(service, state, self.checks.get(service))
                for service, state in current.items()
                if state != "missing"
            ]
            # Listed last, so an inspection keyed by the service label alone keeps the one-off.
            one_offs = [
                container(service, state, one_off=True) for service, state in self.one_offs.items()
            ]
            return subprocess.CompletedProcess(command, 0, json.dumps(containers + one_offs), "")
        if "check_delivery_health" in command:
            if isinstance(self.delivery, BaseException):
                raise self.delivery
            return subprocess.CompletedProcess(command, self.delivery, self.delivery_output, "")
        return subprocess.CompletedProcess(command, 0, "", "")

    @contextmanager
    def release_lock(self, wait_seconds: float) -> Iterator[bool]:
        assert wait_seconds == 0
        if not self.lock_free:
            yield False
            return
        self.held = True
        self.on_lock()
        try:
            yield True
        finally:
            self.held = False

    def report(self, event: str, severity: str, **details: object) -> bool:
        self.events.append((event, severity, details))
        return True

    def names(self) -> list[str]:
        return [event for event, _, _ in self.events]

    def details(self, name: str) -> list[dict[str, object]]:
        return [details for event, _, details in self.events if event == name]

    def heartbeat(self) -> dict[str, object]:
        assert self.events[-1][:2] == ("pyracast_watchdog_heartbeat", "INFO")
        return self.events[-1][2]

    def compose(self, *arguments: str) -> list[list[str]]:
        return [
            command for command in self.commands if command[-len(arguments) :] == list(arguments)
        ]

    def starts(self) -> list[list[str]]:
        return [
            command[index:]
            for command in self.commands
            for index, part in enumerate(command)
            if part in ("restart", "up")
        ]

    def heals(self) -> list[list[str]]:
        return [command for command in self.starts() if command[0] in ("restart", "up")]

    def probes(self) -> list[list[str]]:
        return [command for command in self.commands if "pyracast.background.liveness" in command]

    def guards(self) -> list[list[str]]:
        return [command for command in self.commands if "transmitting_mail" in command]

    def timeout_of(self, command: list[str]) -> float:
        return self.timeouts[self.commands.index(command)]

    def marks(self) -> dict[str, list[float]]:
        if not self.budget.exists():
            return {}
        return cast("dict[str, list[float]]", json.loads(self.budget.read_text())["heals"])

    def next_run(self, *, uptime: float | None = None, boot: str | None = None) -> None:
        if uptime is not None:
            self.uptime.write_text(f"{uptime:.2f} 0.00\n")
        if boot is not None:
            self.boot_id.write_text(f"{boot}\n")
        self.events.clear()
        self.commands.clear()
        self.locked.clear()
        self.timeouts.clear()
        self.budgets.clear()


def in_flight(count: int, oldest_seconds: int = 60) -> tuple[int, str]:
    return 0, json.dumps({"transmitting": count, "oldest_seconds": oldest_seconds if count else 0})


def answered(
    command: list[str], answer: int | tuple[int, str] | BaseException
) -> subprocess.CompletedProcess[str]:
    if isinstance(answer, BaseException):
        raise answer
    code, output = answer if isinstance(answer, tuple) else (answer, "")
    return subprocess.CompletedProcess(command, code, output, "")


# How long a delivery failure lasts before the watchdog sends it.
LASTING = 20 * 60
QUIET_REPORT: dict[str, object] = {
    "alarms": {},
    "unhealthy_dispatch_phases": [],
    "broker": {"reachable": True, "queues": {}},
    "missing_queues": [],
    "unconsumed_queues": [],
    "notices": [],
}


def delivery_report(**fields: object) -> str:
    return json.dumps({**QUIET_REPORT, **fields})


def delivery_check(watched: Host, uptime: float, output: str, code: int = 1) -> int:
    """One watchdog run whose delivery check is due, at this uptime of boot-a."""
    watched.next_run(uptime=uptime)
    watched.delivery_checked.unlink(missing_ok=True)
    watched.delivery = code
    watched.delivery_output = output
    return watchdog.main()


def lasting_delivery_check(watched: Host, output: str, code: int = 1) -> int:
    """The run that sees a failure for the twentieth minute; the first sight is discarded."""
    delivery_check(watched, UPTIME, output, code)
    return delivery_check(watched, UPTIME + LASTING, output, code)


@pytest.fixture
def watched(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Host:
    fake = Host(tmp_path)
    monkeypatch.setattr(host, "CURRENT_RELEASE", fake.release)
    monkeypatch.setattr(host, "RELEASE_BLOCKED", fake.blocked)
    monkeypatch.setattr(host, "LAST_BACKUP", fake.last_backup)
    monkeypatch.setattr(host, "LAST_REHEARSAL", fake.last_rehearsal)
    monkeypatch.setattr(host, "CONTENT_STATE", fake.content_state)
    monkeypatch.setattr(host, "BOOT_ID", fake.boot_id)
    monkeypatch.setattr(host, "UPTIME", fake.uptime)
    monkeypatch.setattr(host, "release_lock", fake.release_lock)
    monkeypatch.setattr(host, "RESTART_BUDGET", fake.budget, raising=False)
    monkeypatch.setattr(host, "DELIVERY_FAILURES", fake.delivery_failures, raising=False)
    monkeypatch.setattr(host, "LAST_RELEASE_BLOCK", fake.last_release_block, raising=False)
    monkeypatch.setattr(watchdog, "DELIVERY_CHECKED", fake.delivery_checked)
    monkeypatch.setattr(watchdog, "MEMINFO", fake.meminfo)
    monkeypatch.setattr(watchdog, "REBOOT_REQUIRED", fake.reboot_required)
    monkeypatch.setattr(watchdog, "report", fake.report)
    monkeypatch.setattr(subprocess, "run", fake.run)
    monkeypatch.setattr(
        shutil, "disk_usage", lambda path: Usage(100, 100 - fake.free[path], fake.free[path])
    )
    monkeypatch.setattr(watchdog, "certificate_validity", lambda *_args: (60 * DAY, 90 * DAY))
    return fake


def test_timed_out_delivery_check_still_checks_backup_age_and_capacity(watched: Host) -> None:
    watched.delivery = subprocess.TimeoutExpired(["check_delivery_health"], 60)
    watched.free["/var/lib/pyracast"] = 5
    watched.backed_up(age=2 * 3600)

    assert watchdog.main() == 0
    assert watched.names() == [
        "pyracast_host_capacity",
        "pyracast_backup_failed",
        "pyracast_delivery_unreadable",
        "pyracast_watchdog_heartbeat",
    ]
    assert watched.details("pyracast_delivery_unreadable") == [{"reason": "timeout"}]
    assert watched.heartbeat() == {"state": "ok"}


def test_unrecovered_runtime_is_reported_and_every_other_check_still_runs(
    watched: Host,
) -> None:
    watched.snapshots = [states(worker="exited")]
    watched.free["/"] = 5

    assert watchdog.main() == 0
    assert watched.heals() == [start_command("worker")]
    assert watched.details("pyracast_runtime_unhealthy") == [
        {"services": {"worker": "exited"}, "heal": "failed"}
    ]
    assert "pyracast_host_capacity" in watched.names()
    assert watched.compose("pyracast", "check_delivery_health", "--record")
    assert watched.heartbeat() == {"state": "ok"}


@pytest.mark.parametrize("failing", [{"ps", "--all", "--quiet"}, {"docker", "inspect"}])
def test_a_lasting_engine_fault_is_reported_without_skipping_other_checks(
    watched: Host, monkeypatch: pytest.MonkeyPatch, failing: set[str]
) -> None:
    def broken(command: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        if failing <= set(command):
            raise subprocess.CalledProcessError(1, command, "private-output")
        return watched.run(command, **options)

    monkeypatch.setattr(subprocess, "run", broken)
    watched.free["/"] = 5

    assert watchdog.main() == 1
    assert watched.details("pyracast_watchdog_step_failed") == [
        {"step": "runtime", "outcome": "error", "error_type": "CalledProcessError"}
    ]
    assert "pyracast_host_capacity" in watched.names()
    assert watched.compose("pyracast", "check_delivery_health", "--record")


def test_application_services_restart_under_the_release_lock_only(watched: Host) -> None:
    watched.snapshots = [states(api="unhealthy"), states(api="unhealthy"), HEALTHY]

    assert watchdog.main() == 0
    assert watched.details("pyracast_runtime_restarted") == [
        {"services": ["api"], "states": {"api": "unhealthy"}}
    ]
    locked = [command[-1] for command in watched.locked]
    assert locked[:3] == ["pyracast.service", "--quiet", "container"]
    assert watched.compose("restart", "--timeout", "60", "api")[0] in watched.locked
    assert any(
        command[-8:-2] == ["up", "-d", "--no-deps", "--no-recreate", "--wait", "--wait-timeout"]
        for command in watched.locked
    )
    unlocked = [command for command in watched.commands if command not in watched.locked]
    assert watched.compose("pyracast", "check_delivery_health", "--record")[0] in unlocked
    assert watched.heartbeat() == {"state": "ok"}


def test_busy_release_lock_skips_recovery_and_says_so(watched: Host) -> None:
    watched.snapshots = [states(dispatcher="unhealthy")]
    watched.lock_free = False

    assert watchdog.main() == 0
    assert not watched.compose("restart", "--timeout", "60", "dispatcher")
    assert watched.heartbeat() == {"state": "lock_busy"}


@pytest.mark.parametrize(
    ("change", "heartbeat"),
    [
        ("blocked", {"state": "blocked"}),
        ("unit", {"state": "unit_failed", "unit_state": "deactivating"}),
        ("recovered", {"state": "ok"}),
    ],
)
def test_recovery_checks_the_marker_unit_and_containers_again_inside_the_lock(
    watched: Host, change: str, heartbeat: dict[str, object]
) -> None:
    watched.snapshots = [states(api="unhealthy"), states(api="unhealthy")]

    def changed() -> None:
        if change == "blocked":
            watched.blocked.touch()
        elif change == "unit":
            watched.unit = "deactivating"
        else:
            watched.snapshots = [HEALTHY]

    watched.on_lock = changed
    watchdog.main()
    assert not any("restart" in command for command in watched.commands)
    assert "pyracast_runtime_restarted" not in watched.names()
    assert watched.heartbeat() == heartbeat


def test_missing_containers_are_created_again(watched: Host) -> None:
    watched.snapshots = [states(rabbitmq="missing"), states(rabbitmq="missing"), HEALTHY]

    assert watchdog.main() == 0
    assert not any("restart" in command for command in watched.commands)
    assert watched.heals() == [
        ["up", "-d", "--no-deps", "--no-recreate", "--wait", "--wait-timeout", ANY, "rabbitmq"]
    ]
    assert watched.details("pyracast_runtime_restarted") == [
        {"services": ["rabbitmq"], "states": {"rabbitmq": "missing"}}
    ]


def test_a_stopped_application_container_with_a_health_check_is_reported_as_stopped(
    watched: Host,
) -> None:
    watched.snapshots = [states(api="exited")]

    assert watchdog.main() == 0
    assert watched.heals() == [start_command("api")]
    assert watched.details("pyracast_runtime_unhealthy") == [
        {"services": {"api": "exited"}, "heal": "failed"}
    ]


def test_a_stopped_postgres_with_a_health_check_is_reported_as_exited(watched: Host) -> None:
    watched.snapshots = [states(postgres="exited")]

    assert watchdog.main() == 0
    assert watched.details("pyracast_runtime_unhealthy") == [
        {"services": {"postgres": "exited"}, "heal": "failed"}
    ]


def test_a_container_never_started_reads_created_and_a_stopped_one_its_engine_status() -> None:
    listing = Listing(
        "one\ntwo\nthree\n",
        [
            container("rabbitmq", "created"),
            container("worker", "exited"),
            container("dispatcher", "restarting"),
        ],
    )

    inspected = watchdog.inspect_services(cast(watchdog.Run, listing), ["compose"])
    assert {service: inspected[service] for service in ("rabbitmq", "worker", "dispatcher")} == {
        "rabbitmq": "created",
        "worker": "exited",
        "dispatcher": "restarting",
    }


@pytest.mark.parametrize("one_off", ["unhealthy", "exited"])
def test_a_one_off_container_beside_a_healthy_service_is_never_healed_or_reported(
    watched: Host, one_off: str
) -> None:
    watched.one_offs = {"api": one_off}

    assert watchdog.main() == 0
    assert watched.heals() == []
    assert watched.marks() == {}
    assert not {"pyracast_runtime_restarted", "pyracast_runtime_unhealthy"} & set(watched.names())
    assert watched.heartbeat() == {"state": "ok"}


def test_an_unhealthy_service_beside_a_healthy_one_off_container_is_healed(watched: Host) -> None:
    watched.snapshots = [states(api="unhealthy"), states(api="unhealthy"), HEALTHY]
    watched.one_offs = {"api": "healthy"}

    assert watchdog.main() == 0
    assert watched.heals() == heal_commands("api")
    assert watched.marks() == {"api": [UPTIME]}
    assert watched.details("pyracast_runtime_restarted") == restarted(api="unhealthy")


@pytest.mark.parametrize(
    ("before", "after", "restarted", "unhealthy"),
    [
        (
            states(worker="exited", postgres="unhealthy"),
            states(postgres="unhealthy"),
            ["worker"],
            [
                {
                    "services": {"postgres": "unhealthy"},
                    "heal": "not_restarted",
                    "reason": "postgres_never_restarted",
                }
            ],
        ),
        (
            states(worker="exited", api="exited"),
            states(api="exited"),
            ["worker"],
            [{"services": {"api": "exited"}, "heal": "failed"}],
        ),
        (states(api="exited"), states(api="healthy", dispatcher="starting"), ["api"], []),
    ],
)
def test_a_heal_is_judged_only_by_the_services_it_acted_on(
    watched: Host,
    before: dict[str, str],
    after: dict[str, str],
    restarted: list[str],
    unhealthy: list[dict[str, object]],
) -> None:
    watched.snapshots = [before, before, after]

    assert watchdog.main() == 0
    assert watched.details("pyracast_runtime_restarted") == [
        {"services": restarted, "states": {service: before[service] for service in restarted}}
    ]
    assert watched.details("pyracast_runtime_unhealthy") == unhealthy


GATES = ["lock_busy", "blocked", "unit"]
NOT_RESTARTED = "not_restarted"


def close_gate(watched: Host, gate: str) -> None:
    if gate == "lock_busy":
        watched.lock_free = False
    elif gate == "blocked":
        watched.on_lock = watched.blocked.touch
    else:
        watched.on_lock = lambda: setattr(watched, "unit", "deactivating")


def label(command: list[str]) -> str:
    if command[0] == "systemctl":
        return "unit"
    if command[-1] == "--quiet":
        return "list"
    if command[:2] == ["docker", "inspect"]:
        return "inspect"
    if "transmitting_mail" in command:
        return "guard"
    if "pyracast.background.liveness" in command:
        return "probe"
    if "rabbitmq-diagnostics" in command:
        return "ping"
    return next(part for part in command if part in ("restart", "up"))


def refused(services: dict[str, str], reason: str) -> dict[str, object]:
    return {"services": services, "heal": NOT_RESTARTED, "reason": reason}


def restarted(**before: str) -> list[dict[str, object]]:
    return [{"services": list(before), "states": before}]


def start_command(*services: str) -> list[str]:
    return ["up", "-d", "--no-deps", "--no-recreate", "--wait", "--wait-timeout", ANY, *services]


def heal_commands(*services: str) -> list[list[str]]:
    return [["restart", "--timeout", "60", *services], start_command(*services)]


def test_a_stuck_worker_is_restarted_once_under_the_gate_after_its_check_fails_again(
    watched: Host,
) -> None:
    watched.snapshots = [states(worker="unhealthy"), states(worker="unhealthy"), HEALTHY]

    assert watchdog.main() == 0
    (probe,) = watched.compose("exec", "-T", "worker", *liveness_check("worker"))
    (restart,) = watched.compose("restart", "--timeout", "60", "worker")
    assert watched.timeout_of(probe) == 15
    assert watched.heals() == heal_commands("worker")
    assert all(command in watched.locked for command in (probe, restart))
    assert all(command in watched.locked for command in watched.commands if "up" in command)
    spent = json.loads(watched.budgets[watched.commands.index(restart)] or "{}")
    assert spent["heals"] == {"worker": [UPTIME]}
    assert watched.details("pyracast_runtime_restarted") == restarted(worker="unhealthy")

    watched.next_run()
    watched.snapshots = [HEALTHY]
    assert watchdog.main() == 0
    assert watched.heals() == []
    assert watched.probes() == []
    assert not {"pyracast_runtime_restarted", "pyracast_runtime_unhealthy"} & set(watched.names())


def test_a_worker_whose_check_passes_again_is_left_running_without_a_line_or_a_mark(
    watched: Host,
) -> None:
    watched.snapshots = [states(worker="unhealthy")]
    watched.liveness["worker"] = 0

    assert watchdog.main() == 0
    assert len(watched.probes()) == 1
    assert watched.heals() == []
    assert not {"pyracast_runtime_restarted", "pyracast_runtime_unhealthy"} & set(watched.names())
    assert not watched.budget.exists()
    assert watched.heartbeat() == {"state": "ok"}


@pytest.mark.parametrize("oldest_seconds", [1, MAIL_BUSY_SECONDS - 1])
def test_a_notifications_restart_waits_silently_while_mail_is_in_flight(
    watched: Host, oldest_seconds: int
) -> None:
    watched.snapshots = [states(notifications="unhealthy")]
    watched.transmitting = in_flight(1, oldest_seconds)

    assert watchdog.main() == 0
    assert len(watched.guards()) == 1
    assert watched.probes() == []
    assert watched.heals() == []
    assert not {"pyracast_runtime_restarted", "pyracast_runtime_unhealthy"} & set(watched.names())
    assert watched.heartbeat() == {
        "state": "ok",
        "deferred": {"notifications": "mail_transmitting"},
    }
    assert not watched.budget.exists()


@pytest.mark.parametrize("oldest_seconds", [MAIL_BUSY_SECONDS, 10 * MAIL_BUSY_SECONDS])
def test_mail_in_flight_longer_than_any_sender_may_be_busy_is_told_and_never_cut(
    watched: Host, oldest_seconds: int
) -> None:
    for _ in range(2):
        watched.next_run()
        watched.snapshots = [states(notifications="unhealthy")]
        watched.transmitting = in_flight(1, oldest_seconds)

        assert watchdog.main() == 0
        assert len(watched.guards()) == 1
        assert watched.probes() == []
        assert watched.heals() == []
        assert watched.details("pyracast_runtime_unhealthy") == [
            refused({"notifications": "unhealthy"}, "mail_transmitting")
        ]
        assert "pyracast_runtime_restarted" not in watched.names()
        assert watched.heartbeat() == {"state": "ok"}
        assert not watched.budget.exists()


def test_mail_in_flight_for_long_never_holds_back_the_worker_heal(watched: Host) -> None:
    stuck = states(worker="unhealthy", notifications="unhealthy")
    watched.snapshots = [stuck, stuck, states(notifications="unhealthy")]
    watched.transmitting = in_flight(1, MAIL_BUSY_SECONDS)

    assert watchdog.main() == 0
    assert watched.heals() == heal_commands("worker")
    assert watched.details("pyracast_runtime_restarted") == restarted(worker="unhealthy")
    assert watched.details("pyracast_runtime_unhealthy") == [
        refused({"notifications": "unhealthy"}, "mail_transmitting")
    ]
    assert watched.marks() == {"worker": [UPTIME]}


def test_a_stuck_notifications_worker_is_checked_for_mail_then_again_then_restarted(
    watched: Host,
) -> None:
    watched.snapshots = [
        states(notifications="unhealthy"),
        states(notifications="unhealthy"),
        HEALTHY,
    ]

    assert watchdog.main() == 0
    (guard,) = watched.guards()
    assert watched.timeout_of(guard) == 30
    assert [label(command) for command in watched.locked] == [
        "unit",
        "list",
        "inspect",
        "guard",
        "probe",
        "restart",
        "up",
        "list",
        "inspect",
    ]
    assert watched.heals() == heal_commands("notifications")
    assert watched.details("pyracast_runtime_restarted") == restarted(notifications="unhealthy")


@pytest.mark.parametrize(
    "answer",
    [
        (1, ""),
        (0, "not json"),
        (0, "[1]"),
        (0, '{"transmitting": "1", "oldest_seconds": 60}'),
        (0, '{"transmitting": 1}'),
        (0, '{"transmitting": 1, "oldest_seconds": -1}'),
        subprocess.TimeoutExpired("x", 30),
    ],
)
def test_unreadable_mail_state_leaves_notifications_running_and_still_heals_the_worker(
    watched: Host, answer: tuple[int, str] | BaseException
) -> None:
    stuck = states(worker="unhealthy", notifications="unhealthy")
    watched.snapshots = [stuck, stuck, states(notifications="unhealthy")]
    watched.transmitting = answer

    assert watchdog.main() == 0
    (guard,) = watched.guards()
    assert watched.timeout_of(guard) == 30
    assert watched.heals() == heal_commands("worker")
    assert watched.details("pyracast_runtime_restarted") == restarted(worker="unhealthy")
    assert watched.details("pyracast_runtime_unhealthy") == [
        refused({"notifications": "unhealthy"}, "mail_state_unreadable")
    ]


def test_a_paused_mail_consumer_is_left_to_the_operator_even_with_mail_in_flight(
    watched: Host,
) -> None:
    watched.snapshots = [states(notifications="paused")]
    watched.transmitting = in_flight(1)

    assert watchdog.main() == 0
    assert watched.guards() == []
    assert watched.probes() == []
    assert watched.heals() == []
    assert watched.details("pyracast_runtime_unhealthy") == [
        refused({"notifications": "paused"}, "paused")
    ]
    assert not watched.budget.exists()


def test_a_stopped_mail_consumer_is_only_started_so_one_back_meanwhile_is_not_cut(
    watched: Host,
) -> None:
    watched.snapshots = [states(notifications="exited"), states(notifications="exited"), HEALTHY]

    assert watchdog.main() == 0
    assert watched.guards() == []
    assert watched.probes() == []
    assert watched.heals() == [start_command("notifications")]
    assert watched.details("pyracast_runtime_restarted") == restarted(notifications="exited")


@pytest.mark.parametrize("service", ["dispatcher", "notifications"])
def test_an_application_container_the_engine_is_restarting_is_left_to_finish(
    watched: Host, service: str
) -> None:
    watched.snapshots = [states(**{service: "restarting"})]

    assert watchdog.main() == 0
    assert watched.guards() == []
    assert watched.heals() == []
    assert watched.details("pyracast_runtime_unhealthy") == [
        refused({service: "restarting"}, "left_to_docker")
    ]
    assert not watched.budget.exists()


@pytest.mark.parametrize(
    ("failure", "left", "healed"),
    [
        (states(worker="unhealthy"), watchdog.HEAL_STOP_SECONDS + 15, False),
        (states(worker="unhealthy"), watchdog.HEAL_STOP_SECONDS + 25, True),
        (states(api="missing"), 15, False),
        (states(api="missing"), 25, True),
    ],
)
def test_a_heal_starts_only_with_time_left_for_the_stop_the_start_and_the_inspection_after_it(
    watched: Host,
    monkeypatch: pytest.MonkeyPatch,
    failure: dict[str, str],
    left: float,
    healed: bool,
) -> None:
    clock = [1000.0]
    monkeypatch.setattr(
        watchdog, "time", SimpleNamespace(monotonic=lambda: clock[0], time=time.time)
    )

    def late() -> None:
        clock[0] = 1000.0 + watchdog.DEADLINE_SECONDS - left

    watched.on_lock = late
    watched.snapshots = [failure, failure, HEALTHY]
    (service,) = [name for name, state in failure.items() if state != "running"]

    assert watchdog.main() == 0
    assert bool(watched.heals()) is healed
    assert watched.budget.exists() is healed
    if healed:
        assert watched.heartbeat() == {"state": "ok"}
    else:
        assert watched.heartbeat() == {"state": "ok", "deferred": {service: "out_of_run_time"}}
        assert not {"pyracast_runtime_restarted", "pyracast_runtime_unhealthy"} & set(
            watched.names()
        )


def test_one_run_restarts_the_worker_defers_mail_and_reports_postgres_once(watched: Host) -> None:
    stuck = states(worker="unhealthy", notifications="unhealthy", postgres="unhealthy")
    watched.snapshots = [stuck, stuck, states(notifications="unhealthy", postgres="unhealthy")]
    watched.transmitting = in_flight(2)

    assert watchdog.main() == 0
    assert watched.heals() == heal_commands("worker")
    assert watched.details("pyracast_runtime_restarted") == restarted(worker="unhealthy")
    assert watched.details("pyracast_runtime_unhealthy") == [
        refused({"postgres": "unhealthy"}, "postgres_never_restarted")
    ]
    assert watched.heartbeat() == {
        "state": "ok",
        "deferred": {"notifications": "mail_transmitting"},
    }


def run_clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    clock = [1000.0]
    monkeypatch.setattr(
        watchdog, "time", SimpleNamespace(monotonic=lambda: clock[0], time=time.time)
    )
    return clock


@pytest.mark.parametrize(("left", "admitted"), [(124, False), (126, True)])
def test_a_later_stage_begins_only_with_time_for_its_probes_its_heal_and_the_inspection(
    watched: Host, monkeypatch: pytest.MonkeyPatch, left: float, admitted: bool
) -> None:
    clock = run_clock(monkeypatch)

    def slow_worker_stop(command: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        if command[-2:] == ["60", "worker"]:
            clock[0] = 1000.0 + watchdog.DEADLINE_SECONDS - left
        return watched.run(command, **options)

    monkeypatch.setattr(subprocess, "run", slow_worker_stop)
    stuck = states(worker="unhealthy", notifications="unhealthy")
    watched.snapshots = [stuck, stuck, HEALTHY]

    assert watchdog.main() == 0
    healed = ("worker", "notifications") if admitted else ("worker",)
    assert watched.details("pyracast_runtime_restarted") == restarted(
        **dict.fromkeys(healed, "unhealthy")
    )
    if admitted:
        assert watched.heals() == [
            ["restart", "--timeout", "60", "worker"],
            ["restart", "--timeout", "60", "notifications"],
            start_command("worker", "notifications"),
        ]
        assert watched.heartbeat() == {"state": "ok"}
    else:
        assert watched.guards() == []
        assert [command[command.index("-T") + 1] for command in watched.probes()] == ["worker"]
        assert watched.heals() == heal_commands("worker")
        assert watched.marks() == {"worker": [UPTIME]}
        assert watched.heartbeat() == {
            "state": "ok",
            "deferred": {"notifications": "out_of_run_time"},
        }


def test_a_stage_that_hangs_still_starts_and_reports_what_earlier_stages_healed(
    watched: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = run_clock(monkeypatch)

    def hung_mail_stop(command: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        answer = watched.run(command, **options)
        if command[-2:] == ["60", "notifications"]:
            clock[0] += options["timeout"]
            raise subprocess.TimeoutExpired(command, options["timeout"])
        return answer

    monkeypatch.setattr(subprocess, "run", hung_mail_stop)
    stuck = states(api="exited", worker="unhealthy", notifications="unhealthy")
    watched.snapshots = [stuck, stuck, states(notifications="unhealthy")]

    assert watchdog.main() == 1
    assert watched.heals()[-1] == start_command("api", "worker")
    assert watched.details("pyracast_runtime_restarted") == restarted(
        api="exited", worker="unhealthy"
    )
    assert {"step": "runtime", "outcome": "timeout"} in watched.details(
        "pyracast_watchdog_step_failed"
    )
    assert watched.marks() == {"api": [UPTIME], "worker": [UPTIME], "notifications": [UPTIME]}
    assert watched.heartbeat() == {"state": "runtime_failed"}


def test_a_hung_restart_still_starts_the_service_its_stage_only_had_to_start(
    watched: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = run_clock(monkeypatch)

    def hung_worker_stop(command: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        answer = watched.run(command, **options)
        if command[-2:] == ["60", "worker"]:
            clock[0] += options["timeout"]
            raise subprocess.TimeoutExpired(command, options["timeout"])
        return answer

    monkeypatch.setattr(subprocess, "run", hung_worker_stop)
    stuck = states(api="exited", worker="unhealthy")
    watched.snapshots = [stuck, stuck, states(worker="unhealthy")]

    assert watchdog.main() == 1
    (restart,) = watched.compose("restart", "--timeout", "60", "worker")
    spent = json.loads(watched.budgets[watched.commands.index(restart)] or "{}")
    assert spent["heals"] == {"api": [UPTIME], "worker": [UPTIME]}
    assert watched.heals()[-1] == start_command("api")
    assert watched.details("pyracast_runtime_restarted") == restarted(api="exited")
    assert watched.heartbeat() == {"state": "runtime_failed"}


def test_the_inspection_keeps_its_time_after_a_start_that_hangs(
    watched: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = run_clock(monkeypatch)

    def hung(command: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        answer = watched.run(command, **options)
        if command[-2:] == ["60", "notifications"] or "up" in command:
            clock[0] += options["timeout"]
            raise subprocess.TimeoutExpired(command, options["timeout"])
        return answer

    monkeypatch.setattr(subprocess, "run", hung)
    stuck = states(worker="unhealthy", notifications="unhealthy")
    watched.snapshots = [stuck, stuck, states(notifications="unhealthy")]

    assert watchdog.main() == 1
    (start,) = [index for index, command in enumerate(watched.commands) if "up" in command]
    inspection = [
        watched.timeouts[index]
        for index, command in enumerate(watched.commands)
        if index > start and command[:2] == ["docker", "inspect"]
    ]
    assert inspection
    assert min(inspection) >= watchdog.INSPECTION_SECONDS
    assert watched.details("pyracast_runtime_restarted") == restarted(worker="unhealthy")
    assert watched.heartbeat() == {"state": "runtime_failed"}


def test_a_confirmed_worker_is_marked_and_stopped_before_the_mail_guard_begins(
    watched: Host,
) -> None:
    stuck = states(worker="unhealthy", notifications="unhealthy")
    watched.snapshots = [stuck, stuck, HEALTHY]

    assert watchdog.main() == 0
    assert [label(command) for command in watched.locked] == [
        "unit",
        "list",
        "inspect",
        "probe",
        "restart",
        "guard",
        "probe",
        "restart",
        "up",
        "list",
        "inspect",
    ]
    assert [command[command.index("-T") + 1] for command in watched.probes()] == [
        "worker",
        "notifications",
    ]
    stops = [command for command in watched.heals() if command[0] == "restart"]
    assert [command[-1] for command in stops] == ["worker", "notifications"]
    marks = [
        json.loads(watched.budgets[watched.commands.index(command)] or "{}")["heals"]
        for command in watched.commands
        if "restart" in command
    ]
    assert marks == [{"worker": [UPTIME]}, {"worker": [UPTIME], "notifications": [UPTIME]}]


def test_a_deferred_notifications_check_is_never_read_and_the_worker_is_still_healed(
    watched: Host,
) -> None:
    stuck = states(worker="unhealthy", notifications="unhealthy")
    watched.snapshots = [stuck, stuck, states(notifications="unhealthy")]
    watched.checks["notifications"] = ["CMD-SHELL", "exit 1"]
    watched.transmitting = in_flight(1)

    assert watchdog.main() == 0
    assert watched.heals() == heal_commands("worker")
    assert watched.details("pyracast_runtime_restarted") == restarted(worker="unhealthy")
    assert watched.heartbeat() == {
        "state": "ok",
        "deferred": {"notifications": "mail_transmitting"},
    }


def test_a_check_the_watchdog_cannot_run_again_fails_the_step_and_heals_nothing(
    watched: Host,
) -> None:
    watched.snapshots = [states(worker="unhealthy")]
    watched.checks["worker"] = ["CMD-SHELL", "exit 1"]

    assert watchdog.main() == 1
    assert watched.probes() == []
    assert watched.heals() == []
    assert not watched.budget.exists()
    assert {"step": "runtime", "outcome": "error", "error_type": "ValueError"} in watched.details(
        "pyracast_watchdog_step_failed"
    )


def test_a_worker_whose_check_takes_its_whole_limit_is_restarted(watched: Host) -> None:
    watched.snapshots = [states(worker="unhealthy"), states(worker="unhealthy"), HEALTHY]
    watched.liveness["worker"] = subprocess.TimeoutExpired("x", 15)

    assert watchdog.main() == 0
    assert watched.heals() == heal_commands("worker")
    assert watched.details("pyracast_runtime_restarted") == restarted(worker="unhealthy")


@pytest.mark.parametrize("stuck", ["worker", "notifications"])
def test_a_probe_or_guard_cut_short_by_the_run_deadline_heals_nothing_and_fails_the_step(
    watched: Host, monkeypatch: pytest.MonkeyPatch, stuck: str
) -> None:
    clock = [1000.0]
    monkeypatch.setattr(
        watchdog, "time", SimpleNamespace(monotonic=lambda: clock[0], time=time.time)
    )

    def late() -> None:
        clock[0] += watchdog.DEADLINE_SECONDS - 10

    watched.on_lock = late
    watched.snapshots = [states(**{stuck: "unhealthy"})]
    watched.liveness[stuck] = subprocess.TimeoutExpired("x", 10)
    watched.transmitting = subprocess.TimeoutExpired("x", 10)

    assert watchdog.main() == 1
    assert watched.heals() == []
    assert not watched.budget.exists()
    assert not {"pyracast_runtime_restarted", "pyracast_runtime_unhealthy"} & set(watched.names())
    assert {"step": "runtime", "outcome": "timeout"} in watched.details(
        "pyracast_watchdog_step_failed"
    )


@pytest.mark.parametrize("gate", GATES)
@pytest.mark.parametrize("stuck", ["notifications", "worker", "rabbitmq", "postgres_exited"])
def test_nothing_is_probed_or_healed_while_the_host_is_held(
    watched: Host, gate: str, stuck: str
) -> None:
    failure = (
        states(postgres="exited") if stuck == "postgres_exited" else states(**{stuck: "unhealthy"})
    )
    watched.snapshots = [failure]
    close_gate(watched, gate)

    watchdog.main()
    assert watched.guards() == []
    assert watched.probes() == []
    assert watched.heals() == []
    assert not {"pyracast_runtime_restarted", "pyracast_runtime_unhealthy"} & set(watched.names())
    assert not watched.budget.exists()


@pytest.mark.parametrize("answer", [1, subprocess.TimeoutExpired("x", 20)])
def test_rabbitmq_is_restarted_when_unhealthy_and_its_runtime_does_not_answer(
    watched: Host, answer: int | BaseException
) -> None:
    watched.snapshots = [states(rabbitmq="unhealthy"), states(rabbitmq="unhealthy"), HEALTHY]
    watched.ping = answer

    assert watchdog.main() == 0
    (ping,) = watched.compose("exec", "-T", "rabbitmq", *PING)
    assert watched.timeout_of(ping) == 20
    assert ping in watched.locked
    assert watched.heals() == [
        ["restart", "--timeout", "60", "rabbitmq"],
        start_command("rabbitmq"),
    ]
    assert watched.details("pyracast_runtime_restarted") == restarted(rabbitmq="unhealthy")


def test_rabbitmq_that_answers_ping_is_reported_and_not_restarted(watched: Host) -> None:
    watched.snapshots = [states(rabbitmq="unhealthy")]
    watched.ping = 0

    assert watchdog.main() == 0
    assert watched.heals() == []
    assert watched.details("pyracast_runtime_unhealthy") == [
        refused({"rabbitmq": "unhealthy"}, "broker_answers")
    ]
    assert not watched.budget.exists()


def test_a_ping_cut_short_by_the_run_deadline_heals_nothing_and_fails_the_step(
    watched: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [1000.0]
    monkeypatch.setattr(
        watchdog, "time", SimpleNamespace(monotonic=lambda: clock[0], time=time.time)
    )

    def late() -> None:
        clock[0] += watchdog.DEADLINE_SECONDS - 15

    watched.on_lock = late
    watched.snapshots = [states(rabbitmq="unhealthy")]
    watched.ping = subprocess.TimeoutExpired("x", 15)

    assert watchdog.main() == 1
    (ping,) = watched.compose("exec", "-T", "rabbitmq", *PING)
    assert watched.timeout_of(ping) == 15
    assert watched.heals() == []
    assert not watched.budget.exists()
    assert not {"pyracast_runtime_restarted", "pyracast_runtime_unhealthy"} & set(watched.names())
    assert {"step": "runtime", "outcome": "timeout"} in watched.details(
        "pyracast_watchdog_step_failed"
    )


def test_a_delivery_report_never_restarts_anything(watched: Host) -> None:
    output = delivery_report(
        alarms={"overdue_collections": 3, "overdue_notifications": 2},
        broker={"reachable": False},
    )

    for uptime in (UPTIME, UPTIME + LASTING):
        assert delivery_check(watched, uptime, output) == 0
        assert watched.heals() == []
        assert watched.compose("exec", "-T", "rabbitmq", *PING) == []
        assert not watched.budget.exists()
    assert watched.details("pyracast_delivery_unhealthy")


@pytest.mark.parametrize(("service", "state"), [("postgres", "exited"), ("rabbitmq", "created")])
def test_a_stopped_support_service_is_started_and_never_restarted(
    watched: Host, service: str, state: str
) -> None:
    watched.snapshots = [states(**{service: state}), states(**{service: state}), HEALTHY]

    assert watchdog.main() == 0
    assert watched.heals() == [start_command(service)]
    assert watched.details("pyracast_runtime_restarted") == restarted(**{service: state})


@pytest.mark.parametrize("worker", ["unhealthy", "exited"])
def test_a_run_that_starts_a_support_service_leaves_the_worker_to_the_next_run(
    watched: Host, worker: str
) -> None:
    failure = states(postgres="exited", worker=worker)
    watched.snapshots = [failure, failure, states(worker=worker)]

    assert watchdog.main() == 0
    assert watched.probes() == []
    assert watched.heals() == [start_command("postgres")]
    assert watched.details("pyracast_runtime_restarted") == restarted(postgres="exited")
    assert "pyracast_runtime_unhealthy" not in watched.names()

    watched.next_run()
    watched.snapshots = [states(worker=worker), states(worker=worker), HEALTHY]
    assert watchdog.main() == 0
    assert watched.heals() == (
        heal_commands("worker") if worker == "unhealthy" else [start_command("worker")]
    )
    assert watched.details("pyracast_runtime_restarted") == restarted(worker=worker)


def test_a_missing_broker_is_created_before_the_worker_is_started(watched: Host) -> None:
    failure = states(rabbitmq="missing", worker="exited")
    watched.snapshots = [failure, failure, states(worker="exited")]

    assert watchdog.main() == 0
    assert watched.heals() == [start_command("rabbitmq")]

    watched.next_run()
    watched.snapshots = [states(worker="exited"), states(worker="exited"), HEALTHY]
    assert watchdog.main() == 0
    assert watched.heals() == [start_command("worker")]


@pytest.mark.parametrize("lock_free", [True, False])
def test_a_running_unhealthy_postgres_is_reported_and_never_restarted(
    watched: Host, lock_free: bool
) -> None:
    watched.snapshots = [states(postgres="unhealthy")]
    watched.lock_free = lock_free

    assert watchdog.main() == 0
    assert watched.heals() == []
    assert watched.details("pyracast_runtime_unhealthy") == [
        refused({"postgres": "unhealthy"}, "postgres_never_restarted")
    ]


@pytest.mark.parametrize("state", ["restarting", "dead"])
@pytest.mark.parametrize("service", ["postgres", "rabbitmq"])
def test_a_support_service_docker_is_restarting_or_has_given_up_is_left_to_docker(
    watched: Host, service: str, state: str
) -> None:
    watched.snapshots = [states(**{service: state})]

    assert watchdog.main() == 0
    assert watched.heals() == []
    assert watched.compose("exec", "-T", "rabbitmq", *PING) == []
    assert watched.details("pyracast_runtime_unhealthy") == [
        refused({service: state}, "left_to_docker")
    ]


def stuck_after_every_heal(watched: Host) -> None:
    watched.snapshots = [states(worker="unhealthy"), states(worker="unhealthy"), HEALTHY]


def test_three_heals_of_one_service_within_an_hour_reach_the_cap_until_the_first_leaves_it(
    watched: Host,
) -> None:
    for run in range(3):
        watched.next_run(uptime=UPTIME + 60 * run)
        stuck_after_every_heal(watched)
        assert watchdog.main() == 0
        assert watched.heals() == heal_commands("worker")

    watched.next_run(uptime=UPTIME + 600)
    watched.snapshots = [states(worker="unhealthy")]
    assert watchdog.main() == 0
    assert watched.heals() == []
    assert watched.probes() == []
    assert watched.details("pyracast_runtime_unhealthy") == [
        {"services": {"worker": "unhealthy"}, "heal": "cap_reached"}
    ]

    watched.next_run(uptime=UPTIME + 3601)
    stuck_after_every_heal(watched)
    assert watchdog.main() == 0
    assert watched.heals() == heal_commands("worker")
    assert watched.marks() == {"worker": [UPTIME + 60, UPTIME + 120, UPTIME + 3601]}


def test_heals_of_an_earlier_boot_count_nothing(watched: Host) -> None:
    watched.budget.write_text(
        json.dumps({"boot_id": "boot-a", "heals": {"worker": [UPTIME - 30, UPTIME - 20, UPTIME]}})
    )
    watched.next_run(boot="boot-b", uptime=200)
    stuck_after_every_heal(watched)

    assert watchdog.main() == 0
    assert watched.heals() == heal_commands("worker")
    assert watched.marks() == {"worker": [200]}


@pytest.mark.parametrize(
    "record",
    ["not json", '["boot-a"]', '{"boot_id": "boot-a", "heals": [3600, 3601, 3602]}'],
)
def test_an_unreadable_budget_counts_nothing_and_is_replaced(watched: Host, record: str) -> None:
    watched.budget.write_text(record)
    stuck_after_every_heal(watched)

    assert watchdog.main() == 0
    assert watched.heals() == heal_commands("worker")
    assert watched.marks() == {"worker": [UPTIME]}


def test_a_heal_cut_off_by_the_run_still_spends_its_mark(
    watched: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    def hung(command: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        result = watched.run(command, **options)
        if "up" in command:
            raise subprocess.TimeoutExpired(command, options["timeout"])
        return result

    monkeypatch.setattr(subprocess, "run", hung)
    for run in range(3):
        watched.next_run(uptime=UPTIME + 60 * run)
        watched.snapshots = [states(worker="exited")]
        assert watchdog.main() == 1
        assert watched.details("pyracast_watchdog_step_failed") == [
            {"step": "runtime", "outcome": "timeout"}
        ]

    watched.next_run(uptime=UPTIME + 600)
    watched.snapshots = [states(worker="exited")]
    assert watchdog.main() == 0
    assert watched.heals() == []
    assert watched.details("pyracast_runtime_unhealthy") == [
        {"services": {"worker": "exited"}, "heal": "cap_reached"}
    ]


def test_a_budget_that_cannot_be_written_stops_the_heal_before_any_action(
    watched: Host, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(host, "RESTART_BUDGET", tmp_path / "absent" / "restart-budget.json")
    watched.snapshots = [states(worker="exited")]

    assert watchdog.main() == 1
    assert watched.heals() == []
    assert watched.details("pyracast_watchdog_step_failed") == [
        {"step": "runtime", "outcome": "error", "error_type": "FileNotFoundError"}
    ]


def test_each_service_has_its_own_budget(watched: Host) -> None:
    watched.budget.write_text(
        json.dumps({"boot_id": "boot-a", "heals": {"worker": [UPTIME - 30, UPTIME - 20, UPTIME]}})
    )
    failure = states(worker="unhealthy", api="exited")
    watched.snapshots = [failure, failure, states(worker="unhealthy")]

    assert watchdog.main() == 0
    assert watched.heals() == [start_command("api")]
    assert watched.details("pyracast_runtime_restarted") == restarted(api="exited")
    assert watched.details("pyracast_runtime_unhealthy") == [
        {"services": {"worker": "unhealthy"}, "heal": "cap_reached"}
    ]
    assert watched.marks() == {"worker": [UPTIME - 30, UPTIME - 20, UPTIME], "api": [UPTIME]}


MORNING_REPORTS = [
    ("05:30", 0, {}, [], True),
    ("05:41", 1, {"overdue_collections": 4}, [], True),
    ("05:52", 1, {"morning_weather_late": 1}, ["method"], True),
    ("06:30", 1, {"overdue_notifications": 2}, [], True),
    ("07:10", 1, {"overdue_collections": 1}, ["collection"], False),
    ("09:30", 0, {}, [], True),
]


def test_no_heal_fires_on_a_normal_or_slow_morning(watched: Host, tmp_path: Path) -> None:
    liveness = importlib.import_module("pyracast.background.liveness")
    middleware = importlib.import_module("pyracast.background.liveness_middleware")
    directory = tmp_path / "worker-liveness"
    directory.mkdir()
    actor = "collect_epias"
    liveness.mark_busy(directory, 1, actor, middleware.liveness_bound(actor).total_seconds())
    at_its_bound = deadlines.ACTORS[actor].longest_run.total_seconds()
    worker = "unhealthy" if liveness.stuck_actors(directory, at_its_bound) else "healthy"

    for _time, code, alarms, phases, reachable in MORNING_REPORTS:
        watched.next_run()
        watched.delivery_checked.unlink(missing_ok=True)
        watched.snapshots = [states(worker=worker)]
        watched.delivery = code
        watched.delivery_output = json.dumps(
            {
                "alarms": alarms,
                "unhealthy_dispatch_phases": phases,
                "broker": {"reachable": reachable},
                "notices": [],
            }
        )
        assert watchdog.main() == 0
        assert watched.heals() == []
        assert watched.probes() == []
        assert watched.guards() == []
        assert not {"pyracast_runtime_restarted", "pyracast_runtime_unhealthy"} & set(
            watched.names()
        )
    assert worker == "healthy"
    assert not watched.budget.exists()


def test_blocked_release_reports_heartbeat_and_capacity_without_touching_containers(
    watched: Host,
) -> None:
    watched.blocked.touch()
    watched.free["/"] = 5
    watched.backed_up(age=3 * 3600)
    watched.rehearsed("failed", age=DAY)

    assert watchdog.main() == 0
    assert watched.commands == []
    assert watched.names() == ["pyracast_host_capacity", "pyracast_watchdog_heartbeat"]
    assert watched.heartbeat() == {"state": "blocked"}


@pytest.mark.parametrize(
    ("age", "events"),
    [
        (29 * 60, []),
        (31 * 60, [{"hours": 0.5, "recovery": "longer_than_a_release"}]),
        (5 * DAY, [{"hours": 120.0, "recovery": "longer_than_a_release"}]),
    ],
)
def test_a_release_blocked_for_longer_than_a_release_is_reported_with_its_age(
    watched: Host, age: float, events: list[dict[str, object]]
) -> None:
    watched.blocked.touch()
    stamp = time.time() - age
    os.utime(watched.blocked, (stamp, stamp))

    assert watchdog.main() == 0
    assert watched.details("pyracast_release_blocked") == events
    assert watched.heartbeat() == {"state": "blocked"}


@pytest.mark.parametrize(
    ("began", "events"),
    [
        (29 * 60, []),
        (31 * 60, [{"hours": 0.5, "recovery": "longer_than_a_release"}]),
        (DAY, [{"hours": 24.0, "recovery": "longer_than_a_release"}]),
    ],
)
def test_a_block_counts_from_the_attempt_that_began_it_while_later_attempts_follow(
    watched: Host, began: float, events: list[dict[str, object]]
) -> None:
    start = datetime.datetime.fromtimestamp(time.time() - began, datetime.UTC)
    watched.blocked.write_text(
        json.dumps({"revision": "a" * 40, "started_at": start.strftime("%Y-%m-%dT%H:%M:%SZ")})
        + "\n"
    )
    # Attempts every few minutes; the latest one a minute ago.
    latest = time.time() - 60
    os.utime(watched.blocked, (latest, latest))

    assert watchdog.main() == 0
    assert watched.details("pyracast_release_blocked") == events
    assert watched.heartbeat() == {"state": "blocked"}


@pytest.mark.parametrize(
    "content",
    [
        "",
        "3f2a9c0d4e5b6a7f8091a2b3c4d5e6f7\n",
        "1234\n",
        "[]",
        '{"revision": "abc"}',
        '{"started_at": 7}',
        '{"started_at": "yesterday"}',
        '{"started_at": "2026-11-20T10:00:00"}',
    ],
)
def test_a_marker_without_a_recorded_start_counts_from_its_file_time(
    watched: Host, content: str
) -> None:
    watched.blocked.write_text(content)
    stamp = time.time() - 2 * 3600
    os.utime(watched.blocked, (stamp, stamp))

    assert watchdog.main() == 0
    assert watched.details("pyracast_release_blocked") == [
        {"hours": 2.0, "recovery": "longer_than_a_release"}
    ]


@pytest.mark.parametrize("ended_before", ["stat", "read"])
def test_a_block_that_ends_while_it_is_checked_is_not_reported(
    watched: Host, monkeypatch: pytest.MonkeyPatch, ended_before: str
) -> None:
    def ended() -> os.stat_result:
        raise FileNotFoundError(watched.blocked)

    # Had it not ended, its file time would report a two-hour block.
    watched.blocked.touch()
    stamp = time.time() - 2 * 3600
    os.utime(watched.blocked, (stamp, stamp))
    status = ended if ended_before == "stat" else watched.blocked.stat
    monkeypatch.setattr(
        host,
        "RELEASE_BLOCKED",
        SimpleNamespace(exists=lambda: True, read_text=ended, stat=status),
    )

    assert watchdog.main() == 0
    assert watched.names() == ["pyracast_watchdog_heartbeat"]
    assert watched.heartbeat() == {"state": "blocked"}


@pytest.mark.parametrize(
    ("unit", "reported"), [("inactive", True), ("failed", True), ("deactivating", False)]
)
def test_inactive_application_unit_is_reported_without_recovery(
    watched: Host, unit: str, reported: bool
) -> None:
    watched.unit = unit
    watched.snapshots = [states(worker="exited")]
    watched.backed_up(age=3 * 3600)

    assert watchdog.main() == 0
    assert {command[0] for command in watched.commands} == {"systemctl"}
    assert watched.names() == [
        "pyracast_backup_failed",
        *(["pyracast_runtime_unhealthy"] if reported else []),
        "pyracast_watchdog_heartbeat",
    ]
    assert watched.details("pyracast_runtime_unhealthy") == (
        [{"unit_state": unit}] if reported else []
    )
    assert watched.heartbeat() == {"state": "unit_failed", "unit_state": unit}


@pytest.mark.parametrize(("retries", "reported"), [(3, False), (4, True), (90, True)])
def test_a_start_that_keeps_failing_is_reported_until_it_works(
    watched: Host, retries: int, reported: bool
) -> None:
    watched.unit = "activating"
    watched.retries = retries

    assert watchdog.main() == 0
    assert watched.details("pyracast_runtime_unhealthy") == (
        [{"unit_state": "activating", "retries": retries}] if reported else []
    )
    assert watched.heals() == []
    assert watched.heartbeat() == {"state": "unit_failed", "unit_state": "activating"}


@pytest.mark.parametrize("unit", ["inactive", "activating"])
@pytest.mark.parametrize("meanwhile", ["release_running", "release_blocked", "unit_started"])
def test_a_unit_that_is_down_is_not_reported_while_a_release_holds_or_changes_it(
    watched: Host, meanwhile: str, unit: str
) -> None:
    watched.unit = unit
    watched.retries = 9
    if meanwhile == "release_running":
        watched.lock_free = False
    elif meanwhile == "release_blocked":
        watched.on_lock = watched.blocked.touch
    else:
        watched.on_lock = lambda: setattr(watched, "unit", "active")

    assert watchdog.main() == 0
    assert "pyracast_runtime_unhealthy" not in watched.names()
    assert watched.heartbeat() == {"state": "unit_failed", "unit_state": unit}


@pytest.mark.parametrize(
    ("age", "runs"), [(60, False), (watchdog.DELIVERY_INTERVAL_SECONDS, True), (-3600, True)]
)
def test_delivery_check_runs_at_most_every_five_minutes(
    watched: Host, age: float, runs: bool
) -> None:
    watched.delivery_checked.touch()
    stamp = time.time() - age
    os.utime(watched.delivery_checked, (stamp, stamp))
    watched.delivery = 1

    watchdog.main()
    assert bool(watched.compose("pyracast", "check_delivery_health", "--record")) is runs
    assert (watched.delivery_checked.stat().st_mtime != pytest.approx(stamp, abs=1)) is runs


def test_first_delivery_check_runs_and_records_its_time(watched: Host) -> None:
    watchdog.main()
    assert watched.compose("pyracast", "check_delivery_health", "--record")
    assert watched.delivery_checked.exists()
    assert "pyracast_delivery_unhealthy" not in watched.names()


def test_an_unhealthy_delivery_report_names_its_failing_checks_and_counts(watched: Host) -> None:
    output = delivery_report(
        healthy=False,
        alarms={"overdue_collections": 2, "failed_mail": 1},
        overdue_collections=2,
        paused_notifications=4,
        unhealthy_dispatch_phases=["collection"],
        broker={
            "reachable": True,
            "queues": {
                "collections": {"missing": True, "messages": 0},
                "notifications": {"missing": False, "messages": 3},
            },
        },
        missing_queues=["collections"],
    )

    assert lasting_delivery_check(watched, output) == 0
    assert watched.details("pyracast_delivery_unhealthy") == [
        {
            "alarms": {"overdue_collections": 2, "failed_mail": 1},
            "dispatch_phases": ["collection"],
            "broker_unreachable": False,
            "missing_queues": ["collections"],
            "unconsumed_queues": [],
            "checks": "dispatch_phases,failed_mail,missing_queues,overdue_collections",
        }
    ]
    assert "pyracast_runtime_unhealthy" not in watched.names()


def test_an_unreachable_broker_is_named_by_the_delivery_alert(watched: Host) -> None:
    lasting_delivery_check(watched, delivery_report(broker={"reachable": False}))

    assert watched.details("pyracast_delivery_unhealthy") == [
        {
            "alarms": {},
            "dispatch_phases": [],
            "broker_unreachable": True,
            "missing_queues": [],
            "unconsumed_queues": [],
            "checks": "broker_unreachable",
        }
    ]


@pytest.mark.parametrize(
    "output",
    [
        "",
        "not json",
        "[]",
        delivery_report(alarms=None),
        delivery_report(alarms=[]),
        delivery_report(unhealthy_dispatch_phases="collection"),
        delivery_report(broker="down"),
        delivery_report(missing_queues=None),
        delivery_report(missing_queues="outages"),
        delivery_report(unconsumed_queues=None),
        delivery_report(unconsumed_queues=[1]),
        delivery_report(notices=None),
        delivery_report(notices=[{"number": 7}]),
    ],
)
def test_a_delivery_check_without_a_readable_report_says_so(watched: Host, output: str) -> None:
    assert lasting_delivery_check(watched, output) == 0
    assert watched.details("pyracast_delivery_unhealthy") == [
        {"outcome": "unreadable", "exit_status": 1, "checks": "unreadable"}
    ]
    assert watched.details("pyracast_delivery_unreadable") == [{"reason": "1"}]


def notice(number: int, *, ended: bool) -> dict[str, object]:
    faults = "Eksik tahminler (2 santral)"
    return {"number": number, "ended": ended, "faults": faults, "advice": "Tahmini kontrol edin."}


@pytest.mark.parametrize("code", [0, 1])
def test_each_notice_of_the_report_is_written_and_then_acknowledged(
    watched: Host, code: int
) -> None:
    output = delivery_report(
        alarms={"tomorrow_missing": 2} if code else {},
        notices=[notice(7, ended=False), notice(5, ended=True)],
    )

    assert delivery_check(watched, UPTIME, output, code) == 0

    assert watched.details("pyracast_fault_began") == [
        {
            "notice": "7",
            "faults": "Eksik tahminler (2 santral)",
            "advice": "Tahmini kontrol edin.",
        }
    ]
    assert watched.details("pyracast_fault_ended") == [
        {"notice": "5", "faults": "Eksik tahminler (2 santral)"}
    ]
    assert len(watched.compose("pyracast", "fault_notice_sent", "7")) == 1
    assert len(watched.compose("pyracast", "fault_notice_sent", "5", "--ended")) == 1


def test_a_notice_whose_line_the_log_refused_is_not_acknowledged(
    watched: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refused(event: str, severity: str, **fields: Any) -> bool:
        watched.report(event, severity, **fields)
        return not event.startswith("pyracast_fault_")

    monkeypatch.setattr(watchdog, "report", refused)
    notices = [notice(7, ended=False), notice(5, ended=True)]

    delivery_check(watched, UPTIME, delivery_report(notices=notices), code=0)

    assert {"pyracast_fault_began", "pyracast_fault_ended"} <= set(watched.names())
    assert not [command for command in watched.commands if "fault_notice_sent" in command]


def test_a_delivery_failure_is_sent_only_once_it_has_lasted_twenty_minutes(watched: Host) -> None:
    output = delivery_report(alarms={"failed_collections": 1})

    for uptime in range(UPTIME, UPTIME + LASTING, 300):
        delivery_check(watched, uptime, output)
        assert "pyracast_delivery_unhealthy" not in watched.names(), uptime
        assert watched.heartbeat() == {"state": "ok"}

    delivery_check(watched, UPTIME + LASTING, output)
    assert watched.details("pyracast_delivery_unhealthy") == [
        {
            "alarms": {"failed_collections": 1},
            "dispatch_phases": [],
            "broker_unreachable": False,
            "missing_queues": [],
            "unconsumed_queues": [],
            "checks": "failed_collections",
        }
    ]
    delivery_check(watched, UPTIME + LASTING + 300, output)
    assert len(watched.details("pyracast_delivery_unhealthy")) == 1


def blocked_run(watched: Host, uptime: float) -> None:
    watched.next_run(uptime=uptime)
    watched.blocked.touch()
    watchdog.main()
    watched.blocked.unlink()


def stopped_unit_run(watched: Host, uptime: float) -> None:
    watched.next_run(uptime=uptime)
    watched.unit = "inactive"
    watchdog.main()
    watched.unit = "active"


def healthy_run(watched: Host, uptime: float) -> None:
    delivery_check(watched, uptime, delivery_report(), code=0)


@pytest.mark.parametrize("between", [healthy_run, blocked_run, stopped_unit_run])
def test_a_healthy_report_a_maintenance_or_a_stopped_unit_starts_the_count_again(
    watched: Host, between: Callable[[Host, float], None]
) -> None:
    output = delivery_report(alarms={"overdue_collections": 1})
    delivery_check(watched, UPTIME, output)
    between(watched, UPTIME + 300)

    for uptime in (UPTIME + 600, UPTIME + LASTING + 300):
        delivery_check(watched, uptime, output)
        assert "pyracast_delivery_unhealthy" not in watched.names(), uptime
    delivery_check(watched, UPTIME + LASTING + 600, output)
    assert len(watched.details("pyracast_delivery_unhealthy")) == 1


RELEASES = [UPTIME + number * 15 * 60 for number in range(10)]


def reported(watched: Host, uptime: float, output: str) -> list[object]:
    delivery_check(watched, uptime, output)
    return [line["checks"] for line in watched.details("pyracast_delivery_unhealthy")]


def test_a_failure_that_outlasts_an_hour_of_releases_is_reported(watched: Host) -> None:
    output = delivery_report(alarms={"tomorrow_missing": 1})
    first_seen = UPTIME + 5 * 60
    for release in RELEASES:
        blocked_run(watched, release)
        for uptime in (release + 5 * 60, release + 10 * 60):
            expected = ["tomorrow_missing"] if uptime >= first_seen + 3600 else []
            assert reported(watched, uptime, output) == expected, uptime


def test_a_healthy_report_between_releases_ends_the_failure_they_interrupt(watched: Host) -> None:
    output = delivery_report(alarms={"overdue_collections": 1})
    for release in RELEASES:
        blocked_run(watched, release)
        assert reported(watched, release + 5 * 60, output) == []
        healthy_run(watched, release + 10 * 60)
    assert not watched.delivery_failures.exists()


def test_a_failure_first_seen_in_the_hour_before_a_release_gets_its_settling_time(
    watched: Host,
) -> None:
    output = delivery_report(alarms={"overdue_collections": 1})
    delivery_check(watched, UPTIME, output)
    blocked_run(watched, UPTIME + 300)

    assert reported(watched, UPTIME + 600, output) == []
    assert reported(watched, UPTIME + 600 + LASTING, output) == ["overdue_collections"]


def test_marks_of_the_release_before_standing_marks_count_across_releases(watched: Host) -> None:
    output = delivery_report(alarms={"overdue_collections": 1})
    watched.delivery_failures.write_text(
        json.dumps({"boot_id": "boot-a", "first_seen": {"overdue_collections": UPTIME}})
    )
    blocked_run(watched, UPTIME + 300)

    assert reported(watched, UPTIME + 3300, output) == []
    assert reported(watched, UPTIME + 3600, output) == ["overdue_collections"]


def test_a_failure_seen_in_an_earlier_boot_starts_its_count_again(watched: Host) -> None:
    output = delivery_report(alarms={"overdue_collections": 1})
    delivery_check(watched, UPTIME, output)

    watched.next_run(boot="boot-b")
    delivery_check(watched, 2 * LASTING, output)
    assert "pyracast_delivery_unhealthy" not in watched.names()
    delivery_check(watched, 3 * LASTING, output)
    assert len(watched.details("pyracast_delivery_unhealthy")) == 1


@pytest.mark.parametrize("record", ["not json", '["boot-a"]', '{"boot_id": "boot-a"}'])
def test_an_unreadable_failure_record_counts_from_the_run_that_finds_it(
    watched: Host, record: str
) -> None:
    output = delivery_report(alarms={"overdue_collections": 1})
    watched.delivery_failures.write_text(record)

    delivery_check(watched, UPTIME, output)
    assert "pyracast_delivery_unhealthy" not in watched.names()
    delivery_check(watched, UPTIME + LASTING, output)
    assert len(watched.details("pyracast_delivery_unhealthy")) == 1


@pytest.mark.parametrize("then", ["unreadable", "readable"])
def test_an_unreadable_report_keeps_the_count_of_a_failure_it_cannot_see(
    watched: Host, then: str
) -> None:
    failing = delivery_report(alarms={"failed_collections": 1})
    delivery_check(watched, UPTIME, failing)
    for uptime in range(UPTIME + 300, UPTIME + LASTING + 1, 300):
        delivery_check(watched, uptime, "not json")
        assert "pyracast_delivery_unhealthy" not in watched.names(), uptime

    delivery_check(watched, UPTIME + LASTING + 300, "not json" if then == "unreadable" else failing)
    ((line,),) = [watched.details("pyracast_delivery_unhealthy")]
    if then == "unreadable":
        assert line == {"outcome": "unreadable", "exit_status": 1, "checks": "unreadable"}
    else:
        assert line["checks"] == "failed_collections"


def test_checks_name_only_the_failures_that_have_lasted(watched: Host) -> None:
    first = delivery_report(alarms={"failed_collections": 1})
    both = delivery_report(alarms={"failed_collections": 1, "tomorrow_missing": 2})
    lasting_delivery_check(watched, first)
    assert [line["checks"] for line in watched.details("pyracast_delivery_unhealthy")] == [
        "failed_collections"
    ]

    for uptime in range(UPTIME + LASTING + 300, UPTIME + 2 * LASTING + 300, 300):
        delivery_check(watched, uptime, both)
        assert [line["checks"] for line in watched.details("pyracast_delivery_unhealthy")] == [
            "failed_collections"
        ], uptime
        assert watched.details("pyracast_delivery_unhealthy")[0]["alarms"] == {
            "failed_collections": 1,
            "tomorrow_missing": 2,
        }
    delivery_check(watched, UPTIME + 2 * LASTING + 300, both)
    assert [line["checks"] for line in watched.details("pyracast_delivery_unhealthy")] == [
        "failed_collections,tomorrow_missing"
    ]


def test_checks_name_fields_never_queues_or_phases(watched: Host) -> None:
    lasting_delivery_check(
        watched,
        delivery_report(
            alarms={"overdue_method_jobs": 1},
            unhealthy_dispatch_phases=["method", "collection"],
            broker={"reachable": False},
            missing_queues=["outages"],
            unconsumed_queues=["method"],
        ),
    )

    ((line,),) = [watched.details("pyracast_delivery_unhealthy")]
    assert line["checks"] == (
        "broker_unreachable,dispatch_phases,missing_queues,overdue_method_jobs,unconsumed_queues"
    )


def test_the_delivery_line_carries_the_reports_queue_lists_not_the_brokers(
    watched: Host,
) -> None:
    lasting_delivery_check(
        watched,
        delivery_report(
            broker={
                "reachable": True,
                "queues": {
                    "notifications": {"missing": False, "messages": 4, "consumers": 1},
                    "outages": {"missing": True},
                },
            },
            unconsumed_queues=["notifications"],
        ),
    )

    ((line,),) = [watched.details("pyracast_delivery_unhealthy")]
    assert (line["missing_queues"], line["unconsumed_queues"], line["checks"]) == (
        [],
        ["notifications"],
        "unconsumed_queues",
    )


def test_a_failure_record_that_cannot_be_stored_still_sends_the_lasting_line(
    watched: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = delivery_report(alarms={"overdue_collections": 1})
    delivery_check(watched, UPTIME, output)
    assert "pyracast_delivery_unhealthy" not in watched.names()
    write = backup.write_atomically

    def disk_full(path: Path, content: str) -> None:
        if path == watched.delivery_failures:
            raise OSError(28, "No space left on device")
        write(path, content)

    monkeypatch.setattr(backup, "write_atomically", disk_full)

    assert delivery_check(watched, UPTIME + LASTING, output) == 1
    assert watched.names()[-3:] == [
        "pyracast_delivery_unhealthy",
        "pyracast_watchdog_step_failed",
        "pyracast_watchdog_heartbeat",
    ]
    assert watched.details("pyracast_watchdog_step_failed") == [
        {"step": "delivery", "outcome": "error", "error_type": "OSError"}
    ]


def test_a_healthy_report_leaves_no_failure_record_and_needs_no_disk_space(
    watched: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    delivery_check(watched, UPTIME, delivery_report(alarms={"overdue_collections": 1}))
    assert watched.delivery_failures.exists()
    write = backup.write_atomically

    def disk_full(path: Path, content: str) -> None:
        if path == watched.delivery_failures:
            raise OSError(28, "No space left on device")
        write(path, content)

    monkeypatch.setattr(backup, "write_atomically", disk_full)

    assert delivery_check(watched, UPTIME + 300, delivery_report(), code=0) == 0
    assert not watched.delivery_failures.exists()
    assert "pyracast_watchdog_step_failed" not in watched.names()


def test_a_failure_record_that_cannot_be_forgotten_still_ends_in_a_heartbeat(
    watched: Host, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    undeletable = tmp_path / "undeletable"
    undeletable.mkdir()
    monkeypatch.setattr(host, "DELIVERY_FAILURES", undeletable, raising=False)
    watched.unit = "inactive"

    assert watchdog.main() == 1
    assert watched.details("pyracast_watchdog_step_failed") == [
        {"step": "delivery_failures", "outcome": "error", "error_type": "IsADirectoryError"}
    ]
    assert watched.heartbeat() == {"state": "unit_failed", "unit_state": "inactive"}


def step_wall_clock(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    stepped = time.time() + seconds
    monkeypatch.setattr(time, "time", lambda: stepped)


@pytest.mark.parametrize("step", [-DAY, 0, DAY])
@pytest.mark.parametrize(("age", "stale"), [(60, False), (2 * 3600, True)])
def test_backup_age_is_measured_in_uptime_so_a_clock_step_neither_hides_nor_fakes_staleness(
    watched: Host, monkeypatch: pytest.MonkeyPatch, step: float, age: float, stale: bool
) -> None:
    mark = {"boot_id": "boot-a", "uptime_seconds": UPTIME - age}
    watched.last_backup.write_text(json.dumps({"object": "postgres/x.dump", "mark": mark}))
    step_wall_clock(monkeypatch, step)

    watchdog.main()
    assert ("pyracast_backup_failed" in watched.names()) is stale


@pytest.mark.parametrize(("uptime", "stale"), [(600, False), (3 * 3600, True)])
@pytest.mark.parametrize(
    "pointer",
    [
        {"object": "postgres/x.dump", "mark": {"boot_id": "boot-z", "uptime_seconds": 10}},
        {"object": "postgres/x.dump", "completed_at": 0},
        ["not", "a", "pointer"],
        "not json",
        None,
    ],
)
def test_a_backup_not_recorded_in_this_boot_is_stale_once_the_boot_outlasts_the_bound(
    watched: Host, pointer: object, uptime: float, stale: bool
) -> None:
    watched.uptime.write_text(f"{uptime:.2f} 0.00\n")
    if pointer is None:
        watched.last_backup.unlink()
    else:
        text = pointer if isinstance(pointer, str) else json.dumps(pointer)
        watched.last_backup.write_text(text)

    watchdog.main()
    assert ("pyracast_backup_failed" in watched.names()) is stale


BACKUP_BOUND = 90 * 60


def test_the_end_of_a_maintenance_starts_the_backup_clock_again(watched: Host) -> None:
    watched.backed_up(age=3 * 3600)
    blocked_run(watched, UPTIME)
    assert "pyracast_backup_failed" not in watched.names()

    for uptime in (UPTIME + 60, UPTIME + BACKUP_BOUND - 60):
        watched.next_run(uptime=uptime)
        watchdog.main()
        assert "pyracast_backup_failed" not in watched.names(), uptime
    watched.next_run(uptime=UPTIME + BACKUP_BOUND + 60)
    watchdog.main()
    assert watched.details("pyracast_backup_failed") == [
        {"reason": "last_verified_backup_older_than_90_minutes"}
    ]


@pytest.mark.parametrize(
    "record",
    [
        json.dumps({"mark": {"boot_id": "boot-z", "uptime_seconds": UPTIME}}),
        json.dumps({"mark": {"boot_id": "boot-a", "uptime_seconds": UPTIME + 1}}),
        json.dumps({"mark": "boot-a"}),
        "not json",
    ],
)
def test_a_maintenance_mark_of_another_boot_or_unreadable_restarts_nothing(
    watched: Host, record: str
) -> None:
    watched.backed_up(age=3 * 3600)
    watched.last_release_block.write_text(record)

    watchdog.main()
    assert watched.details("pyracast_backup_failed") == [
        {"reason": "last_verified_backup_older_than_90_minutes"}
    ]


def test_a_maintenance_mark_that_cannot_be_written_never_hides_the_blocked_alarm(
    watched: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    write = backup.write_atomically

    def disk_full(path: Path, content: str) -> None:
        if path == watched.last_release_block:
            raise OSError(28, "No space left on device")
        write(path, content)

    monkeypatch.setattr(backup, "write_atomically", disk_full)
    watched.blocked.touch()
    stamp = time.time() - 2 * 3600
    os.utime(watched.blocked, (stamp, stamp))

    assert watchdog.main() == 1
    assert watched.names() == [
        "pyracast_release_blocked",
        "pyracast_watchdog_step_failed",
        "pyracast_watchdog_heartbeat",
    ]
    assert watched.details("pyracast_watchdog_step_failed") == [
        {"step": "release_block_mark", "outcome": "error", "error_type": "OSError"}
    ]
    assert watched.heartbeat() == {"state": "blocked"}
    assert not watched.last_release_block.exists()


def rehearsal_events(watched: Host) -> list[tuple[str, dict[str, object]]]:
    return [
        (severity, details)
        for event, severity, details in watched.events
        if event == "pyracast_rehearsal_unhealthy"
    ]


@pytest.mark.parametrize("step", [-30 * DAY, 0, 30 * DAY])
@pytest.mark.parametrize(
    ("status", "age", "expected"),
    [
        ("passed", DAY, []),
        ("passed", 9 * DAY, [("WARNING", {"state": "overdue"})]),
        ("failed", DAY, [("WARNING", {"state": "failed", "step": "counts"})]),
        ("failed", 9 * DAY, [("WARNING", {"state": "failed", "step": "counts"})]),
    ],
)
def test_the_rehearsal_status_is_reported_unless_a_recent_rehearsal_passed(
    watched: Host,
    monkeypatch: pytest.MonkeyPatch,
    step: float,
    status: str,
    age: float,
    expected: list[tuple[str, dict[str, object]]],
) -> None:
    watched.rehearsed(status, age=age)
    step_wall_clock(monkeypatch, step)

    watchdog.main()
    assert rehearsal_events(watched) == expected


@pytest.mark.parametrize("uptime", [DAY, 9 * DAY])
def test_a_host_without_a_rehearsal_record_ages_it_from_the_first_check_that_finds_none(
    watched: Host, uptime: float
) -> None:
    watched.uptime.write_text(f"{uptime:.2f} 0.00\n")
    watched.last_rehearsal.unlink()

    watchdog.main()

    assert rehearsal_events(watched) == []
    assert json.loads(watched.last_rehearsal.read_text()) == {
        "status": "scheduled",
        "mark": {"boot_id": "boot-a", "uptime_seconds": uptime},
    }
    assert [
        path.name
        for path in watched.last_rehearsal.parent.iterdir()
        if path.name.startswith(watched.last_rehearsal.name)
    ] == [watched.last_rehearsal.name]


def test_a_rehearsal_record_written_meanwhile_is_never_replaced_by_the_schedule(
    watched: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    watched.last_rehearsal.unlink()
    mark = host.clock_mark

    def rehearsed_meanwhile() -> dict[str, object]:
        watched.rehearsed("failed", age=60)
        return mark()

    monkeypatch.setattr(host, "clock_mark", rehearsed_meanwhile)

    watchdog.main()

    assert json.loads(watched.last_rehearsal.read_text())["status"] == "failed"
    assert [
        path.name
        for path in watched.last_rehearsal.parent.iterdir()
        if path.name.startswith(watched.last_rehearsal.name)
    ] == [watched.last_rehearsal.name]


@pytest.mark.parametrize(
    ("age", "boot", "overdue"),
    [
        (DAY, "boot-a", False),
        (7 * DAY, "boot-a", False),
        (9 * DAY, "boot-a", True),
        (DAY, "boot-z", True),
    ],
)
def test_a_scheduled_rehearsal_is_overdue_once_its_first_run_could_have_passed_long_ago(
    watched: Host, age: float, boot: str, overdue: bool
) -> None:
    watched.uptime.write_text(f"{9 * DAY + 60:.2f} 0.00\n")
    mark = {"boot_id": boot, "uptime_seconds": 9 * DAY + 60 - age}
    watched.last_rehearsal.write_text(json.dumps({"status": "scheduled", "mark": mark}))
    recorded = watched.last_rehearsal.read_bytes()

    watchdog.main()

    assert rehearsal_events(watched) == ([("WARNING", {"state": "overdue"})] if overdue else [])
    assert watched.last_rehearsal.read_bytes() == recorded


@pytest.mark.parametrize(("uptime", "overdue"), [(DAY, False), (9 * DAY, True)])
@pytest.mark.parametrize(
    "status",
    [
        "not json",
        json.dumps(["passed"]),
        json.dumps({"status": "passed", "mark": {"boot_id": "boot-z", "uptime_seconds": 1}}),
        json.dumps({"status": "unknown"}),
    ],
)
def test_without_a_rehearsal_of_this_boot_it_is_overdue_once_the_boot_outlasts_the_bound(
    watched: Host, status: str, uptime: float, overdue: bool
) -> None:
    watched.uptime.write_text(f"{uptime:.2f} 0.00\n")
    watched.last_rehearsal.write_text(status)

    watchdog.main()
    assert rehearsal_events(watched) == ([("WARNING", {"state": "overdue"})] if overdue else [])


@pytest.mark.parametrize(("remaining_days", "warns"), [(30, False), (22, True)])
def test_certificate_warning_when_less_than_a_quarter_of_its_lifetime_remains(
    watched: Host, monkeypatch: pytest.MonkeyPatch, remaining_days: int, warns: bool
) -> None:
    probes: list[tuple[str, tuple[str, int]]] = []

    def validity(server_name: str, address: tuple[str, int]) -> tuple[float, float]:
        probes.append((server_name, address))
        return remaining_days * DAY, 90 * DAY

    monkeypatch.setattr(watchdog, "certificate_validity", validity)
    watchdog.main()
    assert probes == [("example.com", ("127.0.0.1", host.LOCAL_HTTPS_PORT))]
    expected = [{"days_remaining": float(remaining_days)}] if warns else []
    assert watched.details("pyracast_certificate_expiring") == expected


def key_usage(*, signs_certificates: bool) -> x509.KeyUsage:
    return x509.KeyUsage(
        digital_signature=not signs_certificates,
        content_commitment=False,
        key_encipherment=False,
        data_encipherment=False,
        key_agreement=False,
        key_cert_sign=signs_certificates,
        crl_sign=signs_certificates,
        encipher_only=False,
        decipher_only=False,
    )


class ServedCertificate(NamedTuple):
    server: ssl.SSLContext
    authority: str


def served_certificate(tmp_path: Path) -> ServedCertificate:
    now = datetime.datetime.now(datetime.UTC).replace(microsecond=0)
    authority_key = ec.generate_private_key(ec.SECP256R1())
    authority_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Watchdog test CA")])
    authority = (
        x509.CertificateBuilder()
        .subject_name(authority_name)
        .issuer_name(authority_name)
        .public_key(authority_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=100))
        .not_valid_after(now + datetime.timedelta(days=100))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(key_usage(signs_certificates=True), critical=True)
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(authority_key.public_key()), critical=False
        )
        .sign(authority_key, hashes.SHA256())
    )
    key = ec.generate_private_key(ec.SECP256R1())
    certificate = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")]))
        .issuer_name(authority_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=80))
        .not_valid_after(now + datetime.timedelta(days=10))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(key_usage(signs_certificates=False), critical=True)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(authority_key.public_key()),
            critical=False,
        )
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(authority_key, hashes.SHA256())
    )
    chain = tmp_path / "chain.pem"
    chain.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    private = tmp_path / "key.pem"
    private.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(chain, private)
    return ServedCertificate(server, authority.public_bytes(serialization.Encoding.PEM).decode())


def probe_served(server: ssl.SSLContext, authority: str) -> tuple[float, float]:
    with socket.create_server(("127.0.0.1", 0)) as listener:

        def serve() -> None:
            connection, _ = listener.accept()
            try:
                with server.wrap_socket(connection, server_side=True) as secure:
                    secure.recv(1)
            except OSError:
                pass

        thread = threading.Thread(target=serve)
        thread.start()
        validity = watchdog.certificate_validity(
            "localhost", listener.getsockname()[:2], authority=authority
        )
        thread.join(timeout=10)
    return validity


def test_certificate_validity_reads_the_served_certificate(tmp_path: Path) -> None:
    served = served_certificate(tmp_path)

    remaining, lifetime = probe_served(served.server, served.authority)

    assert lifetime == 90 * DAY
    assert abs(remaining - 10 * DAY) < 120


def test_the_certificate_probe_requires_tls_1_2_whatever_the_host_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    served = served_certificate(tmp_path)
    create_default_context = ssl.create_default_context
    built: list[ssl.SSLContext] = []

    def host_default(*, cadata: str | None = None) -> ssl.SSLContext:
        context = create_default_context(cadata=cadata)
        context.minimum_version = ssl.TLSVersion.MINIMUM_SUPPORTED
        built.append(context)
        return context

    monkeypatch.setattr(ssl, "create_default_context", host_default)

    remaining, lifetime = probe_served(served.server, served.authority)

    assert lifetime == 90 * DAY
    assert abs(remaining - 10 * DAY) < 120
    assert [context.minimum_version for context in built] == [ssl.TLSVersion.TLSv1_2]


def test_no_command_starts_after_the_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[list[str]] = []
    monkeypatch.setattr(subprocess, "run", lambda command, **_options: started.append(command))
    run = watchdog.Run()
    run.expires = time.monotonic() - 1

    with pytest.raises(subprocess.TimeoutExpired):
        run.command(["docker", "compose", "ps"])
    assert started == []


@pytest.mark.parametrize(("first", "second", "given"), [(15.1, 14.9, 15.0), (14.9, 15.1, 14.9)])
def test_a_probe_is_judged_by_the_same_limit_it_was_given(
    monkeypatch: pytest.MonkeyPatch, first: float, second: float, given: float
) -> None:
    expires = 1000.0 + watchdog.DEADLINE_SECONDS
    readings = iter([1000.0, expires - first, expires - second])
    monkeypatch.setattr(
        watchdog,
        "time",
        SimpleNamespace(monotonic=lambda: next(readings, expires - second), time=time.time),
    )
    limits: list[float] = []

    def timed_out(command: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        limits.append(options["timeout"])
        raise subprocess.TimeoutExpired(command, options["timeout"])

    monkeypatch.setattr(subprocess, "run", timed_out)
    run = watchdog.Run()

    if given == watchdog.LIVENESS_PROBE_SECONDS:
        assert run.probe(["probe"], watchdog.LIVENESS_PROBE_SECONDS) is None
    else:
        with pytest.raises(subprocess.TimeoutExpired):
            run.probe(["probe"], watchdog.LIVENESS_PROBE_SECONDS)
    assert limits == [pytest.approx(given)]


def test_every_command_gets_only_the_time_left_before_the_shared_deadline(
    watched: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [1000.0]

    def slow(command: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        result = watched.run(command, **options)
        clock[0] += 10
        return result

    monkeypatch.setattr(
        watchdog, "time", SimpleNamespace(monotonic=lambda: clock[0], time=time.time)
    )
    monkeypatch.setattr(subprocess, "run", slow)
    watched.snapshots = [states(worker="exited"), states(worker="exited"), HEALTHY]

    assert watchdog.main() == 0
    assert len(watched.timeouts) > 8
    ((index, start),) = [
        (index, command)
        for index, command in enumerate(watched.commands)
        if "--wait-timeout" in command
    ]
    assert watched.timeouts == [
        watchdog.DEADLINE_SECONDS
        - 10 * position
        - (watchdog.INSPECTION_SECONDS if position == index else 0)
        for position in range(len(watched.timeouts))
    ]
    assert int(start[start.index("--wait-timeout") + 1]) == watched.timeouts[index] - 10


@pytest.mark.parametrize(
    ("boot_free", "data_free", "memory_free", "warns"),
    [(10, 50, 50, True), (50, 10, 50, True), (50, 50, 5, True), (50, 50, 50, False)],
)
def test_capacity_warning_covers_boot_disk_data_disk_and_memory(
    watched: Host, boot_free: int, data_free: int, memory_free: int, warns: bool
) -> None:
    watched.free = {"/": boot_free, "/var/lib/pyracast": data_free}
    watched.meminfo.write_text(f"MemTotal: 100 kB\nMemAvailable: {memory_free} kB\n")
    watchdog.check_capacity()
    expected = (
        "pyracast_host_capacity",
        "WARNING",
        {
            "boot_disk_free_percent": float(boot_free),
            "data_disk_free_percent": float(data_free),
            "memory_available_percent": float(memory_free),
        },
    )
    assert watched.events == ([expected] if warns else [])


class Listing:
    def __init__(self, listed: str, containers: list[dict[str, object]]) -> None:
        self.listed = listed
        self.containers = containers
        self.commands: list[list[str]] = []

    def command(self, command: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
        self.commands.append(command)
        output = (
            json.dumps(self.containers) if command[:2] == ["docker", "inspect"] else self.listed
        )
        return subprocess.CompletedProcess(command, 0, output, "")


def test_a_project_without_containers_reports_every_service_missing() -> None:
    listing = Listing("", [])

    assert watchdog.inspect_services(cast(watchdog.Run, listing), ["compose"]) == dict.fromkeys(
        watchdog.SERVICES, "missing"
    )
    assert listing.commands == [["compose", "ps", "--all", "--quiet"]]


class Engine:
    """Fails the listing or the inspection during which its one-off container vanishes."""

    def __init__(self, vanishing: str) -> None:
        self.containers = {
            "api-id": container("api", "healthy"),
            "worker-id": container("worker", "unhealthy"),
            "one-off-id": container("migrate", "running", one_off=True),
        }
        self.vanishing = vanishing
        self.calls: list[str] = []

    def command(self, command: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        assert options["check"]
        call = "inspect" if command[:2] == ["docker", "inspect"] else "list"
        self.calls.append(call)
        if call == self.vanishing and self.containers.pop("one-off-id", None) is not None:
            raise subprocess.CalledProcessError(1, command)
        if call == "list":
            return subprocess.CompletedProcess(command, 0, "\n".join(self.containers), "")
        inspected = [self.containers[identifier] for identifier in command[2:]]
        return subprocess.CompletedProcess(command, 0, json.dumps(inspected), "")


@pytest.mark.parametrize(
    ("vanishing", "calls"),
    [("list", ["list", "list", "inspect"]), ("inspect", ["list", "inspect", "list", "inspect"])],
)
def test_a_container_that_ends_during_the_look_is_left_out_and_the_others_are_judged(
    vanishing: str, calls: list[str]
) -> None:
    engine = Engine(vanishing)

    assert watchdog.inspect_services(cast(watchdog.Run, engine), ["compose"]) == {
        **dict.fromkeys(watchdog.SERVICES, "missing"),
        "api": "healthy",
        "worker": "unhealthy",
    }
    assert engine.calls == calls


def test_containers_of_services_the_watchdog_does_not_supervise_are_ignored() -> None:
    listing = Listing("one\ntwo\n", [container("api", "healthy"), container("migrate", "exited")])

    assert watchdog.inspect_services(cast(watchdog.Run, listing), ["compose"]) == {
        **dict.fromkeys(watchdog.SERVICES, "missing"),
        "api": "healthy",
    }
    assert listing.commands[-1] == ["docker", "inspect", "one", "two"]


@pytest.mark.parametrize("one_off", ["unhealthy", "starting", "exited"])
def test_a_service_reads_its_own_container_whatever_a_one_off_of_it_reads(one_off: str) -> None:
    listing = Listing(
        "service\none-off\n", [container("api", "healthy"), container("api", one_off, one_off=True)]
    )

    assert watchdog.inspect_services(cast(watchdog.Run, listing), ["compose"])["api"] == "healthy"


def test_a_service_with_only_a_one_off_container_reads_missing() -> None:
    listing = Listing("one-off\n", [container("api", "healthy", one_off=True)])

    assert watchdog.inspect_services(cast(watchdog.Run, listing), ["compose"])["api"] == "missing"


@pytest.mark.parametrize(
    ("origin_pull", "observation", "reported"),
    [
        ("required", probe_origin_pull.ENFORCED, []),
        ("required", probe_origin_pull.CLOSED, [{"observation": probe_origin_pull.CLOSED}]),
        ("off", probe_origin_pull.CLOSED, []),
    ],
)
def test_origin_pull_enforcement_is_checked_between_releases(
    watched: Host,
    monkeypatch: pytest.MonkeyPatch,
    origin_pull: str,
    observation: str,
    reported: list[dict[str, object]],
) -> None:
    (watched.release / "deploy/release.env").write_text(
        f"SITE_ADDRESS=example.com\nORIGIN_PULL={origin_pull}\n"
    )
    probes: list[tuple[object, ...]] = []

    def observe(address: str, port: int, server_name: str, cafile: str | None, wait: float) -> str:
        probes.append((address, port, server_name, cafile, wait))
        return observation

    monkeypatch.setattr(probe_origin_pull, "observe", observe)

    assert watchdog.main() == 0
    assert watched.details("pyracast_origin_pull_unenforced") == reported
    expected = [("127.0.0.1", host.PUBLIC_HTTPS_PORT, "example.com", None, 5.0)]
    assert probes == (expected if origin_pull == "required" else [])
    assert watched.heartbeat() == {"state": "ok"}


WAITING = "pyracast_steps_waiting_for_platform_admin"


def test_steps_waiting_alone_write_their_own_warning_once_they_have_lasted_and_no_failure(
    watched: Host,
) -> None:
    output = delivery_report(alarms={"steps_waiting_for_platform_admin": 2})

    delivery_check(watched, UPTIME, output)
    assert WAITING not in watched.names()
    assert lasting_delivery_check(watched, output) == 0
    assert [event for event in watched.events if event[0] == WAITING] == [
        (WAITING, "WARNING", {"plants": 2})
    ]
    assert "pyracast_delivery_unhealthy" not in watched.names()


def test_steps_waiting_beside_a_delivery_failure_write_both_events_each_check(
    watched: Host,
) -> None:
    output = delivery_report(
        alarms={"steps_waiting_for_platform_admin": 2, "overdue_collections": 1}
    )

    lasting_delivery_check(watched, output)
    events = list(watched.events)
    delivery_check(watched, UPTIME + LASTING + 300, output)
    events += watched.events

    assert [details for event, _, details in events if event == WAITING] == [{"plants": 2}] * 2
    assert [details for event, _, details in events if event == "pyracast_delivery_unhealthy"] == [
        {
            "alarms": {"overdue_collections": 1},
            "dispatch_phases": [],
            "broker_unreachable": False,
            "missing_queues": [],
            "unconsumed_queues": [],
            "checks": "overdue_collections",
        }
    ] * 2


def test_a_failed_check_that_names_no_cause_is_sent_as_an_unreadable_report(
    watched: Host,
) -> None:
    lasting_delivery_check(watched, delivery_report())

    assert WAITING not in watched.names()
    assert watched.details("pyracast_delivery_unhealthy") == [
        {"outcome": "unreadable", "exit_status": 1, "checks": "unreadable"}
    ]


def test_an_unreadable_report_with_waiting_steps_reports_only_the_delivery_failure(
    watched: Host,
) -> None:
    lasting_delivery_check(watched, '{"alarms": {"steps_waiting_for_platform_admin": 2}}')

    assert WAITING not in watched.names()
    assert watched.details("pyracast_delivery_unhealthy") == [
        {"outcome": "unreadable", "exit_status": 1, "checks": "unreadable"}
    ]


@pytest.mark.parametrize(
    ("age", "expected"),
    [
        pytest.param(None, [], id="no-marker"),
        pytest.param(6.9 * DAY, [], id="within-seven-days"),
        pytest.param(7.5 * DAY, [("WARNING", {"days": 7.5})], id="over-seven-days"),
    ],
)
def test_a_host_reboot_pending_for_over_seven_days_is_reported(
    watched: Host, age: float | None, expected: list[tuple[str, dict[str, object]]]
) -> None:
    if age is not None:
        watched.reboot_required.write_text("*** System restart required ***\n")
        stamp = time.time() - age
        os.utime(watched.reboot_required, (stamp, stamp))

    assert watchdog.main() == 0
    reported = [
        (severity, details)
        for event, severity, details in watched.events
        if event == "pyracast_reboot_required"
    ]
    assert reported == expected
    assert watched.heartbeat() == {"state": "ok"}
