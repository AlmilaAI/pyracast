"""PostgreSQL state for weather-centre asking cadence, backoff, road waits and concurrency."""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from django.db import connection
from django.db.models import Value
from django.db.models.functions import Coalesce

from .models import CentreRunState
from .point_history import WeatherPoint
from .runs import Road, Run, Source

# How long a dispatcher's queued claim holds before another dispatcher may re-queue a lost message.
DISPATCH_COOL = timedelta(seconds=30)
RENEWAL_REFUSAL_LIMIT = 3


@dataclass(frozen=True, slots=True)
class RunState:
    next_ask_at: datetime | None
    dispatched_at: datetime | None
    last_asked_at: datetime | None
    last_error: str


@dataclass(frozen=True, slots=True)
class ClaimedTry:
    broken_answers: int
    road_waits: dict[Road, datetime]
    point_refusals: dict[str, int]


def _as_dict(raw: object) -> dict[str, object]:
    if isinstance(raw, str):
        raw = json.loads(raw)
    return raw if isinstance(raw, dict) else {}


def parse_road_waits(raw: object, now: datetime) -> dict[Road, datetime]:
    waits: dict[Road, datetime] = {}
    for name, stamp in _as_dict(raw).items():
        until = datetime.fromisoformat(str(stamp)).astimezone(UTC)
        if until > now:
            waits[Road(name)] = until
    return waits


def _parse_refusals(raw: object) -> dict[str, int]:
    return {
        key: value
        for key, value in _as_dict(raw).items()
        if isinstance(key, str) and isinstance(value, int) and value > 0
    }


def refusal_key(day: date, point: WeatherPoint) -> str:
    return f"{day.isoformat()}|{point[0]},{point[1]}"


def load_boxes_and_states(since: datetime) -> tuple[set[datetime], dict[Run, RunState]]:
    """Loads WeatherNext boxes and active run states in one query."""
    boxes: set[datetime] = set()
    states: dict[Run, RunState] = {}
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT 0, NULL::smallint, starts_at, NULL::timestamptz, NULL::timestamptz,
                   NULL::timestamptz, NULL::text
            FROM weather_centres_weathernextbox
            WHERE starts_at >= %s
            UNION ALL
            SELECT 1, source, starts_at, next_ask_at, dispatched_at, last_asked_at, last_error
            FROM weather_centres_centrerunstate
            WHERE starts_at >= %s
            """,
            [since, since],
        )
        for (
            kind,
            source,
            starts_at,
            next_ask,
            dispatched,
            last_asked,
            last_error,
        ) in cursor.fetchall():
            if kind == 0:
                boxes.add(starts_at)
            else:
                states[Run(Source(source), starts_at)] = RunState(
                    next_ask_at=next_ask,
                    dispatched_at=dispatched,
                    last_asked_at=last_asked,
                    last_error=last_error or "",
                )
    return boxes, states


def save_road_wait(run: Run, road: Road, until: datetime) -> None:
    """Persists a road wait immediately so a crash on another road never forgets it."""
    with connection.cursor() as cursor:
        cursor.execute(
            """
            UPDATE weather_centres_centrerunstate
            SET road_waits = jsonb_set(
                road_waits,
                ARRAY[%s],
                to_jsonb(%s::text),
                true
            )
            WHERE source = %s AND starts_at = %s
            """,
            [road.value, until.astimezone(UTC).isoformat(), int(run.source), run.starts_at],
        )


def claim_dispatch(run: Run, now: datetime) -> bool:
    """Claims a dispatch slot atomically so two dispatchers never queue the same run at once."""
    with connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO weather_centres_centrerunstate
                (source, starts_at, next_ask_at, dispatched_at, last_asked_at, broken_answers,
                 last_error, first_seen_at, held_at, road_waits, point_refusals)
            VALUES (%s, %s, NULL, %s, NULL, 0, '', NULL, NULL, '{}'::jsonb, '{}'::jsonb)
            ON CONFLICT (source, starts_at) DO UPDATE
            SET dispatched_at = EXCLUDED.dispatched_at
            WHERE (weather_centres_centrerunstate.next_ask_at IS NULL
                   OR weather_centres_centrerunstate.next_ask_at <= %s)
              AND (weather_centres_centrerunstate.dispatched_at IS NULL
                   OR weather_centres_centrerunstate.dispatched_at <= %s)
            RETURNING id
            """,
            [int(run.source), run.starts_at, now, now, now - DISPATCH_COOL],
        )
        return cursor.fetchone() is not None


def claim_try(run: Run, now: datetime) -> ClaimedTry | None:
    """Atomically claims one worker attempt and records crash-safe failure backoff before I/O."""
    with connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO weather_centres_centrerunstate
                (source, starts_at, next_ask_at, dispatched_at, last_asked_at, broken_answers,
                 last_error, first_seen_at, held_at, road_waits, point_refusals)
            VALUES (%s, %s, %s + INTERVAL '1 minute', NULL, %s, 1, 'interrupted',
                    NULL, NULL, '{}'::jsonb, '{}'::jsonb)
            ON CONFLICT (source, starts_at) DO UPDATE
            SET broken_answers = weather_centres_centrerunstate.broken_answers + 1,
                last_asked_at = EXCLUDED.last_asked_at,
                dispatched_at = NULL,
                held_at = NULL,
                last_error = 'interrupted',
                next_ask_at = %s + (
                    CASE LEAST(weather_centres_centrerunstate.broken_answers + 1, 5)
                        WHEN 1 THEN INTERVAL '1 minute'
                        WHEN 2 THEN INTERVAL '2 minutes'
                        WHEN 3 THEN INTERVAL '4 minutes'
                        WHEN 4 THEN INTERVAL '8 minutes'
                        ELSE INTERVAL '15 minutes'
                    END
                )
            WHERE weather_centres_centrerunstate.next_ask_at IS NULL
               OR weather_centres_centrerunstate.next_ask_at <= %s
            RETURNING broken_answers, road_waits, point_refusals
            """,
            [int(run.source), run.starts_at, now, now, now, now],
        )
        row = cursor.fetchone()
    if row is None:
        return None
    broken, waits, refusals = row
    return ClaimedTry(
        broken_answers=int(broken),
        road_waits=parse_road_waits(waits, now),
        point_refusals=_parse_refusals(refusals),
    )


def record_outcome(
    run: Run,
    *,
    now: datetime,
    next_ask: datetime | None,
    broken_answers: int,
    last_error: str,
    first_seen_at: datetime | None,
    held_at: datetime | None,
    road_waits: Mapping[Road, datetime],
    point_refusals: Mapping[str, int],
) -> None:
    """Stores the finished attempt's schedule, error, provenance timestamps and waits."""
    active_waits = {
        road.value: until.astimezone(UTC).isoformat()
        for road, until in road_waits.items()
        if until > now
    }
    active_refusals = {key: count for key, count in point_refusals.items() if count > 0}
    updates: dict[str, object] = {
        "next_ask_at": next_ask,
        "dispatched_at": None,
        "broken_answers": broken_answers,
        "last_error": last_error[:64],
        "held_at": held_at,
        "road_waits": active_waits,
        "point_refusals": active_refusals,
    }
    if first_seen_at is not None:
        updates["first_seen_at"] = Coalesce("first_seen_at", Value(first_seen_at))
    CentreRunState.objects.filter(source=run.source, starts_at=run.starts_at).update(**updates)
