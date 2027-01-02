import hashlib
import io
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from deploy import backup, host, host_contract, offsite, runtime_secrets, watchdog


@pytest.fixture
def configured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for field in ("PIN", "LAST", "FAILED", "ALERT"):
        monkeypatch.setattr(offsite, field, tmp_path / field)
    monkeypatch.setattr(host, "LAST_BACKUP", tmp_path / "pointer")
    monkeypatch.setattr(host, "RELEASE_LOCK", tmp_path / "lock")
    monkeypatch.setattr(host, "RELEASE_BLOCKED", tmp_path / "blocked")
    return tmp_path


def test_only_a_verified_copy_clears_the_alarm(
    configured: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events = []

    def tell(event: str, severity: str, *, reason: str) -> bool:
        events.append((event, severity, reason))
        return len(events) > 1

    monkeypatch.setattr(watchdog, "report", tell)
    watchdog.check_offsite()
    assert not events
    offsite.PIN.touch()
    for _ in range(3):
        watchdog.check_offsite()
    assert events == [("pyracast_backup_failed", "ERROR", "offsite_unverified")] * 2
    offsite.LAST.write_text(json.dumps({"snapshot": offsite.now().timestamp()}))
    offsite.FAILED.touch()
    watchdog.check_offsite()
    assert offsite.ALERT.exists()
    offsite.FAILED.unlink()
    watchdog.check_offsite()
    assert not offsite.ALERT.exists()
    offsite.LAST.write_text('{"snapshot": 1}')
    watchdog.check_offsite()
    assert len(events) == 3


def test_failure_keeps_hourly_archive_and_retries_after_unlock(
    configured: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    deploy = (configured / ("a" * 40 + "-123456789abc")) / "deploy"
    deploy.mkdir(parents=True)
    (deploy / "bootstrap.sql").write_text("bootstrap")
    runtime = configured / "stage"
    runtime.write_text("PYRACAST_SECRET_KEY=fake\nPYRACAST_SECRET_KEY_FALLBACKS=old\nOTHER=omit\n")
    (deploy / "release.env").write_text(
        f"RUNTIME_ENV_FILE={runtime}\n"
        + "".join(f"{key}=image@sha256:{'b' * 64}\n" for key in host_contract.IMAGE_KEYS)
    )
    offsite.PIN.touch()
    sends = []

    def dump(_release: Path, archive: Path) -> dict[str, int]:
        archive.write_bytes(b"PGDMP")
        return {"rows": 12}

    def send(archive: Path, manifest: dict[str, object]) -> None:
        with host.release_lock(0) as locked:
            assert locked
        assert archive.read_bytes() == b"PGDMP"
        sends.append(manifest)
        if len(sends) == 1:
            raise OSError

    monkeypatch.setattr(backup, "dump_database", dump)
    monkeypatch.setattr(backup, "upload_backup", lambda *_: None)
    monkeypatch.setattr(backup, "report", lambda *_, **__: True)
    monkeypatch.setattr(offsite, "send", send)
    for attempt in range(3):
        assert backup.create_backup(deploy.parent, "bucket", "hourly", configured)
        assert offsite.FAILED.exists() == (attempt == 0)
    assert len(sends) == 2
    assert sends[1]["counts"] == {"rows": 12}
    assert sends[1]["keys"] == {
        "PYRACAST_SECRET_KEY": "fake",
        "PYRACAST_SECRET_KEY_FALLBACKS": "old",
    }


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
    assert len(store.objects) == 42
    assert min(store.objects).startswith("nightly/20260102")


def test_unmatched_release_is_a_failed_attempt(configured: Path) -> None:
    offsite.PIN.touch()
    deploy = configured / "deploy"
    deploy.mkdir()
    stage = configured / "stage"
    stage.touch()
    (deploy / "release.env").write_text(
        f"RUNTIME_ENV_FILE={stage}\n" + "".join(f"{key}=bad\n" for key in host_contract.IMAGE_KEYS)
    )
    host.LAST_BACKUP.write_text('{"object":"another"}')
    assert offsite.prepare(configured, "archive") is None
    assert offsite.FAILED.exists()
    assert not offsite.LAST.exists()


def test_insecure_remote_endpoints_are_refused() -> None:
    with pytest.raises(ValueError, match="HTTPS"):
        offsite.storage({"ENDPOINT": "http://outside.invalid"})


@pytest.mark.parametrize("corruption", ["encryption", "short", "changed", "manifest", None])
def test_verified_marker_follows_both_encrypted_readbacks(
    configured: Path, monkeypatch: pytest.MonkeyPatch, corruption: str | None
) -> None:
    offsite.PIN.write_text("projects/example/secrets/copy/versions/latest")
    with pytest.raises(ValueError, match="numeric"):
        offsite.credentials()
    offsite.PIN.write_text("projects/example/secrets/copy/versions/5")
    settings = dict(
        ENDPOINT="https://test.invalid",
        BUCKET="bucket",
        ACCESS_KEY_ID="test",
        SECRET_ACCESS_KEY=configured.name,
        RECIPIENT="public",
    )
    monkeypatch.setattr(runtime_secrets, "instance_token", lambda *_: "token")
    monkeypatch.setattr(runtime_secrets, "access_secret", lambda *_: settings)
    client = Mock()
    cipher = b"encrypted dump"
    archive = configured / ("20270102T010000Z-hourly-" + "a" * 32 + ".dump")
    archive.write_bytes(b"test archive")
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
            offsite.send(archive, {})
        assert not offsite.verified(offsite.copies(client, "bucket"))
        client.delete_object.assert_not_called()
    else:
        offsite.send(archive, {})
        assert offsite.verified(offsite.copies(client, "bucket")) == [prefix]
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
