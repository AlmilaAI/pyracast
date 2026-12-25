import argparse
import json
import os
import posixpath
import shutil
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import uuid4

from deploy.pinned_image import UnpinnedImageError, pinned_image

DEPLOY = Path(__file__).resolve().parents[1] / "deploy"
PRODUCTION_DOCKERFILE = DEPLOY / "postgres" / "Dockerfile"
CONTAINER = "pyracast-postgres"
EPHEMERAL_CONTAINER = "pyracast-postgres-ephemeral"
VOLUME = "pyracast-postgres-data"
# Only for throwaway clusters: a crash can lose or corrupt data that was not flushed.
NON_DURABLE_OPTIONS = (
    "-c",
    "fsync=off",
    "-c",
    "synchronous_commit=off",
    "-c",
    "full_page_writes=off",
    # An automatic analyze that runs while a test loads its rows records the table as empty, and
    # joins over it then exceed the statement timeout.
    "-c",
    "autovacuum=off",
)


def execute(
    command: list[str] | tuple[str, ...], **options: Any
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, text=True, **options)  # noqa: S603 -- fixed commands and local paths.


def run(*args: str, env: dict[str, str] | None = None) -> None:
    execute(args, check=True, env=env)


@dataclass(frozen=True)
class Container:
    image: str
    running: bool
    volumes: frozenset[str]
    command: tuple[str, ...]
    ports: frozenset[tuple[str, str]]
    data_directory: PurePosixPath


def inspect_container(docker: str, name: str) -> Container | None:
    result = execute([docker, "container", "inspect", name], capture_output=True, check=False)
    if result.returncode:
        return None
    (details,) = json.loads(result.stdout)
    mounts = details.get("Mounts") or []
    running = details["State"]["Running"] is True
    host_config = details.get("HostConfig") or {}
    # A running container's effective mapping; a stopped one only has the requested bindings,
    # which Docker ignores on the host network.
    if running:
        bindings = (details.get("NetworkSettings") or {}).get("Ports") or {}
    elif host_config.get("NetworkMode") == "host":
        bindings = {}
    else:
        bindings = host_config.get("PortBindings") or {}
    pgdata = next(
        (
            value.removeprefix("PGDATA=")
            for value in details["Config"].get("Env") or ()
            if value.startswith("PGDATA=")
        ),
        "/var/lib/postgresql/19/docker",
    )
    return Container(
        image=details["Config"].get("Image") or "",
        running=running,
        volumes=frozenset(
            mount["Name"]
            for mount in mounts
            if mount.get("Type") == "volume"
            and mount.get("Destination") == "/var/lib/postgresql"
            and mount.get("RW") is True
        ),
        command=tuple(details["Config"].get("Cmd") or ()),
        ports=frozenset(
            (binding["HostIp"], binding["HostPort"]) for binding in (bindings.get("5432/tcp") or [])
        ),
        data_directory=PurePosixPath(posixpath.normpath(pgdata)),
    )


def loopback_port(ports: frozenset[tuple[str, str]]) -> str | None:
    if len(ports) != 1:
        return None
    ((host, published),) = ports
    if host != "127.0.0.1" or not published.isdigit() or not 1 <= int(published) <= 65535:
        return None
    return published


def wait_for_container(docker: str, name: str) -> None:
    for _ in range(60):
        if (
            execute(
                (docker, "exec", name, "pg_isready", "-U", "pyracast"),
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            ).returncode
            == 0
        ):
            return
        time.sleep(1)
    raise RuntimeError("PostgreSQL did not become ready")


def production_image() -> str:
    try:
        return pinned_image(PRODUCTION_DOCKERFILE, "postgres").reference
    except UnpinnedImageError as error:
        raise RuntimeError(f"{PRODUCTION_DOCKERFILE} names no pinned PostgreSQL image.") from error


def pull(image: str) -> None:
    run("bash", str(DEPLOY / "pull_image.sh"), image)


def provision_docker(
    docker: str, port: str, options: tuple[str, ...], *, volume: str | None
) -> str:
    name = CONTAINER if volume else f"{EPHEMERAL_CONTAINER}-{uuid4().hex}"
    existing = inspect_container(docker, name) if volume else None
    if existing is not None and (
        volume not in existing.volumes
        or not existing.data_directory.is_relative_to("/var/lib/postgresql")
        or not frozenset(NON_DURABLE_OPTIONS[1::2]).isdisjoint(existing.command)
    ):
        raise RuntimeError(
            f"Container {name} does not keep durable data in volume {volume}; nothing was "
            "changed. Move its data or remove it, then rerun."
        )
    if existing is not None and existing.ports != frozenset({("127.0.0.1", port)}):
        if published := loopback_port(existing.ports):
            raise RuntimeError(
                f"Container {name} publishes loopback port {published}, not {port}; nothing "
                f"was changed. Set PGPORT={published} for this command and the application, "
                f"or run docker stop {name} and docker rm {name} (volume {volume} keeps the "
                f"data) and rerun to publish port {port}."
            )
        raise RuntimeError(
            f"Container {name} does not publish only loopback port {port}; nothing was changed."
        )
    image = production_image()
    if existing is not None and existing.image != image:
        raise RuntimeError(
            f"Container {name} runs {existing.image}, not {image}; nothing was changed. Dump its "
            f"data, remove the container and volume {volume}, rerun and restore the dump."
        )
    if existing is not None and existing.running:
        wait_for_container(docker, name)
        return "running"
    if existing is not None:
        run(docker, "start", name)
        status = "started"
    else:
        storage = ("--volume", f"{volume}:/var/lib/postgresql") if volume else ()
        pull(image)
        run(
            docker,
            "run",
            "--detach",
            "--name",
            name,
            "-p",
            f"127.0.0.1:{port}:5432",
            *storage,
            "-e",
            "POSTGRES_USER=pyracast",
            "-e",
            "POSTGRES_DB=pyracast",
            "-e",
            "POSTGRES_HOST_AUTH_METHOD=trust",
            image,
            *(("postgres", *options) if options else ()),
        )
        status = "created"
    wait_for_container(docker, name)
    return status


def parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Start the development PostgreSQL in Docker; it keeps its data in a named "
        "Docker volume unless --ephemeral is given."
    )
    parser.add_argument("--ephemeral", action="store_true", help="create a throwaway cluster (CI)")
    parser.add_argument(
        "--non-durable",
        action="store_true",
        help="turn off fsync, synchronous_commit, full_page_writes and autovacuum; "
        "needs --ephemeral",
    )
    parser.add_argument(
        "--port",
        default=os.environ.get("PGPORT", "5432"),
        help="listening port; defaults to PGPORT, else 5432 as in the settings",
    )
    arguments = parser.parse_args(argv)
    if arguments.non_durable and not arguments.ephemeral:
        parser.error("--non-durable is only for a throwaway cluster; add --ephemeral")
    try:
        arguments.port = int(arguments.port)
    except ValueError:
        parser.error("port must be an integer between 1 and 65535")
    if not 1 <= arguments.port <= 65535:
        parser.error("port must be between 1 and 65535")
    return arguments


def main(argv: list[str] | None = None) -> None:
    arguments = parse(argv)
    options = NON_DURABLE_OPTIONS if arguments.non_durable else ()
    port = str(arguments.port)
    if sys.platform != "linux":
        raise RuntimeError(f"Unsupported platform: {sys.platform}")
    docker = shutil.which("docker")
    if docker is None:
        raise RuntimeError("Docker is required on Linux")
    volume = None if arguments.ephemeral else VOLUME
    status = provision_docker(docker, port, options, volume=volume)
    where = f"Docker volume {volume}" if volume else "a throwaway container"
    with socket.create_connection(("127.0.0.1", int(port)), timeout=10):
        pass
    print(f"PostgreSQL {status} on 127.0.0.1:{port}; data in {where}.", flush=True)


if __name__ == "__main__":
    main()
