# ruff: noqa: S603, S607 -- age receives a public recipient and a local archive, without a shell.
import datetime
import hashlib
import importlib
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import IO, Any, cast

from deploy import host, host_contract, runtime_secrets
from deploy.host_contract import IMAGE_KEYS

PIN = Path("/etc/pyracast/offsite-version")
LAST = Path("/var/lib/pyracast/offsite.json")
FAILED = Path("/var/lib/pyracast/offsite-failed")
ALERT = Path("/var/lib/pyracast/offsite-alert")
KEYS = ("PYRACAST_SECRET_KEY", "PYRACAST_SECRET_KEY_FALLBACKS")
PREFIX = "nightly/"
OBJECT = re.compile(r"nightly/([0-9]{8}T[0-9]{6}Z-hourly-[a-f0-9]{32})\.(dump\.age|json\.age|ok)")
BLOCK = 5 * 1024 * 1024


def now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def snapshot() -> float:
    try:
        return float(json.loads(LAST.read_text())["snapshot"])
    except (OSError, ValueError, TypeError, KeyError):
        return 0


def fields(path: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in path.read_text().splitlines() if line)


def prepare(release: Path, name: str) -> dict[str, Any] | None:
    if not PIN.exists():
        return None
    try:
        stamp = Path(name).name[:16]
        if not FAILED.exists() and stamp[:8] == datetime.datetime.fromtimestamp(
            snapshot(), datetime.UTC
        ).strftime("%Y%m%d"):
            return None
        release = release.resolve(strict=True)
        pointer = json.loads(host.LAST_BACKUP.read_text())
        values = fields(release / "deploy/release.env")
        staged = fields(Path(values["RUNTIME_ENV_FILE"]))
        images = {key: values[key] for key in IMAGE_KEYS}
        if (
            pointer["object"] != name
            or not re.fullmatch(r"[0-9a-f]{40}-[0-9a-f]{12}", release.name)
            or not all(
                re.fullmatch(r"[a-z0-9._/-]+@sha256:[a-f0-9]{64}", v) for v in images.values()
            )
            or not staged.get(KEYS[0])
        ):
            raise ValueError("Incomplete recovery material.")
        return {
            "release": release.name,
            "images": images,
            "bootstrap": (release / "deploy/bootstrap.sql").read_text(),
            "keys": {key: staged[key] for key in KEYS if key in staged},
            "outside": ["GitHub source", "Cloudflare account and DNS", "mail transport"],
            "object": name,
            "snapshot": datetime.datetime.strptime(stamp, "%Y%m%dT%H%M%SZ")
            .replace(tzinfo=datetime.UTC)
            .timestamp(),
            "counts": pointer["counts"],
        }
    except Exception as error:
        failed(error)
        return None


def failed(error: Exception) -> None:
    print(f"Offsite copy failed: {type(error).__name__}", file=sys.stderr)
    FAILED.touch()


def credentials() -> dict[str, str]:
    version = PIN.read_text().strip()
    if not re.fullmatch(host_contract.MANAGED_VERSION, version):
        raise ValueError("Pin a numeric offsite secret version.")
    deadline = runtime_secrets.Deadline(time.monotonic() + runtime_secrets.RETRY_SECONDS)
    token = runtime_secrets.instance_token(deadline)
    payload = runtime_secrets.access_secret(
        version, token, runtime_secrets.SecretName.HOST, deadline
    )
    return runtime_secrets.environment_values(payload)


def storage(settings: dict[str, str]) -> Any:
    # Only enabled hosts need the distribution's S3 client. R2 supports a subset of S3 checksums.
    if not re.fullmatch(
        r"https://[a-z0-9.-]+(?::[0-9]+)?|http://127\.0\.0\.1:[0-9]+", settings["ENDPOINT"]
    ):
        raise ValueError("The offsite endpoint must use HTTPS.")
    os.environ["AWS_REQUEST_CHECKSUM_CALCULATION"] = "when_required"
    return importlib.import_module("boto3").client(
        "s3",
        endpoint_url=settings["ENDPOINT"],
        region_name="auto",
        aws_access_key_id=settings["ACCESS_KEY_ID"],
        aws_secret_access_key=settings["SECRET_ACCESS_KEY"],
    )


def copies(client: Any, bucket: str) -> list[str]:
    pages = client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=PREFIX)
    return sorted(
        item["Key"]
        for page in pages
        for item in page.get("Contents", [])
        if OBJECT.fullmatch(item["Key"])
    )


def read_object(client: Any, bucket: str, key: str) -> Iterator[bytes]:
    with closing(client.get_object(Bucket=bucket, Key=key)["Body"]) as body:
        while block := body.read(1024 * 1024):
            yield block


def verify(
    client: Any,
    bucket: str,
    key: str,
    size: int,
    checksum: str,
    destination: IO[bytes] | None = None,
) -> None:
    digest = hashlib.sha256()
    for block in read_object(client, bucket, key):
        digest.update(block)
        size -= len(block)
        if destination is not None:
            destination.write(block)
    if size or digest.hexdigest() != checksum:
        raise ValueError("Offsite size or checksum mismatch.")


class EncryptedStream:
    def __init__(self, stream: IO[bytes]) -> None:
        self.stream = stream
        self.digest = hashlib.sha256()
        self.size = 0

    def read(self, size: int = -1) -> bytes:
        data = self.stream.read(size)
        self.digest.update(data)
        self.size += len(data)
        return data


def upload(client: Any, bucket: str, key: str, archive: Path, recipient: str) -> EncryptedStream:
    transfer = importlib.import_module("boto3.s3.transfer")
    config = transfer.TransferConfig(
        multipart_threshold=BLOCK, multipart_chunksize=BLOCK, use_threads=False
    )
    with subprocess.Popen(
        ["age", "-r", recipient, str(archive)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    ) as process:
        stream = EncryptedStream(cast("IO[bytes]", process.stdout))
        client.upload_fileobj(stream, bucket, key, Config=config)
        if process.wait() or not stream.size:
            raise ValueError("Encryption failed.")
    verify(client, bucket, key, stream.size, stream.digest.hexdigest())
    return stream


def verified(objects: list[str]) -> list[str]:
    names = set(objects)
    return [
        stem
        for key in objects
        if key.endswith(".ok")
        and (stem := key.removesuffix(".ok")) + ".dump.age" in names
        and stem + ".json.age" in names
    ]


def prune(client: Any, bucket: str, newest: str) -> None:
    objects = copies(client, bucket)
    complete = verified(objects)
    if not complete or complete[-1] != newest:
        raise ValueError("Missing or superseded verified copy.")
    # Retain one successful snapshot per UTC date, even after an interrupted retry.
    nights = {stem[:16]: stem for stem in complete}
    keep = set(list(nights.values())[-14:])
    for key in objects:
        stem = key.split(".", 1)[0]
        if stem <= newest and stem not in keep:
            client.delete_object(Bucket=bucket, Key=key)


def send(archive: Path, manifest: dict[str, Any]) -> None:
    settings = credentials()
    client = storage(settings)
    bucket, recipient = settings["BUCKET"], settings["RECIPIENT"]
    prefix = PREFIX + archive.stem
    stream = upload(client, bucket, prefix + ".dump.age", archive, recipient)
    payload = dict(manifest, size=stream.size, sha256=stream.digest.hexdigest())
    encrypted = subprocess.run(
        ["age", "-r", recipient],
        input=json.dumps(payload).encode(),
        check=True,
        capture_output=True,
    ).stdout
    key = prefix + ".json.age"
    client.put_object(Bucket=bucket, Key=key, Body=encrypted)
    verify(client, bucket, key, len(encrypted), hashlib.sha256(encrypted).hexdigest())
    client.put_object(Bucket=bucket, Key=prefix + ".ok", Body=b"")
    prune(client, bucket, prefix)
