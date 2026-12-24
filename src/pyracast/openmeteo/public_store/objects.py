import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from threading import Lock
from time import monotonic

import httpx
import numpy as np
import numpy.typing as npt
from omfiles import OmFileReader

from pyracast.background.deadlines import HTTP_BODY_SECONDS
from pyracast.outbound import TIMEOUT, UnboundedResponseError, read_bounded

from ..access import Road
from ..client import HOSTS, Endpoint, OpenMeteoError

STORE_ADDRESS = f"https://{HOSTS[Road.STORE, Endpoint.SINGLE_RUNS]}"

# One run at one point takes 31 to 57 requests and at most 0.4 MB.
MAX_REQUESTS = 120
MAX_BYTES = 4 * 1024 * 1024
MAX_PART_BYTES = 1024 * 1024
# The description of a file stands in its last kilobyte.
_TAIL_BYTES = 2048
_DOCUMENT_BYTES = 256 * 1024
_MAX_CHUNK_VALUES = 100_000
_FILE_ERRORS = (ValueError, RuntimeError, IndexError, TypeError)


def unreadable() -> OpenMeteoError:
    return OpenMeteoError("invalid_provider_schema", retryable=False)


def _unreachable(status: int | None = None) -> OpenMeteoError:
    return OpenMeteoError("provider_request_failed", retryable=True, status_code=status)


def store_client() -> httpx.Client:
    return httpx.Client(
        base_url=STORE_ADDRESS,
        timeout=TIMEOUT,
        follow_redirects=False,
        trust_env=False,
        headers={"Accept-Encoding": "identity"},
    )


class ObjectMissingError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class _Part:
    start: int
    body: bytes
    size: int
    version: str


class StoreObjects:
    """Parts of the store's objects, read within one limit of time, requests and bytes.

    Different objects may be read side by side.
    """

    def __init__(self, client: httpx.Client) -> None:
        self._client = client
        self._started = monotonic()
        # The first part read of each object, which fixes its size and version.
        self._held: dict[str, _Part] = {}
        self._requests = 0
        self._bytes = 0
        self._counting = Lock()

    def document(self, path: str) -> object:
        try:
            return json.loads(self._read(path, f"0-{_DOCUMENT_BYTES - 1}").body)
        except ValueError, RecursionError:
            raise unreadable() from None

    def size(self, path: str) -> int:
        self._held[path] = self._read(path, f"-{_TAIL_BYTES}")
        return self._held[path].size

    def part(self, path: str, start: int, count: int) -> bytes:
        if start < 0 or not 0 < count <= MAX_PART_BYTES:
            raise unreadable()
        held = self._held.get(path)
        if held and held.start <= start and start + count <= held.start + len(held.body):
            return held.body[start - held.start : start - held.start + count]
        if held and start + count > held.size:
            raise unreadable()
        part = self._read(path, f"{start}-{start + count - 1}", held.version if held else "")
        if (part.start, len(part.body)) != (start, count) or (
            held and (held.size, held.version) != (part.size, part.version)
        ):
            raise unreadable()
        self._held.setdefault(path, part)
        return part.body

    def _read(self, path: str, span: str, version: str = "") -> _Part:
        with self._counting:
            if (
                self._requests >= MAX_REQUESTS
                or self._bytes >= MAX_BYTES
                or monotonic() - self._started > HTTP_BODY_SECONDS
            ):
                raise _unreachable()
            self._requests += 1
        headers = {"Range": f"bytes={span}"}
        if version:
            # An object replaced between two reads answers 412 instead of mixing both versions.
            headers["If-Match"] = version
        try:
            with self._client.stream("GET", f"/{path}", headers=headers) as response:
                if response.status_code == 404:
                    raise ObjectMissingError(path)
                if response.status_code != 206:
                    raise _unreachable(response.status_code)
                body = read_bounded(response, self._started, limit=MAX_PART_BYTES)
        except httpx.HTTPError, UnboundedResponseError:
            raise _unreachable() from None
        with self._counting:
            self._bytes += len(body)
        place = re.fullmatch(
            r"bytes ([0-9]+)-[0-9]+/([0-9]+)", response.headers.get("Content-Range", "")
        )
        served = response.headers.get("ETag", "")
        # Only a strong tag, which is quoted and has no prefix, can hold the next reads to one file.
        if place is None or not served.startswith('"'):
            raise unreadable()
        return _Part(int(place[1]), body, int(place[2]), served)


class _Files:
    """What the file reader asks of a file system. It hides our errors, so the last one is kept."""

    def __init__(self, objects: StoreObjects) -> None:
        self._objects = objects
        self.error: Exception | None = None

    def size(self, path: str) -> int:
        return self._objects.size(path)

    def cat_file(self, path: str, start: int, end: int) -> bytes:
        try:
            return self._objects.part(path, start, end - start)
        except Exception as error:
            self.error = error
            raise


class StoredArray:
    def __init__(self, objects: StoreObjects, path: str, grid: tuple[int, int]) -> None:
        self._files = _Files(objects)
        self._reader = self._decoded(lambda: OmFileReader.from_fsspec(self._files, path))
        self.shape: tuple[int, ...] = self._reader.shape
        if self.shape[:2] != grid or not (
            0 < np.prod(self._reader.chunks, dtype=float) <= _MAX_CHUNK_VALUES
        ):
            raise unreadable()

    def read(self, *index: int | slice) -> npt.NDArray[np.float32]:
        return self._decoded(lambda: np.asarray(self._reader.read_array(index), dtype=np.float32))

    def reference_time(self) -> int:
        return self._decoded(
            lambda: int(self._reader.get_child_by_name("forecast_reference_time").read_scalar())
        )

    def times(self) -> npt.NDArray[np.int64]:
        return self._decoded(
            lambda: np.asarray(
                self._reader.get_child_by_name("time").read_array(slice(None)), dtype=np.int64
            )
        )

    def _decoded[Value](self, decode: Callable[[], Value]) -> Value:
        try:
            return decode()
        except _FILE_ERRORS as error:
            raise self._files.error or unreadable() from error
