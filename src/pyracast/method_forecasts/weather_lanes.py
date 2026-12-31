from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from threading import Condition
from time import monotonic
from types import MappingProxyType, TracebackType
from typing import Self

from pyracast.hosted_weather.capacity import FREE_HISTORY_AT_ONCE
from pyracast.hosted_weather.fetching import fetch_fixed_days, fetch_history_item
from pyracast.hosted_weather.plan import HistoryItem
from pyracast.openmeteo.access import Access, Road
from pyracast.openmeteo.client import KeptConnections, OpenMeteoError, RequestNotSentError
from pyracast.openmeteo.fetch import fetch_runs_from_store
from pyracast.openmeteo.public_store.child import RUNS_SIDE_BY_SIDE, HeldSteps
from pyracast.openmeteo.series import Model, ModelSeries, Point

from .weather_history_reservations import ArmedCall

# The free service answers in 0.1 to 1.3 seconds; one that takes longer is asked one at a time.
SLOW_ANSWER_SECONDS = 3.0


@dataclass(frozen=True, slots=True)
class Answer:
    road: Road
    call: ArmedCall
    response: ModelSeries | OpenMeteoError
    seconds: float
    # Whether one request asked for this item and for others.
    shared: bool = False


@dataclass(frozen=True, slots=True)
class Departure:
    """Items whose requests stand ready to leave; their thread waits for the calls that may."""

    road: Road
    items: tuple[HistoryItem, ...]
    calls: Future[tuple[ArmedCall, ...]] = field(default_factory=Future)


class WeatherLanes:
    """The requests of one point's turn that are under way: one reader with many runs of the public
    store, and beside it a few calls of the free service.

    Its threads touch only the network and the reader. The caller keeps the database to itself and
    books each call at the last moment before it leaves, so one that never gets there costs nothing.
    """

    def __init__(self, access: Access, point: Point, now: Callable[[], datetime]) -> None:
        self._access = access
        self._point = point
        self._now = now
        self._pool = ThreadPoolExecutor(FREE_HISTORY_AT_ONCE + 1, thread_name_prefix="weather-lane")
        self._kept = KeptConnections(FREE_HISTORY_AT_ONCE)
        self._under_way: dict[Future[list[Answer]], Road] = {}
        self._news = Condition()
        self._departures: list[Departure] = []
        # All that ever stood at the wire; a thread waits there until it has its answer.
        self._at_wire: list[Departure] = []
        self._done: list[Future[list[Answer]]] = []
        self._closed = False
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
        self.close()
        self._pool.shutdown(cancel_futures=True)
        self._kept.release()

    @property
    def under_way(self) -> int:
        return len(self._under_way)

    def places(self, road: Road) -> int:
        taken = list(self._under_way.values()).count(road)
        if road == Road.STORE:
            return 0 if taken else RUNS_SIDE_BY_SIDE
        return max(0, self._free_at_once - taken)

    def start(
        self,
        road: Road,
        items: tuple[HistoryItem, ...],
        held: Mapping[tuple[Model, datetime], HeldSteps] = MappingProxyType({}),
    ) -> None:
        """The items share one reader or one request. `held` are the steps of runs that the reader
        need not take from the public store."""
        job = (
            self._pool.submit(self._read, items, held)
            if road == Road.STORE
            else self._pool.submit(self._ask, road, items)
        )
        self._under_way[job] = road
        job.add_done_callback(self._ended)

    def _ended(self, job: Future[list[Answer]]) -> None:
        with self._news:
            self._done.append(job)
            self._news.notify()

    def wait(self, timeout: float | None = None) -> None:
        """Until a call stands ready to leave or an answer has arrived."""
        with self._news:
            self._news.wait_for(lambda: self._departures or self._done, timeout)

    def departures(self) -> list[Departure]:
        with self._news:
            ready, self._departures = self._departures, []
            return ready

    def answers(self) -> list[Answer]:
        """What has arrived."""
        with self._news:
            done, self._done = self._done, []
        # A job that broke is no longer under way either.
        jobs = [(job, self._under_way.pop(job)) for job in done]
        arrived = []
        for job, road in jobs:
            answers = job.result()
            if road != Road.STORE and answers:
                self._pace(answers[0].seconds)
            arrived += answers
        return arrived

    def close(self) -> None:
        """Lets no further call leave; those under way still arrive."""
        with self._news:
            self._closed = True
            self._departures.clear()
            for departure in self._at_wire:
                if not departure.calls.done():
                    departure.calls.set_result(())

    def _leaving(self, road: Road, items: tuple[HistoryItem, ...]) -> tuple[ArmedCall, ...]:
        departure = Departure(road, items)
        with self._news:
            if self._closed:
                return ()
            self._departures.append(departure)
            self._at_wire.append(departure)
            self._news.notify()
        return departure.calls.result()

    def _pace(self, seconds: float) -> None:
        quick = seconds < SLOW_ANSWER_SECONDS
        self._free_at_once = min(self._free_at_once + 1, FREE_HISTORY_AT_ONCE) if quick else 1

    def _read(
        self, items: tuple[HistoryItem, ...], held: Mapping[tuple[Model, datetime], HeldSteps]
    ) -> list[Answer]:
        calls = self._leaving(Road.STORE, items)
        if not calls:
            return []
        left = monotonic()
        responses = fetch_runs_from_store(
            self._access.by(Road.STORE),
            self._point,
            [(call.item.model, call.item.window) for call in calls],
            now=self._now,
            held=held,
        )
        seconds = monotonic() - left
        return [
            Answer(Road.STORE, call, response, seconds)
            for call, response in zip(calls, responses, strict=True)
        ]

    def _ask(self, road: Road, items: tuple[HistoryItem, ...]) -> list[Answer]:
        calls: tuple[ArmedCall, ...] = ()
        left = monotonic()

        def leave() -> None:
            nonlocal calls, left
            calls = self._leaving(road, items)
            if not calls:
                raise RequestNotSentError
            left = monotonic()

        responses: Sequence[ModelSeries | OpenMeteoError]
        access = self._access.by(road)
        try:
            if len(items) > 1:
                responses = fetch_fixed_days(
                    items, access, self._point, now=self._now, before_send=leave, kept=self._kept
                )
            else:
                (item,) = items
                responses = (
                    fetch_history_item(
                        item, access, self._point, now=self._now, before_send=leave, kept=self._kept
                    ),
                )
        except RequestNotSentError:
            return []
        except OpenMeteoError as error:
            responses = [error] * len(items)
        seconds = monotonic() - left
        answered = dict(zip(items, responses, strict=True))
        shared = len(items) > 1
        return [Answer(road, call, answered[call.item], seconds, shared) for call in calls]
