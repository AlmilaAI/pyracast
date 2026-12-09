import gzip
import json
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import IO, Any

import pytest

from deploy import reset_database
from deploy.reset_database import Host

ROOT = Path(__file__).resolve().parents[2]
REVISION = "a" * 40
RELEASE_DIRECTORY = f"{REVISION}-0123456789ab"
BACKEND_IMAGE = "registry.example/backend@sha256:" + "1" * 64
SUPPORT = {"postgres", "rabbitmq"}
EDGE = {"gateway", "maintenance"}
APPLICATION = {"api", "web", "dispatcher", "worker", "notifications"}
CURRENT_BROKER = "registry.example/rabbitmq@sha256:" + "6" * 64
CANDIDATE_BROKER = "registry.example/rabbitmq@sha256:" + "7" * 64
POSTGRES_MOUNT = "/var/lib/postgresql"
# What the restored database's hold command prints for the operator.
HOLD_RECOVERY = "Recovery id: 5b0c4f7e-2f61-4c37-9a51-3d6c0e7b9a10"


class FakeCommands:
    """A dump carries the live row counts as JSON, so a restore reproduces them."""

    def __init__(self, environment: Path) -> None:
        self.environment = environment
        self.calls: list[list[str]] = []
        self.inputs: list[str] = []
        self.unservable = False
        self.running = APPLICATION | EDGE | SUPPORT
        self.stuck: set[str] = set()
        self.live: dict[str, int] = {"accounts_tenant": 2, "django_migrations": 88}
        self.throwaway: dict[str, int] = {}
        self.verification_counts: dict[str, int] | None = None
        self.restore_drops_a_table = False
        self.solcast: list[object] = [
            {"id": 11, "provider": "solcast", "raw_payload": {"forecasts": []}},
            {"id": 12, "provider": "solcast", "raw_payload": {"estimated_actuals": []}},
        ]
        self.solcast_count: int | None = None
        self.gzip_damage: str | None = None
        self.queues = {"default": 3, "default.DQ": 1, "notifications.XQ": 2}
        self.queues_refill = False
        self.ready = True
        self.roles = "2"
        self.fail: str | None = None
        self.lock_held = False
        self.locks = SimpleNamespace(LOCK_EX=2, LOCK_NB=4, flock=self.flock)
        self.lock_handle: IO[str] | None = None
        self.locked: list[bool] = []
        self.release_run: Path | None = None
        self.claims: list[str | None] = []
        # Compose prints the configuration as JSON, whatever the release's file names.
        self.broker_image: object = CURRENT_BROKER
        self.broker_container: str | None = CURRENT_BROKER
        self.postgres_data = environment.parent / "postgres"
        self.unit_active = False

    def flock(self, handle: IO[str], _operation: int) -> None:
        if self.lock_held:
            raise BlockingIOError
        self.lock_handle = handle

    def claim(self) -> str | None:
        if self.release_run is None or not self.release_run.is_file():
            return None
        return self.release_run.read_text()

    def __call__(self, command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        script = kwargs.get("input")
        self.calls.append([*command, script] if isinstance(script, str) and script else [*command])
        self.locked.append(self.lock_handle is not None and not self.lock_handle.closed)
        self.claims.append(self.claim())
        if isinstance(script, str):
            self.inputs.append(script)
        if self.fail is not None and self.fail in " ".join(command):
            raise subprocess.CalledProcessError(1, command, "", "fixture failure detail")
        if self.needs_missing_environment(command):
            # Compose resolves required env_file entries for config, up and run, not for ps or exec.
            if kwargs.get("check"):
                raise subprocess.CalledProcessError(1, command, "", "env file not found")
            return subprocess.CompletedProcess(command, 1, "", "env file not found")
        if command[0] == "curl":
            return subprocess.CompletedProcess(
                command, 0 if self.ready else 22, "ok\n" if self.ready else "", ""
            )
        if command[:2] == ["docker", "inspect"]:
            # An image ID models the reference the image was pulled by.
            return subprocess.CompletedProcess(command, 0, f"id:{self.broker_container}\n", "")
        if command[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(command, 0, f"id:{command[-1]}\n", "")
        if command[:2] == ["systemctl", "is-active"]:
            return subprocess.CompletedProcess(command, 0 if self.unit_active else 3, "", "")
        if "migrate" in command and "--check" in command:
            applied = bool(self.live.get("django_migrations")) and not self.unservable
            return subprocess.CompletedProcess(command, 0 if applied else 1, "", "")
        stdout = ""
        if "hold_after_restore" in command:
            stdout = HOLD_RECOVERY + "\n"
        elif command[1].endswith("runtime_secrets.py"):
            (self.environment / "runtime.env").write_text("PGUSER=pyracast_app\n")
        elif command[0] == "gzip":
            self.compress(Path(command[-1]))
        elif "ps" in command and "--all" in command:
            stdout = "rabbitmq-container\n" if self.broker_container else ""
        elif "ps" in command:
            stdout = "".join(f"{service}\n" for service in sorted(self.running))
        elif "stop" in command:
            self.running -= set(command[command.index("stop") + 3 :]) - self.stuck
        elif "up" in command:
            named = set(command[command.index("--wait-timeout") + 2 :])
            self.running |= named or APPLICATION | EDGE | SUPPORT
        elif "pg_dump" in command:
            kwargs["stdout"].write(json.dumps(self.live).encode())
        elif "pg_restore" in command:
            restored: dict[str, int] = json.loads(kwargs["stdin"].read())
            if "--no-owner" in command:
                self.throwaway = restored
            else:
                if self.restore_drops_a_table:
                    restored.popitem()
                self.live = restored
        elif any(argument.startswith("COPY (") for argument in command):
            rows = "".join(json.dumps(row) + "\n" for row in self.solcast)
            kwargs["stdout"].write(rows.encode())
        elif "psql" in command:
            stdout = self.psql(command)
        elif "rabbitmqctl" in command:
            stdout = self.rabbitmq(command)
        elif "config" in command and "--quiet" not in command:
            stdout = json.dumps(self.configuration())
        elif command[:2] == ["systemctl", "start"]:
            self.unit_active = True
        return subprocess.CompletedProcess(command, 0, stdout, "")

    def needs_missing_environment(self, command: list[str]) -> bool:
        return (
            command[:2] == ["docker", "compose"]
            and bool({"config", "up", "run"} & set(command))
            and "--no-env-resolution" not in command
            and not (self.environment / "runtime.env").is_file()
        )

    def configuration(self) -> dict[str, Any]:
        data = {"type": "bind", "source": str(self.postgres_data), "target": POSTGRES_MOUNT}
        return {
            "services": {
                "postgres": {"image": "postgres@sha256:fixture", "volumes": [data]},
                "rabbitmq": {"image": self.broker_image},
            }
        }

    def psql(self, command: list[str]) -> str:
        if reset_database.COUNT_SQL in command:
            if command[:2] == ["docker", "exec"]:
                counts = self.verification_counts or self.throwaway
            else:
                counts = self.live
            return "".join(f"{name} {count}\n" for name, count in sorted(counts.items()))
        if any("pg_roles" in argument for argument in command):
            return self.roles + "\n"
        if any(argument.startswith("SELECT count(*) FROM forecasts_") for argument in command):
            return f"{len(self.solcast) if self.solcast_count is None else self.solcast_count}\n"
        if "DROP DATABASE IF EXISTS pyracast WITH (FORCE)" in command:
            self.live = {}
        return ""

    def compress(self, source: Path) -> None:
        packed = gzip.compress(source.read_bytes())
        if self.gzip_damage == "truncated":
            packed = packed[: len(packed) // 2]
        elif self.gzip_damage == "corrupt":
            packed = b"PK" + packed[2:]
        elif self.gzip_damage == "empty":
            packed = b""
        source.with_name(source.name + ".gz").write_bytes(packed)
        source.unlink()

    def rabbitmq(self, command: list[str]) -> str:
        if "purge_queue" in command and not self.queues_refill:
            self.queues[command[-1]] = 0
        return "".join(f"{name}\t{count}\n" for name, count in sorted(self.queues.items()))

    def index(self, predicate: str) -> int:
        return next(
            position for position, call in enumerate(self.calls) if predicate in " ".join(call)
        )

    def destructive_calls(self) -> list[list[str]]:
        return [
            call
            for call in self.calls
            if "purge_queue" in call
            or "DROP DATABASE IF EXISTS pyracast WITH (FORCE)" in call
            or ("pg_restore" in call and "--no-owner" not in call)
        ]


@pytest.fixture(name="host")
def host_fixture(tmp_path: Path) -> Host:
    release = tmp_path / "releases" / RELEASE_DIRECTORY
    (release / "deploy").mkdir(parents=True)
    (release / "deploy/release.env").write_text(
        f"BACKEND_IMAGE={BACKEND_IMAGE}\nSITE_ADDRESS=example.com\n"
    )
    (release / "deploy/bootstrap.sql").write_text((ROOT / "deploy/bootstrap.sql").read_text())
    environment = tmp_path / "run"
    environment.mkdir()
    (environment / "runtime.env").write_text("PGUSER=pyracast_app\n")
    return Host(
        config=tmp_path / "host.json",
        release=release,
        bucket="private-backups",
        runtime_version="projects/example/secrets/runtime/versions/7",
        marker=tmp_path / "lib/release-blocked",
        lock=tmp_path / "lock/release.lock",
        state=tmp_path / "lib/reset",
        environment=environment,
    )


@pytest.fixture(name="commands")
def commands_fixture(host: Host, monkeypatch: pytest.MonkeyPatch) -> FakeCommands:
    fake = FakeCommands(host.environment)
    fake.release_run = host.marker.with_name("release-run")
    monkeypatch.setattr(subprocess, "run", fake)
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        reset_database, "importlib", SimpleNamespace(import_module=lambda _name: fake.locks)
    )
    return fake


@pytest.fixture(name="uploads")
def uploads_fixture(monkeypatch: pytest.MonkeyPatch) -> dict[str, bytes]:
    stored: dict[str, bytes] = {}

    def upload(bucket: str, name: str, archive: Path) -> None:
        assert bucket == "private-backups"
        stored[name] = archive.read_bytes()

    monkeypatch.setattr(reset_database, "upload_backup", upload)
    return stored


def prepared(host: Host, uploads: dict[str, bytes]) -> str:
    reset_database.prepare(host)
    return next(iter(uploads))


START_UNIT = [
    ["systemctl", "reset-failed", "pyracast.service"],
    ["systemctl", "start", "pyracast.service"],
]


def secrets_call(host: Host) -> list[str]:
    return [sys.executable, str(host.release / "deploy/runtime_secrets.py"), str(host.config)]


def full_start(commands: FakeCommands) -> int:
    return next(
        position
        for position, call in enumerate(commands.calls)
        if "up" in call and call[-1] == "180"
    )


def finish_release(commands: FakeCommands, host: Host) -> None:
    commands.live = {"accounts_tenant": 1, "django_migrations": 89}
    commands.running = APPLICATION | EDGE | SUPPORT
    host.marker.unlink()


def fail_release(commands: FakeCommands, host: Host) -> None:
    host.marker.touch()
    commands.running = set(SUPPORT)
