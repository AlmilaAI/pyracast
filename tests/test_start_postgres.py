import json
import shutil
import socket
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path
from uuid import UUID

import pytest

from scripts import start_postgres

NON_DURABLE = (
    "-c",
    "fsync=off",
    "-c",
    "synchronous_commit=off",
    "-c",
    "full_page_writes=off",
    "-c",
    "autovacuum=off",
)


def record_commands(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    commands: list[tuple[str, ...]] = []

    def run(*args: str, env: dict[str, str] | None = None) -> None:
        commands.append(args)

    monkeypatch.setattr(start_postgres, "run", run)
    monkeypatch.setattr(start_postgres, "pull", lambda image: None)
    monkeypatch.setattr(socket, "create_connection", lambda *args, **kwargs: nullcontext())
    monkeypatch.setenv("PGPORT", "55432")
    return commands


def linux_server_arguments(monkeypatch: pytest.MonkeyPatch, arguments: list[str]) -> list[str]:
    commands = record_commands(monkeypatch)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(sys, "argv", ["start_postgres.py", *arguments])
    monkeypatch.setattr(shutil, "which", lambda name: "docker")
    monkeypatch.setattr(
        subprocess, "run", lambda args, **kwargs: subprocess.CompletedProcess(args, 0)
    )

    start_postgres.main()

    (container,) = commands
    return list(container[container.index(start_postgres.production_image()) + 1 :])


def test_non_durable_flag_is_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as patch:
        assert linux_server_arguments(patch, ["--ephemeral"]) == []
    with monkeypatch.context() as patch:
        assert linux_server_arguments(patch, ["--ephemeral", "--non-durable"]) == [
            "postgres",
            *NON_DURABLE,
        ]


def test_the_port_argument_overrides_pgport(monkeypatch: pytest.MonkeyPatch) -> None:
    commands = record_commands(monkeypatch)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(sys, "argv", ["start_postgres.py", "--ephemeral", "--port", "5432"])
    monkeypatch.setattr(shutil, "which", lambda name: "docker")
    monkeypatch.setattr(
        subprocess, "run", lambda args, **kwargs: subprocess.CompletedProcess(args, 0)
    )

    start_postgres.main()

    (container,) = commands
    assert container[container.index("-p") + 1] == "127.0.0.1:5432:5432"


def test_without_a_port_or_pgport_the_server_listens_on_the_application_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PGPORT", raising=False)

    assert start_postgres.parse([]).port == 5432


def test_non_durable_settings_are_refused_for_a_cluster_that_keeps_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("no cluster may be provisioned")

    monkeypatch.setattr(start_postgres, "run", refuse)
    monkeypatch.setattr(shutil, "which", refuse)

    with pytest.raises(SystemExit):
        start_postgres.main(["--non-durable"])


def test_non_linux_platform_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")

    with pytest.raises(RuntimeError, match="Unsupported platform: darwin"):
        start_postgres.main(["--ephemeral"])


def test_missing_docker_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(shutil, "which", lambda name: None)

    with pytest.raises(RuntimeError, match="Docker is required on Linux"):
        start_postgres.main(["--ephemeral"])


def inspected(running: bool, volumes: list[str], command: list[str]) -> str:
    mounts = [
        {"Type": "volume", "Name": name, "Destination": "/var/lib/postgresql", "RW": True}
        for name in volumes
    ]
    return json.dumps(
        [
            {
                "State": {"Running": running},
                "Mounts": mounts,
                "Config": {
                    "Image": start_postgres.production_image(),
                    "Cmd": command,
                    "Env": ["PGDATA=/var/lib/postgresql/18/docker"],
                },
                "HostConfig": {
                    "PortBindings": {"5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": "55432"}]}
                },
                "NetworkSettings": {
                    "Ports": (
                        {"5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": "55432"}]}
                        if running
                        else {}
                    )
                },
            }
        ]
    )


def published(
    details: str,
    requested: list[dict[str, str]],
    effective: list[dict[str, str]],
    network: str = "bridge",
) -> str:
    (container,) = json.loads(details)
    container["HostConfig"] = {"PortBindings": {"5432/tcp": requested}, "NetworkMode": network}
    container["NetworkSettings"] = {"Ports": {"5432/tcp": effective} if effective else {}}
    return json.dumps([container])


def fake_docker(
    monkeypatch: pytest.MonkeyPatch, containers: dict[str, str]
) -> list[tuple[str, ...]]:
    commands: list[tuple[str, ...]] = []

    def execute(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
        if command[-1] in containers:
            return subprocess.CompletedProcess(command, 0, stdout=containers[command[-1]])
        return subprocess.CompletedProcess(command, 1, stdout="[]")

    monkeypatch.setattr(start_postgres, "execute", execute)
    monkeypatch.setattr(start_postgres, "run", lambda *args, env=None: commands.append(args))
    monkeypatch.setattr(start_postgres, "pull", lambda image: None)
    monkeypatch.setattr(start_postgres, "wait_for_container", lambda *args: None)
    return commands


@pytest.mark.parametrize(
    ("existing", "expected", "command"),
    [
        (None, "created", "run"),
        (inspected(False, ["data"], ["postgres"]), "started", "start"),
        (inspected(True, ["data"], ["postgres"]), "running", None),
    ],
)
def test_docker_provisioning_keeps_the_cluster_in_a_named_volume(
    monkeypatch: pytest.MonkeyPatch, existing: str | None, expected: str, command: str | None
) -> None:
    containers = {} if existing is None else {"pyracast-postgres": existing}
    commands = fake_docker(monkeypatch, containers)

    assert start_postgres.provision_docker("docker", "55432", (), volume="data") == expected

    assert [arguments[1] for arguments in commands] == ([command] if command else [])
    if command == "run":
        assert "data:/var/lib/postgresql" in commands[0]
        assert "pyracast-postgres" in commands[0]


@pytest.mark.parametrize(
    "existing",
    [
        inspected(True, ["4f1c0e"], ["postgres"]),
        inspected(False, [], ["postgres"]),
        inspected(True, ["data"], ["postgres", *NON_DURABLE]),
    ],
)
def test_docker_provisioning_refuses_a_container_that_does_not_keep_durable_data(
    monkeypatch: pytest.MonkeyPatch, existing: str
) -> None:
    commands = fake_docker(monkeypatch, {"pyracast-postgres": existing})

    with pytest.raises(RuntimeError, match="nothing was changed"):
        start_postgres.provision_docker("docker", "55432", (), volume="data")

    assert commands == []


def test_a_throwaway_docker_cluster_never_takes_the_durable_container(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands = fake_docker(
        monkeypatch, {"pyracast-postgres": inspected(True, ["data"], ["postgres"])}
    )
    monkeypatch.setattr(start_postgres, "uuid4", lambda: UUID(int=1))

    assert start_postgres.provision_docker("docker", "55432", NON_DURABLE, volume=None) == (
        "created"
    )

    (container,) = commands
    assert container[container.index("--name") + 1] == (
        "pyracast-postgres-ephemeral-00000000000000000000000000000001"
    )
    assert "--volume" not in container


@pytest.mark.parametrize(
    ("destination", "writable"), [("/other", True), ("/var/lib/postgresql", False)]
)
def test_durable_container_requires_a_writable_volume_at_the_data_location(
    monkeypatch: pytest.MonkeyPatch, destination: str, writable: bool
) -> None:
    details = json.loads(inspected(True, ["data"], ["postgres"]))
    details[0]["Mounts"][0].update(Destination=destination, RW=writable)
    commands = fake_docker(monkeypatch, {"pyracast-postgres": json.dumps(details)})

    with pytest.raises(RuntimeError, match="nothing was changed"):
        start_postgres.provision_docker("docker", "55432", (), volume="data")

    assert commands == []


@pytest.mark.parametrize("running", [False, True])
@pytest.mark.parametrize(("host", "port"), [("127.0.0.1", "55433"), ("192.0.2.1", "55432")])
def test_existing_container_requires_the_requested_loopback_port(
    monkeypatch: pytest.MonkeyPatch, running: bool, host: str, port: str
) -> None:
    binding = [{"HostIp": host, "HostPort": port}]
    details = published(
        inspected(running, ["data"], ["postgres"]), binding, binding if running else []
    )
    commands = fake_docker(monkeypatch, {"pyracast-postgres": details})

    with pytest.raises(RuntimeError, match="port"):
        start_postgres.provision_docker("docker", "55432", (), volume="data")

    assert commands == []


@pytest.mark.parametrize("running", [False, True])
def test_a_bare_rerun_names_the_port_of_a_durable_container_published_on_another_one(
    monkeypatch: pytest.MonkeyPatch, running: bool
) -> None:
    durable = inspected(running, [start_postgres.VOLUME], ["postgres"])
    commands = fake_docker(monkeypatch, {start_postgres.CONTAINER: durable})
    monkeypatch.delenv("PGPORT", raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(shutil, "which", lambda name: "docker")

    with pytest.raises(
        RuntimeError,
        match=r"publishes loopback port 55432, not 5432; nothing was changed\. Set PGPORT=55432",
    ):
        start_postgres.main([])

    assert commands == []


def test_a_running_container_names_the_port_docker_allocated_for_its_loopback_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    details = published(
        inspected(True, ["data"], ["postgres"]),
        [{"HostIp": "127.0.0.1", "HostPort": ""}],
        [{"HostIp": "127.0.0.1", "HostPort": "49153"}],
    )
    commands = fake_docker(monkeypatch, {"pyracast-postgres": details})

    with pytest.raises(
        RuntimeError, match=r"publishes loopback port 49153, not 55432.*PGPORT=49153"
    ):
        start_postgres.provision_docker("docker", "55432", (), volume="data")

    assert commands == []


@pytest.mark.parametrize(
    ("running", "requested", "effective"),
    [
        (False, [{"HostIp": "127.0.0.1", "HostPort": ""}], []),
        (False, [{"HostIp": "127.0.0.1", "HostPort": "0"}], []),
        (False, [{"HostIp": "::1", "HostPort": "55433"}], []),
        (
            True,
            [
                {"HostIp": "127.0.0.1", "HostPort": "55433"},
                {"HostIp": "127.0.0.1", "HostPort": "55434"},
            ],
            [
                {"HostIp": "127.0.0.1", "HostPort": "55433"},
                {"HostIp": "127.0.0.1", "HostPort": "55434"},
            ],
        ),
        (True, [{"HostIp": "127.0.0.1", "HostPort": "55433"}], []),
    ],
)
def test_a_container_without_one_numeric_ipv4_loopback_port_is_refused_without_an_override(
    monkeypatch: pytest.MonkeyPatch,
    running: bool,
    requested: list[dict[str, str]],
    effective: list[dict[str, str]],
) -> None:
    details = published(inspected(running, ["data"], ["postgres"]), requested, effective)
    commands = fake_docker(monkeypatch, {"pyracast-postgres": details})

    with pytest.raises(RuntimeError, match="does not publish only loopback port 55432") as refusal:
        start_postgres.provision_docker("docker", "55432", (), volume="data")

    assert "PGPORT" not in str(refusal.value)
    assert commands == []


@pytest.mark.parametrize("port", ["55433", "55432"])
def test_a_stopped_container_on_the_host_network_publishes_no_port(
    monkeypatch: pytest.MonkeyPatch, port: str
) -> None:
    requested = [{"HostIp": "127.0.0.1", "HostPort": port}]
    details = published(inspected(False, ["data"], ["postgres"]), requested, [], network="host")
    commands = fake_docker(monkeypatch, {"pyracast-postgres": details})

    with pytest.raises(RuntimeError, match="does not publish only loopback port 55432") as refusal:
        start_postgres.provision_docker("docker", "55432", (), volume="data")

    assert "PGPORT" not in str(refusal.value)
    assert commands == []


def test_running_container_waits_until_postgresql_accepts_connections(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_docker(monkeypatch, {"pyracast-postgres": inspected(True, ["data"], ["postgres"])})

    def not_ready(*args: str) -> None:
        raise RuntimeError("PostgreSQL did not become ready")

    monkeypatch.setattr(start_postgres, "wait_for_container", not_ready)
    with pytest.raises(RuntimeError, match="did not become ready"):
        start_postgres.provision_docker("docker", "55432", (), volume="data")


@pytest.mark.parametrize("port", ["0", "-1", "65536", "invalid"])
@pytest.mark.parametrize("source", ["argument", "environment"])
def test_invalid_port_is_refused_before_provisioning(
    monkeypatch: pytest.MonkeyPatch, port: str, source: str
) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("provisioning must not begin")

    monkeypatch.setattr(shutil, "which", refuse)
    monkeypatch.setenv("PGPORT", port if source == "environment" else "55432")
    with pytest.raises(SystemExit):
        start_postgres.main(["--port", port] if source == "argument" else [])


def test_each_throwaway_cluster_uses_a_fresh_container(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands = fake_docker(
        monkeypatch, {"pyracast-postgres": inspected(True, ["data"], ["postgres"])}
    )

    for _ in range(2):
        assert start_postgres.provision_docker("docker", "55432", (), volume=None) == "created"

    names = [command[command.index("--name") + 1] for command in commands]
    assert len(set(names)) == 2
    assert all(name.startswith("pyracast-postgres-ephemeral-") for name in names)
    assert all("--volume" not in command for command in commands)


@pytest.mark.parametrize(
    "data_directory",
    ["/outside/pgdata", "/var/lib/postgresql2/data", "/var/lib/postgresql/../../../outside"],
)
def test_durable_container_requires_data_inside_the_named_volume(
    monkeypatch: pytest.MonkeyPatch, data_directory: str
) -> None:
    details = json.loads(inspected(True, ["data"], ["postgres"]))
    details[0]["Config"]["Env"] = [f"PGDATA={data_directory}"]
    commands = fake_docker(monkeypatch, {"pyracast-postgres": json.dumps(details)})

    with pytest.raises(RuntimeError, match="nothing was changed"):
        start_postgres.provision_docker("docker", "55432", (), volume="data")

    assert commands == []


def test_every_docker_cluster_runs_the_production_postgresql_image(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands = fake_docker(monkeypatch, {})

    assert start_postgres.provision_docker("docker", "55432", (), volume=None) == "created"
    assert start_postgres.provision_docker("docker", "55432", (), volume="data") == "created"

    for command in commands:
        assert start_postgres.production_image() in command


def test_a_new_cluster_fetches_its_image_before_it_starts_the_container(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands: list[tuple[str, ...]] = []
    monkeypatch.setattr(start_postgres, "inspect_container", lambda *args: None)
    monkeypatch.setattr(start_postgres, "run", lambda *args, env=None: commands.append(args))
    monkeypatch.setattr(start_postgres, "wait_for_container", lambda *args: None)

    start_postgres.provision_docker("docker", "55432", (), volume=None)

    fetch, start = commands
    assert fetch[0] == "bash"
    assert Path(fetch[1]).is_file()
    assert Path(fetch[1]).name == "pull_image.sh"
    assert fetch[2] == start_postgres.production_image()
    assert start[:2] == ("docker", "run")


@pytest.mark.parametrize("running", [False, True])
def test_a_durable_container_of_another_image_is_refused(
    monkeypatch: pytest.MonkeyPatch, running: bool
) -> None:
    details = json.loads(inspected(running, ["data"], ["postgres"]))
    details[0]["Config"]["Image"] = "postgres:18.6@sha256:" + "0" * 64
    commands = fake_docker(monkeypatch, {"pyracast-postgres": json.dumps(details)})

    with pytest.raises(RuntimeError, match="nothing was changed"):
        start_postgres.provision_docker("docker", "55432", (), volume="data")

    assert commands == []


def test_a_dockerfile_without_a_pinned_postgresql_image_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM postgres:18-alpine\n", encoding="utf-8")
    monkeypatch.setattr(start_postgres, "PRODUCTION_DOCKERFILE", dockerfile)

    with pytest.raises(RuntimeError, match="names no pinned PostgreSQL image"):
        start_postgres.production_image()
