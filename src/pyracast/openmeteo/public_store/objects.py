import json
import math
import re
from collections.abc import Callable, Mapping
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from threading import Lock, local
from time import monotonic

import httpx
import numpy as np
import numpy.typing as npt
from omfiles import OmFileReader

from pyracast.background.deadlines import (
    HTTP_BODY_SECONDS,
    HTTP_CONNECT_SECONDS,
    HTTP_READ_SECONDS,
)
from pyracast.outbound import TIMEOUT, UnboundedResponseError, read_bounded
from pyracast.provider_retry import retry_after_within_a_day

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


def _unreachable(
    status: int | None = None, *, retry_after_seconds: int | None = None
) -> OpenMeteoError:
    return OpenMeteoError(
        "provider_request_failed",
        retryable=True,
        status_code=status,
        retry_after_seconds=retry_after_seconds,
    )


def store_client(
    address: str = "", params: Mapping[str, str] | None = None, *, connections: int = 20
) -> httpx.Client:
    return httpx.Client(
        base_url=address or STORE_ADDRESS,
        params=params,
        timeout=TIMEOUT,
        follow_redirects=False,
        trust_env=False,
        limits=httpx.Limits(max_keepalive_connections=connections, max_connections=100),
        headers={"Accept-Encoding": "identity"},
    )


class ObjectMissingError(Exception):
    pass


@dataclass(frozen=True, slots=True, kw_only=True)
class Limits:
    requests: int
    bytes: int
    part_bytes: int
    seconds: float
    # A pause before a busy store is asked again, while the time lasts; without it a refusal stands.
    pause: Callable[[], None] | None = None
    # For a store whose connections can sink to a trickle: the time of one part, before it is
    # asked for again on a new connection. Each further try of the part has as much more; without
    # a pause there is one.
    stalled_after_seconds: float | None = None
    # How long one part is asked for again, so that a store that is down does not take all the time.
    part_seconds: float = math.inf


@dataclass(frozen=True, slots=True)
class _Part:
    start: int
    body: bytes
    size: int
    version: str
    generation: datetime | None


# Cap inner 5xx retries so a persistent 503 returns promptly to the scheduler with its status.
_MAX_SERVER_RETRIES = 3


class StoreObjects:
    """Parts of the store's objects, read within one limit of time, requests and bytes.

    Objects and their parts may be read side by side.
    """

    def __init__(self, client: httpx.Client, limits: Limits | None = None) -> None:
        self._client = client
        self._limits = limits or Limits(
            requests=MAX_REQUESTS,
            bytes=MAX_BYTES,
            part_bytes=MAX_PART_BYTES,
            seconds=HTTP_BODY_SECONDS,
        )
        self._started = monotonic()
        self._changes: set[datetime | None] = set()
        # The first part read of each object, which fixes its size and version.
        self._held: dict[str, _Part] = {}
        self._requests = 0
        self.bytes = 0
        self._counting = Lock()

    @property
    def newest_change(self) -> datetime | None:
        """When the store last changed what was read so far; none if it does not say for a part."""
        with self._counting:
            changes = {change for change in self._changes if change}
            return max(changes) if changes and None not in self._changes else None

    def version(self, path: str) -> str:
        return self._held[path].version

    def generation(self, path: str) -> datetime | None:
        return self._held[path].generation

    def document(self, path: str) -> object:
        try:
            return json.loads(self.whole(path, _DOCUMENT_BYTES))
        except ValueError, RecursionError:
            raise unreadable() from None

    def whole(self, path: str, most: int) -> bytes:
        part = self._read(path, f"0-{most - 1}")
        if (part.start, len(part.body)) != (0, part.size):
            raise unreadable()
        return part.body

    def size(self, path: str) -> int:
        self._held[path] = self._read(path, f"-{_TAIL_BYTES}")
        return self._held[path].size

    def opened(self, path: str, count: int) -> tuple[int, bytes]:
        """The size of an object and its first bytes, for stores that serve no last bytes."""
        part = self._read(path, f"0-{count - 1}")
        if (part.start, len(part.body)) != (0, min(count, part.size)):
            raise unreadable()
        self._held[path] = part
        return part.size, part.body

    def release(self, path: str) -> None:
        """Forgets an object that is read, whose first part would stay in memory."""
        self._held.pop(path, None)

    def part(self, path: str, start: int, count: int) -> bytes:
        if start < 0 or not 0 < count <= self._limits.part_bytes:
            raise unreadable()
        held = self._held.get(path)
        if held and held.start <= start and start + count <= held.start + len(held.body):
            return held.body[start - held.start : start - held.start + count]
        if held and start + count > held.size:
            raise unreadable()
        part = self._read(path, f"{start}-{start + count - 1}", held.version if held else "")
        # Of parts asked for side by side the first to arrive fixes the version.
        first = self._held.setdefault(path, part)
        if (part.start, len(part.body)) != (start, count) or (
            (first.size, first.version) != (part.size, part.version)
        ):
            raise unreadable()
        return part.body

    def _read(self, path: str, span: str, version: str = "") -> _Part:
        attempt = 0
        asked = monotonic()
        last_error: OpenMeteoError | None = None
        while True:
            attempt += 1
            try:
                self._count_request()
            except OpenMeteoError:
                if last_error is not None and last_error.status_code is not None:
                    raise last_error from None
                raise
            try:
                return self._read_once(path, span, version, attempt)
            except OpenMeteoError as error:
                last_error = error
                if (
                    not self._may_pass(error)
                    or (error.status_code is not None and attempt > _MAX_SERVER_RETRIES)
                    or monotonic() - asked > self._limits.part_seconds
                    or (self._limits.pause is None and attempt > 1)
                ):
                    raise
            if self._limits.pause is not None:
                self._limits.pause()

    def _may_pass(self, error: OpenMeteoError) -> bool:
        if error.status_code is None:
            return error.retryable and self._limits.stalled_after_seconds is not None
        return (
            error.status_code >= 500
            and error.retry_after_seconds is None
            and self._limits.pause is not None
        )

    def _count_request(self) -> None:
        with self._counting:
            if (
                self._requests >= self._limits.requests
                or self.bytes >= self._limits.bytes
                or monotonic() - self._started > self._limits.seconds
            ):
                raise _unreachable()
            self._requests += 1

    def _read_once(self, path: str, span: str, version: str, attempt: int) -> _Part:
        until, timeout = self._started + self._limits.seconds, TIMEOUT
        if self._limits.stalled_after_seconds is not None:
            patience = self._limits.stalled_after_seconds * attempt
            until = min(until, monotonic() + patience)
            timeout = httpx.Timeout(min(patience, HTTP_READ_SECONDS), connect=HTTP_CONNECT_SECONDS)
        headers = {"Range": f"bytes={span}"}
        if version:
            # An object replaced between two reads answers 412 instead of mixing both versions.
            headers["If-Match"] = version
        try:
            with self._client.stream(
                "GET", f"/{path}", headers=headers, timeout=timeout
            ) as response:
                if response.status_code == 404:
                    raise ObjectMissingError(path)
                if response.status_code != 206:
                    retry_after = (
                        retry_after_within_a_day(
                            response.headers.get("Retry-After"), "weather_store"
                        )
                        if response.status_code in {429, 503}
                        else None
                    )
                    raise _unreachable(response.status_code, retry_after_seconds=retry_after)
                body = read_bounded(
                    response,
                    until - HTTP_BODY_SECONDS,
                    limit=self._limits.part_bytes,
                )
        except httpx.HTTPError, UnboundedResponseError:
            raise _unreachable() from None
        changed = _changed_at(response)
        with self._counting:
            self.bytes += len(body)
            self._changes.add(changed)
        place = re.fullmatch(
            r"bytes ([0-9]+)-[0-9]+/([0-9]+)", response.headers.get("Content-Range", "")
        )
        served = response.headers.get("ETag", "")
        # Only a strong tag, which is quoted and has no prefix, can hold the next reads to one file.
        if place is None or not served.startswith('"'):
            raise unreadable()
        return _Part(int(place[1]), body, int(place[2]), served, _generation_at(response))


def _changed_at(response: httpx.Response) -> datetime | None:
    try:
        return parsedate_to_datetime(response.headers["Last-Modified"])
    except KeyError, ValueError:
        return None


def _generation_at(response: httpx.Response) -> datetime | None:
    try:
        micros = int(response.headers["x-goog-generation"])
        return (
            datetime(1970, 1, 1, tzinfo=UTC) + timedelta(microseconds=micros)
            if micros > 0
            else None
        )
    except KeyError, ValueError, OverflowError:
        return None


class SharedObjects(StoreObjects):
    _BLOCK_BYTES = 8 * 1024

    def __init__(self, client: httpx.Client, limits: Limits) -> None:
        super().__init__(client, limits)
        self._parts: dict[tuple[str, str, str], Future[_Part]] = {}

    def part(self, path: str, start: int, count: int) -> bytes:
        held = self._held.get(path)
        block = start // self._BLOCK_BYTES * self._BLOCK_BYTES
        if (
            held is None
            or start < 0
            or count <= 0
            or start + count > min(block + self._BLOCK_BYTES, held.size)
            or held.start <= start
        ):
            return super().part(path, start, count)
        body = super().part(path, block, min(self._BLOCK_BYTES, held.size - block))
        return body[start - block : start - block + count]

    def _read(self, path: str, span: str, version: str = "") -> _Part:
        key = path, span, version
        with self._counting:
            if key not in self._parts:
                pending: Future[_Part] = Future()
                self._parts[key] = pending
                owner = True
            else:
                pending = self._parts[key]
                owner = False
        if owner:
            try:
                pending.set_result(super()._read(path, span, version))
            except Exception as error:
                pending.set_exception(error)
        return pending.result()


class _Files(local):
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
        self._files.error = None
        try:
            return decode()
        except _FILE_ERRORS as error:
            raise self._files.error or unreadable() from error
