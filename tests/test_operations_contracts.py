import ast
import dataclasses
import io
import ipaddress
import itertools
import json
import logging
import logging.config
import os
import re
import runpy
import shutil
import socket
import subprocess
import sys
import textwrap
import threading
import urllib.request
from collections import Counter
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit
from wsgiref.simple_server import make_server

import pytest
import yaml
from allauth.account.models import EmailAddress
from django.conf import settings
from django.contrib.auth.models import User
from django.test import Client
from django.urls import URLPattern, URLResolver
from dramatiq.brokers.stub import StubBroker

from deploy import (
    authorize_gmail,
    backup,
    host,
    host_contract,
    operations_log,
    probe_origin,
    probe_origin_pull,
    rehearsal,
    release_state,
    reset_database,
    runtime_secrets,
    watchdog,
)
from pyracast import cli, maintenance
from pyracast.accounts.audit import SecurityEvent, record_security_event
from pyracast.accounts.audit import logger as security_logger
from pyracast.accounts.authentication import login_identity
from pyracast.accounts.management.commands import check_release
from pyracast.accounts.models import Membership, Tenant
from pyracast.hosted_weather.capacity import FREE_HISTORY_AT_ONCE
from pyracast.mail import gmail
from pyracast.method_forecasts import background_admission
from pyracast.method_forecasts.stop_judgement_runtime import deliver_stop_judgement
from pyracast.openmeteo.public_store.child import RUNS_SIDE_BY_SIDE
from pyracast.openmeteo.public_store.named_run import BATCH_STREAMS, MANY_RUNS_STREAMS
from pyracast.orchestration import kinds
from pyracast.orchestration.kinds import register_actors
from pyracast.orchestration.management.commands.worker import Command as WorkerCommand
from pyracast.platform_admin.management.commands.check_delivery_health import (
    Command as DeliveryHealthCommand,
)
from pyracast.urls import urlpatterns
from tests.support.container_logs import container_entry as shipped_entry
from tests.support.gateway_routes import (
    backend_route,
    middleware,
    routed_router,
    router_rule,
    routers,
    routes,
)
from tests.support.log_filters import filter_of, filter_terms, matches, resources, unescaped
from tests.support.workflows import WORKFLOWS, ci_job_names, job_names, workflow

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"
TERRAFORM = ROOT / "infra" / "terraform"
SUPPORT_SERVICES = {"postgres", "rabbitmq"}
EDGE_SERVICES = {"gateway", "maintenance"}
# POSIX only; the deployment helpers run on Linux.
NO_FOLLOW = getattr(os, "O_NOFOLLOW", 0)


def text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def terraform_block(path: Path, header: str) -> str:
    match = re.search(rf"^{re.escape(header)} \{{\n(.*?)\n\}}$", text(path), re.M | re.S)
    assert match, header
    return " ".join(match[1].split())


def compose_services() -> dict[str, dict[str, Any]]:
    services: dict[str, dict[str, Any]] = yaml.safe_load(text(DEPLOY / "compose.yaml"))["services"]
    return services


def compose_environment() -> dict[str, Any]:
    environment: dict[str, Any] = compose_services()["api"]["environment"]
    return environment


def long_running_services() -> set[str]:
    return {name for name, service in compose_services().items() if "profiles" not in service}


def seconds(duration: str) -> int:
    match = re.fullmatch(r"(\d+)s", duration)
    assert match, duration
    return int(match[1])


def gateway_environment() -> dict[str, str]:
    environment: dict[str, str] = compose_services()["gateway"]["environment"]
    return environment


def stop_groups(function: str) -> list[tuple[int, tuple[str, ...]]]:
    """The stops of one installer function, in order: release_in_full, release_lightly or the
    failure path's stop_application."""
    pattern = r'^ *"\$\{(?:old|compose)\[@\]\}" stop -t (\d+) ([a-z ]+?)(?: \|\| stopped=0)?$'
    return [
        (int(timeout), tuple(services.split()))
        for timeout, services in re.findall(pattern, function_body(installer(), function), re.M)
    ]


def systemd_unit(name: str) -> dict[str, str]:
    template = text(TERRAFORM / "templates" / "startup.sh.tftpl")
    match = re.search(
        rf"write_if_changed /etc/systemd/system/{re.escape(name)} 0644 <<'EOF'\n(.*?)\nEOF",
        template,
        re.S,
    )
    assert match, name
    return dict(
        line.split("=", 1) for line in match[1].splitlines() if "=" in line and line[0] != "#"
    )


def reported_events() -> dict[str, set[str]]:
    events: dict[str, set[str]] = {}
    for path in DEPLOY.glob("*.py"):
        for node in ast.walk(ast.parse(text(path))):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "report"
            ):
                event, severity, *_ = node.args
                assert isinstance(event, ast.Constant), path
                assert isinstance(severity, ast.Constant), path
                events.setdefault(str(severity.value), set()).add(str(event.value))
    return events


def run_scripts(commands: str) -> dict[str, str]:
    return {path: text(ROOT / path) for path in set(re.findall(r"scripts/\w+\.py", commands))}


def locked_installs(commands: str, scripts: dict[str, str]) -> tuple[str, ...]:
    direct = re.findall(r"uv sync --locked.*", commands)
    delegated = [
        path for path, source in scripts.items() if re.search(r'"sync",\s*"--locked"', source)
    ]
    return tuple(sorted({*direct, *delegated}))


def top_level_route_prefixes() -> set[str]:
    prefixes = set()
    for pattern in urlpatterns:
        assert isinstance(pattern, URLPattern | URLResolver)
        prefixes.add("/" + str(pattern.pattern).split("/", 1)[0] + "/")
    prefixes.add(settings.STATIC_URL)
    return prefixes


def yaml_scalar(document: str, *keys: str) -> str:
    node = yaml.compose(document, Loader=yaml.SafeLoader)
    for key in keys:
        assert isinstance(node, yaml.MappingNode), key
        node = next(value for name, value in node.value if name.value == key)
    assert isinstance(node, yaml.ScalarNode)
    return str(node.value)


def test_every_actor_queue_is_consumed_by_exactly_one_compose_worker() -> None:
    actors = register_actors(StubBroker()).values()
    queues = {actor.queue_name for actor in actors}
    consumed: Counter[str] = Counter()
    for service in compose_services().values():
        command = service.get("command", [])
        if command[:2] == ["pyracast", "worker"]:
            selected = command[command.index("--queues") + 1 :]
            consumed.update(itertools.takewhile(lambda item: not item.startswith("--"), selected))
    parser = WorkerCommand().create_parser("pyracast", "worker")
    choices = next(action.choices for action in parser._actions if action.dest == "queues")

    assert set(consumed) == queues
    assert set(consumed.values()) == {1}
    assert set(choices or ()) == queues


def test_live_work_and_mail_run_one_thread_and_background_work_one_for_each_place() -> None:
    services = compose_services()
    consuming_mail = []
    # The last place is for the weather centres, which have one reading at a time.
    places = background_admission.WEATHER_POINTS + background_admission.COMPUTATIONS + 1
    for name, threads in (("worker", 1), ("notifications", 1), ("background", places)):
        command = services[name]["command"]
        assert int(command[command.index("--threads") + 1]) == threads
    for name, service in services.items():
        command = service.get("command", [])
        if command[:2] == ["pyracast", "worker"]:
            selected = command[command.index("--queues") + 1 :]
            queues = itertools.takewhile(lambda item: not item.startswith("--"), selected)
            if kinds.MAIL_QUEUE in queues:
                consuming_mail.append(name)

    assert consuming_mail == ["notifications"]
    assert tuple(consuming_mail) == watchdog.MAIL_SERVICES


def test_the_background_container_has_threads_for_live_and_past_weather_at_once() -> None:
    service = compose_services()["background"]
    command = service["command"]
    # Its threads, two for the queue, one for time limits and the main one.
    worker = int(command[command.index("--threads") + 1]) + 4
    # The numeric library has one for each processor; init and a health check run beside.
    others = 16 + 2
    lanes = background_admission.WEATHER_POINTS * (FREE_HISTORY_AT_ONCE + 1)
    # The points at work share the places of the store, yet each may have a reader of its own.
    past = background_admission.WEATHER_POINTS * (MANY_RUNS_STREAMS + RUNS_SIDE_BY_SIDE + 1)
    live = BATCH_STREAMS + 1

    assert worker + others + lanes + past + live <= service["pids_limit"]


def test_the_background_container_has_memory_for_its_program_and_all_its_readers() -> None:
    service = compose_services()["background"]
    (tmpfs,) = service["tmpfs"]
    temporary = int(tmpfs.rpartition("size=")[2].removesuffix("m"))
    # MiB, the most that the kernel found when 1024 were too few: 1021 for the program, before its
    # threads shared two arenas, and 215 for a reader.
    program, reader = 1021, 215
    # A reader of past weather takes about 100; each point has one and live weather another.
    past = background_admission.WEATHER_POINTS * 100

    assert service["environment"]["MALLOC_ARENA_MAX"] == "2"
    assert program + past + reader + temporary <= int(service["mem_limit"].removesuffix("m"))


def test_the_containers_fit_the_host_that_terraform_sets_up() -> None:
    limits = [service["mem_limit"] for service in compose_services().values()]
    machine = terraform_block(TERRAFORM / "variables.tf", 'variable "machine_type"')
    # MiB that the system of each host sees.
    memory = {"e2-standard-2": 7934, "e2-standard-4": 15985}
    (host,) = (size for name, size in memory.items() if f'"{name}"' in machine)

    # The system, Docker and one-off commands took up to 1300 of them.
    assert sum(int(limit.removesuffix("m")) for limit in limits) <= host - 1300


def test_the_worker_command_takes_a_liveness_directory(tmp_path: Path) -> None:
    parser = WorkerCommand().create_parser("pyracast", "worker")

    options = parser.parse_args(["--liveness-dir", str(tmp_path)])
    assert options.liveness_dir == tmp_path
    assert parser.parse_args([]).liveness_dir is None


def test_watchdog_supervises_every_long_running_compose_service() -> None:
    assert set(watchdog.SERVICES) == long_running_services()


@pytest.mark.django_db
def test_smoke_accepts_the_anonymous_session_contract(
    client: Client,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    restored_logging: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    response = client.get("/api/session/")
    assert response.status_code == 200
    probe = re.search(
        r"^csrf_token=.*?python -c '\n(.*?)\n'\)", text(DEPLOY / "smoke.sh"), re.M | re.S
    )
    assert probe
    fixture = tmp_path / "smoke_session.py"
    fixture.write_text(probe[1], encoding="utf-8")
    monkeypatch.setattr("sys.stdin", io.StringIO(response.content.decode()))

    runpy.run_path(str(fixture))

    assert capsys.readouterr().out.strip() == response.json()["csrf_token"]


@pytest.mark.django_db
def test_public_origin_probe_accepts_the_anonymous_session_contract(client: Client) -> None:
    paths: list[str] = []
    sleeps: list[float] = []

    def get(url: str) -> tuple[int, bytes]:
        path = urlsplit(url).path
        paths.append(path)
        if path == "/app/":
            return 200, b"<title>Pyracast</title>"
        response = client.get(path)
        return response.status_code, response.content

    problems = probe_origin.probe("https://pyracast.example", get, sleeps.append)

    assert problems == []
    assert sleeps == []
    assert "/api/session/" in paths


@pytest.mark.django_db
def test_smoke_sign_in_uses_a_verified_email_identity(tmp_path: Path) -> None:
    script = text(DEPLOY / "smoke.sh")
    imports = re.search(r"^from pyracast.accounts.models import .*$", script, re.M)
    assert imports
    setup = re.search(r"^actor = .*?(?=^region = )", script, re.M | re.S)
    assert setup
    fixture = tmp_path / "smoke_identity.py"
    fixture.write_text(imports[0] + "\n" + setup[0], encoding="utf-8")
    actor: User = runpy.run_path(
        str(fixture), init_globals={"User": User, "EmailAddress": EmailAddress}
    )["actor"]

    assert login_identity(actor.email) == actor
    assert actor.has_usable_password()
    assert EmailAddress.objects.filter(
        user=actor, email=actor.email, primary=True, verified=True
    ).exists()
    assert not Membership.objects.filter(user=actor).exists()
    assert Tenant.objects.filter(name="Container smoke").exists()


@pytest.mark.django_db
def test_smoke_approves_a_plant_and_leaves_the_worker_a_job_that_shows_its_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "PYRACAST_OPENMETEO_API_KEY", "test-only-WEATHER")
    asked: list[object] = []
    monkeypatch.setattr(
        "pyracast.method_forecasts.stop_light.fetch_light",
        lambda request, *_args, **_kwargs: asked.append(request),
    )
    [probe] = [
        body
        for body in re.findall(r"<<'PY'\n(.*?)\nPY$", text(DEPLOY / "smoke.sh"), re.M | re.S)
        if "approve_region(" in body
    ]
    imports = re.findall(r"^(?:from \S+ )?import .*$", probe, re.M)
    setup = re.search(r"^actor = .*?(?=^broker = )", probe, re.M | re.S)
    assert setup
    fixture = tmp_path / "smoke_approval.py"
    fixture.write_text("\n".join([*imports, setup[0]]), encoding="utf-8")

    namespace = runpy.run_path(str(fixture))

    region, plant, now = namespace["region"], namespace["plant"], namespace["now"]
    region.refresh_from_db()
    plant.refresh_from_db()
    assert region.approved_revision == region.revision
    assert plant.current_configuration_id is not None
    assert plant.stop_judgement_due_at == now + timedelta(days=1)
    assert plant.stops_unjudged_since is not None

    deliver_stop_judgement(plant.pk)

    plant.refresh_from_db()
    assert plant.stops_unjudged_since is None
    assert asked == []


def test_release_drains_every_application_service_within_its_stop_grace_period() -> None:
    drain = stop_groups("release_in_full")
    light = stop_groups("release_lightly")
    services = compose_services()
    application = long_running_services() - SUPPORT_SERVICES - EDGE_SERVICES

    cleanup = stop_groups("stop_application")
    assert sorted(name for _, group in cleanup for name in group) == sorted(application)
    assert drain == [(timeout, group) for timeout, group in cleanup if group != ("web",)]
    assert sorted(name for _, group in light for name in group) == sorted(
        application - {"api", "web"}
    )
    for timeout, group in cleanup + light:
        for name in group:
            assert timeout == seconds(services[name]["stop_grace_period"]), name


def test_host_service_stops_within_every_compose_stop_grace_period() -> None:
    unit = systemd_unit("pyracast.service")
    stop_timeout = re.search(r"stop --timeout (\d+)$", unit["ExecStop"])
    assert stop_timeout
    grace = max(
        seconds(service["stop_grace_period"])
        for service in compose_services().values()
        if "stop_grace_period" in service
    )

    assert int(stop_timeout[1]) >= grace
    assert int(unit["TimeoutStopSec"]) > int(stop_timeout[1])


def test_the_api_writes_its_security_lines_through_a_blocking_log_path() -> None:
    logging = compose_services()["api"]["logging"]

    assert logging["driver"] == "gcplogs"
    assert logging["options"]["mode"] == "blocking"
    assert compose_environment()["PYRACAST_SECURITY_LOG_PATH"] == "/proc/1/fd/1"


def formatted(record: logging.LogRecord, handler: str) -> str:
    """A record as the formatter a handler of settings.LOGGING names writes it."""
    configuration: dict[str, Any] = settings.LOGGING
    formatter = configuration["formatters"][configuration["handlers"][handler]["formatter"]]
    return (
        logging.config.DictConfigurator(configuration).configure_formatter(formatter).format(record)
    )


def container_entry(record: logging.LogRecord, handler: str) -> dict[str, Any]:
    """One line of the API container's stream, written by a configured handler."""
    return shipped_entry(formatted(record, handler), "/pyracast-api-1")


def operations_entry(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    bodies: list[dict[str, Any]] = []

    def urlopen(request: Any, timeout: float) -> io.BytesIO:
        bodies.append(json.loads(request.data))
        return io.BytesIO(b"{}")

    monkeypatch.setattr(
        operations_log, "log_resource", lambda: ("project", {"type": "gce_instance"})
    )
    monkeypatch.setattr(operations_log, "access_token", lambda: "token")
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    assert operations_log.report(
        "pyracast_backup_failed", "ERROR", reason="last_verified_backup_older_than_90_minutes"
    )
    (body,) = bodies
    (line,) = body["entries"]
    return {"logName": body["logName"], "resource": body["resource"], **line}


def test_the_security_bucket_receives_exactly_the_lines_of_the_security_logger(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(security_logger, "handlers", [caplog.handler])
    caplog.set_level(logging.INFO, logger="pyracast.security")
    record_security_event(
        SecurityEvent.LOGIN_LOCKED, address="someone@example.com", client_ip="203.0.113.7"
    )
    (security,) = caplog.records
    quoting = logging.getLogger("pyracast").makeRecord(
        "pyracast",
        logging.INFO,
        __file__,
        1,
        "pyracast.security %s",
        (security.getMessage(),),
        None,
    )
    monitoring = text(TERRAFORM / "monitoring.tf")
    sink = resources(monitoring, "google_logging_project_sink")["security"]
    metric = resources(monitoring, "google_logging_metric")["security_events"]
    terms = filter_of(sink, monitoring, {"var.project_id": "project"})

    assert security.name == "pyracast.security"
    assert matches(terms, container_entry(security, "security"))
    assert not matches(terms, container_entry(quoting, "console"))
    assert not matches(terms, operations_entry(monkeypatch))
    assert filter_of(metric, monitoring, {"var.project_id": "project"}) == terms
    assert "filter = local.security_log_filter" in " ".join(sink.split())
    assert "filter = local.security_log_filter" in " ".join(metric.split())


def test_only_the_lines_of_the_containers_that_run_the_application_count_as_security_lines(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(security_logger, "handlers", [caplog.handler])
    caplog.set_level(logging.INFO, logger="pyracast.security")
    record_security_event(
        SecurityEvent.LOGIN_LOCKED, address="someone@example.com", client_ip="203.0.113.7"
    )
    (security,) = caplog.records
    line = formatted(security, "security")
    monitoring = text(TERRAFORM / "monitoring.tf")
    terms = filter_of(
        resources(monitoring, "google_logging_project_sink")["security"],
        monitoring,
        {"var.project_id": "project"},
    )
    project = yaml.safe_load(text(DEPLOY / "compose.yaml"))["name"]
    application = {
        name
        for name, service in compose_services().items()
        if "PYRACAST_SECURITY_LOG_PATH" in service.get("environment", {})
    }
    counted = {
        name: [
            matches(terms, shipped_entry(line, f"/{project}-{name}-{replica}"))
            for replica in ("1", "run-0123456789ab")
        ]
        for name in compose_services()
    }

    assert application == {
        "api",
        "worker",
        "background",
        "links",
        "notifications",
        "dispatcher",
        "migrate",
    }
    assert counted == {name: [name in application] * 2 for name in compose_services()}
    for container in ("/pyracast-api", "/pyracast-api-1x", "/other-api-1", "/pyracast-api-run-"):
        assert not matches(terms, shipped_entry(line, container))
    assert not matches(terms, {**shipped_entry(line, "/pyracast-api-1"), "jsonPayload": {}})


def test_support_visits_reach_the_operator_at_most_once_a_day(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(security_logger, "handlers", [caplog.handler])
    caplog.set_level(logging.INFO, logger="pyracast.security")
    for event in (SecurityEvent.SUPPORT_ENTERED, SecurityEvent.SUPPORT_CLOSED):
        record_security_event(event, user_id=1)
    monitoring = text(TERRAFORM / "monitoring.tf")
    sink = resources(monitoring, "google_logging_project_sink")["security"]
    policy = resources(monitoring, "google_monitoring_alert_policy")["support_entries"]
    terms = filter_of(sink, monitoring, {"var.project_id": "project"}) + filter_terms(policy, {})
    configured = " ".join(policy.split())

    assert [matches(terms, container_entry(record, "security")) for record in caplog.records] == [
        True,
        False,
    ]
    assert 'notification_rate_limit { period = "86400s" }' in configured
    assert (
        "notification_channels = [google_monitoring_notification_channel.operator.name]"
        in configured
    )


CONTAINER_LOG_STAMP = "2026-12-29 01:26:30,123"
SECURITY_POLICY_SIGNALS = {
    "sign_in_lockouts": "login_locked",
    "second_factor_lockouts": "second_factor_locked",
    "authorization_refusals": "authorization_denied",
    "csrf_refusals": "csrf_refused",
    "invitation_limits": "invitation_limited",
    "mail_budgets": "mail_budget_reached",
    "proof_intake": "proof_intake_full",
    "proxy_headers": "invalid_proxy_headers",
    "admin_factor": "admin_mfa_provisioned",
}
CONTAINER_LOG_METRICS = frozenset(
    {"unhandled_errors", "container_log_heartbeat", "security_events"}
)
CONTAINER_LOG_POLICIES = frozenset(
    {
        "unhandled_errors",
        "container_log_heartbeat",
        "support_entries",
        *(f"security:{key}" for key in SECURITY_POLICY_SIGNALS),
    }
)


def terraform_sources() -> str:
    return "\n".join(text(path) for path in sorted(TERRAFORM.glob("*.tf")))


def terraform_resources(source: str, kind: str) -> dict[str, str]:
    found = dict(
        re.findall(rf'^resource "{kind}" "([A-Za-z0-9_-]+)" \{{\n(.*?)\n\}}$', source, re.S | re.M)
    )
    declared = re.findall(rf'^resource "{kind}" "([^"]+)" \{{', source, re.M)
    assert set(found) == set(declared), (kind, set(declared) - set(found))
    return found


def container_log_metrics(source: str) -> dict[str, list[str]]:
    metrics: dict[str, list[str]] = {}
    for name, block in terraform_resources(source, "google_logging_metric").items():
        terms = filter_of(block, source, {"var.project_id": "project"})
        if any("gcplogs-docker-driver" in term for term in terms):
            metrics[name] = terms
    return metrics


def container_log_policies(source: str, metrics: set[str]) -> set[str]:
    locals_using_gcplogs = {
        match[1]
        for match in re.finditer(
            r"^\s+([A-Za-z0-9_-]+)\s*=\s*join\(.*?\n\s*\]\)", source, re.S | re.M
        )
        if "gcplogs-docker-driver" in match[0]
    }
    discovered: set[str] = set()
    for name, block in terraform_resources(source, "google_monitoring_alert_policy").items():
        referenced_metrics = set(
            re.findall(r"google_logging_metric\.([A-Za-z0-9_-]+)\.name", block)
        )
        referenced_locals = set(re.findall(r"\blocal\.([A-Za-z0-9_-]+)\b", block))
        if not (
            "gcplogs-docker-driver" in block
            or (referenced_metrics & metrics)
            or (referenced_locals & locals_using_gcplogs)
        ):
            continue
        if "for_each" in block:
            for_each = re.search(r"for_each\s*=\s*\{\n(.*?)\n  \}", block, re.S)
            assert for_each, f"Unsupported for_each form in container-log policy {name}"
            keys = re.findall(r"^\s+([A-Za-z0-9_-]+)\s*=\s*\{", for_each[1], re.M)
            assert keys, name
            discovered.update(f"{name}:{key}" for key in keys)
        else:
            discovered.add(name)
    return discovered


def security_event_extractor(source: str) -> re.Pattern[str]:
    metric = terraform_resources(source, "google_logging_metric")["security_events"]
    raw = re.search(r'event\s*=\s*"((?:[^"\\]|\\.)*)"', metric)
    assert raw
    expression = unescaped(raw[1])
    extracted = re.fullmatch(
        r'REGEXP_EXTRACT\(jsonPayload\.message, "((?:[^"\\]|\\.)*)"\)', expression
    )
    assert extracted
    return re.compile(unescaped(extracted[1]))


def policy_condition_terms(block: str, values: dict[str, str]) -> list[str]:
    return filter_terms(block, values)


def test_every_container_log_metric_and_policy_is_covered_by_the_contract_matrix() -> None:
    source = terraform_sources()
    metrics = container_log_metrics(source)
    sinks = {
        name
        for name, block in terraform_resources(source, "google_logging_project_sink").items()
        if any(
            "gcplogs-docker-driver" in term
            for term in filter_of(block, source, {"var.project_id": "project"})
        )
    }
    policies = container_log_policies(source, set(metrics))
    all_policies = terraform_resources(source, "google_monitoring_alert_policy")
    unhandled = " ".join(all_policies["unhandled_errors"].split())
    heartbeat = " ".join(all_policies["container_log_heartbeat"].split())
    support = " ".join(all_policies["support_entries"].split())
    security = " ".join(all_policies["security"].split())
    dispatcher_grace = seconds(compose_services()["dispatcher"]["stop_grace_period"])

    assert set(metrics) == CONTAINER_LOG_METRICS
    assert sinks == {"security"}
    assert policies == CONTAINER_LOG_POLICIES
    assert len(policies) == 12

    for name, block in (
        ("unhandled_errors", unhandled),
        ("container_log_heartbeat", heartbeat),
        ("support_entries", support),
        ("security", security),
    ):
        assert "enabled = true" in block, name
        assert (
            "notification_channels = [google_monitoring_notification_channel.operator.name]"
            in block
        ), name

    assert policy_condition_terms(
        all_policies["unhandled_errors"],
        {"google_logging_metric.unhandled_errors.name": "pyracast-unhandled-errors"},
    ) == [
        'metric.type="logging.googleapis.com/user/pyracast-unhandled-errors"',
        'resource.type="gce_instance"',
    ]
    assert 'comparison = "COMPARISON_GT" threshold_value = 0 duration = "60s"' in unhandled
    assert "trigger { count = 1 }" in unhandled

    assert "condition_absent" in heartbeat
    assert policy_condition_terms(
        all_policies["container_log_heartbeat"],
        {"google_logging_metric.container_log_heartbeat.name": "pyracast-container-log-heartbeat"},
    ) == [
        'metric.type="logging.googleapis.com/user/pyracast-container-log-heartbeat"',
        'resource.type="gce_instance"',
    ]
    assert 'duration = "1800s"' in heartbeat
    assert 'alignment_period = "300s"' in heartbeat
    assert 'per_series_aligner = "ALIGN_SUM"' in heartbeat
    assert "trigger { count = 1 }" in heartbeat
    assert 'auto_close = "86400s"' in heartbeat
    assert dispatcher_grace < 1800


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        # Positive: all 4 families in legacy plain text and new Header+JSON, ERROR and CRITICAL.
        (f"{CONTAINER_LOG_STAMP} ERROR django.request Internal Server Error: /api/plants/1/", True),
        (
            f"{CONTAINER_LOG_STAMP} CRITICAL django.request Internal Server Error: /api/plants/1/",
            True,
        ),
        (
            f"{CONTAINER_LOG_STAMP} ERROR django.request "
            '{"message": "Internal Server Error: /api/plants/1/", "request_id": "abc123"}',
            True,
        ),
        (
            f"{CONTAINER_LOG_STAMP} CRITICAL django.request "
            '{"message": "Internal Server Error: /api/plants/1/", "error_type": "RuntimeError"}',
            True,
        ),
        (
            f"{CONTAINER_LOG_STAMP} ERROR dramatiq.worker.WorkerThread "
            "Failed to process message deliver_forecast",
            True,
        ),
        (
            f"{CONTAINER_LOG_STAMP} CRITICAL dramatiq.broker.RabbitmqBroker Unexpected failure",
            True,
        ),
        (
            f"{CONTAINER_LOG_STAMP} ERROR dramatiq.worker.WorkerThread "
            '{"message": "Failed to process message deliver_forecast", "actor": "deliver"}',
            True,
        ),
        (
            f"{CONTAINER_LOG_STAMP} CRITICAL dramatiq.middleware.retries "
            '{"message": "Retries exhausted"}',
            True,
        ),
        (
            f"{CONTAINER_LOG_STAMP} ERROR gunicorn.error "
            "Worker (pid:42) was sent SIGKILL! Perhaps out of memory?",
            True,
        ),
        (f"{CONTAINER_LOG_STAMP} CRITICAL gunicorn.error Worker failed to boot.", True),
        (
            f"{CONTAINER_LOG_STAMP} ERROR gunicorn.error "
            '{"message": "Worker (pid:42) was sent SIGKILL!"}',
            True,
        ),
        (
            f"{CONTAINER_LOG_STAMP} CRITICAL gunicorn.error "
            '{"message": "Worker failed to boot."}',
            True,
        ),
        (
            f"{CONTAINER_LOG_STAMP} ERROR pyracast.accounts.audit "
            "security_line_failed event=logout error_type=RuntimeError",
            True,
        ),
        (
            f"{CONTAINER_LOG_STAMP} CRITICAL pyracast.accounts.audit "
            "security_line_failed event=login_locked error_type=OSError",
            True,
        ),
        (
            f"{CONTAINER_LOG_STAMP} ERROR pyracast.accounts.audit "
            '{"event": "security_line_failed", "failed_event": "logout", "error_type": "OSError"}',
            True,
        ),
        (
            f"{CONTAINER_LOG_STAMP} CRITICAL pyracast.accounts.audit "
            '{"event": "security_line_failed", "error_type": "OSError"}',
            True,
        ),
        (
            f"{CONTAINER_LOG_STAMP} CRITICAL pyracast.uncaught "
            '{"event": "uncaught_exception", "error_type": "RuntimeError"}',
            True,
        ),
        (
            f"{CONTAINER_LOG_STAMP} ERROR pyracast.uncaught "
            '{"event": "uncaught_thread_exception thread=worker-1", "error_type": "ValueError"}',
            True,
        ),
        # Negative: 503 api_request_timeout, normal app ERROR, non-500 foreign logs, forged text.
        (
            f"{CONTAINER_LOG_STAMP} WARNING pyracast.api.errors api_request_timeout status=503",
            False,
        ),
        (
            f"{CONTAINER_LOG_STAMP} WARNING pyracast.api.errors "
            '{"event": "api_request_timeout", "http_status": 503}',
            False,
        ),
        (
            f"{CONTAINER_LOG_STAMP} ERROR pyracast.api.errors "
            '{"event": "api_request_timeout", "http_status": 503}',
            False,
        ),
        (
            f"{CONTAINER_LOG_STAMP} ERROR pyracast.metering.market_prices fetch_failed status=500",
            False,
        ),
        (
            f"{CONTAINER_LOG_STAMP} ERROR pyracast.metering.market_prices "
            '{"event": "market_prices_fetch_failed", "http_status": 500}',
            False,
        ),
        (
            f"{CONTAINER_LOG_STAMP} ERROR pyracast.forecasts "
            '{"event": "provider_error", "message": "django.request Internal Server Error '
            'dramatiq. gunicorn.error Worker security_line_failed"}',
            False,
        ),
        (
            f"{CONTAINER_LOG_STAMP} ERROR pyracast.forecasts "
            f"{CONTAINER_LOG_STAMP} ERROR django.request Internal Server Error: /api/",
            False,
        ),
        (
            f"    {CONTAINER_LOG_STAMP} ERROR django.request Internal Server Error: /api/",
            False,
        ),
        (
            f"{CONTAINER_LOG_STAMP} ERROR pyracast.accounts.audit "
            '{"event": "other_audit_error", "detail": "security_line_failed"}',
            False,
        ),
        (f"{CONTAINER_LOG_STAMP} WARNING django.request Not Found: /missing", False),
        (
            f"{CONTAINER_LOG_STAMP} ERROR django.request "
            '{"message": "Service Unavailable: /api/plants/"}',
            False,
        ),
        (f"{CONTAINER_LOG_STAMP} ERROR gunicorn.error Error handling request /api/", False),
        (
            f"{CONTAINER_LOG_STAMP} ERROR gunicorn.error "
            '{"message": "Error handling request /api/"}',
            False,
        ),
        (f"{CONTAINER_LOG_STAMP} INFO gunicorn.error Worker exiting (pid: 42)", False),
        (f"{CONTAINER_LOG_STAMP} WARNING dramatiq.worker.WorkerThread Retrying message", False),
        (
            f"{CONTAINER_LOG_STAMP} ERROR django.request "
            '{"message":"Internal Server Error: /api/"}',
            False,
        ),
        (
            f"{CONTAINER_LOG_STAMP} ERROR django.request "
            '{"request_id": "abc", "message": "Internal Server Error: /api/"}',
            False,
        ),
        (
            f"{CONTAINER_LOG_STAMP} ERROR pyracast.accounts.audit "
            '{"error_type": "OSError", "event": "security_line_failed"}',
            False,
        ),
        (
            f"{CONTAINER_LOG_STAMP} ERROR pyracast.accounts.audit "
            "security_line_failed_retry event=logout error_type=RuntimeError",
            False,
        ),
        (
            f"{CONTAINER_LOG_STAMP} ERROR pyracast.accounts.audit "
            '{"event": "security_line_failed_retry", "error_type": "OSError"}',
            False,
        ),
        (
            f"{CONTAINER_LOG_STAMP} ERROR pyracast.accounts.audit "
            '{"event": "security_line_failed extra"}',
            False,
        ),
        (f"{CONTAINER_LOG_STAMP} ERROR pyracast.accounts.audit security_line_failed", False),
        (
            f"{CONTAINER_LOG_STAMP} WARNING pyracast.uncaught "
            '{"event": "uncaught_exception", "error_type": "RuntimeError"}',
            False,
        ),
        (
            f"{CONTAINER_LOG_STAMP} ERROR pyracast.uncaught_other "
            '{"event": "uncaught_exception", "error_type": "RuntimeError"}',
            False,
        ),
        (
            f"    {CONTAINER_LOG_STAMP} CRITICAL pyracast.uncaught "
            '{"event": "uncaught_exception", "error_type": "RuntimeError"}',
            False,
        ),
        (
            f"{CONTAINER_LOG_STAMP} ERROR pyracast.forecasts "
            '{"event": "provider_error", "message": "pyracast.uncaught uncaught_exception"}',
            False,
        ),
    ],
)
def test_unhandled_errors_filter_matches_legacy_and_json_across_all_families(
    message: str, expected: bool
) -> None:
    monitoring = text(TERRAFORM / "monitoring.tf")
    terms = filter_of(
        resources(monitoring, "google_logging_metric")["unhandled_errors"],
        monitoring,
        {"var.project_id": "project"},
    )

    assert matches(terms, shipped_entry(message, "/pyracast-api-1")) is expected


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (
            f"{CONTAINER_LOG_STAMP} INFO pyracast.orchestration.dispatcher "
            "dispatch_phase_finished phase=method duration_ms=12 published=0 error=",
            True,
        ),
        (
            f"{CONTAINER_LOG_STAMP} INFO pyracast.orchestration.dispatcher "
            '{"event": "dispatch_phase_finished", "phase": "method", "duration_ms": 12}',
            True,
        ),
        (
            f"{CONTAINER_LOG_STAMP} WARNING pyracast.orchestration.dispatcher "
            "dispatch_phase_finished phase=method duration_ms=12 published=0 error=",
            False,
        ),
        (
            f"{CONTAINER_LOG_STAMP} ERROR pyracast.orchestration.dispatcher "
            "dispatch_phase_failed phase=method error_type=RuntimeError",
            False,
        ),
        (
            f"{CONTAINER_LOG_STAMP} ERROR pyracast.orchestration.dispatcher "
            '{"event": "dispatch_phase_failed", "phase": "method", "error_type": "RuntimeError"}',
            False,
        ),
        (
            f"{CONTAINER_LOG_STAMP} INFO pyracast.orchestration.dispatcher "
            '{"event": "other_event", "detail": "dispatch_phase_finished"}',
            False,
        ),
        (
            f"    {CONTAINER_LOG_STAMP} INFO pyracast.orchestration.dispatcher "
            "dispatch_phase_finished phase=method",
            False,
        ),
        (
            f'{CONTAINER_LOG_STAMP} INFO pyracast.forecasts {{"event": "dispatch_phase_finished"}}',
            False,
        ),
        (
            f"{CONTAINER_LOG_STAMP} INFO pyracast.orchestration.dispatcher "
            '{"phase": "method", "event": "dispatch_phase_finished"}',
            False,
        ),
        (
            f"{CONTAINER_LOG_STAMP} INFO pyracast.orchestration.dispatcher "
            '{"event":"dispatch_phase_finished"}',
            False,
        ),
        (
            f"{CONTAINER_LOG_STAMP} INFO pyracast.orchestration.dispatcher "
            "dispatch_phase_finished_late phase=method duration_ms=12",
            False,
        ),
        (
            f"{CONTAINER_LOG_STAMP} INFO pyracast.orchestration.dispatcher "
            '{"event": "dispatch_phase_finished_late", "phase": "method"}',
            False,
        ),
        (
            f"{CONTAINER_LOG_STAMP} INFO pyracast.orchestration.dispatcher "
            '{"event": "dispatch_phase_finished extra"}',
            False,
        ),
        (
            f"{CONTAINER_LOG_STAMP} INFO pyracast.orchestration.dispatcher dispatch_phase_finished",
            False,
        ),
    ],
)
def test_container_log_heartbeat_matches_legacy_and_json_dispatcher_finishes(
    message: str, expected: bool
) -> None:
    monitoring = text(TERRAFORM / "monitoring.tf")
    terms = filter_of(
        resources(monitoring, "google_logging_metric")["container_log_heartbeat"],
        monitoring,
        {"var.project_id": "project"},
    )

    assert matches(terms, shipped_entry(message, "/pyracast-dispatcher-1")) is expected


def test_container_log_filters_enforce_exact_container_name_boundaries() -> None:
    monitoring = text(TERRAFORM / "monitoring.tf")
    metrics = container_log_metrics(monitoring)
    support_terms = filter_of(
        resources(monitoring, "google_logging_project_sink")["security"],
        monitoring,
        {"var.project_id": "project"},
    ) + filter_terms(resources(monitoring, "google_monitoring_alert_policy")["support_entries"], {})

    samples = {
        "unhandled_errors": (
            metrics["unhandled_errors"],
            f"{CONTAINER_LOG_STAMP} ERROR django.request "
            '{"message": "Internal Server Error: /api/"}',
            (
                "/pyracast-api-1",
                "/pyracast-worker-1",
                "/pyracast-background-1",
                "/pyracast-links-1",
                "/pyracast-notifications-1",
                "/pyracast-dispatcher-1",
                "/pyracast-api-12",
            ),
            (
                "/pyracast-migrate-1",
                "/pyracast-api-run-0123456789ab",
                "/pyracast-web-1",
                "/pyracast-gateway-1",
                "/pyracast-drill-1",
                "/pyracast-api",
                "/pyracast-api-1x",
                "/other-api-1",
            ),
        ),
        "container_log_heartbeat": (
            metrics["container_log_heartbeat"],
            f"{CONTAINER_LOG_STAMP} INFO pyracast.orchestration.dispatcher "
            '{"event": "dispatch_phase_finished", "phase": "method"}',
            ("/pyracast-dispatcher-1", "/pyracast-dispatcher-12"),
            (
                "/pyracast-api-1",
                "/pyracast-worker-1",
                "/pyracast-background-1",
                "/pyracast-links-1",
                "/pyracast-notifications-1",
                "/pyracast-migrate-1",
                "/pyracast-dispatcher-run-0123456789ab",
                "/pyracast-drill-1",
                "/pyracast-dispatcher",
                "/pyracast-dispatcher-1x",
                "/pyracast-api",
                "/other-api-1",
                "/other-dispatcher-1",
            ),
        ),
        "security_events": (
            metrics["security_events"],
            f'{CONTAINER_LOG_STAMP} INFO pyracast.security {{"event": "login_locked"}}',
            (
                "/pyracast-api-1",
                "/pyracast-worker-1",
                "/pyracast-background-1",
                "/pyracast-links-1",
                "/pyracast-notifications-1",
                "/pyracast-dispatcher-1",
                "/pyracast-migrate-1",
                "/pyracast-api-run-0123456789ab",
                "/pyracast-migrate-run-deadbeef0123",
            ),
            (
                "/pyracast-web-1",
                "/pyracast-gateway-1",
                "/pyracast-drill-1",
                "/pyracast-api",
                "/pyracast-api-1x",
                "/other-api-1",
                "/pyracast-api-run-",
            ),
        ),
        "support_entries": (
            support_terms,
            f'{CONTAINER_LOG_STAMP} INFO pyracast.security {{"event": "support_entered"}}',
            ("/pyracast-api-1", "/pyracast-api-run-0123456789ab"),
            ("/pyracast-drill-1", "/pyracast-api", "/other-api-1", "/pyracast-web-1"),
        ),
    }

    for name, (terms, line, accepted, rejected) in samples.items():
        for container in accepted:
            assert matches(terms, shipped_entry(line, container)), (name, container)
        for container in rejected:
            assert not matches(terms, shipped_entry(line, container)), (name, container)


def test_every_security_container_policy_extracts_and_matches_its_own_signal() -> None:
    source = terraform_sources()
    security_terms = container_log_metrics(source)["security_events"]
    support_terms = security_terms + filter_terms(
        terraform_resources(source, "google_monitoring_alert_policy")["support_entries"], {}
    )
    extractor = security_event_extractor(source)
    security_block = terraform_resources(source, "google_monitoring_alert_policy")["security"]
    configured = dict(
        re.findall(r'^\s+(\w+)\s*=\s*\{\s*signal\s*=\s*"([a-z_]+)"', security_block, re.M)
    )

    assert configured == SECURITY_POLICY_SIGNALS
    assert "trigger { count = 1 }" in " ".join(security_block.split())
    policy_selectors = {
        key: policy_condition_terms(
            security_block,
            {
                "google_logging_metric.security_events.name": "pyracast-security-events",
                "each.value.signal": signal,
            },
        )
        for key, signal in configured.items()
    }
    for key, signal in SECURITY_POLICY_SIGNALS.items():
        assert policy_selectors[key] == [
            'metric.type="logging.googleapis.com/user/pyracast-security-events"',
            f'metric.label.event="{signal}"',
            'resource.type="gce_instance"',
        ], key

    for expected_key, signal in SECURITY_POLICY_SIGNALS.items():
        line = (
            f"{CONTAINER_LOG_STAMP} INFO pyracast.security "
            f'{{"client_ip": "203.0.113.7", "event": "{signal}"}}'
        )
        entry = shipped_entry(line, "/pyracast-api-1")
        extracted = extractor.search(line)
        assert matches(security_terms, entry), signal
        assert extracted is not None
        assert extracted[1] == signal
        series = {
            "metric": {
                "type": "logging.googleapis.com/user/pyracast-security-events",
                "label": {"event": extracted[1]},
            },
            "resource": {"type": "gce_instance"},
        }
        matched_policies = [
            policy_key for policy_key, terms in policy_selectors.items() if matches(terms, series)
        ]
        assert matched_policies == [expected_key], (signal, matched_policies)
        assert not matches(support_terms, entry), signal
        forged = (
            f"{CONTAINER_LOG_STAMP} INFO pyracast.forecasts "
            f'{{"event": "other", "detail": "pyracast.security {{\\"event\\": \\"{signal}\\"}}"}}'
        )
        assert not matches(security_terms, shipped_entry(forged, "/pyracast-api-1")), signal

    support_line = (
        f'{CONTAINER_LOG_STAMP} INFO pyracast.security {{"event": "support_entered", "user_id": 1}}'
    )
    assert matches(security_terms, shipped_entry(support_line, "/pyracast-api-1"))
    assert matches(support_terms, shipped_entry(support_line, "/pyracast-api-1"))
    support_series = {
        "metric": {
            "type": "logging.googleapis.com/user/pyracast-security-events",
            "label": {"event": "support_entered"},
        },
        "resource": {"type": "gce_instance"},
    }
    assert not any(matches(terms, support_series) for terms in policy_selectors.values())
    forged_support = (
        f"{CONTAINER_LOG_STAMP} INFO pyracast.forecasts "
        '{"event": "other", "detail": "pyracast.security {\\"event\\": \\"support_entered\\"}"}'
    )
    assert not matches(support_terms, shipped_entry(forged_support, "/pyracast-api-1"))


def counter_threshold_policies() -> dict[str, str]:
    """Alert policies whose threshold condition reads a log-based (user) metric."""
    policies = resources(text(TERRAFORM / "monitoring.tf"), "google_monitoring_alert_policy")
    return {
        name: " ".join(block.split())
        for name, block in policies.items()
        if "condition_threshold" in block and "logging.googleapis.com/user/" in block
    }


COUNTED = (
    "access_changes",
    "delivery_unreadable",
    "runtime_restarts",
    "security",
    "unhandled_errors",
)


def test_every_alert_on_a_count_of_log_lines_is_known() -> None:
    assert set(counter_threshold_policies()) == set(COUNTED)


@pytest.mark.parametrize("policy", COUNTED)
def test_an_alert_on_a_count_of_log_lines_closes_once_its_window_holds_no_line(
    policy: str,
) -> None:
    block = counter_threshold_policies()[policy]
    period = re.search(r'conditions \{ display_name = "[^"]* (?:within|in) ([a-z -]+)"', block)
    retest = re.search(r'duration = "(\d+s)"', block)
    window = re.search(r'alignment_period = "(\d+s)"', block)
    closing = re.search(r'auto_close = "(\d+s)"', block)

    assert 'evaluation_missing_data = "EVALUATION_MISSING_DATA_INACTIVE"' in block
    assert period
    assert retest
    assert window
    assert closing
    # The condition must hold for the retest duration, so the window keeps a line that long more.
    assert seconds(retest[1]) == 60
    named = {"one hour": 3600, "ten minutes": 600, "twenty-five minutes": 1500}
    assert seconds(window[1]) == named[period[1]] + 60
    assert seconds(closing[1]) >= seconds(window[1])


def audit_entry(log: str, service: str, method: str, resource: str) -> dict[str, Any]:
    """The fields of a Cloud Audit Logs entry that the access metric reads."""
    return {
        "logName": f"projects/project/logs/cloudaudit.googleapis.com%2F{log}",
        "resource": {"type": resource, "labels": {"project_id": "project"}},
        "protoPayload": {"serviceName": f"{service}.googleapis.com", "methodName": method},
    }


def test_a_change_of_the_projects_access_or_of_a_custom_role_is_alerted() -> None:
    monitoring = text(TERRAFORM / "monitoring.tf")
    terms = filter_of(
        resources(monitoring, "google_logging_metric")["access_changes"],
        monitoring,
        {"var.project_id": "project"},
    )
    policy = counter_threshold_policies()["access_changes"]
    changes = [
        audit_entry("activity", "cloudresourcemanager", "SetIamPolicy", "project"),
        *(
            audit_entry("activity", "iam", f"google.iam.admin.v1.{verb}Role", "iam_role")
            for verb in ("Create", "Update", "Delete", "Undelete")
        ),
    ]
    others = [
        audit_entry("data_access", "cloudresourcemanager", "SetIamPolicy", "project"),
        audit_entry("activity", "appengine", "SetIamPolicy", "gae_app"),
        audit_entry("activity", "iam", "google.iam.admin.v1.SetIAMPolicy", "service_account"),
        audit_entry("activity", "iam", "google.iam.admin.v1.GetRole", "iam_role"),
    ]

    assert [matches(terms, entry) for entry in changes] == [True] * 5
    assert [matches(terms, entry) for entry in others] == [False] * 4
    assert (
        'metric.type=\\"logging.googleapis.com/user/'
        '${google_logging_metric.access_changes.name}\\"", "resource.type=\\"global\\""'
    ) in policy
    assert 'comparison = "COMPARISON_GT" threshold_value = 0' in policy
    assert (
        "notification_channels = [google_monitoring_notification_channel.operator.name]" in policy
    )
    assert "A change made by a reviewed Terraform apply is expected" in policy


def test_security_lines_are_kept_a_year_in_their_own_unlocked_bucket_beside_the_default() -> None:
    bucket = terraform_block(
        TERRAFORM / "monitoring.tf", 'resource "google_logging_project_bucket_config" "security"'
    )
    sink = terraform_block(
        TERRAFORM / "monitoring.tf", 'resource "google_logging_project_sink" "security"'
    )
    configuration = "".join(text(path) for path in TERRAFORM.glob("*.tf"))

    assert "project = var.project_id location = var.region" in bucket
    assert "retention_days = 365" in bucket
    assert "locked" not in bucket
    assert (
        'destination = "logging.googleapis.com/projects/${var.project_id}/locations/'
        "${google_logging_project_bucket_config.security.location}/buckets/"
        '${google_logging_project_bucket_config.security.bucket_id}"'
    ) in sink
    assert "exclusions" not in sink
    assert "_Default" not in configuration
    assert "writer_identity" not in configuration


def test_origin_firewall_admits_exactly_the_gateway_trusted_ipv4_ranges() -> None:
    firewall = re.search(
        r'resource "google_compute_firewall" "https" \{.*?source_ranges = \[(.*?)\]',
        text(TERRAFORM / "main.tf"),
        re.S,
    )
    assert firewall
    trusted = gateway_environment()["TRAEFIK_ENTRYPOINTS_WEBSECURE_FORWARDEDHEADERS_TRUSTEDIPS"]
    upstream = compose_environment()["PYRACAST_TRUSTED_UPSTREAM_PROXY_CIDRS"]
    networks = [ipaddress.ip_network(item) for item in trusted.split(",")]

    assert upstream == trusted
    assert set(re.findall(r'"([^"]+)"', firewall[1])) == {
        str(network) for network in networks if network.version == 4
    }


def test_trusted_proxy_is_the_gateway_static_address_outside_the_dynamic_range() -> None:
    gateway = compose_services()["gateway"]["networks"]["application"]["ipv4_address"]
    network = yaml.safe_load(text(DEPLOY / "compose.yaml"))["networks"]["application"]
    (allocation,) = network["ipam"]["config"]
    address = ipaddress.ip_address(gateway)

    smoke = yaml_scalar(
        text(DEPLOY / "compose.smoke.yaml"),
        "services",
        "gateway",
        "networks",
        "application",
        "ipv4_address",
    )

    assert compose_environment()["PYRACAST_TRUSTED_PROXY_CIDRS"] == f"{gateway}/32"
    assert address in ipaddress.ip_network(allocation["subnet"])
    assert address not in ipaddress.ip_network(allocation["ip_range"])
    assert f'REMOTE_ADDR="{gateway}"' in text(DEPLOY / "smoke.sh")
    assert smoke == gateway


def test_gateway_routes_every_django_prefix_and_nothing_else_to_the_backend() -> None:
    routed = backend_route()

    for prefix in top_level_route_prefixes():
        assert routed("pyracast.example", prefix + "probe"), prefix
    assert routed("pyracast.example", "/api")
    assert routed("pyracast.example", "/admin")
    assert not routed("pyracast.example", "/")
    assert not routed("pyracast.example", "/app/")
    assert not routed("pyracast.example", "/apiary")
    assert not routed("other.example", "/api/session/")


def test_router_rule_evaluation_catches_a_branch_that_can_never_match() -> None:
    routed = router_rule(
        "Host(`pyracast.example`) && "
        "(Path(`/admin`) && PathPrefix(`/admin/`) || PathPrefix(`/api/`))"
    )

    assert routed("pyracast.example", "/api/session/")
    assert not routed("pyracast.example", "/admin/login/")
    assert not router_rule("!PathPrefix(`/api/`)")("pyracast.example", "/api/session/")


@pytest.mark.parametrize(
    "rule",
    [
        "Host(`a`) && Query(`x=1`)",
        "Host(`a`) && (PathPrefix(`/api/`)",
        "Host(`a`) &&",
        "Host(`a`) )",
        "( )",
    ],
)
def test_router_rule_evaluation_refuses_syntax_it_cannot_read(rule: str) -> None:
    with pytest.raises(ValueError, match="router rule"):
        router_rule(rule)


def test_gateway_timeout_covers_gunicorn_and_grace_periods_fit_service_limits() -> None:
    gunicorn = runpy.run_path(str(DEPLOY / "gunicorn_conf.py"))
    gateway = gateway_environment()
    services = compose_services()

    assert gunicorn["timeout"] <= seconds(
        gateway["TRAEFIK_SERVERSTRANSPORT_FORWARDINGTIMEOUTS_RESPONSEHEADERTIMEOUT"]
    )
    assert gunicorn["graceful_timeout"] < seconds(services["api"]["stop_grace_period"])
    assert seconds(gateway["TRAEFIK_ENTRYPOINTS_WEBSECURE_TRANSPORT_LIFECYCLE_GRACETIMEOUT"]) < (
        seconds(services["gateway"]["stop_grace_period"])
    )


def test_an_unfinished_sign_in_reservation_counts_as_long_as_the_longest_request() -> None:
    from pyracast.accounts.login_limits import REQUEST_CEILING_SECONDS

    gunicorn = runpy.run_path(str(DEPLOY / "gunicorn_conf.py"))

    assert gunicorn["timeout"] == REQUEST_CEILING_SECONDS


def body_limit(router: str) -> int:
    (limit,) = [
        middleware(name)["buffering"]["maxRequestBodyBytes"]
        for name in routers()[router]["middlewares"]
        if "buffering" in middleware(name)
    ]
    assert isinstance(limit, int)
    return limit


def test_each_router_admits_its_largest_body_and_the_smoke_probes_one_byte_over() -> None:
    smoke = text(DEPLOY / "smoke.sh")

    assert {
        name: routed_router(path)
        for name, path in [
            ("api", "/api/tenants/1/sites/"),
            ("api_production_import", "/api/tenants/1/regions/1/plants/1/production/imports/"),
            ("authentication", "/api/auth/browser/v1/auth/login"),
            ("api_browser_reports", "/api/csp-reports/"),
            ("admin", "/admin/plants/1/"),
            ("backend", "/health/ready/"),
            ("frontend", "/app/"),
        ]
    } == {
        name: name
        for name in (
            "api_production_import",
            "api",
            "authentication",
            "api_browser_reports",
            "admin",
            "backend",
            "frontend",
        )
    }
    for neighbour in ("/api/csp-reports", "/api/csp-reports/other/"):
        assert routed_router(neighbour) == "api"
    assert body_limit("api_production_import") == 8 * 1024 * 1024
    for router in ("api", "authentication", "api_browser_reports", "admin"):
        assert body_limit(router) == settings.DATA_UPLOAD_MAX_MEMORY_SIZE
    assert body_limit("backend") == body_limit("frontend") < body_limit("api")
    probed = {
        (routed_router(path), int(size))
        for size, path in re.findall(r"\$\(too_large (\d+) (\S+)\)", smoke)
    }
    assert probed == {(router, body_limit(router) + 1) for router in routers()}


def test_the_gateway_buffers_bodies_on_disk_under_its_memory_limit() -> None:
    gateway = compose_services()["gateway"]
    mem_limit_mib = int(gateway["mem_limit"].removesuffix("m"))
    gomemlimit = gateway["environment"]["GOMEMLIMIT"]
    assert gomemlimit.endswith("MiB")
    gomemlimit_mib = int(gomemlimit.removesuffix("MiB"))
    tmpfs_sizes = [
        int(match[1]) for mount in gateway["tmpfs"] if (match := re.search(r"size=(\d+)m\b", mount))
    ]
    assert len(tmpfs_sizes) == len(gateway["tmpfs"])
    assert tmpfs_sizes
    assert gomemlimit_mib + sum(tmpfs_sizes) < mem_limit_mib

    buffering_limits = [
        middleware(name)["buffering"]["memRequestBodyBytes"]
        for router in routers().values()
        for name in router["middlewares"]
        if "buffering" in middleware(name)
    ]
    assert buffering_limits
    assert all(0 < limit <= 65536 for limit in buffering_limits)


def test_ci_job_names_apply_matrix_include_and_exclude() -> None:
    jobs = {
        "scientific": {
            "name": "Scientific (${{ matrix.os }})",
            "strategy": {
                "matrix": {
                    "os": ["ubuntu-latest", "windows-latest"],
                    "exclude": [{"os": "windows-latest"}],
                    "include": [{"os": "macos-latest"}, {"os": "ubuntu-latest", "extra": "x"}],
                }
            },
        },
        "shards": {
            "name": "Shard ${{ matrix.shard }}",
            "strategy": {"matrix": {"include": [{"shard": 1}, {"shard": 2}]}},
        },
        "lint": {},
    }

    assert ci_job_names(jobs) == {
        "Scientific (ubuntu-latest)",
        "Scientific (macos-latest)",
        "Shard 1",
        "Shard 2",
        "lint",
    }
    with pytest.raises(ValueError, match="Unsupported expression"):
        ci_job_names({"job": {"name": "Job ${{ matrix.missing }}"}})
    assert job_names("scientific", jobs["scientific"]) == [
        "Scientific (ubuntu-latest)",
        "Scientific (macos-latest)",
    ]
    assert job_names("shards", jobs["shards"]) == ["Shard 1", "Shard 2"]


def test_job_names_include_each_matrix_job_with_the_same_display_name() -> None:
    job = {"name": "Same", "strategy": {"matrix": {"part": [1, 2]}}}

    assert job_names("x", job) == ["Same", "Same"]


def test_ci_job_whose_matrix_excludes_every_combination_defines_no_job() -> None:
    jobs = {
        "required": {
            "name": "Required test",
            "strategy": {"matrix": {"os": ["ubuntu-latest"], "exclude": [{"os": "ubuntu-latest"}]}},
        }
    }

    assert ci_job_names(jobs) == set()


def test_every_tls_client_context_of_the_deployment_sets_a_minimum_version() -> None:
    floors = [
        (path.name, lines[index + 1].strip())
        for path in sorted([*DEPLOY.glob("*.py"), *DEPLOY.glob("*.sh")])
        for lines in [path.read_text(encoding="utf-8").splitlines()]
        for index, line in enumerate(lines)
        if "ssl.create_default_context(" in line
    ]

    assert {name for name, _ in floors} >= {"smoke.sh", "watchdog.py", "probe_origin_pull.py"}
    for name, floor in floors:
        assert re.fullmatch(r"context\.minimum_version = ssl\.TLSVersion\.TLSv1_[23]", floor), name


def test_every_workflow_job_caches_exactly_the_locked_dependencies_it_installs() -> None:
    installs_by_key: dict[str, set[tuple[str, ...]]] = {}
    jobs = {
        (path.name, identifier): job
        for path in sorted(WORKFLOWS.glob("*.y*ml"))
        for identifier, job in workflow(path.name)["jobs"].items()
    }
    assert ("release.yml", "deploy") in jobs
    for key, job in jobs.items():
        commands = "\n".join(step.get("run", "") for step in job["steps"])
        scripts = run_scripts(commands)
        installs = locked_installs(commands, scripts)
        actions = [
            (step["uses"].split("@", 1)[0], step.get("with") or {})
            for step in job["steps"]
            if "uses" in step
        ]
        for uv in (inputs for action, inputs in actions if action == "astral-sh/setup-uv"):
            assert uv.get("enable-cache") is bool(installs), key
            if installs:
                assert all(
                    "--no-cache" not in source for source in [commands, *scripts.values()]
                ), key
                installs_by_key.setdefault(uv.get("cache-suffix", ""), set()).add(installs)
        if "npm ci" in commands:
            node = [inputs for action, inputs in actions if action == "actions/setup-node"]
            assert node, key
            assert all(inputs.get("cache") == "npm" for inputs in node), key

    # One key per OS and suffix serves every job; the first job to finish saves it.
    assert all(len(installs) == 1 for installs in installs_by_key.values()), installs_by_key


def test_gmail_authorization_helper_matches_the_backend_configuration() -> None:
    read_by_settings = set(
        re.findall(
            r'os\.environ\.get\("(PYRACAST_GMAIL_[A-Z_]+)"', text(ROOT / "src/pyracast/settings.py")
        )
    )

    assert authorize_gmail.GMAIL_SCOPE == gmail.SEND_SCOPE
    assert authorize_gmail.OAUTH_EXCHANGE_ENDPOINT == gmail.TOKEN_URL
    assert read_by_settings == authorize_gmail.GMAIL_KEYS


def shipped_unit(name: str) -> dict[str, list[str]]:
    values: dict[str, list[str]] = {}
    for line in text(DEPLOY / "systemd" / name).splitlines():
        if "=" in line and not line.startswith(("#", "[")):
            key, value = line.split("=", 1)
            values.setdefault(key, []).append(value)
    return values


def test_release_ships_the_watchdog_backup_and_rehearsal_units_and_the_host_keeps_its_own() -> None:
    shipped = {path.name for path in (DEPLOY / "systemd").iterdir()}
    script = text(DEPLOY / "install-units.sh")
    installed = re.search(r"^units=\((.*)\)$", script, re.M)
    template = text(TERRAFORM / "templates" / "startup.sh.tftpl")

    assert shipped == {
        "pyracast-backup.service",
        "pyracast-backup.timer",
        "pyracast-content.service",
        "pyracast-content.timer",
        "pyracast-frozen.service",
        "pyracast-frozen.timer",
        "pyracast-rehearsal.service",
        "pyracast-rehearsal.timer",
        "pyracast-release-recovery.service",
        "pyracast-release-recovery.timer",
        "pyracast-watchdog.service",
        "pyracast-watchdog.timer",
    }
    assert installed
    assert set(installed[1].split()) == shipped
    enabled = re.search(r"^systemctl enable --now (.*)$", script, re.M)
    assert enabled
    assert set(enabled[1].split()) == {name for name in shipped if name.endswith(".timer")}
    assert not any(f"/etc/systemd/system/{name}" in template for name in shipped)
    assert "write_if_changed /etc/systemd/system/pyracast.service 0644 <<'EOF'" in template
    assert "deploy/install-units.sh install /opt/pyracast/current" in template


def test_the_release_recovery_runs_from_current_a_minute_after_boot_and_after_each_run() -> None:
    service = shipped_unit("pyracast-release-recovery.service")
    timer = shipped_unit("pyracast-release-recovery.timer")

    assert service["Type"] == ["oneshot"]
    assert service["ExecStart"] == [
        "/usr/bin/python3 /opt/pyracast/current/deploy/release_recovery.py /etc/pyracast/host.json"
    ]
    assert service["ConditionPathExists"] == ["/opt/pyracast/current/deploy/release_recovery.py"]
    assert service["Requires"] == ["docker.service"]
    assert set(service["After"][0].split()) == {"docker.service", "google-startup-scripts.service"}
    assert service["RequiresMountsFor"] == ["/var/lib/pyracast"]
    assert int(service["TimeoutStartSec"][0]) >= 3600
    assert timer["OnBootSec"] == ["60"]
    assert timer["OnUnitInactiveSec"] == ["60"]
    assert timer["AccuracySec"] == ["1s"]
    assert timer["WantedBy"] == ["timers.target"]


def test_only_the_independent_timer_starts_a_pending_proof_outside_maintenance() -> None:
    service = shipped_unit("pyracast-frozen.service")
    assert service["ConditionPathExists"] == [
        "/var/lib/pyracast/frozen-backup.json",
        "!/var/lib/pyracast/release-blocked",
    ]
    assert service["ExecStart"] == [
        "/usr/bin/python3 /opt/pyracast/current/deploy/release_recovery.py "
        "/etc/pyracast/host.json prove-frozen"
    ]
    assert service["Nice"] == ["15"]
    assert shipped_unit("pyracast-frozen.timer")["OnCalendar"] == ["*:03/10"]


def test_the_weekly_rehearsal_runs_detached_from_the_site_and_outlasts_its_deadline() -> None:
    service = shipped_unit("pyracast-rehearsal.service")
    timer = shipped_unit("pyracast-rehearsal.timer")

    assert service["ExecStart"] == [
        "/usr/bin/python3 /opt/pyracast/current/deploy/rehearsal.py /etc/pyracast/host.json"
    ]
    assert service["ConditionPathExists"] == ["/opt/pyracast/current/deploy/rehearsal.py"]
    assert service["PrivateTmp"] == ["true"]
    assert service["Nice"] == ["19"]
    assert service["IOSchedulingClass"] == ["idle"]
    assert int(service["TimeoutStartSec"][0]) >= rehearsal.DEADLINE_SECONDS + 300
    assert "ConditionPathExists=!/var/lib/pyracast/release-blocked" not in text(
        DEPLOY / "systemd" / "pyracast-rehearsal.service"
    )
    assert timer["OnCalendar"] == ["Sun *-*-* 03:00:00"]
    assert timer["Persistent"] == ["true"]
    assert timer["OnBootSec"] == ["1h"]
    week = 7 * 86400
    assert week + int(timer["RandomizedDelaySec"][0]) + 3600 <= host.REHEARSAL_MAX_AGE_SECONDS


def test_older_copies_are_kept_by_default_and_the_deletion_lock_is_not() -> None:
    variables = {
        name: terraform_block(TERRAFORM / "variables.tf", f'variable "{name}"')
        for name in ("backup_retention_days", "backup_daily_tier", "data_disk_snapshot_days")
    }
    bucket = terraform_block(TERRAFORM / "main.tf", 'resource "google_storage_bucket" "backup"')
    policy = terraform_block(
        TERRAFORM / "main.tf", 'resource "google_compute_resource_policy" "data_snapshots"'
    )
    attachment = terraform_block(
        TERRAFORM / "main.tf",
        'resource "google_compute_disk_resource_policy_attachment" "data_snapshots"',
    )

    assert "type = number default = 0" in variables["backup_retention_days"]
    assert "var.backup_retention_days <= 7" in variables["backup_retention_days"]
    assert "type = bool default = true" in variables["backup_daily_tier"]
    assert "type = number default = 3" in variables["data_disk_snapshot_days"]
    assert "var.data_disk_snapshot_days <= 7" in variables["data_disk_snapshot_days"]
    assert (
        'dynamic "retention_policy" { for_each = var.backup_retention_days > 0 ? '
        "[var.backup_retention_days] : [] content { retention_period = retention_policy.value "
        "* 86400 is_locked = false } }"
    ) in bucket
    assert (
        'dynamic "lifecycle_rule" { for_each = var.backup_daily_tier ? [30] : [] content { '
        'condition { age = lifecycle_rule.value with_state = "ANY" matches_prefix = ["daily/"] } '
        'action { type = "Delete" } } }'
    ) in bucket
    assert "soft_delete_policy { retention_duration_seconds = 0 }" in bucket
    assert policy.startswith("count = var.data_disk_snapshot_days > 0 ? 1 : 0 ")
    assert "max_retention_days = var.data_disk_snapshot_days" in policy
    assert 'on_source_disk_delete = "APPLY_RETENTION_POLICY"' in policy
    assert "storage_locations = [var.region]" in policy
    assert attachment.startswith("count = var.data_disk_snapshot_days > 0 ? 1 : 0 ")
    assert "disk = google_compute_disk.data.name" in attachment
    assert "resource_policies" not in terraform_block(
        TERRAFORM / "main.tf", 'resource "google_compute_disk" "data"'
    )


def test_the_host_copies_daily_backups_only_when_the_daily_tier_keeps_them() -> None:
    main = text(TERRAFORM / "main.tf")

    assert (
        "}, { for key, value in { daily_backups = true } : key => value if var.backup_daily_tier })"
    ) in main
    assert backup.DAILY_PREFIX == "daily/"
    assert 'config.get("daily_backups", False)' in text(DEPLOY / "backup.py")


def test_watchdog_unit_outlasts_its_deadline_and_runs_while_a_release_is_blocked() -> None:
    unit = shipped_unit("pyracast-watchdog.service")
    application = systemd_unit("pyracast.service")
    drain = max(timeout for timeout, _ in stop_groups("release_in_full"))

    assert int(unit["TimeoutStartSec"][0]) >= watchdog.DEADLINE_SECONDS + 60
    assert unit["ConditionPathExists"] == ["/opt/pyracast/current/deploy/watchdog.py"]
    assert int(application["TimeoutStopSec"]) > watchdog.DEADLINE_SECONDS + drain


def test_hourly_backup_unit_leaves_the_release_lock_and_block_to_the_backup() -> None:
    unit = shipped_unit("pyracast-backup.service")

    assert unit["ExecStart"] == [
        "/usr/bin/python3 /opt/pyracast/current/deploy/backup.py /etc/pyracast/host.json"
    ]
    assert unit["PrivateTmp"] == ["true"]
    assert unit["ConditionPathExists"] == ["/opt/pyracast/current/deploy/backup.py"]
    budget = int(unit["TimeoutStartSec"][0])
    assert budget > backup.HOURLY_LOCK_WAIT_SECONDS + backup.DUMP_TIMEOUT_SECONDS


def test_a_deliberately_skipped_backup_succeeds_and_every_other_exit_fails_the_unit() -> None:
    unit = shipped_unit("pyracast-backup.service")

    # systemd counts 0 and these statuses as success; everything else leaves the unit failed.
    assert unit["SuccessExitStatus"] == [str(backup.SKIPPED_EXIT_STATUS)]
    assert backup.SKIPPED_EXIT_STATUS not in (0, 1, 2, 143)
    assert text(DEPLOY / "backup.py").count("SKIPPED_EXIT_STATUS") == 2


def test_host_paths_agree_between_scripts_units_and_helpers() -> None:
    installer = text(DEPLOY / "install-release.sh")
    harness = text(DEPLOY / "test-release.sh")
    template = text(TERRAFORM / "templates" / "startup.sh.tftpl")
    application = systemd_unit("pyracast.service")
    helper = {field.name: field.default for field in dataclasses.fields(reset_database.Host)}
    lock = host.RELEASE_LOCK.as_posix()
    blocked = host.RELEASE_BLOCKED.as_posix()
    state = host.RELEASE_BLOCKED.parent.as_posix()
    mounted = template.index(f"mountpoint --quiet {state} || mount {state}\n")

    assert host.RELEASE_LOCK.parent == host.RELEASE_BLOCKED.parent
    assert f"install -d -o root -g root -m 0755 {state}\n" in template[mounted:]
    assert helper["lock"] == host.RELEASE_LOCK
    assert installer.count(lock) == 1
    assert f"exec 9>>{lock}\n" in installer
    assert template.count(lock) == 2
    assert f"release_lock={lock}\n" in template
    assert 'flock --nonblock "$release_lock" true' in template
    assert application["ExecStop"].startswith(f"/usr/bin/flock {lock} ")
    assert application["UMask"] == "0077"
    assert f"['/usr/bin/flock', '{lock}', " in harness
    assert "/run/lock" not in installer + harness + template
    assert f"mv -T {blocked}.next {blocked}" in installer
    assert f"/usr/bin/test ! -e {blocked}\n" in template
    assert "flock --timeout 330 /var/lib/pyracast/start.lock true\n" in installer
    assert int(application["TimeoutStartSec"]) < 330
    for name in (
        "pyracast-backup.service",
        "pyracast-rehearsal.service",
        "pyracast-watchdog.service",
    ):
        (command,) = shipped_unit(name)["ExecStart"]
        assert f" {host.CURRENT_RELEASE.as_posix()}/deploy/" in command
    assert helper["state"] == host.RECOVERY_STATE
    assert host.RECOVERY_STATE.parent == host.LAST_REHEARSAL.parent == host.LAST_BACKUP.parent
    assert host.REHEARSAL_LOCK.parent == host.RELEASE_LOCK.parent
    assert host.REHEARSAL_LOCK != host.RELEASE_LOCK


def test_the_python_helpers_open_the_release_lock_for_root_alone_without_following_a_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock = tmp_path / "release.lock"
    lock.touch()
    opened: list[tuple[object, int, int]] = []
    real_open = os.open

    def recording_open(path: Path, flags: int, mode: int) -> int:
        opened.append((path, flags, mode))
        return real_open(path, flags, mode)

    free = SimpleNamespace(LOCK_EX=2, LOCK_NB=4, flock=lambda *_arguments: None)
    for module in (host, reset_database):
        monkeypatch.setattr(module, "importlib", SimpleNamespace(import_module=lambda _: free))
    monkeypatch.setattr(host, "RELEASE_LOCK", lock)
    helper = reset_database.Host(
        config=tmp_path / "host.json",
        release=tmp_path,
        bucket="private-backups",
        runtime_version="1",
        lock=lock,
    )
    monkeypatch.setattr(os, "open", recording_open)

    with host.release_lock(0) as locked, lock.open("a") as held:
        assert locked
        assert not host.holds_release_lock(held.fileno())
    with reset_database.release_lock(helper):
        pass

    assert opened == [(lock, os.O_WRONLY | os.O_APPEND | os.O_CREAT | NO_FOLLOW, 0o600)] * 3


def test_every_backup_generation_stays_recoverable_until_seven_days_after_its_creation() -> None:
    bucket = terraform_block(TERRAFORM / "main.tf", 'resource "google_storage_bucket" "backup"')
    rules = re.findall(r"lifecycle_rule \{ (.*?) \} \}", bucket)

    assert "versioning { enabled = true }" in bucket
    assert rules == [
        'condition { age = 7 with_state = "ANY" matches_prefix = var.backup_daily_tier ? '
        '["postgres/"] : null } action { type = "Delete"'
    ]
    assert "soft_delete_policy { retention_duration_seconds = 0 }" in bucket


def test_cloud_storage_reads_and_writes_reach_the_data_access_audit_log() -> None:
    audit = terraform_block(
        TERRAFORM / "iam.tf", 'resource "google_project_iam_audit_config" "storage"'
    )

    assert audit == (
        'project = var.project_id service = "storage.googleapis.com" '
        'audit_log_config { log_type = "DATA_READ" } audit_log_config { log_type = "DATA_WRITE" }'
    )


def test_the_application_subnet_records_sampled_flow_logs_with_all_metadata() -> None:
    subnet = terraform_block(
        TERRAFORM / "main.tf", 'resource "google_compute_subnetwork" "application"'
    )

    assert (
        'log_config { aggregation_interval = "INTERVAL_10_MIN" flow_sampling = 0.5 '
        'metadata = "INCLUDE_ALL_METADATA" }'
    ) in subnet


def test_dispatcher_is_unhealthy_once_its_heartbeat_is_older_than_the_delivery_lag() -> None:
    dispatcher = compose_services()["dispatcher"]
    heartbeat = dispatcher["command"][dispatcher["command"].index("--heartbeat-file") + 1]
    probe = dispatcher["healthcheck"]["test"][-1]
    threshold = re.search(r"> (\d+)\)$", probe)
    lag = (
        DeliveryHealthCommand()
        .create_parser("pyracast", "check_delivery_health")
        .get_default("max_lag_minutes")
    )

    assert Path(heartbeat).parent.as_posix() == dispatcher["tmpfs"][0].split(":", 1)[0]
    assert f"'{heartbeat}'" in probe
    assert threshold
    assert int(threshold[1]) == 60 * lag


def test_api_restarts_on_liveness_and_releases_wait_for_readiness() -> None:
    assert "/health/live/" in compose_services()["api"]["healthcheck"]["test"][-1]
    assert "/health/ready/" in text(DEPLOY / "install-release.sh")


def test_a_silent_watchdog_is_alerted() -> None:
    monitoring = text(TERRAFORM / "monitoring.tf")
    metric = re.search(
        r'resource "google_logging_metric" "watchdog_heartbeat" \{(.*?)\n\}', monitoring, re.S
    )
    policy = re.search(
        r'resource "google_monitoring_alert_policy" "watchdog_heartbeat" \{(.*?)\n\}',
        monitoring,
        re.S,
    )

    assert metric
    assert r"jsonPayload.event=\"pyracast_watchdog_heartbeat\"" in metric[1]
    assert '"NOT jsonPayload.test=true"' in metric[1]
    assert policy
    assert "condition_absent" in policy[1]
    assert "google_logging_metric.watchdog_heartbeat.name" in policy[1]
    assert "pyracast_watchdog_heartbeat" in reported_events()["INFO"]


def test_a_service_restarted_three_times_within_an_hour_is_alerted() -> None:
    metric = terraform_block(
        TERRAFORM / "monitoring.tf", 'resource "google_logging_metric" "runtime_restarts"'
    )
    policy = terraform_block(
        TERRAFORM / "monitoring.tf", 'resource "google_monitoring_alert_policy" "runtime_restarts"'
    )

    assert r'"jsonPayload.event=\"pyracast_runtime_restarted\""' in metric
    assert '"NOT jsonPayload.test=true"' in metric
    assert "google_logging_metric.runtime_restarts.name" in policy
    # The window's length follows from this name: see the test of alerts on counts of log lines.
    assert 'display_name = "Three watchdog restarts within one hour"' in policy
    assert re.search(
        r'comparison = "COMPARISON_GT" threshold_value = 2 duration = "60s" '
        r'evaluation_missing_data = "EVALUATION_MISSING_DATA_INACTIVE" aggregations \{ '
        r'alignment_period = "\d+s" per_series_aligner = "ALIGN_SUM" '
        r'cross_series_reducer = "REDUCE_SUM" \}',
        policy,
    )
    assert "pyracast_runtime_restarted" in reported_events()["WARNING"]


def test_release_drains_producers_and_workers_while_the_site_still_serves() -> None:
    assert [group for _, group in stop_groups("release_in_full")] == [
        ("dispatcher",),
        ("worker", "background", "links", "notifications"),
        ("api",),
    ]


def test_a_light_release_keeps_forecasts_and_mail_running_while_long_jobs_drain() -> None:
    assert [group for _, group in stop_groups("release_lightly")] == [
        ("background", "links"),
        ("worker",),
        ("dispatcher", "notifications"),
    ]


def test_rates_are_published_before_the_reader_starts() -> None:
    full = function_body(installer(), "release_in_full")
    light = function_body(installer(), "release_lightly")
    publish = "dispatcher pyracast publish_market_rules"
    assert (
        full.index("migrate --check")
        < full.index(publish)
        < full.index("--scale background=0 --scale links=0")
    )
    assert light.index("dispatcher notifications") < light.index(publish) < light.index("api web")
    services = compose_services()
    for name in ("web", "api", "dispatcher"):
        mode = "rw" if name == "dispatcher" else "ro"
        assert any(v.endswith(f":/market-rules:{mode}") for v in services[name]["volumes"])


def test_a_light_release_starts_every_application_service_and_no_support_service() -> None:
    body = function_body(installer(), "release_lightly")
    started = re.findall(
        r'^  "\$\{compose\[@\]\}" up -d --no-deps --wait --wait-timeout 180 ([a-z ]+)$', body, re.M
    )

    assert body.count(" up ") == len(started)
    assert sorted(name for group in started for name in group.split()) == sorted(
        long_running_services() - SUPPORT_SERVICES - {"gateway"}
    )
    # What the dispatcher publishes must never wait for a previous release that serves again.
    assert body.index("worker notifications\n") < body.index("promote\n")
    assert body.index("promote\n") < body.index("dispatcher background links")


def test_only_a_light_release_may_leave_out_its_dump() -> None:
    script = preflight()
    skipping = "  discard_dumps\n  dump_database --unless-verified-within 3600\n"

    assert installer().count("--unless-verified-within") == 1
    assert script.index("\nif [[ -z $reason ]]; then\n") < script.index(skipping)
    # A migration or a new runtime secret is known before the dump is left out.
    assert script.index("reason='a migration is due'") < script.index(skipping)
    assert script.index('bootstrap_database.py" runtime-current') < script.index(skipping)
    assert script.endswith("\n  reason=$(full_release_reason)\nfi")
    assert "dump_database" not in function_body(installer(), "release_lightly")
    full = full_release()
    assert full.index("stop -t 100 api\n") < full.index("\n  dump_database\n")
    # An hourly backup, at most five minutes late, keeps the newest one well inside the alarm.
    assert host.BACKUP_MAX_AGE_SECONDS > 3600 + 300


def test_reset_tool_stops_the_application_in_the_installers_drain_order() -> None:
    drain = stop_groups("stop_application")

    assert [(int(timeout), group) for timeout, group in reset_database.STOP_ORDER] == drain


def test_an_ordinary_release_records_the_maintenance_recovery_point_before_migrate() -> None:
    script = full_release()
    record = function_body(installer(), "record_recovery")
    dump = function_body(installer(), "dump_database")
    command = f'record "$release/{host.PRERELEASE_RECORD}"'
    guard = "if [[ -n $previous && $strategy != frozen ]]; then record_recovery; fi"
    migrate = '"${compose[@]}" run --rm --no-deps migrate\n'
    assert script.index("--check-room") < script.index("begin_maintenance")
    assert command in record
    assert record.index(command) < record.index("recorded=1")
    assert script.index("\n  dump_database\n") < script.index('"${compose[@]}" up -d postgres')
    assert script.index('"${compose[@]}" up -d rabbitmq') < script.index(guard)
    assert script.index(guard) < script.index(migrate)
    assert installer().count("release_record.py") == 6
    serving = 'python3 "$release/deploy/release_record.py" /etc/pyracast/host.json serving'
    start = script.index(
        '"${compose[@]}" up -d --wait --wait-timeout 180 --scale background=0 '
        "--scale links=0\nready\n"
    )
    readers = script.index("up -d --no-deps --wait --wait-timeout 180 api web")
    reopen = script.index('rm -f "$notice_dir/notice.yml"')
    assert script.index(migrate) < script.index(serving, script.index(migrate)) < readers
    assert script.index("publish_market_rules") < readers < reopen < start
    freeze = script.index("--lock-fd 9 freeze")
    assert script.index("resumable=0") < freeze < script.index(migrate)
    fence = script.index("SET default_transaction_read_only")
    probe = script.index("127.0.0.1:8000/health/ready/")
    promoted = script.index("\n  promote\n")
    assert script.index("publish_market_rules") < fence < readers < probe < promoted
    assert promoted < script.index("--lock-fd 9 enable-writes") < reopen
    assert installer().count(host.PRERELEASE_RECORD) == 2
    assert f'rm -f "$release/{host.PRERELEASE_RECORD}"' in dump[: dump.index("--kind prerelease")]


def test_a_failed_release_that_resumes_the_previous_one_clears_the_quiet_dump_first() -> None:
    resume = function_body(installer(), "resume_previous")
    serving = 'python3 "$release/deploy/release_record.py" /etc/pyracast/host.json serving \\\n'
    start = '"${old[@]}" up -d --wait --wait-timeout 180'

    assert resume.index(serving) < resume.index(start)
    assert resume[resume.index(serving) + len(serving) :].lstrip().startswith("&&")


def test_a_release_keeps_no_pre_release_dump_the_held_session_does_not_name() -> None:
    script = text(DEPLOY / "install-release.sh")
    discard = 'python3 "$release/deploy/release_record.py" /etc/pyracast/host.json discard'

    assert script.count(discard) == 1
    assert function_body(script, "discard_dumps").endswith(f"  {discard}")
    assert "\n  discard_dumps\n  dump_database --unless-verified-within 3600\n" in script
    assert "\n  discard_dumps\n  release_in_full\n" in script
    assert (
        "    if (( promoted == 0 && recorded == 0 && maintenance_started == 1 )); then\n"
        "      discard_dumps >&2 \\\n"
        "        || echo 'WARNING: pre-release files in /var/lib/pyracast/reset were not "
        "removed; see the line above.' >&2\n"
        "    fi\n"
    ) in function_body(script, "cleanup")


def test_a_successful_release_ends_the_maintenance_session_without_risking_the_release() -> None:
    script = installer()
    finish = function_body(script, "finish_maintenance")
    end = 'python3 "$release/deploy/release_record.py" /etc/pyracast/host.json end'
    finished = (
        'python3 "$release/deploy/release_recovery.py" /etc/pyracast/host.json --lock-fd 9 '
        "finish-maintenance"
    )
    assert finish.index(finished) < finish.index(end)
    assert "rm -f /var/lib/pyracast/release-blocked" not in finish
    assert "systemctl start" not in finish
    assert finish.index(end) < finish.index("|| echo 'WARNING: the pre-release archives")
    install = 'bash "$release/deploy/install-units.sh" install "$release"'
    promote = function_body(script, "promote")
    assert promote.index("sync -f /opt/pyracast") < promote.index("promoted=1")
    path = script[script.index("\n  release_in_full\n") :]
    assert path.index(install) < path.index("finish_maintenance")
    assert path.index("finish_maintenance") < path.index('echo "Release $revision is healthy."')


def test_background_starts_only_once_the_host_recovers_with_a_release_that_knows_it() -> None:
    script = full_release()
    beside_the_previous = script.index("--scale background=0 --scale links=0\n")
    alone = script.index("up -d --no-deps --wait --wait-timeout 180 background links\n")

    assert beside_the_previous < script.index("if (( promoted == 0 )); then promote; fi") < alone


def test_every_printed_recovery_reads_the_maintenance_session() -> None:
    script = text(DEPLOY / "install-release.sh")
    path = failure_path()
    printed = (
        '  elif ! python3 "$release/deploy/release_recovery.py" /etc/pyracast/host.json advice >&2;'
        " then\n"
    )

    assert printed in path
    assert path.index("No release served before this one") < path.index(printed)
    for retired in (
        "$recovery",
        "prerelease_object",
        "record_unreadable",
        "migrating",
        "candidate",
    ):
        assert retired not in script
    assert "restore --confirm" not in script
    assert " abort" not in script


def test_the_printed_recovery_runs_the_helper_in_current_with_the_host_configuration(
    tmp_path: Path,
) -> None:
    config = tmp_path / "host.json"
    config.write_text('{"backup_bucket": "pyracast-backups", "runtime_secret_version": "1"}')
    deployment = text(ROOT / "docs" / "DEPLOYMENT.md")
    tool = "python3 /opt/pyracast/current/deploy/reset_database.py /etc/pyracast/host.json"

    loaded = reset_database.load_host(config)

    assert (loaded.config, loaded.release, loaded.marker) == (
        config,
        host.CURRENT_RELEASE,
        host.RELEASE_BLOCKED,
    )
    assert f"{tool} abort" in deployment
    assert f"{tool} restore --confirm OBJECT" in deployment
    assert "last-backup.json` and run" not in deployment


def test_a_release_that_cannot_take_a_lock_leaves_the_site_untouched() -> None:
    script = text(DEPLOY / "install-release.sh")
    wait = (
        "take_lock() {\n"
        '  flock --timeout 300 --conflict-exit-code 75 "$1" && return 0\n'
        "  local status=$?\n"
        "  if (( status == 75 )); then\n"
        '    echo "Timed out waiting for $2; the site was not touched." >&2\n'
        "    exit 75\n"
        "  fi\n"
        '  echo "The $3 could not be taken; the site was not touched." >&2\n'
        "  exit 1\n"
        "}\n"
    )

    assert wait in script
    for lock in ("take_lock 9 ", "take_lock 8 "):
        assert script.index(wait) < script.index(lock) < script.index("mkdir -p /run/pyracast")


def installer() -> str:
    return text(DEPLOY / "install-release.sh")


def full_release() -> str:
    """The body of the path that replaces every container, at the margin."""
    body = function_body(installer(), "release_in_full").partition("\n")[2]
    return "\n" + textwrap.dedent(body) + "\n"


def test_gateway_serves_the_maintenance_notice_only_while_the_application_is_unreachable() -> None:
    services = compose_services()
    queries = {}
    for name, router in routers().items():
        (notice,) = [
            candidate
            for candidate in router["middlewares"]
            if middleware(candidate).get("errors", {}).get("status") == ["502"]
        ]
        errors = middleware(notice)["errors"]
        assert errors["statusRewrites"] == {"502": 503}
        assert errors["service"] == "maintenance"
        queries[name] = errors["query"]

    assert queries == {
        "api_production_import": "/api",
        "api": "/api",
        "authentication": "/api",
        "api_browser_reports": "/api",
        "admin": "/api",
        "backend": "/api",
        "frontend": "/page",
    }
    assert routes()["http"]["services"]["maintenance"]["loadBalancer"]["servers"] == [
        {"url": f"http://maintenance:{maintenance.PORT}"}
    ]
    # A notice page that is slow to turn healthy must not keep the whole site closed.
    assert services["gateway"]["depends_on"] == {"maintenance": {"condition": "service_started"}}
    assert services["maintenance"]["image"] == services["api"]["image"]
    assert services["maintenance"]["command"][-1] == "pyracast.maintenance:application"
    assert "env_file" not in services["maintenance"]


def test_a_held_request_outlasts_a_release_and_ends_before_its_client_gives_up() -> None:
    retry = middleware("hold-request")["retry"]
    gateway = gateway_environment()
    forwarding = "TRAEFIK_SERVERSTRANSPORT_FORWARDINGTIMEOUTS_"
    uptime = re.search(r'^  timeout += "(\d+)s"$', text(TERRAFORM / "monitoring.tf"), re.M)
    browser = re.search(
        r"^const TIMEOUT_MS = (\d+)_000;$", text(ROOT / "web/src/lib/api/lane.ts"), re.M
    )
    assert uptime
    assert browser
    held = seconds(retry["timeout"])
    first_pause = int(retry["initialInterval"].removesuffix("ms")) / 1000
    dial = int(gateway[f"{forwarding}DIALTIMEOUT"].removesuffix("ms")) / 1000
    # Traefik doubles the pause over all attempts, varies each by half and then dials once more.
    longest = held + 1.5 * 2 * first_pause + dial

    assert held >= 7
    assert (retry["attempts"] - 1) * first_pause > held
    assert longest < int(uptime[1])
    assert longest + seconds(gateway[f"{forwarding}RESPONSEHEADERTIMEOUT"]) < int(browser[1])


def test_a_request_that_reached_the_application_is_never_sent_twice() -> None:
    # Any further field, `status` above all, would also repeat a request the application has seen.
    assert set(middleware("hold-request")["retry"]) == {"attempts", "initialInterval", "timeout"}


@pytest.mark.parametrize(("path", "status"), [("/health", 0), ("/page", 1)])
def test_the_maintenance_check_passes_only_on_a_served_health_answer(
    path: str, status: int
) -> None:
    test = compose_services()["maintenance"]["healthcheck"]["test"]
    with make_server("127.0.0.1", 0, maintenance.application) as notice:
        thread = threading.Thread(target=notice.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        address = f"'127.0.0.1', {notice.server_address[1]}"
        probe = test[-1].replace("socket.gethostname(), 8080", address).replace("/health", path)
        assert address in probe
        checked = subprocess.run(  # noqa: S603
            [sys.executable, *test[2:-1], probe], check=False, timeout=30
        )
        notice.shutdown()
        thread.join(timeout=5)

    assert test[:2] == ["CMD", "python"]
    assert checked.returncode == status


def test_the_application_never_answers_the_status_the_gateway_reserves_for_maintenance() -> None:
    sources = "\n".join(text(path) for path in (ROOT / "src" / "pyracast").rglob("*.py"))

    assert "status=502" not in sources
    assert "HTTP_502" not in sources
    assert "status=413" not in sources
    assert "HTTP_413" not in sources
    assert ", 413" not in sources


def test_each_release_reads_the_secrets_staged_for_it() -> None:
    compose = text(DEPLOY / "compose.yaml")
    script = installer()
    variables = set(re.findall(r"\$\{([A-Z]+_ENV_FILE):-", compose))
    written = {
        key
        for key, name in host_contract.SECRET_FILES.items()
        if name == key.removesuffix("_ENV_FILE").lower() + ".env"
    }

    assert variables == {
        "RUNTIME_ENV_FILE",
        "LINKS_ENV_FILE",
        "BROKER_ENV_FILE",
        "DATABASE_ENV_FILE",
        "MIGRATION_ENV_FILE",
    }
    assert written == variables
    assert release_state.SECRETS == runtime_secrets.SECRETS
    assert f'secrets="{runtime_secrets.SECRETS.as_posix()}/${{release##*/}}"' in script
    assert (
        'python3 "$release/deploy/release_environment.py" /etc/pyracast/host.json '
        '"$release/deploy/release.env" "$secrets" "$backend" "$web" "$gateway" "$postgres" '
        '"$rabbitmq"\n'
    ) in script
    assert "/run/pyracast/runtime.env" not in script
    assert "environment_files" not in script


def test_the_new_gateway_answers_with_the_notice_before_api_stops() -> None:
    script = full_release()
    failure = function_body(installer(), "stop_application")
    edge = '"${compose[@]}" up -d --no-deps --wait --wait-timeout 180 maintenance gateway'
    drain = script.index('  "${compose[@]}" stop -t 660 worker background links notifications\n')
    stop = script.index('  "${compose[@]}" stop -t 100 api\n')
    cleanup = failure.index('"${compose[@]}" stop -t 30 web || stopped=0')

    assert drain < script.index(f"  {edge}\n") < stop
    assert failure.index(f"{edge} || noticed=0") < cleanup
    assert '"${old[@]}" stop -t 30' not in installer()
    assert '"${old[@]}" stop -t 100' not in installer()


def preflight() -> str:
    script = installer()
    return script[
        script.index("trap cleanup EXIT\n") : script.index(
            "\n\nif [[ -z $reason ]]; then\n  echo 'Light release: "
        )
    ]


def function_body(script: str, name: str) -> str:
    start = script.index(f"{name}() {{\n")
    return script[start : script.index("\n}\n", start)]


def test_preflight_changes_nothing_the_serving_release_reads() -> None:
    body = preflight()

    assert '"${old[@]}"' not in body
    assert "switch_runtime" not in body
    assert "switch-runtime" not in body
    assert "/opt/pyracast/current/deploy/runtime_secrets.py" not in body
    assert "\nconverge_roles\n" in body


def test_staged_secrets_that_cannot_read_the_stored_secrets_refuse_before_maintenance() -> None:
    body = preflight()
    check = "\npreflight || {\n"

    assert check in body
    refusal = body[body.index(check) : body.index("\n}\n", body.index(check))]
    assert "status=$?" in refusal
    assert 'exit "$status"' in refusal
    assert f"if (( status != {check_release.MIGRATION_DUE} )); then" in refusal
    assert "api pyracast check_release" not in installer()


def failure_path() -> str:
    cleanup = function_body(installer(), "cleanup")
    return cleanup[cleanup.index("elif (( maintenance_started == 1 )); then") :]


def test_the_normal_path_switches_the_runtime_role_once_the_serving_api_stopped() -> None:
    body = full_release()
    switch = body.index("\nswitch_runtime\nswitched=1\nprobe_database api\n")

    assert body.index('  "${compose[@]}" stop -t 100 api\n') < switch
    assert switch < body.index("\n  dump_database\n")
    assert function_body(installer(), "switch_runtime").endswith(
        'switch-runtime "$release" "$secrets"'
    )


def test_the_failure_path_switches_and_resumes_only_after_every_stop_succeeded() -> None:
    path = failure_path()
    stops = path.index("stop_application\n")
    switch = path.index("(( switched == 0 && stopped == 1 )) && switch_runtime")
    decided = path.index(
        "if (( resumable == 1 && recorded == 0 && stopped == 1 && switched == 1 )); then resume=1"
    )
    resume = path.index("(( resume == 1 )) && resume_previous")

    assert stops < switch < decided < resume
    assert path.count("switch_runtime") == 1
    assert "stopped=0" not in path
    # A resume that did not serve is stopped again before the report.
    assert path.index("stop_application\n", resume) < path.index("if (( stopped == 1 )); then")


def test_a_resume_starts_the_previous_release_as_pyracast_service_starts_it() -> None:
    resume = function_body(installer(), "resume_previous")
    unit = systemd_unit("pyracast.service")
    render = unit["ExecStartPre"].removeprefix("/usr/bin/")
    start = '"${old[@]}" up -d --wait --wait-timeout 180'

    assert (
        render == "python3 /opt/pyracast/current/deploy/runtime_secrets.py /etc/pyracast/host.json"
    )
    assert unit["ExecStart"].endswith(
        "docker compose --env-file deploy/release.env -f deploy/compose.yaml up --detach'"
    )
    assert (
        resume.index(render) < resume.index('rm -f "$notice_dir/notice.yml"') < resume.index(start)
    )
    assert (
        resume.index(start)
        < resume.index("&& ready")
        < resume.index("rm -f /var/lib/pyracast/release-blocked")
    )


def test_a_failure_before_migrate_resumes_the_previous_release() -> None:
    script = installer()
    full = full_release()
    recorded = full.index(
        "\nif [[ -n $previous && $strategy != frozen ]]; then record_recovery; fi\n"
    )

    assert full.index("resumable=1") < full.index("\n  dump_database\n")
    assert full.index('"${compose[@]}" up -d rabbitmq') < recorded
    assert recorded < full.index('"${compose[@]}" run --rm --no-deps migrate\n')
    assert "record_recovery" not in function_body(script, "release_lightly")
    assert re.findall(r"recorded=\d", script) == ["recorded=0", "recorded=1"]
    assert "if [[ -e /var/lib/pyracast/release-blocked ]]; then blocked_before=1; fi" in script


def test_only_the_attempt_that_creates_the_marker_records_when_the_block_began() -> None:
    body = installer().split("begin_maintenance() {\n", 1)[1].split("\n}\n", 1)[0]
    created = body.index("if [[ ! -e /var/lib/pyracast/release-blocked ]]; then\n")
    recorded = body.index(
        """printf '{"revision": "%s", "started_at": "%s"}\\n' "$revision" """
        '"$(date -u +%Y-%m-%dT%H:%M:%SZ)"'
    )
    replaced = body.index(
        "mv -T /var/lib/pyracast/release-blocked.next /var/lib/pyracast/release-blocked"
    )

    assert "touch" not in body
    assert created < recorded < replaced < body.index("  fi\n")
    durable = body.index("sync -f /var/lib/pyracast/release-blocked && sync -f /var/lib/pyracast ")
    assert body.index("  fi\n") < durable < body.index("/var/lib/pyracast/start.lock true")


def test_pruning_runs_after_promotion_and_never_fails_the_release() -> None:
    script = installer()
    promoted = script.index("promoted=1")
    record = script.index('release_state.py" record "$release" ${previous:+"$previous"}')
    prune = script.index('release_state.py" prune')

    assert promoted < record < prune
    assert re.search(r'release_state\.py" prune \|\| echo "WARNING', script)
    assert release_state.STATE.parent == host.RELEASE_BLOCKED.parent
    assert release_state.CURRENT == host.CURRENT_RELEASE


@pytest.mark.parametrize("reached", [True, False])
def test_preflight_refuses_a_reachable_metadata_server_before_it_checks_the_release(
    monkeypatch: pytest.MonkeyPatch, reached: bool
) -> None:
    """No CI job runs the installer against a real image, so its program runs here."""
    command = function_body(installer(), "preflight")
    assert "run --rm --no-deps migrate python -c '" in command
    program = command.split(" python -c '", 1)[1].removesuffix("'")
    probe = SimpleNamespace(
        settimeout=lambda _seconds: None, connect_ex=lambda _address: 0 if reached else 111
    )
    asked: list[list[str]] = []
    monkeypatch.setattr(socket, "socket", lambda: probe)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_args: [])
    monkeypatch.setattr(cli, "main", lambda: asked.append(sys.argv[1:]))
    monkeypatch.setattr(sys, "argv", ["-c"])

    if reached:
        with pytest.raises(SystemExit, match="Containers reach the metadata server"):
            exec(program, {})  # noqa: S102 -- The installer's own program.
    else:
        exec(program, {})  # noqa: S102

    assert asked == ([] if reached else [["check_release"]])


def test_preflight_runs_on_the_network_every_service_has() -> None:
    assert "\npreflight || {\n" in preflight()
    for service in compose_services().values():
        assert "network_mode" not in service
        assert "dns" not in service


def test_every_release_converges_database_provisioning_before_and_after_migrate() -> None:
    full = full_release()
    converge = 'python3 "$release/deploy/bootstrap_database.py" converge "$release" "$secrets"'
    assert function_body(installer(), "converge_roles").endswith(f"  {converge}")
    decided = preflight().split("\nreason=$(full_release_reason)\n")[1]
    converged = decided.index("\nconverge_roles\n")
    # Before a dump, whose locks a waiting statement would pile up behind.
    assert converged < decided.index("\npreflight || {") < decided.index("dump_database")
    assert full.index('"${compose[@]}" run --rm --no-deps migrate\n') < full.index(
        "\nconverge_roles\n"
    )
    assert "if [[ ! -L /opt/pyracast/current ]]; then\n  begin_maintenance\n" in preflight()


def test_postgresql_admits_the_superuser_only_over_its_local_socket() -> None:
    postgres = compose_services()["postgres"]
    rules = [
        line.split()
        for line in text(DEPLOY / "postgres" / "pg_hba.conf").splitlines()
        if line.strip() and not line.startswith("#")
    ]

    assert "hba_file=/etc/postgresql/pg_hba.conf" in postgres["command"]
    assert "COPY pg_hba.conf /etc/postgresql/pg_hba.conf" in text(
        DEPLOY / "postgres" / "Dockerfile"
    )
    assert rules == [
        ["local", "all", "postgres", "trust"],
        ["host", "pyracast", "pyracast_owner,pyracast_app,pyracast_links", "all", "scram-sha-256"],
    ]
    assert "-h" not in postgres["healthcheck"]["test"]


def test_smoke_refusals_without_a_broker_name_their_cause() -> None:
    smoke = text(DEPLOY / "smoke.sh")

    assert "[[ $refused != 0 && $deploy_check == *background.E001* ]]" in smoke
    assert "[[ $refused != 0 && $missing_broker == *PYRACAST_RABBITMQ_URL* ]]" in smoke


def worker_headers() -> list[tuple[str, str]]:
    worker = re.search(
        r'source: "/app/sw\.js",(.*?)\]', text(ROOT / "web" / "next.config.ts"), re.S
    )
    assert worker is not None
    return re.findall(r'key: "([^"]+)",\s*value:\s*"([^"]+)"', worker[1])


def smoke_statement(pattern: str) -> str:
    statement = re.search(pattern, text(DEPLOY / "smoke.sh"), re.M | re.S)
    assert statement is not None
    return statement[0]


SMOKE_WORKER_PIN = r"^app_file /app/sw\.js .*?[^\\]$"
SMOKE_ICON_PINS = r"^for icon in .*?^done$"


def test_smoke_pins_the_app_worker_manifest_and_icons_through_the_gateway() -> None:
    smoke = text(DEPLOY / "smoke.sh")
    pinned = smoke_statement(SMOKE_WORKER_PIN)
    headers = worker_headers()
    assert len(headers) == 3
    for name, value in headers:
        assert f"{name.lower()}: {value}" in pinned, name
    manifest = json.loads(text(ROOT / "web" / "public" / "app" / "manifest.webmanifest"))
    assert [manifest[member] for member in ("id", "start_url", "scope")] == ["/app/"] * 3
    assert 'for member in ("id", "start_url", "scope")] == ["/app/"] * 3' in smoke
    assert "app_file /app/manifest.webmanifest 'content-type: application/manifest+json'" in smoke
    icons = sorted(path.stem for path in (ROOT / "web" / "public" / "app" / "icons").glob("*.png"))
    looped = re.search(r"^for icon in (.+); do\n  app_file \"/app/icons/\$icon\.png\"", smoke, re.M)
    assert looped is not None
    assert sorted(looped[1].split()) == icons
    for page in ("/", "/app/"):
        assert f"app_file {page} 'cache-control: private, no-store'" in smoke


def answered_pin(tmp_path: Path, pin: str, answer: list[str], curl_status: int) -> int:
    lines = [*answer, ""]
    (tmp_path / "answer").write_text("".join(f"{line}\r\n" for line in lines), newline="")
    script = tmp_path / "pin.sh"
    helper = shell_function(text(DEPLOY / "smoke.sh"), "app_file")
    script.write_text(
        "set -euo pipefail\n"
        "temporary=$1 curl_status=$2\n"
        'fake_curl() { cat "$temporary/answer"; return "$curl_status"; }\n'
        "secure_curl=(fake_curl)\n"
        f"{helper}\n}}\n{smoke_statement(pin)}\n",
        newline="\n",
    )
    bash = shutil.which("bash")
    assert bash is not None
    return subprocess.run(  # noqa: S603 -- Resolved bash on a script built from smoke.sh.
        [bash, str(script), str(tmp_path), str(curl_status)], capture_output=True, check=False
    ).returncode


@pytest.mark.parametrize(
    ("answer", "pin", "passes"),
    [
        ("served", "worker", True),
        ("redirected", "worker", False),
        ("another cache policy", "worker", False),
        ("no script policy", "worker", False),
        ("missing file", "worker", False),
        ("widened scope", "worker", False),
        ("served icon", "icons", True),
        ("icon of another type", "icons", False),
    ],
)
def test_the_smoke_pins_pass_the_served_files_and_stop_on_any_other_answer(
    tmp_path: Path, answer: str, pin: str, passes: bool
) -> None:
    served = [f"{name}: {value}" for name, value in worker_headers()]
    status, headers, curl_status = {
        "served": ("HTTP/2 200", served, 0),
        "redirected": ("HTTP/2 308", ["Location: /app/sw.js/", *served], 0),
        "another cache policy": (
            "HTTP/2 200",
            [
                "Cache-Control: max-age=3600" if line.startswith("Cache-") else line
                for line in served
            ],
            0,
        ),
        "no script policy": (
            "HTTP/2 200",
            [line for line in served if not line.startswith("Content-Security-")],
            0,
        ),
        "missing file": ("HTTP/2 404", served, 22),
        "widened scope": ("HTTP/2 200", [*served, "Service-Worker-Allowed: /"], 0),
        "served icon": ("HTTP/2 200", ["Content-Type: image/png"], 0),
        "icon of another type": ("HTTP/2 200", ["Content-Type: text/html; charset=utf-8"], 0),
    }[answer]

    statement = {"worker": SMOKE_WORKER_PIN, "icons": SMOKE_ICON_PINS}[pin]
    exit_status = answered_pin(tmp_path, statement, [status, *headers], curl_status)

    assert (exit_status == 0) is passes, exit_status


def test_smoke_proves_the_maintenance_notice_and_the_restricted_roles() -> None:
    smoke = text(DEPLOY / "smoke.sh")

    assert "https://localhost:18443/app/) == 503 ]]" in smoke
    assert "https://localhost:18443/api/session/) == 503 ]]" in smoke
    assert f"retry-after: {maintenance.RETRY_AFTER_SECONDS}" in smoke
    assert f"== '{maintenance.api_body('en').decode()}' ]]" in smoke
    turkish = '"message": "Pyracast g\\u00fcncelleniyor.'
    assert turkish in maintenance.api_body("tr").decode()
    assert f"*'{turkish}'*" in smoke
    logged = smoke.index("ALTER SYSTEM SET log_statement = 'all'")
    switched = smoke.index('"${bootstrap[@]}" switch-runtime "$temporary" "$temporary/rotated"\n')
    refused = smoke.index("if runtime_connects; then exit 1; fi", switched)
    back = smoke.index('"${bootstrap[@]}" switch-runtime "$temporary" "$temporary"\n', refused)
    assert logged < switched
    assert smoke.index("\nruntime_connects\n", back) < smoke.index("run --rm --no-deps migrate\n")
    assert "INSERT INTO django_migrations" in smoke
    assert "== '42501'" in smoke
    assert "no pg_hba.conf entry" in smoke


def test_postgresql_collects_statement_statistics_from_its_first_start() -> None:
    command = compose_services()["postgres"]["command"]
    smoke = text(DEPLOY / "smoke.sh")
    converged = smoke.index('"${bootstrap[@]}" converge "$temporary" "$temporary"\n')

    assert "shared_preload_libraries=pg_stat_statements" in command
    assert "CREATE EXTENSION IF NOT EXISTS pg_stat_statements WITH SCHEMA public;" in text(
        DEPLOY / "bootstrap.sql"
    )
    assert smoke.index("FROM pg_stat_statements") > converged


def test_gunicorn_keeps_idle_connections_longer_than_the_gateway_reuses_them() -> None:
    gunicorn = runpy.run_path(str(DEPLOY / "gunicorn_conf.py"))
    # Traefik closes idle backend connections after 90 s unless the gateway sets its own value.
    gateway_idle = seconds(
        gateway_environment().get(
            "TRAEFIK_SERVERSTRANSPORT_FORWARDINGTIMEOUTS_IDLECONNTIMEOUT", "90s"
        )
    )

    assert gunicorn["keepalive"] > gateway_idle
    assert gateway_idle <= 5


def test_gateway_keeps_missing_service_names_local_without_cutting_acme_dns_timeouts() -> None:
    gateway = compose_services()["gateway"]
    assert gateway["dns_search"] == ["."]
    assert gateway["dns_opt"] == ["ndots:1"]


def per_second(limit: dict[str, Any]) -> float:
    period = str(limit.get("period", "1s"))
    unit = {"s": 1, "m": 60}[period[-1]]
    return float(limit["average"]) / (int(period[:-1]) * unit)


def test_every_router_limits_each_client_by_the_address_the_edge_appended() -> None:
    chains = {name: router["middlewares"] for name, router in routers().items()}

    assert chains == {
        "api_production_import": [
            "security",
            "api-refusals",
            "client-rate",
            "client-in-flight",
            "production-import-body-limit",
            "maintenance-api",
            "compression",
            "hold-request",
        ],
        "api": [
            "security",
            "api-refusals",
            "client-rate",
            "client-in-flight",
            "api-body-limit",
            "maintenance-api",
            "compression",
            "hold-request",
        ],
        "authentication": [
            "security",
            "api-refusals",
            "narrow-rate",
            "client-rate",
            "client-in-flight",
            "api-body-limit",
            "maintenance-api",
            "compression",
            "hold-request",
        ],
        "api_browser_reports": [
            "security",
            "api-refusals",
            "narrow-rate",
            "client-rate",
            "client-in-flight",
            "api-body-limit",
            "maintenance-api",
            "compression",
            "hold-request",
        ],
        "admin": [
            "security",
            "client-rate",
            "client-in-flight",
            "api-body-limit",
            "maintenance-api",
            "compression",
            "hold-request",
        ],
        "backend": [
            "security",
            "client-rate",
            "client-in-flight",
            "page-body-limit",
            "maintenance-api",
            "compression",
            "hold-request",
        ],
        "frontend": [
            "security",
            "client-rate",
            "client-in-flight",
            "page-body-limit",
            "maintenance-page",
            "compression",
            "hold-request",
        ],
    }
    for name in ("client-rate", "narrow-rate", "client-in-flight"):
        (limit,) = middleware(name).values()
        assert limit["sourceCriterion"] == {"ipStrategy": {"depth": 1, "ipv6Subnet": 64}}, name
    assert per_second(middleware("narrow-rate")["rateLimit"]) < per_second(
        middleware("client-rate")["rateLimit"]
    )
    amount = middleware("client-in-flight")["inFlightReq"]["amount"]
    assert f"--env IN_FLIGHT={amount} header-probe" in text(DEPLOY / "smoke.sh")
    for name in ("authentication", "api_browser_reports"):
        assert routers()[name]["priority"] > routers()["api"]["priority"]


def test_the_smoke_spends_each_routers_own_budget_and_finds_the_next_router_untouched() -> None:
    smoke = text(DEPLOY / "smoke.sh")
    client = middleware("client-rate")["rateLimit"]
    narrow = middleware("narrow-rate")["rateLimit"]
    in_flight = middleware("client-in-flight")["inFlightReq"]["amount"]
    budgets = {
        "RATE_AVERAGE": f"{per_second(client):g}",
        "RATE_BURST": client["burst"],
        "NARROW_AVERAGE": f"{per_second(narrow):g}",
        "NARROW_BURST": narrow["burst"],
        "IN_FLIGHT": in_flight,
    }
    start = smoke.index("ROUTERS = {\n")
    paths = dict(
        re.findall(r"^    '(\w+)': '([^']+)',$", smoke[start : smoke.index("}", start)], re.M)
    )

    assert " ".join(f"--env {name}={value}" for name, value in budgets.items()) in smoke
    assert {router: routed_router(path) for router, path in paths.items()} == {
        router: router for router in routers()
    }
    assert "for router, path in ROUTERS.items():" in smoke
    assert narrow["burst"] < in_flight
    assert {name for name in routers() if "narrow-rate" in routers()[name]["middlewares"]} == {
        "authentication",
        "api_browser_reports",
    }
    assert "NARROW = {'authentication', 'api_browser_reports'}" in smoke
    assert "if router not in NARROW" in smoke


def test_a_body_over_the_api_limit_is_refused_with_the_api_error_body() -> None:
    errors = middleware("api-refusals")["errors"]
    smoke = text(DEPLOY / "smoke.sh")
    body = '{"code": "request_too_large", "message": "Something went wrong. Try again."}'

    assert errors == {"status": ["413"], "service": "maintenance", "query": "/api/413"}
    for path in (
        "/api/session/",
        "/api/auth/browser/v1/config",
        "/api/csp-reports/",
        "/api/tenants/1/regions/1/plants/1/production/imports/",
    ):
        name = routed_router(path)
        assert name is not None
        assert (
            f"[[ $(too_large {body_limit(name) + 1} {path}) == 413 ]]\n"
            f"[[ $(<\"$temporary/too-large\") == '{body}' ]]\n"
        ) in smoke, path
    assert not [
        name
        for name, router in routers().items()
        if "api-refusals" in router["middlewares"] and not name.startswith(("api", "auth"))
    ]


def test_the_gateway_owns_the_transport_headers_and_the_applications_the_rest() -> None:
    headers = middleware("security")["headers"]
    next_config = text(ROOT / "web" / "next.config.ts")
    smoke = text(DEPLOY / "smoke.sh")

    assert {key.lower(): value for key, value in headers["customRequestHeaders"].items()} == {
        "forwarded": "",
        "x-forwarded-proto": "https",
        "x-pyracast-client-ip": "",
    }
    assert headers["customResponseHeaders"] == {
        "Server": "",
        "Cross-Origin-Opener-Policy": "same-origin",
    }
    assert headers["stsSeconds"] == settings.SECURE_HSTS_SECONDS
    assert headers["contentTypeNosniff"] is True
    assert headers["permissionsPolicy"] == "camera=(), microphone=(), geolocation=()"
    assert "referrerPolicy" not in headers
    assert "Permissions-Policy" not in next_config
    assert "X-Content-Type-Options" not in next_config
    assert '{ key: "Referrer-Policy", value: "same-origin" }' in next_config
    for path in ("/", "/app/", "/api/session/", "/admin/login/", "/health/live/"):
        assert f"exact_headers {path}\n" in smoke, path
    for header in (
        f"strict-transport-security: max-age={settings.SECURE_HSTS_SECONDS}",
        "x-content-type-options: nosniff",
        "permissions-policy: camera=(), microphone=(), geolocation=()",
        "cross-origin-opener-policy: same-origin",
        "referrer-policy: same-origin",
    ):
        assert f"'{header}'" in smoke, header


def test_the_origin_requires_the_edge_certificate_only_once_the_host_names_its_authority() -> None:
    client_auth = routes()["tls"]["options"]["edge"]["clientAuth"]
    gateway = compose_services()["gateway"]
    placeholder = text(DEPLOY / "origin-pull-off.pem")
    variables = text(TERRAFORM / "variables.tf")
    host_config = re.search(
        r"host_config_base64 = base64encode\(jsonencode\(merge\(\{(.*?)\}, \{",
        text(TERRAFORM / "main.tf"),
        re.S,
    )
    smoke = text(DEPLOY / "smoke.sh")

    assert client_auth == {
        "caFiles": ["/etc/traefik/origin-pull-ca.pem"],
        "clientAuthType": '{{ if eq (env "ORIGIN_PULL") "required" }}'
        "RequireAndVerifyClientCert{{ else }}NoClientCert{{ end }}",
    }
    assert gateway["environment"]["ORIGIN_PULL"] == "${ORIGIN_PULL:-off}"
    mount = "${ORIGIN_PULL_CA:-./origin-pull-off.pem}:/etc/traefik/origin-pull-ca.pem:ro"
    assert mount in gateway["volumes"]
    assert f"      - {mount}\n" in text(DEPLOY / "compose.smoke.yaml")
    assert placeholder.startswith("-----BEGIN CERTIFICATE-----\n")
    assert placeholder.count("-----BEGIN") == 1
    assert host_config
    assert re.search(r"^\s*origin_pull_ca\s*=\s*var\.origin_pull_ca$", host_config[1], re.M)
    assert re.search(r'variable "origin_pull_ca" \{.*?default\s*=\s*""', variables, re.S)
    assert "ORIGIN_PULL=required" in smoke
    required = smoke[smoke.index("ORIGIN_PULL=required") :]
    proven = required.index('"${edge[@]}" https://localhost:18443/health/ready/) == ok ]]')
    assert proven < required.index("\nrefused_handshake\n")
    assert proven < required.index('\nrefused_handshake "${stranger[@]}"\n')
    assert required.rindex('"${edge[@]}" https://localhost:18443/health/ready/) == ok ]]') > (
        required.index('\nrefused_handshake "${stranger[@]}"\n')
    )
    assert "[[ $status == 35 || $status == 56 ]]" in smoke


def test_the_prerelease_backup_proves_it_runs_under_the_installers_lock() -> None:
    script = installer()

    assert f"exec 9>>{host.RELEASE_LOCK.as_posix()}\n" in script
    assert (
        'python3 "$release/deploy/backup.py" /etc/pyracast/host.json --release-dir "$release" '
        '--lock-fd 9 --kind prerelease "$@"\n'
    ) in script


def test_host_local_probes_use_the_loopback_entrypoint_without_the_edge_certificate() -> None:
    gateway = compose_services()["gateway"]
    environment = gateway["environment"]
    options = routes()["tls"]["options"]
    script = installer()
    smoke = text(DEPLOY / "smoke.sh")

    assert "${LOCAL_HTTPS_BIND:-127.0.0.1:8443}:8444" in gateway["ports"]
    assert environment["TRAEFIK_ENTRYPOINTS_LOCAL_ADDRESS"] == ":8444"
    assert environment["TRAEFIK_ENTRYPOINTS_WEBSECURE_HTTP_TLS_OPTIONS"] == "edge@file"
    assert "TRAEFIK_ENTRYPOINTS_LOCAL_HTTP_TLS_OPTIONS" not in environment
    assert options["default"] == {"minVersion": "VersionTLS12", "sniStrict": True}
    assert {name: router["entryPoints"] for name, router in routers().items()} == {
        name: ["websecure", "local"] for name in routers()
    }
    assert host.LOCAL_HTTPS_PORT == 8443
    probe = shell_function(script, "ready")
    assert f'--resolve "$site_address:{host.LOCAL_HTTPS_PORT}:127.0.0.1"' in probe
    assert f'"https://$site_address:{host.LOCAL_HTTPS_PORT}/health/ready/"' in probe
    assert "&& ready \\\n" in shell_function(script, "resume_previous")
    assert "\nready\n" in full_release()
    assert "\n  ready\n" in function_body(script, "release_lightly")
    assert "LOCAL_HTTPS_BIND=127.0.0.1:18444" in smoke
    assert "https://localhost:18444/health/ready/" in smoke


def shell_function(script: str, name: str) -> str:
    start = script.index(f"\n{name}() {{\n")
    return script[start : script.index("\n}\n", start)]


def test_with_origin_pulls_required_the_site_answers_through_the_edge_before_it_is_current() -> (
    None
):
    script = full_release()
    gateway = '"${compose[@]}" up -d --no-deps --wait --wait-timeout 180 maintenance gateway\n'
    gate = shell_function(installer(), "edge_answers")
    upgrade = (
        f"  {gateway}"
        "  if (( resumable == 1 )); then\n"
        "    edge_answers\n"
        "    gated=1\n"
        "  fi\n"
        "  show_maintenance\n"
        '  "${compose[@]}" stop -t 100 api\n'
    )
    final = "\nready\nif (( gated == 0 )); then edge_answers; fi\n"

    assert "if grep -qsx 'ORIGIN_PULL=required' \"$release/deploy/release.env\"; then" in gate
    assert 'python3 "$release/deploy/edge_gate.py" "$site_address" "${release##*/}"' in gate
    assert "edge" not in shell_function(installer(), "ready")
    assert "probe_origin_pull" not in installer()
    assert upgrade in script
    assert script.index(upgrade) < script.index('"${compose[@]}" run --rm --no-deps migrate\n')
    assert final in script
    assert script.index(final) < script.index("if (( promoted == 0 )); then promote; fi")
    assert re.findall(r"gated=\d", installer()) == ["gated=0", "gated=1"]


def test_the_harness_proves_each_outcome_of_the_edge_gate_and_the_first_install() -> None:
    harness = text(DEPLOY / "test-release.sh")
    modes = re.search(r"^for MODE in (.*); do$", harness, re.M)
    resumed = re.search(r"^      (drain\|backup\|[^)]*)\)$", harness, re.M)
    released = re.search(r"^      (success\|[^)]*)\)$", harness, re.M)
    stopped = re.search(r"^      (first-backup\|[^)]*)\)$", harness, re.M)
    gate_modes = {
        "origin-pull",
        "origin-pull-edge",
        "origin-pull-challenge",
        "first-origin-pull",
        "first-origin-pull-edge",
    }

    assert modes
    assert resumed
    assert released
    assert stopped
    assert gate_modes <= set(modes[1].split())
    assert {"origin-pull-edge", "origin-pull-challenge"} <= set(resumed[1].split("|"))
    assert {"origin-pull", "first-origin-pull"} <= set(released[1].split("|"))
    assert "first-origin-pull-edge" in stopped[1].split("|")
    assert "*/edge_gate.py" in harness
    assert "probe_origin_pull" not in harness
    assert "/source/origin-pull-off.pem" in harness


def test_the_smoke_tells_an_enforcing_entrypoint_from_one_whose_authority_is_rejected() -> None:
    smoke = text(DEPLOY / "smoke.sh")
    required = smoke[smoke.index("ORIGIN_PULL=required") :]
    invalid = 'ORIGIN_PULL=required ORIGIN_PULL_CA="$invalid_authority"'

    assert (
        '"$root/deploy/probe_origin_pull.py" localhost --port 18443 --cafile "$temporary/ca.pem"'
        in smoke
    )
    assert required.index('"${probe_origin_pull[@]}" --attempts 1\n') < required.index(invalid)
    rejected = required[required.index(invalid) :]
    assert r"printf -- '-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n'" in required
    loopback = rejected.index("https://localhost:18444/health/ready/) == ok ]]")
    observed = rejected.index(f"[[ $refused == 1 && $observed == *'{probe_origin_pull.CLOSED}'* ]]")
    assert loopback < observed < rejected.index('refused_handshake "${edge[@]}"\n')
    assert rejected.index('refused_handshake "${edge[@]}"\n') < rejected.index("\nready\n")


def test_only_the_watchdog_runs_the_delivery_health_check() -> None:
    runners = sorted(
        path.relative_to(ROOT).as_posix()
        for folder in ("deploy", ".github")
        for path in (ROOT / folder).rglob("*")
        if path.is_file()
        and "__pycache__" not in path.parts
        and any(
            "check_delivery_health" in line and not line.lstrip().startswith("#")
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines()
        )
    )

    assert runners == ["deploy/watchdog.py"]


def test_operations_template_table_regions_omit_noninteractive_tabindex() -> None:
    from datetime import UTC, date, datetime

    from django.contrib.auth.models import AnonymousUser
    from django.template.loader import render_to_string
    from django.test import RequestFactory

    request = RequestFactory().get("/admin/operations/")
    request.LANGUAGE_CODE = "en"
    request.user = AnonymousUser()
    moment = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
    page = SimpleNamespace(
        start_index=1, end_index=1, paginator=SimpleNamespace(count=1, num_pages=1)
    )
    html = render_to_string(
        "admin/workspace/operations.html",
        {
            "workspace_section": "operations",
            "checks": [],
            "show_deliveries": True,
            "deliveries": [
                {
                    "review_url": "/admin/plants/1/",
                    "plant_name": "Alpha",
                    "company": "Solar Co",
                    "recipient_count": 2,
                    "status": "sent",
                    "status_label": "Sent",
                    "scheduled_for": moment,
                    "sent_at": moment,
                    "attempts": 1,
                    "error_label": "",
                }
            ],
            "deliveries_page": page,
            "deliveries_links": {},
            "forecast_updates": {
                "due_total": 1,
                "failed_count": 0,
                "refused_count": 0,
                "oldest_due": None,
                "recent_issues": [
                    {
                        "review_url": "/admin/plants/1/",
                        "plant_name": "Alpha",
                        "company": "Solar Co",
                        "focus_date": date(2026, 12, 1),
                        "status": "failed",
                        "status_label": "Failed",
                        "reason": "timeout",
                    }
                ],
            },
            "show_metering": True,
            "metering": [
                {
                    "review_url": "/admin/plants/1/",
                    "plant_name": "Alpha",
                    "company": "Solar Co",
                    "target_date": date(2026, 12, 1),
                    "period_end_day": None,
                    "source_label": "Realtime",
                    "status": "pending",
                    "status_label": "Pending",
                    "scheduled_for": moment,
                    "available_at": moment,
                    "error_label": "",
                }
            ],
            "metering_page": page,
            "metering_links": {},
            "show_production_imports": True,
            "production_imports": [
                {
                    "review_url": "/admin/plants/1/",
                    "plant_name": "Alpha",
                    "company": "Solar Co",
                    "status": "review",
                    "status_label": "Review",
                    "created_at": moment,
                    "attempts": 1,
                    "error_label": "",
                }
            ],
            "production_imports_page": page,
            "production_imports_links": {},
            "show_dispatch": True,
            "dispatch_phases": [
                {
                    "label": "Deliver",
                    "state_label": "Healthy",
                    "unhealthy": False,
                    "attempted_at": moment,
                    "succeeded_at": moment,
                    "last_error": "",
                }
            ],
            "broker": {
                "reachable": True,
                "queues": [{"queue": "default", "messages": 0, "consumers": 1, "dead_letters": 0}],
            },
        },
        request=request,
    )
    wraps = re.findall(r'<div class="table-wrap"[^>]*>', html)
    expected_titles = {
        "deliveries-title",
        "forecast-updates-title",
        "metering-title",
        "production_imports-title",
        "dispatch-title",
        "queues-title",
    }
    found_titles = {
        match.group(1) for wrap in wraps if (match := re.search(r'aria-labelledby="([^"]+)"', wrap))
    }
    assert found_titles == expected_titles
    for wrap in wraps:
        assert "tabindex=" not in wrap, wrap


def test_link_service_has_one_thread_and_a_private_queue() -> None:
    services = compose_services()
    links = services["links"]
    assert links["env_file"] == [
        {"path": "${LINKS_ENV_FILE:-/run/pyracast/links.env}", "format": "raw"}
    ]
    assert all(
        "LINKS_ENV_FILE" not in str(service)
        for name, service in services.items()
        if name != "links"
    )
    assert links["command"][-2:] == ["--queues", "links"]
    assert links["command"][3] == "1"
    assert links["mem_limit"] == "320m"
    assert links["cpus"] == 0.5
    assert "links" not in services["background"]["command"]
