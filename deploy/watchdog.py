# ruff: noqa: S603 -- Fixed Docker and systemd executables with argument lists; no shell interpolation.
import argparse
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, TypedDict, TypeGuard

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deploy import backup, host, lasting_failures, probe_origin_pull, restart_budget
from deploy.backup import compose_command
from deploy.operations_log import report

SUPPORT_SERVICES = ("postgres", "rabbitmq")
APPLICATION_SERVICES = (
    "api",
    "web",
    "worker",
    "background",
    "notifications",
    "dispatcher",
    "gateway",
    "maintenance",
)
SERVICES = (*SUPPORT_SERVICES, *APPLICATION_SERVICES)
HEALTHY = ("running", "healthy")
SETTLED = (*HEALTHY, "starting")
STOPPED = ("missing", "exited", "created")
# The services that consume the mail queue; deploy/compose.yaml runs each with one thread.
MAIL_SERVICES = ("notifications",)
# Their container check reads busy threads, so it is run again right before a stop.
THREAD_SERVICES = ("worker", "background", *MAIL_SERVICES)
# A failed check means a stuck thread; what else runs in `background` may be repeated.
HEAL_STOP_SECONDS = 60
# Kept after a heal's actions for the inspection that judges them.
INSPECTION_SECONDS = 10
# For the compose call that issues the start of stopped containers; its wait for health takes
# whatever the run has beyond this and the inspection.
START_SECONDS = 10
# Kept after any stage's actions for the start of everything acted on and the inspection.
FINISH_SECONDS = START_SECONDS + INSPECTION_SECONDS
OUT_OF_RUN_TIME = "out_of_run_time"
PING_SECONDS = 20
TRANSMITTING_MAIL_SECONDS = 30
MAIL_TRANSMITTING = "mail_transmitting"
# A sender lock this old belongs to a sender past any mail actor's busy bound (its longest run
# plus the liveness slack), since the lock is taken after the claim; a slow relay can still be
# answering it, so a person decides, because a restart stores a marked mail as not known whether
# sent.
LASTING_DEFERRAL_SECONDS = 660
LIVENESS_PROBE_SECONDS = 15
STOPPED_UNIT_STATES = ("failed", "inactive")
# An activating unit is starting or waits to try again, which systemd does without end: from this
# many retries on, about six minutes, that is a fault to report.
RETRIES_REPORTED = 4
# The unit's TimeoutStartSec leaves 90 s after this deadline for the reports.
DEADLINE_SECONDS = 210
DELIVERY_INTERVAL_SECONDS = 300
UNREADABLE = "unreadable"
# Equals the delivery health check key; host scripts cannot import pyracast.
STEPS_WAITING = "steps_waiting_for_platform_admin"
DELIVERY_CHECKED = Path("/var/lib/pyracast/delivery-checked")
MEMINFO = Path("/proc/meminfo")
REBOOT_REQUIRED = Path("/var/run/reboot-required")
REBOOT_REQUIRED_WARNING_SECONDS = 7 * 86400
# Traefik renews at one third of the lifetime; below a quarter its renewal has failed for days.
CERTIFICATE_WARNING_FRACTION = 0.25
ORIGIN_PULL_WAIT_SECONDS = 5.0
# A normal release holds its marker for a few minutes; one that reaches this has hit a fault bound.
RELEASE_BLOCKED_WARNING_SECONDS = 30 * 60


class Run:
    def __init__(self) -> None:
        self.expires = time.monotonic() + DEADLINE_SECONDS
        self.failed: list[str] = []

    def remaining(self) -> float:
        return self.expires - time.monotonic()

    def timeout(self, command: list[str], limit: float = float("inf")) -> float:
        remaining = self.remaining()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(command, 0)
        return min(limit, remaining)

    @contextmanager
    def keeping(self, seconds: float) -> Iterator[None]:
        """Commands inside end this long before the run's deadline, even if one hangs."""
        self.expires -= seconds
        try:
            yield
        finally:
            self.expires += seconds

    def command(self, command: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.run(command, text=True, timeout=self.timeout(command), **options)

    def probe(self, command: list[str], limit: float) -> subprocess.CompletedProcess[str] | None:
        """None when the probe took its whole limit, which answers it; a probe that the run's
        deadline cut short answered nothing and raises."""
        timeout = self.timeout(command, limit)
        try:
            return subprocess.run(command, text=True, timeout=timeout, capture_output=True)
        except subprocess.TimeoutExpired:
            if timeout < limit:
                raise
            return None

    def step(self, name: str, check: Callable[..., Any], *arguments: Any) -> Any:
        try:
            return check(*arguments)
        except subprocess.TimeoutExpired:
            self.failed.append(name)
            report("pyracast_watchdog_step_failed", "ERROR", step=name, outcome="timeout")
        except Exception as error:
            self.failed.append(name)
            report(
                "pyracast_watchdog_step_failed",
                "ERROR",
                step=name,
                outcome="error",
                error_type=type(error).__name__,
            )
        return None


def supervised_service(container: dict[str, Any]) -> str | None:
    labels = container["Config"]["Labels"]
    # `ps --all` also lists `compose run` containers, which carry their service's label.
    if labels.get("com.docker.compose.oneoff") == "True":
        return None
    service = labels.get("com.docker.compose.service")
    return service if service in SERVICES else None


def look_at_containers(run: Run, compose: list[str]) -> dict[str, dict[str, Any]]:
    listed = run.command([*compose, "ps", "--all", "--quiet"], capture_output=True, check=True)
    identifiers = listed.stdout.split()
    if not identifiers:
        return {}
    inspected = run.command(["docker", "inspect", *identifiers], capture_output=True, check=True)
    return {
        service: container
        for container in json.loads(inspected.stdout)
        if (service := supervised_service(container)) is not None
    }


def inspect_containers(run: Run, compose: list[str]) -> dict[str, dict[str, Any]]:
    try:
        return look_at_containers(run, compose)
    except subprocess.CalledProcessError:
        # Both commands fail when a container they listed, such as a release's one-off, is gone
        # before they read it. A new listing leaves it out; a lasting fault fails again.
        return look_at_containers(run, compose)


def service_state(container: dict[str, Any]) -> str:
    state = container["State"]
    # The Engine marks a stopped container with a health check unhealthy.
    health = state.get("Health", {}).get("Status")
    return str(health if state["Status"] == "running" and health else state["Status"])


def states_of(containers: dict[str, dict[str, Any]]) -> dict[str, str]:
    return {
        service: service_state(containers[service]) if service in containers else "missing"
        for service in SERVICES
    }


def inspect_services(run: Run, compose: list[str]) -> dict[str, str]:
    return states_of(inspect_containers(run, compose))


def container_check(container: dict[str, Any]) -> list[str]:
    test: list[str] = container["Config"]["Healthcheck"]["Test"]
    if test[0] != "CMD":
        raise ValueError("a container check the watchdog can run again starts with CMD")
    return test[1:]


def unit_state(run: Run) -> str:
    return run.command(
        ["systemctl", "is-active", "pyracast.service"], capture_output=True
    ).stdout.strip()


def start_retries(run: Run) -> int:
    shown = run.command(
        ["systemctl", "show", "--property=NRestarts", "--value", "pyracast.service"],
        capture_output=True,
        check=True,
    )
    return int(shown.stdout)


def check_unit_down(run: Run) -> None:
    # A release, and systemd stopping the unit, hold the release lock while the unit is down.
    with host.release_lock(0) as locked:
        if not locked or host.RELEASE_BLOCKED.exists():
            return
        unit = unit_state(run)
        retries = start_retries(run) if unit == "activating" else 0
    if unit in STOPPED_UNIT_STATES:
        report("pyracast_runtime_unhealthy", "ERROR", unit_state=unit)
    elif retries >= RETRIES_REPORTED:
        report("pyracast_runtime_unhealthy", "ERROR", unit_state=unit, retries=retries)


def check_capacity() -> None:
    boot_disk = shutil.disk_usage("/")
    data_disk = shutil.disk_usage("/var/lib/pyracast")
    memory = dict(line.split(":", 1) for line in MEMINFO.read_text().splitlines())
    available = int(memory["MemAvailable"].split()[0]) / int(memory["MemTotal"].split()[0])
    boot_available = boot_disk.free / boot_disk.total
    data_available = data_disk.free / data_disk.total
    if min(boot_available, data_available) < 0.15 or available < 0.1:
        report(
            "pyracast_host_capacity",
            "WARNING",
            boot_disk_free_percent=round(100 * boot_available, 1),
            data_disk_free_percent=round(100 * data_available, 1),
            memory_available_percent=round(available * 100, 1),
        )


def recorded(path: Path) -> dict[str, Any]:
    try:
        content = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return content if isinstance(content, dict) else {}


def check_backup_age() -> None:
    # Hourly backups skip while a marker stands, so the bound also counts from a maintenance's end.
    backed_up = host.minimum_age(recorded(host.LAST_BACKUP).get("mark"))
    unblocked = host.minimum_age(recorded(host.LAST_RELEASE_BLOCK).get("mark"))
    if min(backed_up, unblocked) > host.BACKUP_MAX_AGE_SECONDS:
        report(
            "pyracast_backup_failed", "ERROR", reason="last_verified_backup_older_than_90_minutes"
        )


def check_content_sync(run: Run) -> None:
    timer = run.command(
        ["systemctl", "is-active", "pyracast-content.timer"], capture_output=True
    ).stdout.strip()
    if timer != "active":
        report("pyracast_content_sync_unhealthy", "WARNING", reason="timer_inactive")
        return
    succeeded = recorded(host.CONTENT_STATE).get("last_succeeded")
    mark = succeeded.get("mark") if isinstance(succeeded, dict) else None
    if host.minimum_age(mark) > host.CONTENT_SYNC_MAX_AGE_SECONDS:
        report("pyracast_content_sync_unhealthy", "WARNING", reason="stale_check")


def record_release_block() -> None:
    backup.write_atomically(host.LAST_RELEASE_BLOCK, json.dumps({"mark": host.clock_mark()}))


def check_release_blocked() -> None:
    began = host.release_blocked_since(host.RELEASE_BLOCKED)
    if began is None:
        return
    age = time.time() - began
    if age > RELEASE_BLOCKED_WARNING_SECONDS:
        report(
            "pyracast_release_blocked",
            "WARNING",
            hours=round(age / 3600, 1),
            recovery="longer_than_a_release",
        )


def schedule_rehearsal() -> None:
    # A host without a record starts the rehearsal's window at the first check after the units
    # are installed; linking never replaces a record the rehearsal wrote meanwhile.
    temporary = host.LAST_REHEARSAL.with_name(f"{host.LAST_REHEARSAL.name}.{uuid.uuid4().hex}")
    temporary.write_text(json.dumps({"status": "scheduled", "mark": host.clock_mark()}))
    try:
        os.link(temporary, host.LAST_REHEARSAL)
    except FileExistsError:
        pass
    finally:
        temporary.unlink()


def check_rehearsal() -> None:
    if not host.LAST_REHEARSAL.exists():
        schedule_rehearsal()
        return
    status = recorded(host.LAST_REHEARSAL)
    if status.get("status") == "failed":
        step = str(status.get("step"))
        report("pyracast_rehearsal_unhealthy", "WARNING", state="failed", step=step)
        return
    mark = status.get("mark") if status.get("status") in ("passed", "scheduled") else None
    if host.minimum_age(mark) > host.REHEARSAL_MAX_AGE_SECONDS:
        report("pyracast_rehearsal_unhealthy", "WARNING", state="overdue")


def check_reboot_required() -> None:
    try:
        modified = REBOOT_REQUIRED.stat().st_mtime
    except FileNotFoundError:
        return
    age = time.time() - modified
    if age > REBOOT_REQUIRED_WARNING_SECONDS:
        report("pyracast_reboot_required", "WARNING", days=round(age / 86400, 1))


@dataclass(frozen=True)
class Refusal:
    heal: str
    reason: str | None = None


CAP_REACHED = Refusal("cap_reached")
LEFT_TO_DOCKER = Refusal("not_restarted", "left_to_docker")
PAUSED = Refusal("not_restarted", "paused")
BROKER_ANSWERS = Refusal("not_restarted", "broker_answers")
MAIL_STATE_UNREADABLE = Refusal("not_restarted", "mail_state_unreadable")
LASTING_MAIL = Refusal("not_restarted", MAIL_TRANSMITTING)
POSTGRES_NEVER_RESTARTED = Refusal("not_restarted", "postgres_never_restarted")
type HealAction = Literal["restart", "start"]


@dataclass(frozen=True)
class HealPlan:
    restart: tuple[str, ...]
    start: tuple[str, ...]
    refused: dict[Refusal, dict[str, str]]

    @property
    def idle(self) -> bool:
        return not (self.start or self.refused)

    @property
    def stages(self) -> list[tuple[str, ...]]:
        """Each stage is confirmed, marked and stopped on its own; the mail consumers come last,
        so no other probe sits between the mail guard and their stop."""
        mail = tuple(service for service in self.restart if service in MAIL_SERVICES)
        first = tuple(service for service in self.start if service not in mail)
        return [stage for stage in (first, mail) if stage]


def heal_action(service: str, state: str, *, broker_answers: bool) -> HealAction | Refusal | None:
    if state in SETTLED:
        return None
    if state == "paused":
        return PAUSED
    if state == "restarting":
        return LEFT_TO_DOCKER
    if service in APPLICATION_SERVICES:
        # Only a running container is stopped; a stopped one is started as it is, so one that
        # came back meanwhile is not cut.
        return "restart" if state == "unhealthy" else "start"
    if state in STOPPED:
        return "start"
    if state != "unhealthy":
        return LEFT_TO_DOCKER
    if service == "rabbitmq":
        return BROKER_ANSWERS if broker_answers else "restart"
    # A running PostgreSQL is never restarted; check_runtime reports it, also while held.
    return None


def heal_plan(
    states: dict[str, str], *, broker_answers: bool, spent: Mapping[str, int]
) -> HealPlan:
    actions: dict[str, HealAction] = {}
    refused: dict[Refusal, dict[str, str]] = {}
    for service, state in states.items():
        action = heal_action(service, state, broker_answers=broker_answers)
        if isinstance(action, str) and spent.get(service, 0) >= restart_budget.RESTART_CAP:
            action = CAP_REACHED
        if isinstance(action, Refusal):
            refused.setdefault(action, {})[service] = state
        elif action is not None:
            actions[service] = action
    # A run that brings a support service back acts on nothing else; the next run judges the
    # application services again.
    if any(service in SUPPORT_SERVICES for service in actions):
        actions = {
            service: action for service, action in actions.items() if service in SUPPORT_SERVICES
        }
    return HealPlan(
        restart=tuple(service for service, action in actions.items() if action == "restart"),
        start=tuple(actions),
        refused=refused,
    )


@contextmanager
def heal_gate(run: Run) -> Iterator[tuple[str, str | None] | None]:
    with host.release_lock(0) as locked:
        if not locked:
            yield ("lock_busy", None)
        elif host.RELEASE_BLOCKED.exists():
            yield ("blocked", None)
        elif (unit := unit_state(run)) != "active":
            yield ("unit_failed", unit)
        else:
            yield None


def rabbitmq_answers_ping(run: Run, compose: list[str]) -> bool:
    # The CLI ends itself after its own timeout; the probe's limit only catches a hung exec.
    ping = ["rabbitmq-diagnostics", "-q", "ping", "--timeout", "15"]
    answer = run.probe([*compose, "exec", "-T", "rabbitmq", *ping], PING_SECONDS)
    return answer is not None and answer.returncode == 0


@dataclass(frozen=True)
class MailInFlight:
    count: int
    oldest_seconds: int


def is_count(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def mail_in_flight(run: Run, compose: list[str]) -> MailInFlight | None:
    answer = run.probe(
        [*compose, "exec", "-T", "api", "pyracast", "transmitting_mail"], TRANSMITTING_MAIL_SECONDS
    )
    if answer is None or answer.returncode:
        return None
    try:
        printed = json.loads(answer.stdout)
    except ValueError:
        return None
    if not isinstance(printed, dict):
        return None
    count, oldest = printed.get("transmitting"), printed.get("oldest_seconds")
    if is_count(count) and is_count(oldest):
        return MailInFlight(count, oldest)
    return None


def thread_past_bound(
    run: Run, compose: list[str], service: str, container: dict[str, Any]
) -> bool:
    check = [*compose, "exec", "-T", service, *container_check(container)]
    answer = run.probe(check, LIVENESS_PROBE_SECONDS)
    return answer is None or answer.returncode != 0


def threads_back_in_bound(
    run: Run, compose: list[str], services: list[str], containers: dict[str, dict[str, Any]]
) -> set[str]:
    return {
        service
        for service in services
        if not thread_past_bound(run, compose, service, containers[service])
    }


def hold_mail_consumers(
    run: Run, compose: list[str], consumers: dict[str, str]
) -> tuple[set[str], dict[str, str]]:
    in_flight = mail_in_flight(run, compose)
    if in_flight is None:
        report_refusals({MAIL_STATE_UNREADABLE: consumers})
        return set(consumers), {}
    if in_flight.count == 0:
        return set(), {}
    if in_flight.oldest_seconds >= LASTING_DEFERRAL_SECONDS:
        report_refusals({LASTING_MAIL: consumers})
        return set(consumers), {}
    return set(consumers), dict.fromkeys(consumers, MAIL_TRANSMITTING)


def stuck_threads(stage: tuple[str, ...], states: dict[str, str]) -> list[str]:
    return [
        service
        for service in stage
        if service in THREAD_SERVICES and states[service] == "unhealthy"
    ]


def confirm_time(stage: tuple[str, ...], states: dict[str, str]) -> float:
    stuck = stuck_threads(stage, states)
    guard = TRANSMITTING_MAIL_SECONDS if any(service in MAIL_SERVICES for service in stuck) else 0
    return guard + LIVENESS_PROBE_SECONDS * len(stuck)


def confirm_stage(
    run: Run, compose: list[str], stage: tuple[str, ...], containers: dict[str, dict[str, Any]]
) -> tuple[list[str], dict[str, str]]:
    # Docker keeps a container unhealthy until its next passing check, so a thread that has
    # finished meanwhile may already run a healthy message; a mail consumer also waits while any
    # mail is in flight.
    states = states_of(containers)
    stuck = stuck_threads(stage, states)
    consumers = {service: states[service] for service in stuck if service in MAIL_SERVICES}
    held, deferred = hold_mail_consumers(run, compose, consumers) if consumers else (set(), {})
    unheld = [service for service in stuck if service not in held]
    left_running = held | threads_back_in_bound(run, compose, unheld, containers)
    return [service for service in stage if service not in left_running], deferred


def stop_time(plan: HealPlan, services: Collection[str]) -> float:
    return HEAL_STOP_SECONDS if any(service in plan.restart for service in services) else 0


def confirm_mark_and_stop(
    run: Run,
    compose: list[str],
    plan: HealPlan,
    containers: dict[str, dict[str, Any]],
    acted: list[str],
) -> dict[str, str]:
    """Adds a service a stage only starts to acted right after its mark, and a restarted one once
    its restart returns, so every spent mark is followed by a start, also when a later action
    hangs or fails."""
    deferred: dict[str, str] = {}
    stages = plan.stages
    states = states_of(containers)
    for index, stage in enumerate(stages):
        later = [service for waiting in stages[index + 1 :] for service in waiting]
        with run.keeping(FINISH_SECONDS):
            if index and run.remaining() < confirm_time(stage, states) + stop_time(plan, stage):
                return deferred | dict.fromkeys([*stage, *later], OUT_OF_RUN_TIME)
            services, held = confirm_stage(run, compose, stage, containers)
            deferred |= held
            if not services:
                continue
            # A stop the run cannot wait for would leave the Engine restarting after the lock is
            # released; such a heal waits for the next run.
            if run.remaining() < stop_time(plan, services):
                return deferred | dict.fromkeys([*services, *later], OUT_OF_RUN_TIME)
            # Spent before the first action, so a heal that never finishes still counts.
            restart_budget.spend(services)
            stopped = [service for service in services if service in plan.restart]
            acted.extend(service for service in services if service not in stopped)
            if stopped:
                run.command(
                    [*compose, "restart", "--timeout", str(HEAL_STOP_SECONDS), *stopped],
                    capture_output=True,
                )
                acted.extend(stopped)
    return deferred


def start_services(run: Run, compose: list[str], services: list[str]) -> None:
    """Ends before the inspection's time, and compose's own wait ends START_SECONDS before the
    command, so a service that never turns healthy ends in a clean exit."""
    with run.keeping(INSPECTION_SECONDS):
        wait = max(1, int(run.remaining()) - START_SECONDS)
        # Without --no-deps, up also starts stopped dependencies such as PostgreSQL;
        # --no-recreate starts a stopped container as it is and leaves a running one alone.
        run.command(
            [
                *compose,
                "up",
                "-d",
                "--no-deps",
                "--no-recreate",
                "--wait",
                "--wait-timeout",
                str(wait),
                *services,
            ],
            capture_output=True,
        )


def start_and_judge(run: Run, compose: list[str], acted: list[str], before: dict[str, str]) -> None:
    try:
        start_services(run, compose, acted)
    finally:
        report_heals(acted, before, inspect_services(run, compose))


def report_refusals(refused: Mapping[Refusal, dict[str, str]]) -> None:
    for refusal, services in refused.items():
        if refusal.reason is None:
            report("pyracast_runtime_unhealthy", "ERROR", services=services, heal=refusal.heal)
        else:
            report(
                "pyracast_runtime_unhealthy",
                "ERROR",
                services=services,
                heal=refusal.heal,
                reason=refusal.reason,
            )


def report_heals(acted: list[str], before: dict[str, str], after: dict[str, str]) -> None:
    recovered = [service for service in acted if after[service] in HEALTHY]
    unrecovered = {service: after[service] for service in acted if service not in recovered}
    if recovered:
        report(
            "pyracast_runtime_restarted",
            "WARNING",
            services=recovered,
            states={service: before[service] for service in recovered},
        )
    if unrecovered:
        report("pyracast_runtime_unhealthy", "ERROR", services=unrecovered, heal="failed")


def heal(run: Run, compose: list[str]) -> dict[str, str]:
    containers = inspect_containers(run, compose)
    states = states_of(containers)
    broker_answers = states["rabbitmq"] == "unhealthy" and rabbitmq_answers_ping(run, compose)
    plan = heal_plan(states, broker_answers=broker_answers, spent=restart_budget.spent())
    report_refusals(plan.refused)
    acted: list[str] = []
    try:
        return confirm_mark_and_stop(run, compose, plan, containers, acted)
    finally:
        if acted:
            start_and_judge(run, compose, acted, states)


def recover(run: Run, compose: list[str]) -> dict[str, object]:
    with heal_gate(run) as closed:
        if closed is not None:
            state, unit = closed
            if unit is None:
                return {"state": state}
            return {"state": state, "unit_state": unit}
        deferred = heal(run, compose)
    if deferred:
        return {"state": "ok", "deferred": deferred}
    return {"state": "ok"}


def check_runtime(run: Run, compose: list[str]) -> dict[str, object]:
    states = inspect_services(run, compose)
    if states["postgres"] == "unhealthy":
        report_refusals({POSTGRES_NEVER_RESTARTED: {"postgres": "unhealthy"}})
    if heal_plan(states, broker_answers=False, spent={}).idle:
        return {"state": "ok"}
    return recover(run, compose)


class FailingDelivery(TypedDict):
    alarms: dict[str, int]
    dispatch_phases: list[str]
    broker_unreachable: bool
    missing_queues: list[str]
    unconsumed_queues: list[str]


@dataclass(frozen=True)
class UnreadableDelivery:
    # "timeout" when it took the rest of the run.
    exit_status: int | Literal["timeout"]


class Notice(TypedDict):
    number: int
    ended: bool
    faults: str
    advice: str


def delivery_due() -> bool:
    # A check dated in the future was made before the clock was set back.
    if (
        DELIVERY_CHECKED.exists()
        and 0 <= time.time() - DELIVERY_CHECKED.stat().st_mtime < DELIVERY_INTERVAL_SECONDS
    ):
        return False
    DELIVERY_CHECKED.touch()
    return True


def delivery_output(run: Run, compose: list[str]) -> tuple[int, str] | UnreadableDelivery:
    try:
        result = run.command(
            [*compose, "exec", "-T", "api", "pyracast", "check_delivery_health", "--record"],
            capture_output=True,
        )
    except subprocess.TimeoutExpired:
        return UnreadableDelivery("timeout")
    if fault_notices(result.stdout) is None:
        return UnreadableDelivery(result.returncode)
    return result.returncode, result.stdout


def fault_notices(output: str) -> list[Notice] | None:
    """The mails due by the report; None when it is no report."""
    try:
        printed = json.loads(output)
    except ValueError:
        return None
    notices = printed.get("notices") if isinstance(printed, dict) else None
    if not isinstance(notices, list) or not all(is_notice(notice) for notice in notices):
        return None
    return notices


def is_notice(value: object) -> TypeGuard[Notice]:
    return (
        isinstance(value, dict)
        and isinstance(value.get("number"), int)
        and isinstance(value.get("ended"), bool)
        and isinstance(value.get("faults"), str)
        and isinstance(value.get("advice"), str)
    )


def tell(run: Run, compose: list[str], notice: Notice) -> None:
    """A notice whose line the log refused, or whose record failed, is offered again under its
    number; the cloud mails one number once."""
    number, faults, advice = str(notice["number"]), notice["faults"], notice["advice"]
    sent = [*compose, "exec", "-T", "api", "pyracast", "fault_notice_sent", number]
    if notice["ended"]:
        if report("pyracast_fault_ended", "INFO", notice=number, faults=faults):
            run.command([*sent, "--ended"], capture_output=True, check=True)
    elif report("pyracast_fault_began", "ERROR", notice=number, faults=faults, advice=advice):
        run.command(sent, capture_output=True, check=True)


def read_delivery(
    output: tuple[int, str] | UnreadableDelivery,
) -> FailingDelivery | UnreadableDelivery | None:
    """None when the report is healthy."""
    if isinstance(output, UnreadableDelivery):
        return output
    code, printed = output
    if not code:
        return None
    failing = failing_delivery(printed)
    # A failed check whose report names no cause cannot be read for one.
    if failing is None or not failure_names(failing):
        return UnreadableDelivery(code)
    return failing


def failure_names(delivery: FailingDelivery | UnreadableDelivery) -> set[str]:
    """Field and check names, never queue or phase names, so the alert's label set stays small."""
    if isinstance(delivery, UnreadableDelivery):
        return {UNREADABLE}
    named = {
        "dispatch_phases": delivery["dispatch_phases"],
        "broker_unreachable": delivery["broker_unreachable"],
        "missing_queues": delivery["missing_queues"],
        "unconsumed_queues": delivery["unconsumed_queues"],
    }
    return {key for key, count in delivery["alarms"].items() if count} | {
        name for name, failing in named.items() if failing
    }


def report_delivery(delivery: FailingDelivery | UnreadableDelivery, lasting: list[str]) -> None:
    checks = ",".join(name for name in lasting if name != STEPS_WAITING)
    if isinstance(delivery, UnreadableDelivery):
        if checks:
            report(
                "pyracast_delivery_unhealthy",
                "ERROR",
                outcome="unreadable",
                exit_status=delivery.exit_status,
                checks=checks,
            )
        return
    if STEPS_WAITING in lasting:
        plants = delivery["alarms"][STEPS_WAITING]
        report("pyracast_steps_waiting_for_platform_admin", "WARNING", plants=plants)
    if checks:
        alarms = {key: count for key, count in delivery["alarms"].items() if key != STEPS_WAITING}
        report(
            "pyracast_delivery_unhealthy", "ERROR", **{**delivery, "alarms": alarms}, checks=checks
        )


def check_delivery(run: Run, compose: list[str]) -> None:
    if not delivery_due():
        return
    output = delivery_output(run, compose)
    delivery = read_delivery(output)
    if isinstance(delivery, UnreadableDelivery):
        report("pyracast_delivery_unreadable", "WARNING", reason=str(delivery.exit_status))
    persistence = lasting_failures.observe(
        set() if delivery is None else failure_names(delivery),
        keep_others=isinstance(delivery, UnreadableDelivery),
    )
    if delivery is not None:
        report_delivery(delivery, persistence.lasting)
    lasting_failures.store(persistence)
    if not isinstance(output, UnreadableDelivery):
        for notice in fault_notices(output[1]) or ():
            tell(run, compose, notice)


def failing_delivery(output: str) -> FailingDelivery | None:
    try:
        printed = json.loads(output)
    except ValueError:
        return None
    if not isinstance(printed, dict):
        return None
    alarms = printed.get("alarms")
    phases = printed.get("unhealthy_dispatch_phases")
    broker = printed.get("broker")
    missing = printed.get("missing_queues")
    unconsumed = printed.get("unconsumed_queues")
    if not (
        isinstance(alarms, dict)
        and isinstance(phases, list)
        and isinstance(broker, dict)
        and is_names(missing)
        and is_names(unconsumed)
    ):
        return None
    return {
        "alarms": alarms,
        "dispatch_phases": phases,
        "broker_unreachable": broker.get("reachable") is not True,
        "missing_queues": missing,
        "unconsumed_queues": unconsumed,
    }


def is_names(value: object) -> TypeGuard[list[str]]:
    return isinstance(value, list) and all(isinstance(name, str) for name in value)


def certificate_validity(
    server_name: str, address: tuple[str, int], *, authority: str | None = None
) -> tuple[float, float]:
    context = ssl.create_default_context(cadata=authority)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    with (
        socket.create_connection(address, timeout=10) as connection,
        context.wrap_socket(connection, server_hostname=server_name) as secure,
    ):
        certificate = secure.getpeercert() or {}
    not_before = ssl.cert_time_to_seconds(str(certificate["notBefore"]))
    not_after = ssl.cert_time_to_seconds(str(certificate["notAfter"]))
    return not_after - time.time(), not_after - not_before


def release_settings(release: Path) -> dict[str, str]:
    lines = (release / "deploy/release.env").read_text().splitlines()
    return dict(line.split("=", 1) for line in lines if "=" in line)


def check_certificate(release: Path) -> None:
    site = release_settings(release)["SITE_ADDRESS"]
    remaining, lifetime = certificate_validity(site, ("127.0.0.1", host.LOCAL_HTTPS_PORT))
    if remaining < lifetime * CERTIFICATE_WARNING_FRACTION:
        report(
            "pyracast_certificate_expiring", "WARNING", days_remaining=round(remaining / 86400, 1)
        )


def check_origin_pull(release: Path) -> None:
    settings = release_settings(release)
    if settings.get("ORIGIN_PULL") != "required":
        return
    observation = probe_origin_pull.observe(
        "127.0.0.1",
        host.PUBLIC_HTTPS_PORT,
        settings["SITE_ADDRESS"],
        None,
        ORIGIN_PULL_WAIT_SECONDS,
    )
    if observation != probe_origin_pull.ENFORCED:
        report("pyracast_origin_pull_unenforced", "ERROR", observation=observation)


def supervise(run: Run, release: Path) -> dict[str, object]:
    run.step("capacity", check_capacity)
    if host.RELEASE_BLOCKED.exists():
        run.step("release_blocked", check_release_blocked)
        run.step("release_block_mark", record_release_block)
        run.step("delivery_failures", lasting_failures.restart_count)
        return {"state": "blocked"}
    run.step("backup_age", check_backup_age)
    run.step("content_sync", check_content_sync, run)
    run.step("rehearsal", check_rehearsal)
    run.step("reboot_required", check_reboot_required)
    unit = run.step("unit", unit_state, run)
    if unit != "active":
        if unit in (*STOPPED_UNIT_STATES, "activating"):
            run.step("unit", check_unit_down, run)
        run.step("delivery_failures", lasting_failures.restart_count)
        return {"state": "unit_failed", "unit_state": str(unit or "unknown")}
    compose = compose_command(release)
    heartbeat = run.step("runtime", check_runtime, run, compose)
    run.step("delivery", check_delivery, run, compose)
    run.step("certificate", check_certificate, release)
    run.step("origin_pull", check_origin_pull, release)
    if heartbeat is None:
        return {"state": "runtime_failed"}
    return dict(heartbeat)


def main(arguments: Sequence[str] = ()) -> int:
    argparse.ArgumentParser(
        description="Check the production host once, heal failed services and report the outcome."
    ).parse_args(arguments)
    run = Run()
    heartbeat = supervise(run, host.CURRENT_RELEASE)
    report("pyracast_watchdog_heartbeat", "INFO", **heartbeat)
    return 1 if run.failed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
