# ruff: noqa: S603, S607 -- age receives a public recipient and a local archive, without a shell.
import argparse
import datetime
import hashlib
import importlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import IO, Any, cast

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deploy import host

CONFIG = Path("/var/lib/pyracast/offsite-store.json")
LAST = Path("/var/lib/pyracast/offsite.json")
ALERT = Path("/var/lib/pyracast/offsite-alert")
DRILL_ALERT = Path("/var/lib/pyracast/offsite-drill-alert")
MAX_AGE = 36 * 3600
KEYS = ("PYRACAST_SECRET_KEY", "PYRACAST_SECRET_KEY_FALLBACKS")
PREFIX = "nightly/"
STEM = r"[0-9]{8}T[0-9]{6}Z-hourly-[a-f0-9]{32}"
OBJECT = re.compile(rf"nightly/{STEM}\.(dump\.age|json\.age|ok)")
ARCHIVE = re.compile(rf"postgres/[0-9]{{4}}/[0-9]{{2}}/[0-9]{{2}}/{STEM}\.dump")
BUCKET = re.compile(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]")
RECIPIENT = re.compile(r"age1[023456789acdefghjklmnpqrstuvwxyz]{58}")
WORKSTATION = Path.home() / ".config/pyracast-offsite"
BLOCK = 5 * 1024 * 1024


def fields(path: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in path.read_text().splitlines() if line)


def sent_today(stamp: datetime.datetime) -> bool:
    try:
        previous = json.loads(LAST.read_text())["snapshot"]
        return datetime.datetime.fromtimestamp(previous, datetime.UTC).date() == stamp.date()
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return False


def prepare(release: Path, name: str) -> dict[str, Any] | None:
    if not CONFIG.exists():
        return None
    try:
        stamp = datetime.datetime.strptime(Path(name).name[:16], "%Y%m%dT%H%M%SZ").replace(
            tzinfo=datetime.UTC
        )
        if sent_today(stamp):
            return None
        release = release.resolve(strict=True)
        pointer = json.loads(host.LAST_BACKUP.read_text())
        values = fields(release / "deploy/release.env")
        staged = fields(Path(values["RUNTIME_ENV_FILE"]))
        if (
            pointer["object"] != name
            or not re.fullmatch(r"[0-9a-f]{40}-[0-9a-f]{12}", release.name)
            or not staged.get(KEYS[0])
        ):
            raise ValueError("Incomplete recovery material.")
        return {
            "release": release.name,
            "runtime": staged,
            "object": name,
            "snapshot": stamp.timestamp(),
            "counts": pointer["counts"],
        }
    except Exception as error:
        print(f"Offsite preparation failed: {type(error).__name__}", file=sys.stderr)
        return None


def settings(path: Path) -> dict[str, str]:
    if path.stat().st_mode & 0o077:
        raise ValueError("Restrict offsite credentials to their owner.")
    values: dict[str, str] = json.loads(path.read_text())
    if not BUCKET.fullmatch(values["BUCKET"]):
        raise ValueError("Invalid bucket.")
    return values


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


def upload(client: Any, bucket: str, key: str, archive: int, recipient: str) -> EncryptedStream:
    transfer = importlib.import_module("boto3.s3.transfer")
    config = transfer.TransferConfig(
        multipart_threshold=BLOCK, multipart_chunksize=BLOCK, use_threads=False
    )
    with subprocess.Popen(
        ["age", "-r", recipient], stdin=archive, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    ) as process:
        stream = EncryptedStream(cast("IO[bytes]", process.stdout))
        client.upload_fileobj(stream, bucket, key, Config=config)
        if process.wait() or not stream.size:
            raise ValueError("Encryption failed.")
    verify(client, bucket, key, stream.size, stream.digest.hexdigest())
    return stream


def complete(objects: list[str]) -> list[str]:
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
    published = complete(objects)
    if not published or published[-1] != newest:
        raise ValueError("Missing or superseded copy.")
    # Retain one successful snapshot per UTC date, even after an interrupted retry.
    nights = {stem[:16]: stem for stem in published}
    keep = set(list(nights.values())[-7:])
    for key in objects:
        stem = key.split(".", 1)[0]
        if stem <= newest and stem not in keep:
            client.delete_object(Bucket=bucket, Key=key)


def archive_prefix(name: str) -> str:
    if not ARCHIVE.fullmatch(name):
        raise ValueError("Invalid hourly archive name.")
    return PREFIX + Path(name).stem


def send(archive: int, manifest: dict[str, Any]) -> float | None:
    config = settings(CONFIG)
    bucket, recipient = config["BUCKET"], config["RECIPIENT"]
    if not RECIPIENT.fullmatch(recipient):
        raise ValueError("Invalid age recipient.")
    prefix = archive_prefix(manifest["object"])
    client = storage(config)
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

    results = client.list_objects_v2(Bucket=bucket, Prefix="drill/").get("Contents", [])
    if not results:
        return None
    latest = max(results, key=lambda item: item["LastModified"])
    return float(latest["LastModified"].timestamp()) if latest["Key"] == "drill/passed" else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Send an hourly archive and read it back.")
    parser.add_argument("archive", type=int, help="Inherited hourly dump descriptor")
    print(json.dumps(send(parser.parse_args().archive, json.load(sys.stdin))))
