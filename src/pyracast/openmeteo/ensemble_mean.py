"""Light of Google's WeatherNext 3, the mean of its members, from the newest run of the service.

The service names no run in this answer; only the model's note says which one it holds.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time

import httpx

from .access import Access, Mode
from .client import (
    Endpoint,
    ExchangeKind,
    ExchangeMeter,
    ExchangeSpec,
    OpenMeteoError,
    get_json,
)
from .satellite import GHI_VARIABLE, HOUR, decode_light
from .series import decode_metadata, stamp

MODEL = "google_weathernext3_ensemble_mean"
HOURS = 24
_NOTE_PATH = f"/data/{MODEL}/static/meta.json"
_LIGHT_PATH = "/v1/ensemble"
# An answer names its place on a grid of 0.05°, not the cell of 0.1° whose light it holds.
_PLACE_WITHIN_DEGREES = 0.03


@dataclass(frozen=True, slots=True)
class RunNote:
    starts_at: datetime
    available_at: datetime


def unreadable() -> OpenMeteoError:
    return OpenMeteoError("invalid_provider_schema", retryable=False)


@dataclass(frozen=True)
class EnsembleMean:
    client: httpx.Client
    access: Access
    clock: Callable[[], datetime]
    meter: ExchangeMeter
    last_start: datetime

    def __post_init__(self) -> None:
        if self.access.mode != Mode.PAID:
            raise OpenMeteoError("paid_mode_required", retryable=False)

    def note(self) -> RunNote:
        """The newest run that the service says it holds."""
        payload = self._ask(ExchangeKind.METADATA, _NOTE_PATH, (), variables=0, hours=0)
        starts_at, available_at = decode_metadata(payload)
        if starts_at is None or available_at is None or available_at < starts_at:
            raise unreadable()
        return RunNote(starts_at, available_at)

    def light(
        self, points: Sequence[tuple[float, float]], day: date
    ) -> list[tuple[float | None, ...]]:
        """W/m² for each point and hour of a UTC day, the mean of the hour."""
        midnight = datetime.combine(day, time(), UTC)
        ends = [midnight + hour * HOUR for hour in range(1, HOURS + 1)]
        params = (
            ("latitude", ",".join(str(latitude) for latitude, _ in points)),
            ("longitude", ",".join(str(longitude) for _, longitude in points)),
            ("models", MODEL),
            ("hourly", GHI_VARIABLE),
            ("timezone", "GMT"),
            ("cell_selection", "nearest"),
            ("start_hour", stamp(ends[0])),
            ("end_hour", stamp(ends[-1])),
        )
        payload = self._ask(
            ExchangeKind.ENSEMBLE,
            _LIGHT_PATH,
            params,
            variables=1,
            hours=HOURS,
            places=len(points),
        )
        # One point is answered by itself, several by a list in the order asked.
        answers = [payload] if len(points) == 1 else payload
        if not isinstance(answers, list) or len(answers) != len(points):
            raise unreadable()
        return [
            tuple(
                decode_light(
                    answer, point, ends, (GHI_VARIABLE,), within_degrees=_PLACE_WITHIN_DEGREES
                )[2][GHI_VARIABLE]
            )
            for point, answer in zip(points, answers, strict=True)
        ]

    def _ask(
        self,
        kind: ExchangeKind,
        path: str,
        params: tuple[tuple[str, str], ...],
        *,
        variables: int,
        hours: int,
        places: int = 1,
    ) -> object:
        if self.clock() > self.last_start:
            raise OpenMeteoError("request_time_spent", retryable=True)
        spec = ExchangeSpec(
            self.access.mode,
            Endpoint.ENSEMBLE,
            kind,
            path,
            variables,
            hours,
            location_count=places,
        )
        payload, _record = get_json(
            self.client,
            self.access,
            spec.endpoint,
            path,
            params,
            self.clock,
            meter=self.meter,
            spec=spec,
        )
        return payload
