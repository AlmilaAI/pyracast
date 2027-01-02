import datetime
import hashlib
import io
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from deploy import backup, host, offsite, reset_database, watchdog
from scripts import rehearse_offsite


@pytest.fixture
def configured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for field in ("CONFIG", "LAST", "ALERT", "DRILL_ALERT"):
        monkeypatch.setattr(offsite, field, tmp_path / field)
    monkeypatch.setattr(host, "LAST_BACKUP", tmp_path / "pointer")
    monkeypatch.setattr(host, "RELEASE_LOCK", tmp_path / "lock")
    monkeypatch.setattr(host, "RELEASE_BLOCKED", tmp_path / "blocked")
    return tmp_path


def test_alarm_waits_for_overdue_copy_and_retries_failed_notification(
    configured: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events = []

    def report(event: str, severity: str, **details: str) -> bool:
        events.append((event, details))
        return len(events) > 1

    monkeypatch.setattr(watchdog, "report", report)
    watchdog.check_offsite()
    offsite.CONFIG.touch()
    watchdog.check_offsite()
    assert not events
    now = time.time()
    os.utime(offsite.CONFIG, (1, 1))
    for _ in range(3):
        watchdog.check_offsite()
    assert events == [("pyracast_backup_failed", {"reason": "offsite_overdue"})] * 2
    offsite.LAST.write_text(json.dumps({"snapshot": now, "drill": 0}))
    watchdog.check_offsite()
    watchdog.check_offsite()
    assert len(events) == 3
    assert events[-1][0] == "pyracast_rehearsal_unhealthy"
    assert not offsite.ALERT.exists()
    offsite.LAST.write_text(json.dumps({"snapshot": now, "drill": now}))
    watchdog.check_offsite()
    assert not offsite.DRILL_ALERT.exists()
    offsite.LAST.write_text(json.dumps({"snapshot": now, "drill": now - 34 * 86400}))
    watchdog.check_offsite()
    assert len(events) == 4
    offsite.LAST.write_text(json.dumps({"snapshot": now, "drill": None}))
    watchdog.check_offsite()
    assert len(events) == 4


def test_sender_runs_last_outside_lock_and_retries_without_changing_hourly_result(
    configured: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    deploy = (configured / ("a" * 40 + "-123456789abc")) / "deploy"
    deploy.mkdir(parents=True)
    runtime = configured / "stage"
    runtime.write_text(
        "PYRACAST_SECRET_KEY=fake\nPYRACAST_NEW_SETTING=future\nEPIAS_USERNAME=test\n"
    )
    (deploy / "release.env").write_text(f"RUNTIME_ENV_FILE={runtime}\n")
    offsite.CONFIG.touch()
    offsite.LAST.write_text("broken status")
    events: list[str] = []

    def dump(_release: Path, archive: Path) -> dict[str, int]:
        archive.write_bytes(b"PGDMP")
        return {"rows": 12}

    def sender(
        command: list[str], *, input: bytes, timeout: float, **kwargs: object
    ) -> subprocess.CompletedProcess[bytes]:
        with host.release_lock(0) as locked:
            assert locked
        assert 0 < timeout <= 1200
        assert os.read(int(command[-1]), 5) == b"PGDMP"
        manifest = json.loads(input)
        assert manifest["counts"] == {"rows": 12}
        assert manifest["runtime"] == offsite.fields(runtime)
        assert "images" not in manifest
        assert "bootstrap" not in manifest
        events.append("send")
        if events.count("send") == 1:
            raise subprocess.TimeoutExpired(command, timeout)
        if events.count("send") == 2:
            raise SystemExit(143)
        return subprocess.CompletedProcess(command, 0, stdout=b"null")

    monkeypatch.setattr(backup, "dump_database", dump)
    monkeypatch.setattr(backup, "upload_backup", lambda *_: None)
    monkeypatch.setattr(backup, "keep_daily", lambda *_: events.append("daily"))
    monkeypatch.setattr(backup, "report", lambda event, *_, **__: events.append(event))
    monkeypatch.setattr(subprocess, "run", sender)
    for _ in range(4):
        assert backup.create_backup(deploy.parent, "bucket", "hourly", configured, daily=True)
    success = ["pyracast_backup_succeeded", "daily"]
    assert events == ([*success, "send"]) * 3 + success


def test_no_pruning_before_a_complete_verified_pair() -> None:
    class Bucket:
        def __init__(self) -> None:
            self.objects = {
                f"nightly/202601{day:02}T010000Z-hourly-{'a' * 32}.{kind}"
                for day in range(1, 16)
                for kind in ("json.age", "dump.age", "ok")
            }

        def get_paginator(self, operation: str) -> Bucket:
            assert operation == "list_objects_v2"
            return self

        def paginate(self, **kwargs: str) -> list[dict[str, list[dict[str, str]]]]:
            return [{"Contents": [{"Key": key} for key in self.objects]}]

        def delete_object(self, **kwargs: str) -> None:
            self.objects.remove(kwargs["Key"])

    store = Bucket()
    newest = max(store.objects).removesuffix(".ok")
    store.objects.remove(newest + ".dump.age")
    with pytest.raises(ValueError, match="Missing"):
        offsite.prune(store, "test", newest)
    assert len(store.objects) == 44
    store.objects.add(newest + ".dump.age")
    offsite.prune(store, "test", newest)
    assert len(store.objects) == 21
    assert min(store.objects).startswith("nightly/20260109")


def test_unmatched_release_is_a_failed_attempt(configured: Path) -> None:
    offsite.CONFIG.touch()
    deploy = configured / "deploy"
    deploy.mkdir()
    stage = configured / "stage"
    stage.touch()
    (deploy / "release.env").write_text(f"RUNTIME_ENV_FILE={stage}\n")
    host.LAST_BACKUP.write_text('{"object":"another"}')
    assert offsite.prepare(configured, "20270101T010000Z-hourly-archive") is None
    assert not offsite.LAST.exists()


def test_insecure_remote_endpoints_are_refused() -> None:
    with pytest.raises(ValueError, match="HTTPS"):
        offsite.storage({"ENDPOINT": "http://outside.invalid"})


@pytest.mark.parametrize("corruption", ["encryption", "short", "changed", "manifest", None])
def test_completion_marker_follows_both_encrypted_readbacks(
    configured: Path, monkeypatch: pytest.MonkeyPatch, corruption: str | None
) -> None:
    settings = dict(
        ENDPOINT="https://test.invalid",
        BUCKET="bucket",
        ACCESS_KEY_ID="test",
        SECRET_ACCESS_KEY=configured.name,
        RECIPIENT="age1" + "q" * 58,
    )
    offsite.CONFIG.write_text(json.dumps(settings))
    offsite.CONFIG.chmod(0o600)
    client = Mock()
    client.list_objects_v2.return_value = {}
    cipher = b"encrypted dump"
    archive = configured / ("20270102T010000Z-hourly-" + "a" * 32 + ".dump")
    manifest = {"object": "postgres/2027/01/02/" + archive.name}
    prefix = "nightly/" + archive.stem
    remote: dict[str, bytes] = {}

    def accept(stream: offsite.EncryptedStream, bucket: str, key: str, **options: object) -> None:
        remote[key] = stream.read(5) + stream.read()

    def publish(*, Bucket: str, Key: str, Body: bytes) -> None:  # noqa: N803 -- S3 API
        remote[Key] = Body

    def read(**options: str) -> dict[str, io.BytesIO]:
        key = options["Key"]
        data = remote[key]
        if key.endswith(".dump.age"):
            if corruption == "short":
                data = data[:-1]
            if corruption == "changed":
                data = b"x" + data[1:]
        elif corruption == "manifest":
            data = b"damaged"
        return {"Body": io.BytesIO(data)}

    client.upload_fileobj.side_effect = accept
    client.put_object.side_effect = publish
    client.get_object.side_effect = read
    client.get_paginator.return_value.paginate.side_effect = lambda **_: [
        {},
        {"Contents": [{"Key": key} for key in remote]},
    ]
    sdk = Mock()
    sdk.client.return_value = client
    monkeypatch.setattr(offsite, "importlib", SimpleNamespace(import_module=lambda _: sdk))
    process = MagicMock()
    process.__enter__.return_value = process
    process.stdout = io.BytesIO(cipher)
    process.wait.return_value = int(corruption == "encryption")
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: process)

    def seal(
        command: list[str], *, input: bytes, **kwargs: bool
    ) -> subprocess.CompletedProcess[bytes]:
        manifest = json.loads(input)
        assert manifest["sha256"] == hashlib.sha256(cipher).hexdigest()
        assert manifest["size"] == len(cipher)
        return subprocess.CompletedProcess(command, 0, stdout=b"sealed manifest")

    monkeypatch.setattr(subprocess, "run", seal)
    monkeypatch.setenv("AWS_REQUEST_CHECKSUM_CALCULATION", "when_required")
    if corruption:
        with pytest.raises(ValueError, match=r"Encryption|checksum"):
            offsite.send(3, manifest)
        assert not offsite.complete(offsite.copies(client, "bucket"))
        client.delete_object.assert_not_called()
    else:
        assert offsite.send(3, manifest) is None
        process.stdout = io.BytesIO(cipher)
        client.list_objects_v2.return_value = {
            "Contents": [
                {"Key": "drill/passed", "LastModified": datetime.datetime.now(datetime.UTC)}
            ]
        }
        assert offsite.send(3, manifest)
        assert offsite.complete(offsite.copies(client, "bucket")) == [prefix]
        destination = io.BytesIO()
        offsite.verify(
            client,
            "bucket",
            prefix + ".dump.age",
            len(cipher),
            hashlib.sha256(cipher).hexdigest(),
            destination,
        )
        assert destination.getvalue() == cipher
        assert remote[prefix + ".json.age"] == b"sealed manifest"


def test_an_old_or_future_snapshot_cannot_pass_the_drill() -> None:
    now = time.time()
    for age in (36 * 3600 + 1, -30):
        with pytest.raises(ValueError, match="snapshot"):
            rehearse_offsite.require_recent(now - age)
    rehearse_offsite.require_recent(now - 35 * 3600)


def test_insecure_store_file_is_refused(configured: Path) -> None:
    offsite.CONFIG.touch(mode=0o644)
    offsite.CONFIG.chmod(0o644)
    with pytest.raises(ValueError, match="owner"):
        offsite.settings(offsite.CONFIG)


def test_sweep_uses_only_the_offsite_label(
    configured: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = configured / f"{rehearse_offsite.LABEL}-abandoned"
    old.mkdir()
    other = configured / "another"
    other.mkdir()
    commands = []

    def capture(command: list[str], **kwargs: int) -> str:
        commands.append(command)
        return "stale" if "--filter" in command else ""

    monkeypatch.setattr(reset_database, "capture", capture)
    rehearse_offsite.sweep(configured)
    assert other.exists()
    assert not old.exists()
    assert [command[-1] for command in commands] == ["label=pyracast.offsite-drill", "stale"] * 3


@pytest.mark.parametrize("passed", [False, True])
def test_status_reaches_the_bucket_only_after_the_drill(
    configured: Path, monkeypatch: pytest.MonkeyPatch, passed: bool
) -> None:
    client = Mock()
    monkeypatch.setattr(sys, "argv", ["drill"])
    monkeypatch.setattr(offsite, "WORKSTATION", configured)
    monkeypatch.setattr(offsite, "CONFIG", configured / "store.json")
    offsite.CONFIG.write_text('{"BUCKET":"test"}')
    offsite.CONFIG.chmod(0o600)
    monkeypatch.setattr(offsite, "storage", lambda _: client)
    monkeypatch.setattr(signal, "signal", lambda *_: None)

    def attempt(*args: object) -> None:
        client.put_object.assert_not_called()
        if not passed:
            raise ValueError("bad copy")

    monkeypatch.setattr(rehearse_offsite, "drill", attempt)
    if passed:
        rehearse_offsite.main()
    else:
        with pytest.raises(ValueError, match="bad copy"):
            rehearse_offsite.main()
    client.put_object.assert_called_once_with(
        Bucket="test", Key="drill/passed" if passed else "drill/failed", Body=b""
    )


def test_setup_limits_one_account_token_to_one_bucket(monkeypatch: pytest.MonkeyPatch) -> None:
    from scripts import enable_offsite

    account = "a" * 32
    calls = []

    def cf(*args: str) -> object:
        calls.append(args)
        if "permission-groups" in args:
            return [{"name": "Workers R2 Storage Bucket Item Write", "id": "permission"}]
        if "tokens" in args:
            return {"id": "access", "value": "value"}
        return {}

    monkeypatch.setattr(enable_offsite, "cf", cf)
    config = enable_offsite.create_store(account)
    assert config["BUCKET"] == "pyracast-nightly"
    assert calls[1][3:5] == ("--name", "pyracast-nightly")
    assert config["SECRET_ACCESS_KEY"] == hashlib.sha256(b"value").hexdigest()
    assert config["ACCESS_KEY_ID"] == "access"
    assert json.loads(calls[-1][-1]) == [
        {
            "effect": "allow",
            "resources": {f"com.cloudflare.edge.r2.bucket.{account}_default_pyracast-nightly": "*"},
            "permission_groups": [{"id": "permission"}],
        }
    ]


@pytest.mark.parametrize("field", ["RECIPIENT", "BUCKET", "object"])
def test_invalid_transfer_inputs_stop_before_storage(
    configured: Path, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    values = {
        "RECIPIENT": "age1" + "q" * 58,
        "BUCKET": "backups",
        "object": "postgres/2027/01/02/20270102T010000Z-hourly-" + "a" * 32 + ".dump",
    }
    values[field] = "../unexpected"
    manifest = {"object": values.pop("object")}
    offsite.CONFIG.write_text(json.dumps(values))
    offsite.CONFIG.chmod(0o600)
    monkeypatch.setattr(offsite, "storage", Mock(side_effect=AssertionError))
    with pytest.raises(ValueError, match="Invalid"):
        offsite.send(3, manifest)


@pytest.mark.parametrize("index", range(3))
def test_setup_rejects_bad_resource_names(index: int, monkeypatch: pytest.MonkeyPatch) -> None:
    from scripts import enable_offsite

    args = ["project-id", "europe-west1-b", "vm"]
    args[index] = "bad/name"
    monkeypatch.setattr(sys, "argv", ["setup", *args])
    monkeypatch.setattr(enable_offsite, "configure", Mock(side_effect=AssertionError))
    with pytest.raises(ValueError, match="Invalid"):
        enable_offsite.main()


@pytest.mark.parametrize("accounts", [[], [{"id": "a" * 32}, {"id": "b" * 32}], [{"id": "-bad"}]])
def test_setup_requires_one_valid_account_before_writing(
    accounts: list[dict[str, str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import enable_offsite

    def cf(*args: str) -> object:
        assert args == ("accounts", "list")
        return accounts

    monkeypatch.setattr(enable_offsite, "cf", cf)
    with pytest.raises(ValueError, match="account"):
        enable_offsite.configure(tmp_path / "settings")
    assert not (tmp_path / "settings").exists()
