from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import datetime
from time import monotonic
from types import TracebackType
from typing import Self

from pyracast.hosted_weather.capacity import FREE_HISTORY_AT_ONCE
from pyracast.hosted_weather.fetching import fetch_history_item
from pyracast.openmeteo.access import Access, Road
from pyracast.openmeteo.client import KeptConnections, OpenMeteoError
from pyracast.openmeteo.fetch import fetch_runs_from_store
from pyracast.openmeteo.public_store.child import RUNS_SIDE_BY_SIDE
from pyracast.openmeteo.series import ModelSeries, Point

from .weather_history_reservations import ArmedCall

# The free service answers in 0.1 to 1.3 seconds; one that takes longer is asked one at a time.
SLOW_ANSWER_SECONDS = 3.0


@dataclass(frozen=True, slots=True)
class Answer:
    road: Road
    call: ArmedCall
    response: ModelSeries | OpenMeteoError
    seconds: float


class WeatherLanes:
    """The requests of one point's turn that are under way: one reader with many runs of the public
    store, and beside it a few calls of the free service.

    Its threads touch only the network and the reader; the caller keeps the database to itself.
    """

    def __init__(self, access: Access, point: Point, now: Callable[[], datetime]) -> None:
        self._access = access
        self._point = point
        self._now = now
        self._pool = ThreadPoolExecutor(FREE_HISTORY_AT_ONCE + 1, thread_name_prefix="weather-lane")
        self._kept = KeptConnections(FREE_HISTORY_AT_ONCE)
        self._under_way: dict[Future[list[Answer]], Road] = {}
        # Each turn begins with one call at a time, also the turn that follows a refusal.
        self._free_at_once = 1

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        _type: type[BaseException] | None,
        _error: BaseException | None,
        _trace: TracebackType | None,
    ) -> None:
        self._pool.shutdown(cancel_futures=True)
        self._kept.release()

    @property
    def busy(self) -> bool:
        return bool(self._under_way)

    def places(self, road: Road) -> int:
        taken = list(self._under_way.values()).count(road)
        if road == Road.STORE:
            return 0 if taken else RUNS_SIDE_BY_SIDE
        return max(0, self._free_at_once - taken)

    def start(self, road: Road, calls: tuple[ArmedCall, ...]) -> None:
        if road == Road.STORE:
            if calls:
                self._under_way[self._pool.submit(self._read, calls)] = road
            return
        for call in calls:
            self._under_way[self._pool.submit(self._ask, road, call)] = road

    def answers(self, timeout: float | None = None) -> list[Answer]:
        """What has arrived, after a wait for the first."""
        done, _ = wait(self._under_way, timeout=timeout, return_when=FIRST_COMPLETED)
        for future in done:
            del self._under_way[future]
        arrived = [answer for future in done for answer in future.result()]
        for answer in arrived:
            if answer.road != Road.STORE:
                self._pace(answer.seconds)
        return arrived

    def _pace(self, seconds: float) -> None:
        quick = seconds < SLOW_ANSWER_SECONDS
        self._free_at_once = min(self._free_at_once + 1, FREE_HISTORY_AT_ONCE) if quick else 1

    def _read(self, calls: tuple[ArmedCall, ...]) -> list[Answer]:
        asked = monotonic()
        responses = fetch_runs_from_store(
            self._access.by(Road.STORE),
            self._point,
            [(call.item.model, call.item.window) for call in calls],
            now=self._now,
        )
        return [
            Answer(Road.STORE, call, response, monotonic() - asked)
            for call, response in zip(calls, responses, strict=True)
        ]

    def _ask(self, road: Road, call: ArmedCall) -> list[Answer]:
        response: ModelSeries | OpenMeteoError
        asked = monotonic()
        try:
            response = fetch_history_item(
                call.item,
                self._access.by(road),
                self._point,
                now=self._now,
                # An armed call has its admission.
                before_send=lambda: None,
                kept=self._kept,
            )
        except OpenMeteoError as error:
            response = error
        return [Answer(road, call, response, monotonic() - asked)]
