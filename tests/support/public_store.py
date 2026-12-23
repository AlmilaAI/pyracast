import json
import re
from base64 import b64decode
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "public_store" / "recorded.json"
HOST = "openmeteo.s3.amazonaws.com"
RECORDED: dict[str, Any] = json.loads(FIXTURE.read_bytes())


@dataclass(frozen=True)
class StoredObject:
    size: int
    pieces: tuple[tuple[int, bytes], ...]
    etag: str = '"recorded"'

    def read(self, start: int, end: int) -> bytes:
        """Only the pieces that a reader needed were recorded; the bytes between them are zero."""
        body = bytearray(end - start)
        found = False
        for at, piece in self.pieces:
            low, high = max(at, start), min(at + len(piece), end)
            if low < high:
                body[low - start : high - start] = piece[low - at : high - at]
                found = True
        assert found, f"bytes {start} to {end} were not recorded"
        return bytes(body)


def whole(body: bytes) -> StoredObject:
    return StoredObject(len(body), ((0, body),))


class PublicStore:
    def __init__(self, objects: dict[str, StoredObject]) -> None:
        self.objects = objects
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.scheme, request.url.host) == ("GET", "https", HOST)
        assert not request.url.query
        self.requests.append(request)
        held = self.objects.get(request.url.path.removeprefix("/"))
        if held is None:
            return self._refusal(404, "NoSuchKey")
        if request.headers.get("If-Match", held.etag) != held.etag:
            return self._refusal(412, "PreconditionFailed")
        asked = re.fullmatch(r"bytes=(\d*)-(\d*)", request.headers["Range"])
        assert asked is not None
        if asked[1]:
            start, end = int(asked[1]), min(int(asked[2]) + 1, held.size)
        else:
            start, end = max(held.size - int(asked[2]), 0), held.size
        if start >= held.size:
            return self._refusal(416, "InvalidRange")
        return httpx.Response(
            206,
            content=held.read(start, end),
            headers={"Content-Range": f"bytes {start}-{end - 1}/{held.size}", "ETag": held.etag},
        )

    @staticmethod
    def _refusal(status: int, code: str) -> httpx.Response:
        return httpx.Response(status, text=f"<Error><Code>{code}</Code></Error>")


def recorded_store() -> PublicStore:
    return PublicStore(
        {
            path: StoredObject(
                held["size"], tuple((at, b64decode(piece)) for at, piece in held["pieces"])
            )
            for path, held in RECORDED["objects"].items()
        }
    )


def recorded_run(answer: dict[str, Any]) -> datetime:
    return datetime.fromisoformat(f"{answer['run']}:00").replace(tzinfo=UTC)
