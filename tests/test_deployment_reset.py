import base64
import contextlib
import dataclasses
import gzip
import hashlib
import io
import json
import os
import re
import runpy
import shlex
import shutil
import signal
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import FrameType
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
from django.contrib.auth.models import User
from django.db import connection

from deploy import backup, release_record, reset_database
from deploy.reset_database import Host, RefusedError
from pyracast.accounts.models import Tenant
from pyracast.connections.models import ProviderAccount, SiteBinding
from pyracast.forecasts.models import CollectionJob, ForecastSnapshot
from pyracast.plants.models import Plant, PlantConfiguration
from pyracast.regions.models import Region
from tests.support.domain import plant_today
from tests.support.reset_host import (
    APPLICATION,
    BACKEND_IMAGE,
    BROKER_CASES,
    EDGE,
    HOLD_RECOVERY,
    REVISION,
    START_UNIT,
    SUPPORT,
    FakeCommands,
    arrange_broker,
    broker_step,
    fail_release,
    finish_release,
    full_start,
    moved_step,
    prepared,
    secrets_call,
)
from tests.support.reset_host import commands_fixture as commands_fixture
from tests.support.reset_host import host_fixture as host_fixture
from tests.support.reset_host import uploads_fixture as uploads_fixture

ROOT = Path(__file__).resolve().parents[1]
FOREIGN_OBJECT = "postgres/2026/11/16/20261116T220000Z-prerelease-0123456789abcdef.dump"
OTHER_OBJECT = "postgres/2026/11/17/20261117T220000Z-prerelease-0123456789abcdef.dump"
DEFERRED = (signal.SIGINT, signal.SIGTERM)


@pytest.fixture(autouse=True)
def restored_signal_handlers() -> Iterator[None]:
    """A failed start defers SIGINT and SIGTERM until main restores them; direct calls do not."""
    saved = [(number, signal.getsignal(number)) for number in DEFERRED]
    yield
    for number, handler in saved:
        signal.signal(number, handler)


def kept_archive(host: Host, name: str) -> Path:
    return host.state / name.rsplit("/", 1)[-1]


def solcast_object(name: str) -> str:
    return name.removesuffix(".dump") + ".solcast.jsonl.gz"


def kept_export(host: Host, name: str) -> Path:
    return kept_archive(host, solcast_object(name))


def saved_record(host: Host, name: str) -> dict[str, Any]:
    record: dict[str, Any] = json.loads(kept_archive(host, name).with_suffix(".json").read_text())
    return record


def test_prepare_blocks_drains_dumps_uploads_verifies_and_keeps_the_archive(
    host: Host,
    commands: FakeCommands,
    uploads: dict[str, bytes],
    capsys: pytest.CaptureFixture[str],
) -> None:
    name = prepared(host, uploads)
    output = capsys.readouterr().out
    assert re.fullmatch(r"postgres/\d{4}/\d\d/\d\d/\d{8}T\d{6}Z-prereset-[0-9a-f]{32}\.dump", name)
    archive = kept_archive(host, name)
    assert archive.read_bytes() == uploads[name]
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    assert host.marker.exists()
    assert commands.running == EDGE | SUPPORT
    stops = [call[call.index("stop") + 1 :] for call in commands.calls if "stop" in call]
    assert stops == [
        ["-t", "660", "dispatcher"],
        ["-t", "660", "worker", "background", "notifications"],
        ["-t", "100", "api", "web"],
    ]
    assert commands.calls.index(["sync", "-f", str(host.marker)]) < commands.index(" stop ")
    assert commands.index(" stop -t 100 api") < commands.index("pg_dump")
    listed = commands.calls[commands.index(" ps --services")]
    assert listed[-6:] == ["--status", "running", "--status", "restarting", "--status", "paused"]
    probe = commands.calls[commands.index("curl")]
    assert "--resolve" in probe
    assert "example.com:8443:127.0.0.1" in probe
    assert probe[-1] == "https://example.com:8443/health/ready/"
    for expected in (
        f"gs://private-backups/{name}",
        digest,
        str(archive),
        f"Release commit: {REVISION}\n",
        f"BACKEND_IMAGE={BACKEND_IMAGE}",
        "projects/example/secrets/runtime/versions/7",
        "accounts_tenant 2",
        "django_migrations 88",
        f"reset_database.py {host.config} reset --confirm {name}",
        f"reset_database.py {host.config} abort",
    ):
        assert expected in output


def test_prepare_refuses_while_a_release_is_blocked(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes]
) -> None:
    host.marker.parent.mkdir(parents=True)
    host.marker.touch()
    expected = f"release-blocked exists.* {re.escape(str(host.config))} abort;"
    with pytest.raises(RefusedError, match=expected):
        reset_database.prepare(host)
    assert not any("stop" in call for call in commands.calls)
    assert uploads == {}


def test_a_reset_sends_the_operator_to_ci_on_main_before_release(
    host: Host,
    commands: FakeCommands,
    uploads: dict[str, bytes],
    capsys: pytest.CaptureFixture[str],
) -> None:
    name = prepared(host, uploads)
    capsys.readouterr()

    reset_database.reset(host, name)

    output = capsys.readouterr().out
    assert "Next: redeploy main." in output
    assert 0 < output.index("run CI on main") < output.index("run Release on main")
    assert "The marker holds back its automatic Release; once that ends, run Release" in output
    assert (
        output.index("run Release on main")
        < output.index("Only if its advice names this command")
        < output.index(f"restore --confirm {name}")
    )


def test_prepare_refused_after_a_reset_names_the_restore_of_its_archive(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes]
) -> None:
    name = prepared(host, uploads)
    reset_database.reset(host, name)
    uploaded = dict(uploads)
    with pytest.raises(RefusedError, match=f"run .* restore --confirm {name};"):
        reset_database.prepare(host)
    assert uploads == uploaded


def test_prepare_refuses_when_the_site_is_not_ready(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes]
) -> None:
    commands.ready = False
    with pytest.raises(RefusedError, match="health/ready"):
        reset_database.prepare(host)
    assert not host.marker.exists()
    assert commands.running == APPLICATION | EDGE | SUPPORT


@pytest.mark.parametrize("subcommand", ["prepare", "abort", "reset", "restore"])
def test_every_subcommand_refuses_while_another_operation_holds_the_release_lock(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes], subcommand: str
) -> None:
    commands.lock_held = True
    host.marker.parent.mkdir(parents=True)
    if subcommand != "prepare":
        host.marker.touch()
    run: Callable[[], None] = {
        "prepare": lambda: reset_database.prepare(host),
        "abort": lambda: reset_database.abort(host),
        "reset": lambda: reset_database.reset(host, FOREIGN_OBJECT),
        "restore": lambda: reset_database.restore(host, FOREIGN_OBJECT),
    }[subcommand]
    with pytest.raises(RefusedError, match="release lock"):
        run()
    assert commands.calls == []
    assert host.marker.exists() == (subcommand != "prepare")


def test_prepare_dumps_nothing_while_an_application_container_keeps_running(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes]
) -> None:
    commands.stuck = {"worker"}
    with pytest.raises(RuntimeError, match="still run: worker"):
        reset_database.prepare(host)
    assert host.marker.exists()
    assert not any("pg_dump" in call for call in commands.calls)
    assert uploads == {}


def test_prepare_records_nothing_when_the_verification_restore_differs(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes]
) -> None:
    commands.verification_counts = {"accounts_tenant": 1, "django_migrations": 88}
    with pytest.raises(RuntimeError, match="accounts_tenant: expected 2, found 1"):
        reset_database.prepare(host)
    assert host.marker.exists()
    name = next(iter(uploads))
    with pytest.raises(RefusedError, match="not the pre-reset archive that prepare verified"):
        reset_database.reset(host, name)
    assert commands.destructive_calls() == []


def test_failed_verification_restore_removes_its_container_and_volume(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes]
) -> None:
    commands.fail = "--no-owner"
    with pytest.raises(subprocess.CalledProcessError):
        reset_database.prepare(host)
    assert commands.calls[-2][:3] == ["docker", "rm", "--force"]
    assert commands.calls[-1][:3] == ["docker", "volume", "rm"]
    start = next(call for call in commands.calls if call[:2] == ["docker", "run"])
    assert start[start.index("--network") + 1] == "none"


def test_verification_restore_waits_for_the_tcp_server(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes], monkeypatch: pytest.MonkeyPatch
) -> None:
    probes = 0
    answer = commands.__call__

    def slow_start(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        nonlocal probes
        if "pg_isready" in command:
            probes += 1
            return subprocess.CompletedProcess(command, 2 if probes < 3 else 0)
        return answer(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", slow_start)
    reset_database.prepare(host)
    assert probes == 3


def test_verification_restore_gives_up_when_the_throwaway_server_never_starts(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes], monkeypatch: pytest.MonkeyPatch
) -> None:
    answer = commands.__call__

    def never_ready(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        if "pg_isready" in command:
            return subprocess.CompletedProcess(command, 2)
        return answer(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", never_ready)
    with pytest.raises(RuntimeError, match="did not become ready"):
        reset_database.prepare(host)


def exported(path: Path) -> list[object]:
    return [json.loads(line) for line in gzip.decompress(path.read_bytes()).split(b"\n")[:-1]]


def test_prepare_exports_the_solcast_snapshots_beside_the_archive_and_abort_keeps_them(
    host: Host,
    commands: FakeCommands,
    uploads: dict[str, bytes],
    capsys: pytest.CaptureFixture[str],
) -> None:
    name = prepared(host, uploads)
    export = solcast_object(name)
    path = kept_export(host, name)
    assert exported(path) == commands.solcast
    assert list(uploads) == [name, export]
    assert uploads[export] == path.read_bytes()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    assert saved_record(host, name)["solcast"] == {"object": export, "sha256": digest, "rows": 2}
    copy = commands.calls[commands.index("COPY (")]
    assert copy[copy.index("exec") : copy.index("psql") + 1] == [
        "exec",
        "-T",
        "--env",
        "PGTZ=UTC",
        "postgres",
        "psql",
    ]
    assert commands.index("--no-owner") < commands.index("COPY (")
    assert commands.index("COPY (") < commands.index("SELECT count(*) FROM forecasts_")
    assert not path.with_suffix("").exists()
    output = capsys.readouterr().out
    for expected in (
        f"Solcast export: gs://private-backups/{export}",
        f"Solcast SHA-256: {digest}",
        "Solcast snapshots: 2",
        "Copy the archive and the Solcast export off the host",
    ):
        assert expected in output
    reset_database.abort(host)
    assert path.read_bytes() == uploads[export]


def test_prepare_records_an_empty_solcast_export_that_reset_accepts(
    host: Host,
    commands: FakeCommands,
    uploads: dict[str, bytes],
    capsys: pytest.CaptureFixture[str],
) -> None:
    commands.solcast = []
    name = prepared(host, uploads)
    path = kept_export(host, name)
    assert gzip.decompress(path.read_bytes()) == b""
    assert uploads[solcast_object(name)] == path.read_bytes()
    assert saved_record(host, name)["solcast"]["rows"] == 0
    assert "Solcast snapshots: 0" in capsys.readouterr().out
    reset_database.reset(host, name)
    assert commands.live == {}


@pytest.mark.parametrize(
    ("fault", "message"),
    [
        ("count-mismatch", "holds 2 snapshots; the database counts 3"),
        ("truncated", "is not gzip-compressed JSON lines"),
        ("corrupt", "is not gzip-compressed JSON lines"),
        ("empty", "is not gzip-compressed JSON lines"),
        ("not-an-object", "is not gzip-compressed JSON lines"),
    ],
)
def test_prepare_records_nothing_when_the_solcast_export_does_not_verify(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes], fault: str, message: str
) -> None:
    match fault:
        case "count-mismatch":
            commands.solcast_count = 3
        case "not-an-object":
            commands.solcast.append([13])
        case "empty":
            commands.solcast = []
            commands.gzip_damage = fault
        case _:
            commands.gzip_damage = fault
    with pytest.raises(RuntimeError, match=message):
        reset_database.prepare(host)
    name = next(iter(uploads))
    assert list(uploads) == [name]
    assert host.marker.exists()
    with pytest.raises(RefusedError, match="not the pre-reset archive that prepare verified"):
        reset_database.reset(host, name)
    assert commands.destructive_calls() == []


def test_prepare_records_nothing_when_the_bucket_reports_another_hash_for_the_export(
    host: Host, commands: FakeCommands, monkeypatch: pytest.MonkeyPatch
) -> None:
    stored: dict[str, bytes] = {}

    def urlopen(request: urllib.request.Request, **_kwargs: object) -> io.BytesIO:
        name = parse_qs(urlsplit(request.full_url).query)["name"][0]
        assert isinstance(request.data, io.BufferedReader)
        stored[name] = request.data.read()
        reported = stored[name] if name.endswith(".dump") else b"another object"
        digest = base64.b64encode(hashlib.md5(reported, usedforsecurity=False).digest()).decode()
        return io.BytesIO(json.dumps({"md5Hash": digest, "size": str(len(stored[name]))}).encode())

    monkeypatch.setattr(backup, "access_token", lambda: "private-token")
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    with pytest.raises(ValueError, match="checksum does not match"):
        reset_database.prepare(host)
    name = next(iter(stored))
    assert list(stored) == [name, solcast_object(name)]
    with pytest.raises(RefusedError, match="not the pre-reset archive that prepare verified"):
        reset_database.reset(host, name)
    assert commands.destructive_calls() == []


def test_abort_starts_the_previous_release_and_clears_the_marker(
    host: Host,
    commands: FakeCommands,
    uploads: dict[str, bytes],
    capsys: pytest.CaptureFixture[str],
) -> None:
    prepared(host, uploads)
    reset_database.abort(host)
    assert not host.marker.exists()
    assert commands.running == APPLICATION | EDGE | SUPPORT
    # The previous release renders its own secrets: the failed release may have changed them.
    secrets = commands.calls.index(secrets_call(host))
    check = commands.index("api pyracast migrate --check")
    assert secrets < check < full_start(commands)
    assert commands.calls[-3][:3] == ["sync", "-f", str(host.marker.parent)]
    assert "--retry" in commands.calls[-4]
    assert commands.calls[-2:] == START_UNIT
    assert not host.session.exists()
    assert "serves again" in capsys.readouterr().out


def test_abort_stops_the_application_again_and_keeps_the_marker_when_readiness_fails(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes]
) -> None:
    prepared(host, uploads)
    commands.ready = False
    with pytest.raises(RuntimeError, match="did not answer ok"):
        reset_database.abort(host)
    assert host.marker.exists()
    assert commands.running == EDGE | SUPPORT
    commands.ready = True
    reset_database.abort(host)
    assert not host.marker.exists()


def test_abort_refuses_when_the_release_cannot_serve_the_database(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes]
) -> None:
    host.marker.parent.mkdir(parents=True)
    host.marker.touch()
    commands.running = set(SUPPORT)
    commands.live = {}
    with pytest.raises(RefusedError, match="cannot serve database pyracast"):
        reset_database.abort(host)
    assert not any("up" in call and call[-1] == "180" for call in commands.calls)
    assert host.marker.exists()


def test_abort_requires_an_active_maintenance_marker(host: Host, commands: FakeCommands) -> None:
    with pytest.raises(RefusedError, match="only during maintenance"):
        reset_database.abort(host)
    assert commands.calls == []


@pytest.mark.parametrize("operation", ["abort", "restore"])
@pytest.mark.parametrize("failure", ["systemctl reset-failed", "systemctl start"])
def test_service_unit_failure_preserves_maintenance_for_retry(
    host: Host,
    commands: FakeCommands,
    uploads: dict[str, bytes],
    operation: str,
    failure: str,
) -> None:
    name = prepared(host, uploads)
    if operation == "restore":
        reset_database.reset(host, name)
    identity = host.marker.read_text()
    commands.fail = failure

    def action() -> None:
        if operation == "abort":
            reset_database.abort(host)
        else:
            reset_database.restore(host, name)

    with pytest.raises(reset_database.StartFailedError) as failed:
        action()
    assert isinstance(failed.value.failure, subprocess.CalledProcessError)
    assert host.marker.read_text() == identity
    assert reset_database.current_session(host) is not None
    assert commands.running == EDGE | SUPPORT
    commands.fail = None
    action()
    assert not host.marker.exists()
    assert not host.session.exists()
    assert commands.running == APPLICATION | EDGE | SUPPORT


def test_abort_refuses_once_the_database_was_replaced(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes]
) -> None:
    name = prepared(host, uploads)
    reset_database.reset(host, name)
    calls = len(commands.calls)
    changed = f"the database changed in this maintenance.* restore --confirm {name}"
    with pytest.raises(RefusedError, match=changed):
        reset_database.abort(host)
    assert only_reads(commands.calls[calls:])
    assert host.marker.exists()


def test_abort_stays_refused_when_the_drop_fails(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes]
) -> None:
    name = prepared(host, uploads)
    commands.fail = "DROP DATABASE"
    with pytest.raises(subprocess.CalledProcessError):
        reset_database.reset(host, name)
    assert commands.calls.index(["sync", "-f", str(host.session)]) < commands.index("DROP")
    commands.fail = None
    with pytest.raises(RefusedError, match=f"restore --confirm {name}"):
        reset_database.abort(host)


def test_abort_stays_refused_when_restored_counts_differ(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes]
) -> None:
    name = prepared(host, uploads)
    reset_database.reset(host, name)
    commands.restore_drops_a_table = True
    with pytest.raises(RuntimeError, match="row counts differ"):
        reset_database.restore(host, name)
    with pytest.raises(RefusedError, match=f"restore --confirm {name}"):
        reset_database.abort(host)
    assert commands.running == EDGE | SUPPORT


def test_abort_serves_the_new_database_after_a_successful_reset_release(
    host: Host,
    commands: FakeCommands,
    uploads: dict[str, bytes],
    capsys: pytest.CaptureFixture[str],
) -> None:
    name = prepared(host, uploads)
    reset_database.reset(host, name)
    finish_release(commands, host)
    fail_release(commands, host)
    reset_database.abort(host)
    assert commands.live == {"accounts_tenant": 1, "django_migrations": 89}
    assert commands.running == APPLICATION | EDGE | SUPPORT
    assert not host.marker.exists()
    assert "restore --confirm" not in capsys.readouterr().err
    reset_database.prepare(host)
    earlier = f"Earlier archives in {host.state}: {kept_archive(host, name).name}."
    assert earlier in capsys.readouterr().out
    with pytest.raises(RefusedError, match="not the pre-reset archive that prepare verified"):
        reset_database.reset(host, name)
    assert commands.live == {"accounts_tenant": 1, "django_migrations": 89}


def test_abort_writes_runtime_secrets_and_rearms_the_unit_after_a_host_restart(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes]
) -> None:
    prepared(host, uploads)
    (host.environment / "runtime.env").unlink()
    reset_database.abort(host)
    secrets = commands.calls.index(secrets_call(host))
    assert secrets < commands.index("up --detach --wait --wait-timeout 180")
    assert commands.calls[-2:] == START_UNIT
    assert not host.marker.exists()


def test_reset_and_restore_write_the_runtime_secrets_after_a_host_restart(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes]
) -> None:
    name = prepared(host, uploads)
    (host.environment / "runtime.env").unlink()
    reset_database.reset(host, name)
    first = len(commands.calls)
    assert commands.calls.index(secrets_call(host)) < commands.index(" up --detach")
    fail_release(commands, host)
    reset_database.restore(host, name)
    restored = commands.calls[first:]
    assert restored.index(secrets_call(host)) < next(
        position for position, call in enumerate(restored) if "up" in call
    )
    assert commands.calls[-2:] == START_UNIT
    assert not host.marker.exists()


def test_a_retried_abort_after_a_host_restart_starts_the_unit(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes]
) -> None:
    prepared(host, uploads)
    (host.environment / "runtime.env").unlink()
    commands.ready = False
    with pytest.raises(RuntimeError, match="did not answer ok"):
        reset_database.abort(host)
    assert not any("systemctl" in call for call in commands.calls)
    commands.ready = True
    reset_database.abort(host)
    assert commands.calls[-2:] == START_UNIT
    assert not host.marker.exists()


@pytest.mark.django_db
@pytest.mark.parametrize(("role", "readable"), [("pg_read_all_data", True), ("pg_monitor", False)])
def test_runtime_table_privilege_check_uses_each_tables_schema(role: str, readable: bool) -> None:
    query = re.search(
        r"SELECT FROM pg_tables WHERE schemaname = 'public'\s+"
        r"AND NOT has_table_privilege\(.+?'SELECT'\)",
        reset_database.ROLE_CHECK_SQL,
        re.DOTALL,
    )
    assert query is not None
    statement = query[0].replace("%", "%%").replace("'pyracast_app'", "%s")
    with connection.cursor() as cursor:
        cursor.execute(statement, [role])
        missing = cursor.fetchall()
    assert (missing == []) is readable


@pytest.mark.django_db
def test_solcast_export_copies_each_solcast_snapshot_with_its_job_binding_and_plants() -> None:
    creator = User.objects.create(username="exporter")
    tenant = Tenant.objects.create(name="Export tenant")
    collected = datetime(2026, 11, 9, 13, tzinfo=UTC)
    payload = {
        "forecasts": [{"period": "PT30M", "pv_estimate": 0.5}],
        "note": 'quote " backslash \\ newline \n tab \t separators \x01\x02 '
        + chr(0x15F)
        + chr(0x2028),
    }
    intervals = [{"start": "2026-11-09T12:30:00+00:00", "power_kw": 0.5}]
    snapshots: list[ForecastSnapshot] = []
    plants: list[Plant] = []
    for provider, key, latitude in (("solcast", "encrypted:v1:fixture", 40), ("fixture", "", 41)):
        region = Region.objects.create(
            tenant=tenant,
            name=provider,
            latitude=latitude,
            longitude=29,
            timezone="Europe/Istanbul",
        )
        account = ProviderAccount.objects.create(
            provider=provider, external_account_id=provider, encrypted_api_key=key
        )
        binding = SiteBinding.objects.create(
            region=region,
            region_revision=1,
            provider_account=account,
            site_id=f"{provider}-site",
            capacity_kw=1000,
            azimuth_degrees=180,
            losses_percent=7,
            latitude=latitude,
            longitude=29,
            timezone="Europe/Istanbul",
        )
        plants.append(Plant.objects.create(region=region, name=provider))
        PlantConfiguration.objects.create(
            production_start=plant_today(),
            plant=plants[-1],
            region=region,
            binding=binding,
            region_revision=binding.region_revision,
            latitude=binding.latitude,
            longitude=binding.longitude,
            timezone=binding.timezone,
            revision=1,
            created_by=creator,
        )
        for endpoint in ("forecasts", "scaled_forecasts"):
            job = CollectionJob.objects.create(
                binding=binding,
                endpoint=endpoint,
                scheduled_for=collected,
                target_date=collected.date(),
                available_at=collected,
            )
            snapshots.append(
                ForecastSnapshot.objects.create(
                    job=job,
                    binding=binding,
                    raw_payload=payload,
                    normalized_intervals=intervals,
                    collected_at=collected,
                    issued_at=collected if endpoint == "forecasts" else None,
                    source_kind="forecast",
                    coverage_start=collected,
                    coverage_end=collected + timedelta(days=3),
                    available_at=collected + timedelta(minutes=1)
                    if endpoint == "forecasts"
                    else None,
                )
            )
    selection = reset_database.SOLCAST_COUNT_SQL.removeprefix("SELECT count(*) ")
    assert f"binding {selection}) e ORDER BY e.id)" in reset_database.SOLCAST_EXPORT_SQL
    with connection.cursor() as cursor:
        cursor.execute(reset_database.SOLCAST_COUNT_SQL)
        assert cursor.fetchone() == (2,)
        with cursor.cursor.copy(reset_database.SOLCAST_EXPORT_SQL) as copy:
            output = b"".join(copy)
    rows = [json.loads(line) for line in output.split(b"\n")[:-1]]
    assert output.count(b"\n") == 2
    sites = [row.pop("binding") for row in rows]
    jobs = [row.pop("job") for row in rows]
    columns = {field.attname for field in CollectionJob._meta.concrete_fields}
    for job, snapshot in zip(jobs, snapshots[:2], strict=True):
        assert set(job) == columns
        assert job["id"] == snapshot.job_id
        assert {key: job[key] for key in ("scheduled_for", "target_date", "status")} == {
            "scheduled_for": "2026-11-09T13:00:00+00:00",
            "target_date": "2026-11-09",
            "status": "pending",
        }
    assert rows == [
        {
            "id": snapshots[0].pk,
            "provider": "solcast",
            "source_kind": "forecast",
            "endpoint": "forecasts",
            "issued_at": "2026-11-09T13:00:00+00:00",
            "collected_at": "2026-11-09T13:00:00+00:00",
            "available_at": "2026-11-09T13:01:00+00:00",
            "coverage_start": "2026-11-09T13:00:00+00:00",
            "coverage_end": "2026-11-12T13:00:00+00:00",
            "raw_payload": payload,
            "normalized_intervals": intervals,
            "plant_ids": [plants[0].pk],
        },
        {
            "id": snapshots[1].pk,
            "provider": "solcast",
            "source_kind": "forecast",
            "endpoint": "scaled_forecasts",
            "issued_at": None,
            "collected_at": "2026-11-09T13:00:00+00:00",
            "available_at": None,
            "coverage_start": "2026-11-09T13:00:00+00:00",
            "coverage_end": "2026-11-12T13:00:00+00:00",
            "raw_payload": payload,
            "normalized_intervals": intervals,
            "plant_ids": [plants[0].pk],
        },
    ]
    binding = snapshots[0].binding
    for site in sites:
        assert {key: site[key] for key in ("id", "region_id", "provider_account_id")} == {
            "id": binding.pk,
            "region_id": binding.region_id,
            "provider_account_id": binding.provider_account_id,
        }
        assert {
            key: site[key]
            for key in (
                "site_id",
                "capacity_kw",
                "dc_capacity_kw",
                "power_basis",
                "azimuth_degrees",
                "losses_percent",
                "installation_date",
                "latitude",
                "longitude",
                "timezone",
            )
        } == {
            "site_id": "solcast-site",
            "capacity_kw": 1000,
            "dc_capacity_kw": None,
            "power_basis": "ac",
            "azimuth_degrees": 180,
            "losses_percent": 7,
            "installation_date": None,
            "latitude": 40,
            "longitude": 29,
            "timezone": "Europe/Istanbul",
        }


def test_reset_purges_every_queue_recreates_the_database_and_checks_both_roles(
    host: Host,
    commands: FakeCommands,
    uploads: dict[str, bytes],
    capsys: pytest.CaptureFixture[str],
) -> None:
    name = prepared(host, uploads)
    reset_database.reset(host, name)
    assert commands.queues == {"default": 0, "default.DQ": 0, "notifications.XQ": 0}
    purged = [call[-1] for call in commands.calls if "purge_queue" in call]
    assert purged == ["default", "default.DQ", "notifications.XQ"]
    recreate = commands.calls[commands.index("DROP DATABASE")]
    assert recreate[recreate.index("-d") + 1] == "postgres"
    assert recreate[-4:] == [
        "-c",
        "DROP DATABASE IF EXISTS pyracast WITH (FORCE)",
        "-c",
        "CREATE DATABASE pyracast",
    ]
    assert commands.index("purge_queue") < commands.index("DROP DATABASE")
    assert (ROOT / "deploy/bootstrap.sql").read_text() in commands.inputs
    applied = commands.calls[commands.index("--single-transaction")]
    assert applied[applied.index("-d") + 1] == "pyracast"
    assert reset_database.ROLE_CHECK_SQL in commands.inputs
    connect = commands.calls[commands.index("run --rm --no-deps api")]
    assert connect[-1] == reset_database.CONNECT_CHECK
    assert commands.live == {}
    assert host.marker.exists()
    output = capsys.readouterr().out
    assert f"reset_database.py {host.config} restore --confirm {name}" in output
    assert "Release" in output
    reset_database.reset(host, name)
    assert commands.calls.count(recreate) == 2


@pytest.mark.parametrize(
    "condition",
    [
        "unknown-object",
        "invalid-object",
        "missing-archive",
        "changed-archive",
        "no-marker",
        "application-running",
        "missing-roles",
        "same-basename-elsewhere",
        "earlier-maintenance",
        "record-without-prepare",
        "missing-record",
    ],
)
def test_reset_refuses_before_any_destructive_step(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes], condition: str
) -> None:
    name = prepared(host, uploads)
    match condition:
        case "unknown-object":
            name = FOREIGN_OBJECT
        case "same-basename-elsewhere":
            name = "postgres/elsewhere/" + kept_archive(host, name).name
        case "earlier-maintenance":
            reset_database.abort(host)
            fail_release(commands, host)
        case "record-without-prepare":
            host.session.unlink()
        case "missing-record":
            kept_archive(host, name).with_suffix(".json").unlink()
        case "invalid-object":
            name = "backups/database.dump"
        case "missing-archive":
            kept_archive(host, name).unlink()
        case "changed-archive":
            kept_archive(host, name).write_bytes(b"tampered")
        case "no-marker":
            host.marker.unlink()
        case "application-running":
            commands.running.add("worker")
        case "missing-roles":
            commands.roles = "1"
    with pytest.raises(RefusedError):
        reset_database.reset(host, name)
    assert commands.destructive_calls() == []


def test_reset_stops_before_dropping_when_a_queue_keeps_messages(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes]
) -> None:
    name = prepared(host, uploads)
    commands.queues_refill = True
    with pytest.raises(RuntimeError, match="default: 3"):
        reset_database.reset(host, name)
    assert not any("DROP DATABASE" in " ".join(call) for call in commands.calls)


@pytest.mark.parametrize("operation", ["reset", "restore"])
@pytest.mark.parametrize("condition", ["missing-export", "changed-export", "record-without-export"])
def test_reset_and_restore_refuse_a_pre_reset_archive_without_its_verified_solcast_export(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes], operation: str, condition: str
) -> None:
    name = prepared(host, uploads)
    match condition:
        case "missing-export":
            kept_export(host, name).unlink(missing_ok=True)
        case "changed-export":
            kept_export(host, name).write_bytes(b"tampered")
        case _:
            record = saved_record(host, name)
            record.pop("solcast", None)
            kept_archive(host, name).with_suffix(".json").write_text(json.dumps(record))
    run = reset_database.reset if operation == "reset" else reset_database.restore
    with pytest.raises(RefusedError, match="Solcast export"):
        run(host, name)
    assert commands.destructive_calls() == []
    assert host.marker.exists()


def test_restore_brings_back_the_kept_archive_with_owners_and_starts_the_previous_release(
    host: Host,
    commands: FakeCommands,
    uploads: dict[str, bytes],
    capsys: pytest.CaptureFixture[str],
) -> None:
    before = dict(commands.live)
    name = prepared(host, uploads)
    reset_database.reset(host, name)
    commands.queues["default"] = 5
    reset_database.restore(host, name)
    assert commands.live == before
    assert commands.queues["default"] == 0
    restore = next(
        call for call in commands.calls if "pg_restore" in call and "--no-owner" not in call
    )
    assert "--no-acl" not in restore
    assert {"--exit-on-error", "--single-transaction"} <= set(restore)
    restored = commands.calls.index(restore)
    assert commands.index("DROP DATABASE") < restored
    later = [" ".join(call) for call in commands.calls[restored:]]
    order = [
        next(position for position, call in enumerate(later) if predicate in call)
        for predicate in (
            "pyracast_reset_probe",
            reset_database.CONNECT_CHECK,
            "up --detach --wait --wait-timeout 180",
        )
    ]
    assert order == sorted(order)
    assert order[0] > 0
    served = commands.index("--env PGUSER=postgres api pyracast migrate --check")
    assert commands.index("DROP DATABASE") < served < restored
    assert not host.marker.exists()
    assert not host.session.exists()
    assert commands.running == APPLICATION | EDGE | SUPPORT
    assert "serves again" in capsys.readouterr().out
    calls = len(commands.calls)
    with pytest.raises(RefusedError, match="only during maintenance"):
        reset_database.abort(host)
    assert len(commands.calls) == calls


def test_restore_converges_provisioning_over_the_privileges_the_archive_brought_back(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes]
) -> None:
    name = prepared(host, uploads)
    reset_database.reset(host, name)
    calls = len(commands.calls)

    reset_database.restore(host, name)

    later = commands.calls[calls:]
    restored = next(
        position
        for position, call in enumerate(later)
        if "pg_restore" in call and "--no-owner" not in call
    )
    checked = next(
        position for position, call in enumerate(later) if call[-1] == reset_database.ROLE_CHECK_SQL
    )
    bootstrap = (ROOT / "deploy/bootstrap.sql").read_text()
    converged = [
        position
        for position, call in enumerate(later[restored:checked], restored)
        if call[-1] == bootstrap
    ]
    assert len(converged) == 1
    assert "--single-transaction" in later[converged[0]]


def test_restore_keeps_the_site_stopped_when_restored_counts_differ(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes]
) -> None:
    name = prepared(host, uploads)
    commands.restore_drops_a_table = True
    with pytest.raises(RuntimeError, match="django_migrations: expected 88, found None"):
        reset_database.restore(host, name)
    assert host.marker.exists()
    assert commands.running == EDGE | SUPPORT


def test_restore_refuses_another_object_once_reset_replaced_the_database(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes]
) -> None:
    name = prepared(host, uploads)
    reset_database.reset(host, name)
    calls = len(commands.calls)
    changed = f"the database changed in this maintenance; only {name} holds the data"
    with pytest.raises(RefusedError, match=changed):
        reset_database.restore(host, FOREIGN_OBJECT)
    assert commands.destructive_calls()[-1][-1] == "CREATE DATABASE pyracast"
    assert not any("pg_restore" in call for call in commands.calls[calls:])


def test_restore_refuses_a_kept_archive_recorded_for_another_object(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes]
) -> None:
    name = prepared(host, uploads)
    other = "postgres/elsewhere/" + kept_archive(host, name).name
    with pytest.raises(RefusedError, match=f"is {name}, not {other}"):
        reset_database.restore(host, other)
    assert commands.destructive_calls() == []


def test_restore_refuses_an_archive_without_applied_migrations(
    host: Host, commands: FakeCommands, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_bucket(monkeypatch, {FOREIGN_OBJECT: json.dumps({}).encode()})
    host.marker.parent.mkdir(parents=True)
    fail_release(commands, host)
    with pytest.raises(RefusedError, match="holds no applied migration"):
        reset_database.restore(host, FOREIGN_OBJECT)
    assert commands.destructive_calls() == []
    assert host.marker.exists()


def test_restore_refuses_an_archive_the_release_cannot_serve_before_it_changes_anything(
    host: Host,
    commands: FakeCommands,
    uploads: dict[str, bytes],
    capsys: pytest.CaptureFixture[str],
) -> None:
    name = prepared(host, uploads)
    session = host.session.read_bytes()
    live = dict(commands.live)
    commands.unservable = True

    with pytest.raises(RefusedError, match=f"cannot serve {name}: migrate --check"):
        reset_database.restore(host, name)

    assert capsys.readouterr().err == "the ledger is not served\n"
    assert commands.destructive_calls() == []
    assert commands.live == live
    assert host.marker.exists()
    assert host.session.read_bytes() == session
    commands.unservable = False
    reset_database.abort(host)
    assert commands.running == APPLICATION | EDGE | SUPPORT


@pytest.mark.parametrize("subcommand", ["prepare", "reset", "restore"])
def test_a_command_that_dumps_or_replaces_the_database_refuses_while_a_one_off_runs(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes], subcommand: str
) -> None:
    name = FOREIGN_OBJECT if subcommand == "prepare" else prepared(host, uploads)
    commands.one_off_running = True
    calls = len(commands.calls)

    with pytest.raises(RefusedError, match="A one-off command still runs"):
        run_command(host, subcommand, name)

    assert commands.calls[calls:] == []


@pytest.mark.parametrize("subcommand", ["prepare", "reset", "restore"])
def test_a_command_that_dumps_or_replaces_the_database_refuses_an_orphaned_one_off(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes], subcommand: str
) -> None:
    name = FOREIGN_OBJECT if subcommand == "prepare" else prepared(host, uploads)
    commands.listed_one_offs = "pyracast-rehearsal-01-probe true\npyracast-api-run-01 \n"
    calls = len(commands.calls)

    with pytest.raises(RefusedError, match="container still runs: pyracast-api-run-01"):
        run_command(host, subcommand, name)

    assert only_reads(commands.calls[calls:])


def test_a_rehearsal_probe_does_not_block_a_reset(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes]
) -> None:
    name = prepared(host, uploads)
    commands.listed_one_offs = "pyracast-rehearsal-01-probe true\n"

    reset_database.reset(host, name)

    assert commands.live == {}


def test_a_restore_check_that_never_answers_leaves_no_probe_behind(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes]
) -> None:
    name = prepared(host, uploads)
    commands.hung = "migrate --check"

    with pytest.raises(subprocess.TimeoutExpired):
        reset_database.restore(host, name)

    probe = next(call for call in commands.calls if "--check" in call)
    container = probe[probe.index("--name") + 1]
    assert ["docker", "rm", "--force", container] in commands.calls
    assert commands.destructive_calls() == []


@pytest.mark.parametrize("case", BROKER_CASES)
@pytest.mark.parametrize("subcommand", ["abort", "reset", "restore"])
def test_no_command_starts_the_broker_unless_its_own_image_last_opened_the_data(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes], subcommand: str, case: str
) -> None:
    name = prepared(host, uploads)
    arrange_broker(case, host, commands)
    calls = len(commands.calls)

    with pytest.raises(RefusedError) as refused:
        run_command(host, subcommand, name)

    assert str(refused.value) == broker_step(case, host, claimed=False)
    assert only_reads(commands.calls[calls:])


def test_an_interrupted_restore_whose_session_was_not_replaced_still_refuses_abort(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes]
) -> None:
    name = prepared(host, uploads)
    session = reset_database.current_session(host)
    assert session is not None
    reset_database.save_session(host, dataclasses.replace(session, restoring=True))

    with pytest.raises(RefusedError, match=f"restore --confirm {name}"):
        reset_database.abort(host)
    with pytest.raises(RefusedError, match=f"only {name} holds the data"):
        reset_database.restore(host, FOREIGN_OBJECT)


def fake_bucket(
    monkeypatch: pytest.MonkeyPatch, objects: dict[str, bytes], *, md5: str | None = None
) -> None:
    prefix = "https://storage.googleapis.com/storage/v1/b/private-backups/o/"

    def urlopen(request: urllib.request.Request, **_kwargs: object) -> io.BytesIO:
        assert request.get_header("Authorization") == "Bearer private-token"
        assert request.full_url.startswith(prefix)
        encoded, media, _ = request.full_url.removeprefix(prefix).partition("?alt=media")
        assert "/" not in encoded
        name = unquote(encoded)
        if name not in objects:
            raise urllib.error.URLError(f"{name} not found")
        content = objects[name]
        if media:
            return io.BytesIO(content)
        digest = base64.b64encode(hashlib.md5(content, usedforsecurity=False).digest()).decode()
        reported = {"md5Hash": md5 or digest, "size": str(len(content))}
        return io.BytesIO(json.dumps(reported).encode())

    monkeypatch.setattr(reset_database, "access_token", lambda: "private-token")
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)


def test_restore_downloads_and_verifies_an_archive_this_host_did_not_prepare(
    host: Host, commands: FakeCommands, monkeypatch: pytest.MonkeyPatch
) -> None:
    archived = {"accounts_tenant": 4, "django_migrations": 87}
    fake_bucket(monkeypatch, {FOREIGN_OBJECT: json.dumps(archived).encode()})
    host.marker.parent.mkdir(parents=True)
    host.marker.touch()
    commands.running = set(SUPPORT)
    reset_database.restore(host, FOREIGN_OBJECT)
    assert commands.throwaway == archived
    assert commands.live == archived
    assert kept_archive(host, FOREIGN_OBJECT).is_file()
    assert not host.marker.exists()


def test_restore_fetches_a_pre_reset_archive_with_its_solcast_export_when_the_host_lost_them(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes], monkeypatch: pytest.MonkeyPatch
) -> None:
    before = dict(commands.live)
    name = prepared(host, uploads)
    reset_database.reset(host, name)
    shutil.rmtree(host.state)
    fake_bucket(monkeypatch, uploads)
    reset_database.restore(host, name)
    export = solcast_object(name)
    assert kept_export(host, name).read_bytes() == uploads[export]
    assert saved_record(host, name)["solcast"] == {
        "object": export,
        "sha256": hashlib.sha256(uploads[export]).hexdigest(),
        "rows": 2,
    }
    counted = [call for call in commands.calls if reset_database.SOLCAST_COUNT_SQL in call]
    assert counted[-1][:2] == ["docker", "exec"]
    assert commands.live == before
    assert not host.marker.exists()


@pytest.mark.parametrize(
    ("fault", "error", "message"),
    [
        ("count-mismatch", RuntimeError, "holds 2 snapshots; the database counts 3"),
        ("corrupt-export", RuntimeError, "is not gzip-compressed JSON lines"),
        ("missing-export", urllib.error.URLError, r"\.solcast\.jsonl\.gz not found"),
    ],
)
def test_restore_of_a_fetched_pre_reset_archive_stops_unless_its_solcast_export_verifies(
    host: Host,
    commands: FakeCommands,
    uploads: dict[str, bytes],
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
    error: type[Exception],
    message: str,
) -> None:
    name = prepared(host, uploads)
    reset_database.reset(host, name)
    shutil.rmtree(host.state)
    objects = dict(uploads)
    match fault:
        case "count-mismatch":
            commands.solcast_count = 3
        case "corrupt-export":
            objects[solcast_object(name)] = b"not gzip"
        case _:
            del objects[solcast_object(name)]
    fake_bucket(monkeypatch, objects)
    destroyed = len(commands.destructive_calls())
    with pytest.raises(error, match=message):
        reset_database.restore(host, name)
    assert len(commands.destructive_calls()) == destroyed
    assert not kept_archive(host, name).with_suffix(".json").exists()
    assert host.marker.exists()


def test_restore_refuses_a_download_that_differs_from_the_bucket_checksum(
    host: Host, commands: FakeCommands, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_bucket(monkeypatch, {FOREIGN_OBJECT: b"{}"}, md5="invalid")
    host.marker.parent.mkdir(parents=True)
    host.marker.touch()
    commands.running = set(SUPPORT)
    with pytest.raises(RefusedError, match="checksum"):
        reset_database.restore(host, FOREIGN_OBJECT)
    assert not kept_archive(host, FOREIGN_OBJECT).exists()
    assert commands.destructive_calls() == []
    assert host.marker.exists()


def test_host_configuration_selects_the_production_paths(tmp_path: Path) -> None:
    config = tmp_path / "host.json"
    config.write_text(
        json.dumps({"backup_bucket": "private-backups", "runtime_secret_version": "versions/7"})
    )
    host = reset_database.load_host(config)
    assert host.release == Path("/opt/pyracast/current")
    assert host.marker == Path("/var/lib/pyracast/release-blocked")
    assert host.state == Path("/var/lib/pyracast/reset")
    config.write_text(json.dumps({"backup_bucket": "Invalid Bucket"}))
    with pytest.raises(ValueError, match="bucket"):
        reset_database.load_host(config)
    assert reset_database.main([str(config), "abort"]) == 2
    assert reset_database.main([str(tmp_path / "missing.json"), "abort"]) == 2


def test_command_line_reports_refusals_failures_and_the_next_step(
    host: Host,
    commands: FakeCommands,
    uploads: dict[str, bytes],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(reset_database, "load_host", lambda _path: host)
    config = str(host.config)
    with pytest.raises(SystemExit) as missing:
        reset_database.main([config, "reset"])
    assert missing.value.code == 2
    capsys.readouterr()
    commands.fail = "pg_dump"
    assert reset_database.main([config, "prepare"]) == 1
    error = capsys.readouterr().err
    assert "prepare failed" in error
    assert "fixture failure detail" in error
    assert f"reset_database.py {config} abort" in error
    assert reset_database.main([config, "prepare"]) == 2
    assert "Refused:" in capsys.readouterr().err
    commands.fail = None
    assert reset_database.main([config, "abort"]) == 0
    assert reset_database.main([config, "prepare"]) == 0
    name = next(iter(uploads))
    assert reset_database.main([config, "reset", "--confirm", name]) == 0
    assert reset_database.main([config, "restore", "--confirm", name]) == 0
    assert not host.marker.exists()
    capsys.readouterr()
    host.marker.touch()
    commands.running = set(SUPPORT)
    commands.ready = False
    assert reset_database.main([config, "restore", "--confirm", name]) == 1
    error = capsys.readouterr().err
    assert "restore failed: The release started, but /health/ready/ did not answer ok." in error
    assert f"reset_database.py {config} restore --confirm {name} again" in error
    assert commands.running == EDGE | SUPPORT
    commands.ready = True
    assert reset_database.main([config, "restore", "--confirm", name]) == 0
    assert not host.marker.exists()


CLEANUP_HEADER = "Writing the maintenance marker back and stopping the application again"
ORDERED_STOPS = [["dispatcher"], ["worker", "background", "notifications"], ["api", "web"]]
STOP_POINTS = {
    "dispatcher stop": "dispatcher",
    "consumer stop": "worker, background, notifications",
    "ingress stop": "api, web",
}
STOP_SUMMARY = "Stop commands in the installer's order: "
ARRIVED = "{} arrived after the start failed; every cleanup step was still attempted."
STOP_OUTCOMES = {
    "error": "failed",
    "failure": "failed",
    "sigint failure": "failed",
    "interrupt": "interrupted",
}
FAULT_POINTS: dict[str, Callable[[list[str], Host], bool]] = {
    "start": lambda call, _host: "up" in call and call[-1] == "180",
    "readiness": lambda call, _host: call[0] == "curl",
    "unit": lambda call, _host: call[:2] == ["systemctl", "start"],
    "marker sync": lambda call, host: call == ["sync", "-f", str(host.marker)],
    "ingress stop": lambda call, _host: "stop" in call and "web" in call,
    "dispatcher stop": lambda call, _host: "stop" in call and "dispatcher" in call,
    "consumer stop": lambda call, _host: "stop" in call and "worker" in call,
    "status": lambda call, _host: "ps" in call,
}


def stop_calls(calls: list[list[str]]) -> list[list[str]]:
    return [call[call.index("stop") + 3 :] for call in calls if "stop" in call]


def stop_summary(faults: dict[str, str]) -> str:
    groups = (
        f"{names} {STOP_OUTCOMES.get(faults.get(point, ''), 'done')}"
        for point, names in STOP_POINTS.items()
    )
    return STOP_SUMMARY + "; ".join(groups) + "."


def inject_faults(
    monkeypatch: pytest.MonkeyPatch, host: Host, commands: FakeCommands, faults: dict[str, str]
) -> list[list[str]]:
    """Arms each fault at its point once the release start begins; returns every command tried.

    "error" fails before the command or file operation runs, "interrupt", "failure" (non-zero
    exit with captured stderr), "timeout" (killed at its timeout with captured stderr bytes, not
    valid UTF-8) and "sigint failure" (a real SIGINT reaches the tool, then the command fails as a
    terminal Ctrl-C makes it) after the command ran, and "stuck" lets the worker survive its stop.
    """
    attempted: list[list[str]] = []
    started = [False]

    def kind(point: str) -> str | None:
        return faults.get(point) if started[0] else None

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        attempted.append(command)
        started[0] = started[0] or FAULT_POINTS["start"](command, host)
        point = next((name for name, hit in FAULT_POINTS.items() if hit(command, host)), "")
        fault = kind(point)
        if fault == "error":
            raise OSError(5, "Input/output error")
        if fault == "stuck":
            commands.stuck = {"worker"}
        result = commands(command, **kwargs)
        if fault == "interrupt":
            raise KeyboardInterrupt
        if fault == "sigint failure":
            signal.raise_signal(signal.SIGINT)
            fault = "failure"
        if fault == "failure":
            raise subprocess.CalledProcessError(1, command, "", f"{point} failure detail")
        if fault == "timeout":
            detail = f"{point} failure detail ".encode() + b"\xff"
            raise subprocess.TimeoutExpired(command, kwargs["timeout"], b"", detail)
        return result

    def file_fault(point: str) -> None:
        if kind(point) == "error":
            raise OSError(5, "Input/output error")
        if kind(point) == "interrupt":
            raise KeyboardInterrupt

    write_text, read_text = Path.write_text, Path.read_text

    def guarded_write(path: Path, data: str, *args: Any, **kwargs: Any) -> int:
        if path == host.marker.with_name(host.marker.name + ".next"):
            file_fault("marker write")
        return write_text(path, data, *args, **kwargs)

    def guarded_read(path: Path, *args: Any, **kwargs: Any) -> str:
        if path == host.marker:
            file_fault("marker read")
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(Path, "write_text", guarded_write)
    monkeypatch.setattr(Path, "read_text", guarded_read)
    return attempted


@pytest.mark.parametrize(
    ("operation", "faults", "marker", "running", "code"),
    [
        pytest.param("abort", {"start": "error"}, "held", set(), 1, id="start-error"),
        pytest.param("abort", {"start": "interrupt"}, "held", set(), 130, id="start-interrupt"),
        pytest.param("abort", {"readiness": "error"}, "held", set(), 1, id="readiness-error"),
        pytest.param(
            "abort", {"readiness": "interrupt"}, "held", set(), 130, id="readiness-interrupt"
        ),
        pytest.param(
            "abort",
            {"readiness": "error", "marker write": "error"},
            "held",
            set(),
            1,
            id="marker-write-error-before-removal",
        ),
        pytest.param(
            "abort",
            {"unit": "failure", "marker write": "error"},
            "missing",
            set(),
            1,
            id="marker-write-error",
        ),
        pytest.param(
            "abort",
            {"unit": "failure", "marker write": "interrupt"},
            "missing",
            set(),
            130,
            id="marker-write-interrupt",
        ),
        pytest.param(
            "abort",
            {"unit": "failure", "marker sync": "error"},
            "held",
            set(),
            1,
            id="marker-sync-error",
        ),
        pytest.param(
            "abort",
            {"unit": "failure", "marker sync": "interrupt"},
            "held",
            set(),
            130,
            id="marker-sync-interrupt",
        ),
        pytest.param(
            "abort",
            {"unit": "failure", "ingress stop": "error"},
            "held",
            {"api", "web"},
            1,
            id="shutdown-error",
        ),
        pytest.param(
            "abort",
            {"readiness": "interrupt", "ingress stop": "interrupt"},
            "held",
            set(),
            130,
            id="shutdown-interrupt-after-readiness-interrupt",
        ),
        pytest.param(
            "abort",
            {"unit": "failure", "dispatcher stop": "error"},
            "held",
            {"dispatcher"},
            1,
            id="dispatcher-stop-error",
        ),
        pytest.param(
            "abort",
            {
                "unit": "failure",
                "ingress stop": "error",
                "dispatcher stop": "error",
                "consumer stop": "error",
            },
            "held",
            APPLICATION,
            1,
            id="every-stop-error",
        ),
        pytest.param(
            "abort",
            {"unit": "failure", "marker write": "error", "ingress stop": "failure"},
            "missing",
            set(),
            1,
            id="ingress-stop-failure-without-marker",
        ),
        pytest.param(
            "abort",
            {"unit": "failure", "marker write": "error", "ingress stop": "sigint failure"},
            "missing",
            set(),
            130,
            id="sigint-failing-the-ingress-stop-without-marker",
        ),
        pytest.param(
            "abort", {"unit": "failure", "status": "error"}, "held", None, 1, id="status-error"
        ),
        pytest.param(
            "abort",
            {"unit": "failure", "status": "interrupt"},
            "held",
            None,
            130,
            id="status-interrupt",
        ),
        pytest.param(
            "abort", {"unit": "failure", "status": "timeout"}, "held", None, 1, id="status-timeout"
        ),
        pytest.param(
            "abort",
            {"unit": "failure", "marker write": "error", "status": "failure"},
            "missing",
            None,
            1,
            id="status-failure-without-marker",
        ),
        pytest.param(
            "abort",
            {"unit": "failure", "marker read": "error"},
            "unknown",
            set(),
            1,
            id="marker-read-error",
        ),
        pytest.param(
            "restore",
            {"unit": "failure", "marker write": "error", "consumer stop": "stuck"},
            "missing",
            {"worker"},
            1,
            id="restore-stuck-worker-without-marker",
        ),
        pytest.param(
            "abort without session",
            {"unit": "failure", "marker write": "interrupt"},
            "missing",
            set(),
            130,
            id="empty-marker-lost",
        ),
    ],
)
def test_a_failed_start_attempts_the_shutdown_and_reports_the_state_it_observed(
    host: Host,
    commands: FakeCommands,
    uploads: dict[str, bytes],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    operation: str,
    faults: dict[str, str],
    marker: str,
    running: set[str] | None,
    code: int,
) -> None:
    monkeypatch.setattr(reset_database, "load_host", lambda _path: host)
    arguments = ["abort"]
    if operation == "abort without session":
        host.marker.parent.mkdir(parents=True)
        host.marker.touch()
        commands.running = set(SUPPORT)
    elif operation == "restore":
        name = prepared(host, uploads)
        reset_database.reset(host, name)
        arguments = ["restore", "--confirm", name]
    else:
        prepared(host, uploads)
    identity = host.marker.read_text()
    capsys.readouterr()
    attempted = inject_faults(monkeypatch, host, commands, faults)
    assert reset_database.main([str(host.config), *arguments]) == code
    assert stop_calls(attempted) == ORDERED_STOPS
    assert commands.running & APPLICATION == (running or set())
    assert commands.running == EDGE | SUPPORT | (running or set())
    assert host.marker.is_file() == (marker != "missing")
    if host.marker.is_file():
        assert host.marker.read_bytes().decode() == identity
    error = capsys.readouterr().err
    kinds = list(faults.values())
    first = "was interrupted." if kinds[0] == "interrupt" else "failed: "
    assert error.startswith(f"{arguments[0]} {first}")
    assert error.count("was interrupted.") == kinds.count("interrupt")
    assert error.count("Input/output error") == kinds.count("error")
    for point, fault in faults.items():
        detailed = fault in ("failure", "timeout", "sigint failure")
        assert (f"{point} failure detail" in error) == detailed
    assert (ARRIVED.format("SIGINT") in error) == ("sigint failure" in kinds)
    assert stop_summary(faults) in error
    shown = shlex.quote(identity)
    assert {
        "held": f"The maintenance marker {host.marker} is present and holds {shown}.",
        "missing": f"The maintenance marker {host.marker} is missing.",
        "unknown": f"The maintenance marker {host.marker} could not be read.",
    }[marker] in error
    if running is None:
        assert "Whether application containers run is unknown." in error
    elif running:
        assert f"Application containers still run: {', '.join(sorted(running))}." in error
    else:
        assert "No application container runs: the site is down." in error
    rerun = host.command(" ".join(arguments))
    write_back = f"write the identity back with printf %s {shown} > {host.marker} && sync"
    assert (write_back in error) == (marker != "held")
    assert (f"stop -t 660 {' '.join(sorted(running or ()))};" in error) == bool(running)
    assert (" ps --services --status running" in error) == (running is None)
    assert (f"Next: run {rerun} again." in error) == (marker == "held" and running == set())
    assert error.rstrip().endswith(f"run {rerun} again.")


def raise_interrupt(_number: int, _frame: FrameType | None) -> None:
    raise KeyboardInterrupt


@pytest.fixture
def interrupting_handlers() -> Iterator[None]:
    """Makes SIGINT and SIGTERM raise KeyboardInterrupt, as Python's default SIGINT handler does."""
    previous = [(number, signal.signal(number, raise_interrupt)) for number in DEFERRED]
    yield
    for number, handler in previous:
        signal.signal(number, handler)


class FailingConsole(io.StringIO):
    """Breaks, closes or delivers a real signal while a line containing `trigger` is written."""

    def __init__(self, trigger: str, fault: str) -> None:
        super().__init__()
        self.trigger = trigger
        self.fault = fault
        self.broken = False

    def write(self, text: str) -> int:
        if self.trigger in text:
            match self.fault:
                case "broken pipe":
                    self.broken = True
                case "closed":
                    self.close()
                case name:
                    signal.raise_signal(signal.Signals[name])
        if self.broken:
            raise BrokenPipeError(32, "Broken pipe")
        return super().write(text)

    def flush(self) -> None:
        if self.broken:
            raise BrokenPipeError(32, "Broken pipe")
        super().flush()


def run_abort(
    host: Host,
    monkeypatch: pytest.MonkeyPatch,
    console: contextlib.AbstractContextManager[Any] | None = None,
) -> int:
    monkeypatch.setattr(reset_database, "load_host", lambda _path: host)
    try:
        with console or contextlib.nullcontext():
            return reset_database.main([str(host.config), "abort"])
    except KeyboardInterrupt:
        pytest.fail("KeyboardInterrupt escaped main")


def cleanup_stops(commands: FakeCommands) -> list[list[str]]:
    return stop_calls(commands.calls[full_start(commands) :])


def handlers() -> list[object]:
    return [signal.getsignal(number) for number in DEFERRED]


@pytest.mark.usefixtures("interrupting_handlers")
@pytest.mark.parametrize(
    ("trigger", "fault"),
    [
        pytest.param(CLEANUP_HEADER, "broken pipe", id="broken-stdout-at-the-cleanup-header"),
        pytest.param("Stopping dispatcher", "closed", id="closed-stdout-before-the-first-stop"),
        pytest.param(CLEANUP_HEADER, "SIGINT", id="sigint-at-the-cleanup-header"),
        pytest.param("Stopping dispatcher", "SIGINT", id="sigint-after-the-marker-restoration"),
        pytest.param("Stopping worker", "SIGINT", id="sigint-between-two-stops"),
        pytest.param("Stopping api", "SIGTERM", id="sigterm-before-the-last-stop"),
    ],
)
def test_a_failed_start_shuts_down_despite_a_failing_console_or_a_signal(
    host: Host,
    commands: FakeCommands,
    uploads: dict[str, bytes],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    trigger: str,
    fault: str,
) -> None:
    prepared(host, uploads)
    identity = host.marker.read_text()
    capsys.readouterr()
    commands.ready = False
    code = run_abort(host, monkeypatch, contextlib.redirect_stdout(FailingConsole(trigger, fault)))
    signalled = fault.startswith("SIG")
    assert code == (130 if signalled else 1)
    assert cleanup_stops(commands) == ORDERED_STOPS
    assert commands.running == EDGE | SUPPORT
    assert handlers() == [raise_interrupt] * 2
    assert host.marker.read_text() == identity
    error = capsys.readouterr().err
    assert error.startswith(
        "abort failed: The release started, but /health/ready/ did not answer ok.\n"
    )
    assert stop_summary({}) in error
    assert (ARRIVED.format(fault) in error) == signalled
    assert f"{host.marker} is present and holds {shlex.quote(identity)}." in error
    assert "No application container runs: the site is down." in error
    assert error.rstrip().endswith(f"Next: run {host.command('abort')} again.")


@pytest.mark.usefixtures("interrupting_handlers")
@pytest.mark.parametrize(
    ("fault", "code"),
    [pytest.param("broken pipe", 1, id="broken-stderr"), pytest.param("SIGINT", 130, id="sigint")],
)
def test_a_failed_start_keeps_its_exit_status_while_the_report_is_written(
    host: Host,
    commands: FakeCommands,
    uploads: dict[str, bytes],
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
    code: int,
) -> None:
    prepared(host, uploads)
    identity = host.marker.read_text()
    commands.ready = False
    console = FailingConsole("abort failed", fault)
    assert run_abort(host, monkeypatch, contextlib.redirect_stderr(console)) == code
    assert cleanup_stops(commands) == ORDERED_STOPS
    assert commands.running == EDGE | SUPPORT
    assert handlers() == [raise_interrupt] * 2
    assert host.marker.read_text() == identity
    report = console.getvalue()
    assert report.startswith("abort failed: ") == (fault == "SIGINT")
    assert report.rstrip().endswith(f"Next: run {host.command('abort')} again.") == (
        fault == "SIGINT"
    )


@pytest.mark.usefixtures("interrupting_handlers")
def test_a_sigint_right_after_the_handlers_are_restored_keeps_the_report(
    host: Host,
    commands: FakeCommands,
    uploads: dict[str, bytes],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    prepared(host, uploads)
    identity = host.marker.read_text()
    capsys.readouterr()
    faults = {"unit": "failure", "marker write": "error", "consumer stop": "stuck"}
    attempted = inject_faults(monkeypatch, host, commands, faults)
    install = signal.signal
    delivered: list[int] = []

    def restore_then_interrupt(number: int, handler: Any) -> Any:
        previous = install(number, handler)
        if number == signal.SIGINT and handler is raise_interrupt and not delivered:
            delivered.append(number)
            signal.raise_signal(signal.SIGINT)
        return previous

    monkeypatch.setattr(signal, "signal", restore_then_interrupt)
    assert run_abort(host, monkeypatch) == 130
    assert delivered == [signal.SIGINT]
    assert handlers() == [raise_interrupt] * 2
    assert stop_calls(attempted) == ORDERED_STOPS
    assert commands.running == EDGE | SUPPORT | {"worker"}
    assert not host.marker.exists()
    error = capsys.readouterr().err
    assert error.startswith("abort failed: ")
    assert "The marker stays" not in error
    assert f"The maintenance marker {host.marker} is missing." in error
    assert "Application containers still run: worker." in error
    shown = shlex.quote(identity)
    assert f"write the identity back with printf %s {shown} > {host.marker} && sync" in error
    assert error.rstrip().endswith(f"run {host.command('abort')} again.")


@pytest.mark.parametrize(("delivered", "code"), [("none", 1), ("SIGINT", 130)])
def test_the_process_exits_with_the_status_of_main_when_its_console_is_gone(
    tmp_path: Path, delivered: str, code: int
) -> None:
    environment = {**os.environ, "PYTHONPATH": str(ROOT), "RESET_EXIT_SIGNAL": delivered}
    child = subprocess.run(
        [sys.executable, "-m", "tests.reset_exit_driver"],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env=environment,
        timeout=120,
        check=False,
    )
    assert child.returncode == code, child.stderr
    assert child.stderr.startswith("abort failed: The release started")
    assert (ARRIVED.format("SIGINT") in child.stderr) == (delivered == "SIGINT")
    assert child.stderr.rstrip().endswith(f"{tmp_path / 'host.json'} abort again.")


def test_a_console_that_is_gone_is_pointed_at_the_null_device() -> None:
    reader, writer = os.pipe()
    os.close(reader)
    closed = io.StringIO()
    closed.close()
    with open(writer, "w") as broken:
        broken.write("lost")
        with contextlib.redirect_stdout(broken), contextlib.redirect_stderr(closed):
            reset_database.release_broken_streams()
            reset_database.release_broken_streams()
        broken.write("discarded")
        broken.flush()


def test_command_line_names_the_next_step_after_an_interruption(
    host: Host, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def interrupted(_host: Host) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(reset_database, "load_host", lambda _path: host)
    monkeypatch.setattr(reset_database, "prepare", interrupted)
    assert reset_database.main([str(host.config), "prepare"]) == 130
    error = capsys.readouterr().err
    assert "prepare was interrupted." in error
    assert f"run {host.command('abort')} to serve the previous release again" in error


def test_script_entry_point_prints_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["reset_database.py", "--help"])
    monkeypatch.setattr(sys, "path", list(sys.path))
    with pytest.raises(SystemExit) as finished:
        runpy.run_path(str(ROOT / "deploy/reset_database.py"), run_name="__main__")
    assert finished.value.code == 0


SESSION_FIELDS = {"marker", "object", "release", "replaced", "restoring"}


def release_run(host: Host) -> Path:
    return host.marker.with_name("release-run")


def installer_maintenance(host: Host, commands: FakeCommands, **session: object) -> str:
    """An installer killed after its recovery point: its JSON marker, session and verified dump."""
    host.state.mkdir(parents=True, exist_ok=True)
    marker = json.dumps({"revision": REVISION, "started_at": "2026-12-08T10:00:00Z"})
    reset_database.write_synced(host.marker, marker + "\n")
    archive = kept_archive(host, FOREIGN_OBJECT)
    archive.write_text(json.dumps(commands.live))
    digest = reset_database.file_sha256(archive)
    record = reset_database.Record(object=FOREIGN_OBJECT, sha256=digest, counts=commands.live)
    reset_database.save_record(host, record)
    values = {
        "marker": marker,
        "object": FOREIGN_OBJECT,
        "release": host.release.name,
        "replaced": True,
    }
    host.session.write_text(json.dumps(values | session))
    commands.running = set(SUPPORT)
    return FOREIGN_OBJECT


@pytest.mark.parametrize("interrupted", ["purge_queue", "-T postgres pg_restore"])
def test_a_restore_claims_its_maintenance_before_it_changes_the_database_or_the_queues(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes], interrupted: str
) -> None:
    name = prepared(host, uploads)
    claim_run(host, f"{RUN}\n")
    commands.fail = interrupted

    with pytest.raises(subprocess.CalledProcessError):
        reset_database.restore(host, name)

    session = json.loads(host.session.read_text())
    assert session["object"] == name
    assert session["replaced"] is True
    assert session.get("restoring") is True
    assert release_run(host).read_text() == f"withdrawn {RUN}\n"
    assert host.marker.exists()


def test_a_restore_reads_the_session_a_newer_installer_wrote_and_keeps_only_its_own_fields(
    host: Host, commands: FakeCommands
) -> None:
    name = installer_maintenance(host, commands, target="c" * 40 + "-fedcba987654")
    session = json.loads(host.session.read_text())
    host.session.write_text(json.dumps(session | {"later": {"field": 1}}))
    commands.fail = "purge_queue"

    with pytest.raises(subprocess.CalledProcessError):
        reset_database.restore(host, name)

    saved = json.loads(host.session.read_text())
    assert set(saved) == SESSION_FIELDS
    assert (saved["object"], saved["replaced"], saved["restoring"]) == (name, True, True)


def restoring_prepared_session(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes]
) -> str:
    name = prepared(host, uploads)
    session = json.loads(host.session.read_text())
    host.session.write_text(json.dumps(session | {"replaced": True, "restoring": True}))
    return name


@pytest.mark.parametrize("maintenance", ["installer", "restoring"])
def test_reset_refuses_a_maintenance_that_prepare_did_not_begin(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes], maintenance: str
) -> None:
    if maintenance == "installer":
        name = installer_maintenance(host, commands)
    else:
        name = restoring_prepared_session(host, commands, uploads)
    release_run(host).write_text("run-1\n")
    kept = {
        path: path.read_bytes()
        for path in (host.marker, host.session, kept_archive(host, name), release_run(host))
    }
    commands.calls.clear()

    with pytest.raises(
        RefusedError,
        match=f"{re.escape(name)} is not the pre-reset archive that prepare verified in this "
        "maintenance, or a restore holds it. Run prepare first and confirm the object it printed.",
    ):
        reset_database.reset(host, name)

    assert commands.destructive_calls() == []
    assert secrets_call(host) not in commands.calls
    assert not [call for call in commands.calls if "up" in call]
    assert {path: path.read_bytes() for path in kept} == kept


def test_reset_runs_again_on_prepares_archive_after_a_release_replaced_the_database(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes]
) -> None:
    name = prepared(host, uploads)
    session = json.loads(host.session.read_text())
    host.session.write_text(json.dumps(session | {"replaced": True}))
    fail_release(commands, host)

    reset_database.reset(host, name)

    assert commands.live == {}
    assert json.loads(host.session.read_text())["replaced"] is True


RUN = "a" * 40 + "-77-1"
OTHER_RUN = "b" * 40 + "-78-1"
OLDER_RELEASE = "c" * 40 + "-fedcba987654"
LATER_RELEASE = "d" * 40 + "-0123456789ab"
# What each command reads to match the maintenance before it withdraws the claim.
BROKER_READS = (
    " config --format json --no-env-resolution",
    " ps --all --quiet rabbitmq",
    "inspect",
)
ONE_OFF_READ = "docker ps --filter"
MATCH_READS = {
    "prepare": (ONE_OFF_READ, "curl"),
    "abort": BROKER_READS,
    "reset": (ONE_OFF_READ, "--services", *BROKER_READS),
    "restore": (ONE_OFF_READ, "--services", *BROKER_READS),
}
CONFIRMED = {"reset", "restore"}


def claim_run(host: Host, content: str | None) -> None:
    release_run(host).parent.mkdir(parents=True, exist_ok=True)
    if content is None:
        release_run(host).unlink(missing_ok=True)
    else:
        release_run(host).write_text(content)


def claimed(host: Host) -> bytes | None:
    return release_run(host).read_bytes() if release_run(host).is_file() else None


def run_command(host: Host, command: str, name: str | None) -> None:
    match command:
        case "prepare":
            reset_database.prepare(host)
        case "reset":
            reset_database.reset(host, str(name))
        case "restore":
            reset_database.restore(host, str(name))
        case _:
            reset_database.abort(host)


def matched_reads(command: str, calls: list[list[str]]) -> int:
    reads = MATCH_READS[command]
    return next(
        (
            position
            for position, call in enumerate(calls)
            if not any(read in " ".join(call) for read in reads)
        ),
        len(calls),
    )


def helper_command_on(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes], command: str
) -> str | None:
    name = None if command == "prepare" else prepared(host, uploads)
    commands.calls.clear()
    commands.claims.clear()
    if command in {"reset", "restore"}:
        commands.running = set(SUPPORT)
    return name


@pytest.mark.parametrize(
    ("claim", "after"),
    [
        (f"{RUN}\n", f"withdrawn {RUN}\n"),
        (None, None),
        (f"withdrawn {OTHER_RUN}\n", f"withdrawn {OTHER_RUN}\n"),
        ("withdrawn\n", "withdrawn\n"),
        ("x\n", "x\n"),
    ],
)
@pytest.mark.parametrize("command", ["prepare", "reset", "restore", "abort"])
def test_a_helper_command_withdraws_the_claim_of_the_run_it_takes_over_right_after_its_match(
    host: Host,
    commands: FakeCommands,
    uploads: dict[str, bytes],
    command: str,
    claim: str | None,
    after: str | None,
) -> None:
    name = helper_command_on(host, commands, uploads, command)
    claim_run(host, claim)

    run_command(host, command, name)

    matched = matched_reads(command, commands.calls)
    assert commands.claims == [claim] * matched + [after] * (len(commands.calls) - matched)
    assert claimed(host) == (None if after is None else after.encode())


@pytest.mark.parametrize("command", ["reset", "restore", "abort"])
def test_a_second_helper_command_keeps_the_first_withdrawal(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes], command: str
) -> None:
    claim_run(host, f"{RUN}\n")
    name = helper_command_on(host, commands, uploads, command)

    run_command(host, command, name)

    assert set(commands.claims) == {f"withdrawn {RUN}\n"}
    assert claimed(host) == f"withdrawn {RUN}\n".encode()


@pytest.mark.parametrize("command", ["prepare", "reset", "restore", "abort"])
def test_a_helper_command_that_cannot_read_the_claim_refuses_before_it_acts(
    host: Host,
    commands: FakeCommands,
    uploads: dict[str, bytes],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
) -> None:
    name = helper_command_on(host, commands, uploads, command)
    release_run(host).unlink(missing_ok=True)
    release_run(host).mkdir(parents=True)
    before = left_by_a_helper(host)
    monkeypatch.setattr(reset_database, "load_host", lambda _path: host)
    capsys.readouterr()

    status = reset_database.main(
        [str(host.config), command, *(["--confirm", str(name)] if command in CONFIRMED else [])]
    )

    assert status == 2
    error = (
        f"The release run claim {release_run(host)} cannot be read ([Errno 21] Is a directory: "
        f"'{release_run(host)}'); run the same command again once it reads."
    )
    assert capsys.readouterr().err == f"Refused: {error} No data was changed.\n"
    assert matched_reads(command, commands.calls) == len(commands.calls)
    assert left_by_a_helper(host) == before


def left_by_a_helper(host: Host) -> tuple[bytes | None, bytes | None, bool]:
    def content(path: Path) -> bytes | None:
        return path.read_bytes() if path.is_file() else None

    return content(host.marker), content(host.session), host.state.is_dir()


@pytest.mark.parametrize("command", ["prepare", "reset", "restore", "abort"])
def test_a_helper_command_syncs_a_withdrawal_an_earlier_one_left_unsynced_before_it_acts(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes], command: str
) -> None:
    name = helper_command_on(host, commands, uploads, command)
    claim_run(host, f"{RUN}\n")
    commands.fail = f"sync -f {release_run(host)}"
    with pytest.raises(subprocess.CalledProcessError):
        run_command(host, command, name)
    assert claimed(host) == f"withdrawn {RUN}\n".encode()
    commands.fail = None
    commands.calls.clear()

    run_command(host, command, name)

    matched = matched_reads(command, commands.calls)
    assert commands.calls[matched] == ["sync", "-f", str(release_run(host))]


def restore_refused_at_a_changed_archive(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes], monkeypatch: pytest.MonkeyPatch
) -> tuple[str, str]:
    name = prepared(host, uploads)
    kept_archive(host, name).write_bytes(b"tampered")
    return "restore", name


def restore_refused_at_an_archive_without_migrations(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes], monkeypatch: pytest.MonkeyPatch
) -> tuple[str, str]:
    fake_bucket(monkeypatch, {FOREIGN_OBJECT: json.dumps({}).encode()})
    host.marker.parent.mkdir(parents=True)
    fail_release(commands, host)
    return "restore", FOREIGN_OBJECT


def restore_whose_download_fails(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes], monkeypatch: pytest.MonkeyPatch
) -> tuple[str, str]:
    fake_bucket(monkeypatch, {})
    host.marker.parent.mkdir(parents=True)
    fail_release(commands, host)
    return "restore", FOREIGN_OBJECT


def reset_refused_at_a_changed_archive(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes], monkeypatch: pytest.MonkeyPatch
) -> tuple[str, str]:
    name = prepared(host, uploads)
    kept_archive(host, name).write_bytes(b"tampered")
    return "reset", name


@pytest.mark.parametrize(
    ("arrange", "status"),
    [
        (restore_refused_at_a_changed_archive, 2),
        (restore_refused_at_an_archive_without_migrations, 2),
        (restore_whose_download_fails, 1),
        (reset_refused_at_a_changed_archive, 2),
    ],
)
def test_reset_and_restore_withdraw_before_a_refusal_that_follows_their_match(
    host: Host,
    commands: FakeCommands,
    uploads: dict[str, bytes],
    monkeypatch: pytest.MonkeyPatch,
    arrange: Callable[..., tuple[str, str]],
    status: int,
) -> None:
    command, name = arrange(host, commands, uploads, monkeypatch)
    commands.running = set(SUPPORT)
    claim_run(host, f"{RUN}\n")
    monkeypatch.setattr(reset_database, "load_host", lambda _path: host)
    destroyed = len(commands.destructive_calls())

    assert reset_database.main([str(host.config), command, "--confirm", name]) == status

    assert claimed(host) == f"withdrawn {RUN}\n".encode()
    assert len(commands.destructive_calls()) == destroyed


@pytest.mark.parametrize("refusal", ["no marker", "another object"])
@pytest.mark.parametrize("command", ["reset", "restore"])
def test_a_refusal_before_the_match_leaves_the_claim(
    host: Host,
    commands: FakeCommands,
    uploads: dict[str, bytes],
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    refusal: str,
) -> None:
    name = prepared(host, uploads)
    commands.running = set(SUPPORT)
    if refusal == "no marker":
        host.marker.unlink()
    else:
        reset_database.reset(host, name)
        name = FOREIGN_OBJECT
    claim_run(host, f"{RUN}\n")
    monkeypatch.setattr(reset_database, "load_host", lambda _path: host)

    assert reset_database.main([str(host.config), command, "--confirm", name]) == 2

    assert claimed(host) == f"{RUN}\n".encode()


def promoted_over(host: Host, commands: FakeCommands, served_by: str, **session: object) -> str:
    """The installer promoted the release in current over served_by before its maintenance ended."""
    (host.release.parent / served_by).mkdir(exist_ok=True)
    (host.release.parent / LATER_RELEASE).mkdir(exist_ok=True)
    return installer_maintenance(host, commands, release=served_by, **session)


def refusal(
    host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *arguments: str,
) -> str:
    monkeypatch.setattr(reset_database, "load_host", lambda _path: host)
    capsys.readouterr()
    assert reset_database.main([str(host.config), *arguments]) == 2
    out, err = capsys.readouterr()
    assert out == ""
    return err


def only_reads(calls: list[list[str]]) -> bool:
    reads = (ONE_OFF_READ, "--services", *BROKER_READS)
    return all(any(read in " ".join(call) for read in reads) for call in calls)


@pytest.mark.parametrize("target", [None, LATER_RELEASE])
def test_restore_refuses_once_current_no_longer_names_the_release_that_served_its_archive(
    host: Host,
    commands: FakeCommands,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    target: str | None,
) -> None:
    name = promoted_over(host, commands, OLDER_RELEASE, target=target or host.release.name)
    claim_run(host, f"{RUN}\n")
    commands.calls.clear()

    error = refusal(host, monkeypatch, capsys, "restore", "--confirm", name)

    assert error == (
        f"Refused: a restore now would start the release in {host.release} on data it did not "
        f"serve. {moved_step(host, OLDER_RELEASE, name)} No data was changed.\n"
    )
    assert claimed(host) == f"{RUN}\n".encode()
    assert commands.destructive_calls() == []
    assert only_reads(commands.calls)


@pytest.mark.parametrize("command", ["prepare", "abort"])
def test_once_current_moved_the_helpers_refusals_name_no_helper_command(
    host: Host,
    commands: FakeCommands,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
) -> None:
    name = promoted_over(host, commands, OLDER_RELEASE, target=host.release.name)

    error = refusal(host, monkeypatch, capsys, command)

    lead = (
        f"{host.marker} exists: the site is in maintenance."
        if command == "prepare"
        else "the database changed in this maintenance; starting the previous release now would "
        "serve it without the data it served."
    )
    assert error == (
        f"Refused: {lead} {moved_step(host, OLDER_RELEASE, name)} No data was changed.\n"
    )


def test_a_reset_repeated_after_a_promotion_erases_nothing(
    host: Host,
    commands: FakeCommands,
    uploads: dict[str, bytes],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    name = prepared(host, uploads)
    reset_database.reset(host, name)
    later = host.release.parent / LATER_RELEASE
    shutil.copytree(host.release, later)
    promoted = dataclasses.replace(host, release=later)
    commands.live = {"accounts_tenant": 5, "django_migrations": 90}
    commands.queues = {"default": 4}
    commands.running = set(SUPPORT)
    claim_run(host, f"{RUN}\n")
    commands.calls.clear()

    error = refusal(promoted, monkeypatch, capsys, "reset", "--confirm", name)

    assert error == (
        f"Refused: a reset now would erase what the release in {later} has served since. "
        f"{moved_step(promoted, host.release.name, name)} No data was changed.\n"
    )
    assert commands.destructive_calls() == []
    assert commands.live == {"accounts_tenant": 5, "django_migrations": 90}
    assert commands.queues == {"default": 4}
    assert claimed(host) == f"{RUN}\n".encode()


def claimed_restore(host: Host, commands: FakeCommands) -> str:
    return installer_maintenance(host, commands, restoring=True)


@pytest.mark.parametrize("case", [*BROKER_CASES, "service container unchanged"])
@pytest.mark.parametrize("command", ["prepare", "restore"])
def test_under_a_claim_every_refusal_names_the_step_the_broker_evidence_allows(
    host: Host,
    commands: FakeCommands,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
    case: str,
) -> None:
    name = claimed_restore(host, commands)
    if case in BROKER_CASES:
        arrange_broker(case, host, commands)
    claim_run(host, f"{RUN}\n")
    kept = {path: path.read_bytes() for path in (host.marker, host.session, release_run(host))}
    commands.calls.clear()
    arguments = ["restore", "--confirm", OTHER_OBJECT] if command == "restore" else ["prepare"]

    error = refusal(host, monkeypatch, capsys, *arguments)

    restore = host.command(f"restore --confirm {name}")
    if command == "prepare":
        lead = f"{host.marker} exists: the site is in maintenance."
        helper = (
            f"After an interrupted prepare run {restore}; after a failed release follow 'A "
            "release that fails during maintenance' in the deployment guide."
        )
    else:
        lead = (
            f"the database changed in this maintenance; only {name} holds the data the previous "
            "release served."
        )
        helper = f"Run {restore}"
    step = broker_step(case, host, claimed=True) if case in BROKER_CASES else helper
    assert error == f"Refused: {lead} {step} No data was changed.\n"
    assert {path: path.read_bytes() for path in kept} == kept
    assert only_reads(commands.calls)


@pytest.mark.parametrize("case", BROKER_CASES)
def test_abort_after_a_database_change_names_the_step_the_broker_evidence_allows(
    host: Host,
    commands: FakeCommands,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: str,
) -> None:
    installer_maintenance(host, commands)
    arrange_broker(case, host, commands)
    claim_run(host, f"{RUN}\n")
    kept = {path: path.read_bytes() for path in (host.marker, host.session, release_run(host))}
    commands.calls.clear()

    error = refusal(host, monkeypatch, capsys, "abort")

    assert error == (
        "Refused: the database changed in this maintenance; starting the previous release now "
        f"would serve it without the data it served. {broker_step(case, host, claimed=False)} "
        "No data was changed.\n"
    )
    assert {path: path.read_bytes() for path in kept} == kept
    assert only_reads(commands.calls)


HOLD = "run --rm --no-deps api pyracast hold_after_restore --archive "
HELD = "Mail and scheduled work are held and every session has ended."
RELEASE_TARGET = "c" * 40 + "-fedcba987654"


def holds(commands: FakeCommands, name: str) -> list[int]:
    return [
        position for position, call in enumerate(commands.calls) if HOLD + name in " ".join(call)
    ]


def started(commands: FakeCommands) -> bool:
    return any("up" in call and call[-1] == "180" for call in commands.calls)


def fetched_hourly_backup(
    host: Host, commands: FakeCommands, monkeypatch: pytest.MonkeyPatch
) -> str:
    fake_bucket(monkeypatch, {FOREIGN_OBJECT: json.dumps(commands.live).encode()})
    host.marker.parent.mkdir(parents=True)
    host.marker.touch()
    commands.running = set(SUPPORT)
    return FOREIGN_OBJECT


def recorded_release(host: Host, commands: FakeCommands, tmp_path: Path) -> str:
    """The installer's record of its pre-release dump, taken after it stopped every writer."""
    host.state.mkdir(parents=True, exist_ok=True)
    marker = json.dumps({"revision": REVISION, "started_at": "2026-12-08T10:00:00Z"})
    reset_database.write_synced(host.marker, marker + "\n")
    kept_archive(host, FOREIGN_OBJECT).write_text(json.dumps(commands.live))
    record = tmp_path / "prerelease-backup.json"
    record.write_text(json.dumps({"object": FOREIGN_OBJECT, "counts": commands.live}))
    release_record.record_session(host, record, RELEASE_TARGET)
    commands.running = set(SUPPORT)
    return FOREIGN_OBJECT


def served_release(host: Host, commands: FakeCommands, monkeypatch: pytest.MonkeyPatch) -> int:
    """The installer's step right before it starts the new release's containers."""
    monkeypatch.setattr(reset_database, "load_host", lambda _path: host)
    served = release_record.main([str(host.config), "serving"])
    commands.running = APPLICATION | EDGE | SUPPORT
    fail_release(commands, host)
    return served


@pytest.mark.parametrize("evidence", ["fetched backup", "session without the field", "malformed"])
def test_a_restore_without_evidence_of_a_quiet_dump_holds_before_it_starts_anything(
    host: Host,
    commands: FakeCommands,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    evidence: str,
) -> None:
    if evidence == "fetched backup":
        name = fetched_hourly_backup(host, commands, monkeypatch)
    elif evidence == "malformed":
        name = installer_maintenance(host, commands, quiet_since_dump="yes")
    else:
        name = installer_maintenance(host, commands)

    reset_database.restore(host, name)

    held = holds(commands, name)
    assert len(held) == 1
    checked = max(commands.calls.index(call) for call in commands.calls if "--check" in call)
    assert checked < held[0] < full_start(commands)
    printed = capsys.readouterr().out
    assert HOLD_RECOVERY in printed
    assert HELD in printed
    assert not host.marker.exists()


def test_a_restore_whose_hold_fails_starts_nothing_and_holds_again_when_run_again(
    host: Host, commands: FakeCommands
) -> None:
    name = installer_maintenance(host, commands)
    commands.fail = "hold_after_restore"

    with pytest.raises(subprocess.CalledProcessError):
        reset_database.restore(host, name)

    assert host.marker.exists()
    assert not started(commands)
    commands.fail = None
    commands.calls.clear()
    reset_database.restore(host, name)
    assert len(holds(commands, name)) == 1
    assert not host.marker.exists()


def test_only_the_dump_the_installer_took_after_stopping_every_writer_catches_up(
    host: Host, commands: FakeCommands, tmp_path: Path
) -> None:
    name = recorded_release(host, commands, tmp_path)

    assert json.loads(host.session.read_text()).get("quiet_since_dump") is True
    reset_database.restore(host, name)
    assert holds(commands, name) == []
    assert not host.marker.exists()


def test_a_prepared_archive_restored_before_anything_served_catches_up(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes]
) -> None:
    name = prepared(host, uploads)

    reset_database.restore(host, name)

    assert holds(commands, name) == []


@pytest.mark.parametrize("archive", ["prepared", "installer"])
@pytest.mark.parametrize("failure", ["readiness", "systemctl start"])
def test_a_restore_that_served_before_its_start_failed_holds_when_run_again(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes], archive: str, failure: str
) -> None:
    name = (
        prepared(host, uploads) if archive == "prepared" else installer_maintenance(host, commands)
    )
    commands.running = set(SUPPORT)
    if failure == "readiness":
        commands.ready = False
    else:
        commands.fail = "systemctl start"

    with pytest.raises(reset_database.StartFailedError):
        reset_database.restore(host, name)

    assert json.loads(host.session.read_text()).get("quiet_since_dump", False) is False
    commands.ready, commands.fail = True, None
    commands.calls.clear()
    reset_database.restore(host, name)
    assert len(holds(commands, name)) == 1


def test_a_restore_after_an_abort_that_served_holds(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes]
) -> None:
    name = prepared(host, uploads)
    commands.ready = False
    with pytest.raises(reset_database.StartFailedError):
        reset_database.abort(host)
    commands.ready = True

    reset_database.restore(host, name)

    assert len(holds(commands, name)) == 1


def test_a_restore_of_the_pre_reset_archive_after_a_release_served_holds(
    host: Host,
    commands: FakeCommands,
    uploads: dict[str, bytes],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    name = prepared(host, uploads)
    reset_database.reset(host, name)
    record = tmp_path / "prerelease-backup.json"
    record.write_text(json.dumps({"object": FOREIGN_OBJECT, "counts": commands.live}))
    release_record.record_session(host, record, RELEASE_TARGET)
    served = served_release(host, commands, monkeypatch)

    reset_database.restore(host, name)

    assert len(holds(commands, name)) == 1
    assert served == 0


def test_a_retry_that_inherits_an_older_installers_session_holds(
    host: Host, commands: FakeCommands, tmp_path: Path
) -> None:
    name = installer_maintenance(host, commands)
    record = tmp_path / "prerelease-backup.json"
    record.write_text(json.dumps({"object": FOREIGN_OBJECT, "counts": commands.live}))
    release_record.record_session(host, record, RELEASE_TARGET)

    reset_database.restore(host, name)

    assert len(holds(commands, name)) == 1


def test_a_start_that_cannot_clear_the_quiet_dump_evidence_starts_nothing(
    host: Host, commands: FakeCommands, uploads: dict[str, bytes], monkeypatch: pytest.MonkeyPatch
) -> None:
    prepared(host, uploads)
    write_text = Path.write_text

    def refuse_session(path: Path, data: str, *args: Any, **kwargs: Any) -> int:
        if path.name.startswith(host.session.name):
            raise OSError(28, "No space left on device")
        return write_text(path, data, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", refuse_session)

    with pytest.raises(OSError, match="No space left"):
        reset_database.abort(host)

    assert not started(commands)
    assert host.marker.exists()


def test_serving_without_a_session_writes_nothing(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(reset_database, "load_host", lambda _path: host)

    assert release_record.main([str(host.config), "serving"]) == 0

    assert not host.session.exists()


def test_serving_that_cannot_clear_the_quiet_dump_evidence_exits_one_and_says_why(
    host: Host,
    commands: FakeCommands,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    installer_maintenance(host, commands, quiet_since_dump=True)
    monkeypatch.setattr(reset_database, "load_host", lambda _path: host)
    write_text = Path.write_text

    def refuse_session(path: Path, data: str, *args: Any, **kwargs: Any) -> int:
        if path.name.startswith(host.session.name):
            raise OSError(28, "No space left on device")
        return write_text(path, data, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", refuse_session)

    assert release_record.main([str(host.config), "serving"]) == 1

    assert "could not record that the release serves" in capsys.readouterr().err
    assert json.loads(host.session.read_text())["quiet_since_dump"] is True


def test_serving_clears_a_malformed_quiet_dump_field_and_the_reader_refuses_it(
    host: Host, commands: FakeCommands, monkeypatch: pytest.MonkeyPatch
) -> None:
    installer_maintenance(host, commands, quiet_since_dump="yes")
    with pytest.raises(ValueError, match="does not name a database"):
        release_record.readable_session(host)
    monkeypatch.setattr(reset_database, "load_host", lambda _path: host)

    assert release_record.main([str(host.config), "serving"]) == 0

    # A false field is written by leaving it out, as every optional session field is.
    assert "quiet_since_dump" not in json.loads(host.session.read_text())
    session = release_record.readable_session(host)
    assert session is not None
    assert session.quiet_since_dump is False
