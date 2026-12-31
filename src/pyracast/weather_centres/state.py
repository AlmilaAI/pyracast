"""PostgreSQL state for weather-centre asking cadence, backoff, road waits and concurrency."""

import json
import logging
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from functools import reduce
from operator import or_

from django.db import DatabaseError, connection, transaction
from django.db.models import Q, Value
from django.db.models.functions import Coalesce, Greatest

from pyracast.db import limited_transaction
from pyracast.hosted_weather.contracts import contract_sha256
from pyracast.hosted_weather.models import HostedRunRecheck, WeatherService
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.openmeteo.access import Mode
from pyracast.openmeteo.access import Road as OpenMeteoRoad
from pyracast.openmeteo.series import Model

from .models import CentreRun, CentreRunState
from .point_history import WeatherPoint
from .runs import HOSTED_MODELS, Road, Run, Source
from .schedule import BROKEN_WAITS, GAP_AFTER
from .values import is_whole

logger = logging.getLogger(__name__)
# How long a dispatcher's queued claim holds before another dispatcher may re-queue a lost message.
DISPATCH_COOL = timedelta(seconds=30)
RENEWAL_REFUSAL_LIMIT = 3
_BROKEN_WAIT_SECONDS = [int(wait.total_seconds()) for wait in BROKEN_WAITS]
_ARRIVAL_WRITE_LIMIT = timedelta(milliseconds=200)


@dataclass(frozen=True, slots=True)
class RunState:
    next_ask_at: datetime | None
    dispatched_at: datetime | None
    last_asked_at: datetime | None
    last_error: str
    box_refused: frozenset[WeatherPoint]
    renewal_next_ask_at: datetime | None
    waits: Mapping[Road, datetime]
    refusals: Mapping[str, int]
    cached_day: date | None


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
        if isinstance(key, str) and isinstance(value, int) and value >= 0
    }


_BOX_REFUSAL_PREFIX = "box|"


def refusal_key(day: date, point: WeatherPoint) -> str:
    return f"{day.isoformat()}|{point[0]},{point[1]}"


def box_refusal_key(point: WeatherPoint) -> str:
    return f"{_BOX_REFUSAL_PREFIX}{point[0]},{point[1]}"


def _parse_box_refusals(raw: object) -> frozenset[WeatherPoint]:
    points: set[WeatherPoint] = set()
    for key, value in _as_dict(raw).items():
        if (
            isinstance(key, str)
            and key.startswith(_BOX_REFUSAL_PREFIX)
            and isinstance(value, int)
            and value > 0
        ):
            lat, lon = key.removeprefix(_BOX_REFUSAL_PREFIX).split(",", 1)
            points.add((float(lat), float(lon)))
    return frozenset(points)


def box_refusals(starts: Collection[datetime]) -> dict[datetime, frozenset[WeatherPoint]]:
    rows = CentreRunState.objects.filter(
        source=Source.WEATHERNEXT, starts_at__in=starts
    ).values_list("starts_at", "point_refusals")
    return {start: _parse_box_refusals(raw) for start, raw in rows if raw}


def load_boxes_and_states(
    since: datetime, now: datetime, today: date
) -> tuple[set[datetime], dict[Run, RunState]]:
    """Loads WeatherNext boxes and run states from `since` onward in one statement."""
    boxes: set[datetime] = set()
    states: dict[Run, RunState] = {}
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT 0, NULL::smallint, starts_at, NULL::timestamptz, NULL::timestamptz,
                   NULL::timestamptz, NULL::text, NULL::jsonb, NULL::timestamptz,
                   NULL::jsonb, NULL::date
            FROM weather_centres_weathernextbox
            WHERE starts_at >= %s
            UNION ALL
            SELECT 1, source, s.starts_at, next_ask_at, dispatched_at, last_asked_at, last_error,
                   point_refusals, renewal_next_ask_at, road_waits, r.day
            FROM weather_centres_centrerunstate s
            LEFT JOIN weather_centres_weathernextrenewal r
              ON source = %s AND r.starts_at = s.starts_at AND r.day = %s
            WHERE s.starts_at >= %s
            """,
            [since, int(Source.WEATHERNEXT), today, since],
        )
        for (
            kind,
            source,
            starts_at,
            next_ask,
            dispatched,
            last_asked,
            last_error,
            point_refusals,
            renewal_next,
            waits,
            cached_day,
        ) in cursor.fetchall():
            if kind == 0:
                boxes.add(starts_at)
            else:
                states[Run(Source(source), starts_at)] = RunState(
                    next_ask_at=next_ask,
                    dispatched_at=dispatched,
                    last_asked_at=last_asked,
                    last_error=last_error or "",
                    renewal_next_ask_at=renewal_next,
                    waits=parse_road_waits(waits, now),
                    cached_day=cached_day,
                    refusals=_parse_refusals(point_refusals),
                    box_refused=_parse_box_refusals(point_refusals)
                    if point_refusals
                    else frozenset(),
                )
    return boxes, states


def store_is_open(now: datetime) -> bool:
    """Whether the public store road is enabled and not paused by a 429/503 wait."""
    return (
        WeatherService.objects.filter(mode=OpenMeteoRoad.STORE.value, in_use=True)
        .filter(Q(rate_limited_until__isnull=True) | Q(rate_limited_until__lte=now))
        .exists()
    )


def load_active_hosted_claims(
    run: Run, points: Collection[WeatherPoint], now: datetime
) -> dict[WeatherPoint, datetime]:
    """Points whose HostedRunRecheck currently has a live morning or history claim."""
    model = HOSTED_MODELS[run.source]
    contract = contract_sha256(Mode.PAID, model, "single_run")
    point_filter = reduce(
        or_,
        (
            Q(latitude=coordinate_decimal(lat), longitude=coordinate_decimal(lon))
            for lat, lon in points
        ),
    )
    rows = HostedRunRecheck.objects.filter(
        point_filter,
        mode=Mode.PAID.value,
        model=model.value,
        kind="single_run",
        first_hour=run.starts_at,
        contract_sha256=contract,
        active_claim_token__isnull=False,
    ).values_list("latitude", "longitude", "active_claim_expires_at")
    active: dict[WeatherPoint, datetime] = {}
    for lat, lon, expires_at in rows:
        if expires_at is None or expires_at > now:
            active[(float(lat), float(lon))] = expires_at or (now + timedelta(seconds=60))
    return active


def record_store_wait(until: datetime) -> None:
    """Shares a store-road 429/503 wait with morning and history buyers via WeatherService."""
    WeatherService.objects.filter(mode=OpenMeteoRoad.STORE.value).update(
        rate_limited_until=Greatest(Coalesce("rate_limited_until", Value(until)), Value(until))
    )


_HOSTED_ARRIVAL_SOURCES: Mapping[Model, Source] = {
    Model.ICON_GLOBAL: Source.ICON,
    **{model: source for source, model in HOSTED_MODELS.items()},
}


def record_hosted_arrival(model: Model, starts_at: datetime, at: datetime) -> None:
    """Marks a complete live hosted run held in CentreRunState so silence clears."""
    if at - starts_at >= GAP_AFTER:
        return
    source = _HOSTED_ARRIVAL_SOURCES[model]
    try:
        with limited_transaction(_ARRIVAL_WRITE_LIMIT), connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO weather_centres_centrerunstate (
                    source, starts_at, first_seen_at, held_at, broken_answers,
                    road_waits, point_refusals, last_error
                )
                VALUES (%s, %s, %s, %s, 0, '{}'::jsonb, '{}'::jsonb, '')
                ON CONFLICT (source, starts_at) DO UPDATE SET
                    first_seen_at = COALESCE(
                        weather_centres_centrerunstate.first_seen_at, EXCLUDED.first_seen_at
                    ),
                    held_at = COALESCE(
                        weather_centres_centrerunstate.held_at, EXCLUDED.held_at
                    )
                """,
                [int(source), starts_at, at, at],
            )
    except DatabaseError:
        logger.warning(
            "hosted_arrival_not_recorded source=%s run=%s",
            source.name,
            starts_at.isoformat(),
        )


def save_box_refusals(run: Run, points: set[WeatherPoint]) -> None:
    """Remembers points refused by the stored box without disturbing active network waits."""
    payload = json.dumps({box_refusal_key(point): 1 for point in points})
    with connection.cursor() as cursor:
        cursor.execute(
            """
            UPDATE weather_centres_centrerunstate
            SET point_refusals = point_refusals || %s::jsonb
            WHERE source = %s AND starts_at = %s
            """,
            [payload, int(run.source), run.starts_at],
        )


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


def clear_dispatch(run: Run) -> None:
    """Clears the short dispatch claim without disturbing persisted network waits or backoff."""
    CentreRunState.objects.filter(source=run.source, starts_at=run.starts_at).update(
        dispatched_at=None
    )


def drop_damaged_run(pk: int) -> None:
    """Without its row the run is asked for as one that never came. One whose numbers are intact
    stays, whatever its reader makes of it."""
    with transaction.atomic():
        run = CentreRun.objects.select_for_update().filter(pk=pk, gap="").first()
        if run is None or is_whole(bytes(run.content or b""), run.sha256):
            return
        run.delete()
    logger.error(
        "centre_run_damaged id=%s source=%s run=%s",
        pk,
        Source(run.source).name,
        run.starts_at.isoformat(),
    )


def live_run_on_its_way(now: datetime) -> bool:
    """Whether a run was sent to a worker that has not begun to read it."""
    return CentreRunState.objects.filter(dispatched_at__gt=now - DISPATCH_COOL).exists()


def claim_dispatch(
    run: Run, now: datetime, *, primary: bool = True, renewal: bool = False, local: bool = False
) -> bool:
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
            WHERE (%s
                   OR (%s AND (weather_centres_centrerunstate.next_ask_at IS NULL
                               OR weather_centres_centrerunstate.next_ask_at <= %s))
                   OR (%s AND (weather_centres_centrerunstate.renewal_next_ask_at IS NULL
                               OR weather_centres_centrerunstate.renewal_next_ask_at <= %s)))
              AND (weather_centres_centrerunstate.dispatched_at IS NULL
                   OR weather_centres_centrerunstate.dispatched_at <= %s)
            RETURNING id
            """,
            [
                int(run.source),
                run.starts_at,
                now,
                local,
                primary,
                now,
                renewal,
                now,
                now - DISPATCH_COOL,
            ],
        )
        return cursor.fetchone() is not None


def claim_try(run: Run, now: datetime, *, renewal: bool = False) -> ClaimedTry | None:
    with connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO weather_centres_centrerunstate AS s
                (source, starts_at, last_asked_at, last_error, road_waits, point_refusals,
                 next_ask_at, renewal_next_ask_at, broken_answers, renewal_broken_answers)
            VALUES (%(source)s, %(start)s, %(now)s, 'interrupted', '{}', '{}',
                    %(primary_due)s, %(renewal_due)s, %(primary_try)s, %(renewal_try)s)
            ON CONFLICT (source, starts_at) DO UPDATE
            SET last_asked_at = EXCLUDED.last_asked_at, last_error = 'interrupted',
                dispatched_at = NULL, held_at = NULL,
                broken_answers = s.broken_answers + EXCLUDED.broken_answers,
                renewal_broken_answers = s.renewal_broken_answers + EXCLUDED.renewal_broken_answers,
                next_ask_at = CASE WHEN %(renewal)s THEN s.next_ask_at ELSE
                    %(now)s + make_interval(secs => (%(waits)s::int[])[
                        LEAST(s.broken_answers + 1, %(cap)s)]) END,
                renewal_next_ask_at = CASE WHEN NOT %(renewal)s THEN s.renewal_next_ask_at ELSE
                    %(now)s + make_interval(secs => (%(waits)s::int[])[
                        LEAST(s.renewal_broken_answers + 1, %(cap)s)]) END
            WHERE COALESCE(CASE WHEN %(renewal)s THEN s.renewal_next_ask_at
                                ELSE s.next_ask_at END, %(now)s) <= %(now)s
            RETURNING CASE WHEN %(renewal)s THEN renewal_broken_answers ELSE broken_answers END,
                      road_waits, point_refusals
            """,
            {
                "source": int(run.source),
                "start": run.starts_at,
                "now": now,
                "primary_due": None if renewal else now + BROKEN_WAITS[0],
                "renewal_due": now + BROKEN_WAITS[0] if renewal else None,
                "primary_try": int(not renewal),
                "renewal_try": int(renewal),
                "renewal": renewal,
                "waits": _BROKEN_WAIT_SECONDS,
                "cap": len(_BROKEN_WAIT_SECONDS),
            },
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
    renewal: bool = False,
) -> None:
    """Stores the finished attempt's schedule, error, provenance timestamps and waits."""
    active_waits = {
        road.value: until.astimezone(UTC).isoformat()
        for road, until in road_waits.items()
        if until > now
    }
    active_refusals = {key: count for key, count in point_refusals.items() if count >= 0}
    prefix = "renewal_" if renewal else ""
    updates: dict[str, object] = {
        prefix + "next_ask_at": next_ask,
        "dispatched_at": None,
        prefix + "broken_answers": broken_answers,
        "last_error": last_error[:64],
        "held_at": held_at,
        "road_waits": active_waits,
        "point_refusals": active_refusals,
    }
    if first_seen_at is not None:
        updates["first_seen_at"] = Coalesce("first_seen_at", Value(first_seen_at))
    CentreRunState.objects.filter(source=run.source, starts_at=run.starts_at).update(**updates)
