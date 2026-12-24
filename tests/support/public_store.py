import json
import re
import sys
from base64 import b64decode
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import Any

import httpx

from pyracast.openmeteo.client import OpenMeteoError

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "public_store" / "recorded.json"
HOST = "openmeteo.s3.amazonaws.com"
RECORDED: dict[str, Any] = json.loads(FIXTURE.read_bytes())


@dataclass(frozen=True)
class StoredObject:
    size: int
    pieces: tuple[tuple[int, bytes], ...]
    etag: str = '"recorded"'
    changed: str = ""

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


def damaged(held: StoredObject, at: int, value: int) -> StoredObject:
    body = bytearray(held.read(at, at + 1))
    body[0] = value
    return replace(held, pieces=(*held.pieces, (at, bytes(body))))


def refusal(status: int, code: str) -> httpx.Response:
    return httpx.Response(status, text=f"<Error><Code>{code}</Code></Error>")


def part_of(held: StoredObject | None, request: httpx.Request) -> httpx.Response:
    if held is None:
        return refusal(404, "NoSuchKey")
    if request.headers.get("If-Match", held.etag) != held.etag:
        return refusal(412, "PreconditionFailed")
    asked = re.fullmatch(r"bytes=(\d*)-(\d*)", request.headers["Range"])
    assert asked is not None
    if asked[1]:
        start, end = int(asked[1]), min(int(asked[2]) + 1, held.size)
    else:
        start, end = max(held.size - int(asked[2]), 0), held.size
    if start >= held.size:
        return refusal(416, "InvalidRange")
    changed = {"Last-Modified": held.changed} if held.changed else {}
    return httpx.Response(
        206,
        content=held.read(start, end),
        headers={
            "Content-Range": f"bytes {start}-{end - 1}/{held.size}",
            "ETag": held.etag,
            **changed,
        },
    )


class PublicStore:
    def __init__(self, objects: dict[str, StoredObject]) -> None:
        self.objects = objects
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.scheme, request.url.host) == ("GET", "https", HOST)
        assert not request.url.query
        self.requests.append(request)
        return part_of(self.objects.get(request.url.path.removeprefix("/")), request)

    def damage(self, path: str, at: int, value: int) -> None:
        self.objects[path] = damaged(self.objects[path], at, value)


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


def store_is_down(*_: object) -> dict[str, object]:
    raise OpenMeteoError("provider_request_failed", retryable=True)


def reader_of(address: str) -> tuple[str, ...]:
    """The reading process, for a store at another address than the provider's."""
    package = "pyracast.openmeteo.public_store"
    return (
        sys.executable,
        "-I",
        "-c",
        f"import runpy; from {package} import objects; objects.STORE_ADDRESS = {address!r}; "
        f"runpy.run_module({package!r}, run_name='__main__')",
    )


@contextmanager
def served(answer: Callable[[httpx.Request], httpx.Response]) -> Iterator[str]:
    """The store on a loopback address, for a reader in another process."""

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            response = answer(
                httpx.Request("GET", f"https://{HOST}{self.path}", headers=dict(self.headers))
            )
            self.send_response(response.status_code)
            for name, value in response.headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(response.content)

        def log_message(self, format: str, *args: object) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.daemon_threads = True
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()
