"""PostgreSQL state for weather-centre asking cadence, backoff, road waits and concurrency."""

import json
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from django.db import connection
from django.db.models import Value
from django.db.models.functions import Coalesce, Greatest

from pyracast.hosted_weather.contracts import CONTRACT_VERSION, contract_sha256
from pyracast.hosted_weather.models import HostedRunRecheck, WeatherService
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.hosted_weather.selection import (
    MAX_ELEVATION_M,
    MIN_ELEVATION_M,
    hosted_mask_complete,
)
from pyracast.openmeteo.access import Mode
from pyracast.openmeteo.access import Road as OpenMeteoRoad

from .models import CentreRunState
from .point_history import WeatherPoint
from .runs import HOSTED_MODELS, Road, Run, Source
from .schedule import BROKEN_WAITS

# How long a dispatcher's queued claim holds before another dispatcher may re-queue a lost message.
DISPATCH_COOL = timedelta(seconds=30)
RENEWAL_REFUSAL_LIMIT = 3
_BROKEN_WAIT_SECONDS = [int(wait.total_seconds()) for wait in BROKEN_WAITS]


@dataclass(frozen=True, slots=True)
class RunState:
    next_ask_at: datetime | None
    dispatched_at: datetime | None
    last_asked_at: datetime | None
    last_error: str
    box_refused: frozenset[WeatherPoint] = frozenset()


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


def _hosted_model_params() -> tuple[list[str], list[int], list[str]]:
    models = [model.value for model in HOSTED_MODELS.values()]
    sources = [int(source) for source in HOSTED_MODELS]
    contracts = [
        contract_sha256(Mode.PAID, model, "single_run") for model in HOSTED_MODELS.values()
    ]
    return models, sources, contracts


def _record_hosted_coverage(
    covered: dict[Run, set[WeatherPoint]],
    source: Source,
    starts_at: datetime,
    meta: str,
    raw_masks: object,
) -> None:
    payload = _as_dict(raw_masks)
    lat_text, lon_text, count_text, elev_text = meta.split("|", 3)
    point: WeatherPoint = (float(lat_text), float(lon_text))
    masks = (str(payload["g"]), str(payload["n"]), str(payload["d"]), str(payload["t"]))
    if hosted_mask_complete(
        point, HOSTED_MODELS[source], starts_at, int(count_text), float(elev_text), masks
    ):
        covered.setdefault(Run(source, starts_at), set()).add(point)


def load_boxes_and_states(
    since: datetime,
    *,
    now: datetime,
    hosted_hours: Collection[datetime],
    points: Collection[WeatherPoint],
) -> tuple[set[datetime], dict[Run, RunState], dict[Run, set[WeatherPoint]], bool]:
    """Loads WeatherNext boxes, run states, and (only when hosted runs may start) hosted state."""
    boxes: set[datetime] = set()
    states: dict[Run, RunState] = {}
    hosted_covered: dict[Run, set[WeatherPoint]] = {}
    store_open = True
    hours = list(hosted_hours)
    query = """
            SELECT 0, NULL::smallint, starts_at, NULL::timestamptz, NULL::timestamptz,
                   NULL::timestamptz, NULL::text, NULL::jsonb
            FROM weather_centres_weathernextbox
            WHERE starts_at >= %s
            UNION ALL
            SELECT 1, source, starts_at, next_ask_at, dispatched_at, last_asked_at, last_error,
                   point_refusals
            FROM weather_centres_centrerunstate
            WHERE starts_at >= %s
            """
    params: list[Any] = [since, since]
    if hours and points:
        models, sources, contracts = _hosted_model_params()
        lats = [coordinate_decimal(lat) for lat, _lon in points]
        lons = [coordinate_decimal(lon) for _lat, lon in points]
        query += """
            UNION ALL
            SELECT 2, m.source, r.first_hour, NULL::timestamptz, NULL::timestamptz,
                   NULL::timestamptz,
                   r.latitude::text || '|' || r.longitude::text || '|'
                       || r.hour_count::text || '|' || r.elevation_m::text,
                   jsonb_build_object(
                       'g', e.ghi_mask,
                       'n', e.dni_mask,
                       'd', e.dhi_mask,
                       't', e.temperature_2m_mask
                   )
            FROM UNNEST(%s::numeric[], %s::numeric[]) AS p(lat, lon)
            JOIN hosted_weather_hostedrun r
              ON r.latitude = p.lat
             AND r.longitude = p.lon
             AND r.mode = %s
             AND r.kind = 'single_run'
             AND r.first_hour = ANY(%s::timestamptz[])
            JOIN UNNEST(%s::text[], %s::smallint[], %s::text[]) AS m(model, source, sha)
              ON m.model = r.model
            JOIN hosted_weather_hostedrunevidence e
              ON e.run_id = r.id
             AND e.contract_version = %s
             AND e.contract_sha256 = m.sha
            JOIN hosted_weather_hostedrunavailability a
              ON a.run_id = r.id
             AND a.available_at <= %s
            LEFT JOIN hosted_weather_hostedrunwithdrawal w
              ON w.run_id = r.id
            WHERE (e.legacy
                   OR (r.cell_latitude BETWEEN -90 AND 90
                       AND r.cell_longitude BETWEEN -180 AND 180
                       AND r.elevation_m >= %s
                       AND r.elevation_m < %s))
              AND (w.run_id IS NULL OR w.withdrawn_at > %s)
            UNION ALL
            SELECT 3, NULL::smallint, NULL::timestamptz, NULL::timestamptz, NULL::timestamptz,
                   NULL::timestamptz, NULL::text, NULL::jsonb
            FROM hosted_weather_weatherservice
            WHERE mode = %s AND (in_use = FALSE OR rate_limited_until > %s)
            """
        params.extend(
            [
                lats,
                lons,
                Mode.PAID.value,
                hours,
                models,
                sources,
                contracts,
                CONTRACT_VERSION,
                now,
                MIN_ELEVATION_M,
                MAX_ELEVATION_M,
                now,
                OpenMeteoRoad.STORE.value,
                now,
            ]
        )
    with connection.cursor() as cursor:
        cursor.execute(query, params)
        for (
            kind,
            source,
            starts_at,
            next_ask,
            dispatched,
            last_asked,
            last_error,
            point_refusals,
        ) in cursor.fetchall():
            if kind == 0:
                boxes.add(starts_at)
            elif kind == 1:
                states[Run(Source(source), starts_at)] = RunState(
                    next_ask_at=next_ask,
                    dispatched_at=dispatched,
                    last_asked_at=last_asked,
                    last_error=last_error or "",
                    box_refused=_parse_box_refusals(point_refusals)
                    if point_refusals
                    else frozenset(),
                )
            elif kind == 2:
                _record_hosted_coverage(
                    hosted_covered, Source(source), starts_at, last_error or "", point_refusals
                )
            else:
                store_open = False
    return boxes, states, hosted_covered, store_open


def load_unpublished_hosted(
    run: Run, points: Collection[WeatherPoint], now: datetime
) -> dict[WeatherPoint, int]:
    """Newest complete, eligible, non-withdrawn HostedRun id per point missing availability."""
    if not points:
        return {}
    model = HOSTED_MODELS[run.source]
    contract = contract_sha256(Mode.PAID, model, "single_run")
    lats = [coordinate_decimal(lat) for lat, _lon in points]
    lons = [coordinate_decimal(lon) for _lat, lon in points]
    found: dict[WeatherPoint, int] = {}
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT r.id, r.latitude, r.longitude, r.hour_count, r.elevation_m,
                   e.ghi_mask, e.dni_mask, e.dhi_mask, e.temperature_2m_mask
            FROM UNNEST(%s::numeric[], %s::numeric[]) AS p(lat, lon)
            JOIN hosted_weather_hostedrun r
              ON r.latitude = p.lat
             AND r.longitude = p.lon
             AND r.mode = %s
             AND r.model = %s
             AND r.kind = 'single_run'
             AND r.first_hour = %s
            JOIN hosted_weather_hostedrunevidence e
              ON e.run_id = r.id
             AND e.contract_version = %s
             AND e.contract_sha256 = %s
            LEFT JOIN hosted_weather_hostedrunavailability a
              ON a.run_id = r.id
            LEFT JOIN hosted_weather_hostedrunwithdrawal w
              ON w.run_id = r.id
            WHERE a.run_id IS NULL
              AND (e.legacy
                   OR (r.cell_latitude BETWEEN -90 AND 90
                       AND r.cell_longitude BETWEEN -180 AND 180
                       AND r.elevation_m >= %s
                       AND r.elevation_m < %s))
              AND (w.run_id IS NULL OR w.withdrawn_at > %s)
            ORDER BY r.version DESC
            """,
            [
                lats,
                lons,
                Mode.PAID.value,
                model.value,
                run.starts_at,
                CONTRACT_VERSION,
                contract,
                MIN_ELEVATION_M,
                MAX_ELEVATION_M,
                now,
            ],
        )
        for row_id, lat, lon, hour_count, elev, g_m, n_m, d_m, t_m in cursor.fetchall():
            pt: WeatherPoint = (float(lat), float(lon))
            if pt in found:
                continue
            if hosted_mask_complete(
                pt, model, run.starts_at, int(hour_count), float(elev), (g_m, n_m, d_m, t_m)
            ):
                found[pt] = int(row_id)
    return found


def load_active_hosted_claims(
    run: Run, points: Collection[WeatherPoint], now: datetime
) -> dict[WeatherPoint, datetime]:
    """Points whose HostedRunRecheck currently has a live morning or history claim."""
    if not points:
        return {}
    model = HOSTED_MODELS[run.source]
    contract = contract_sha256(Mode.PAID, model, "single_run")
    point_set = {(coordinate_decimal(lat), coordinate_decimal(lon)) for lat, lon in points}
    rows = HostedRunRecheck.objects.filter(
        mode=Mode.PAID.value,
        model=model.value,
        kind="single_run",
        first_hour=run.starts_at,
        contract_sha256=contract,
        active_claim_token__isnull=False,
    ).values_list("latitude", "longitude", "active_claim_expires_at")
    active: dict[WeatherPoint, datetime] = {}
    for lat, lon, expires_at in rows:
        if (lat, lon) not in point_set:
            continue
        if expires_at is None or expires_at > now:
            active[(float(lat), float(lon))] = expires_at or (now + timedelta(seconds=60))
    return active


def record_store_wait(until: datetime) -> None:
    """Shares a store-road 429/503 wait with morning and history buyers via WeatherService."""
    WeatherService.objects.filter(mode=OpenMeteoRoad.STORE.value).update(
        rate_limited_until=Greatest(Coalesce("rate_limited_until", Value(until)), Value(until))
    )


def load_hosted_coverage(
    runs: Collection[Run], points: Collection[WeatherPoint], now: datetime
) -> dict[Run, set[WeatherPoint]]:
    """Loads daylight-complete paid single_run coverage for the requested hosted runs and points."""
    if not runs or not points:
        return {}
    covered: dict[Run, set[WeatherPoint]] = {}
    lats = [coordinate_decimal(lat) for lat, _lon in points]
    lons = [coordinate_decimal(lon) for _lat, lon in points]
    run_models = [HOSTED_MODELS[run.source].value for run in runs]
    run_sources = [int(run.source) for run in runs]
    run_hours = [run.starts_at for run in runs]
    run_contracts = [
        contract_sha256(Mode.PAID, HOSTED_MODELS[run.source], "single_run") for run in runs
    ]
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT m.source,
                   r.first_hour,
                   r.latitude::text || '|' || r.longitude::text || '|'
                       || r.hour_count::text || '|' || r.elevation_m::text,
                   jsonb_build_object(
                       'g', e.ghi_mask,
                       'n', e.dni_mask,
                       'd', e.dhi_mask,
                       't', e.temperature_2m_mask
                   )
            FROM UNNEST(%s::numeric[], %s::numeric[]) AS p(lat, lon)
            CROSS JOIN UNNEST(%s::text[], %s::smallint[], %s::timestamptz[], %s::text[])
                AS m(model, source, starts_at, sha)
            JOIN hosted_weather_hostedrun r
              ON r.latitude = p.lat
             AND r.longitude = p.lon
             AND r.mode = %s
             AND r.kind = 'single_run'
             AND r.model = m.model
             AND r.first_hour = m.starts_at
            JOIN hosted_weather_hostedrunevidence e
              ON e.run_id = r.id
             AND e.contract_version = %s
             AND e.contract_sha256 = m.sha
            JOIN hosted_weather_hostedrunavailability a
              ON a.run_id = r.id
             AND a.available_at <= %s
            LEFT JOIN hosted_weather_hostedrunwithdrawal w
              ON w.run_id = r.id
            WHERE (e.legacy
                   OR (r.cell_latitude BETWEEN -90 AND 90
                       AND r.cell_longitude BETWEEN -180 AND 180
                       AND r.elevation_m >= %s
                       AND r.elevation_m < %s))
              AND (w.run_id IS NULL OR w.withdrawn_at > %s)
            """,
            [
                lats,
                lons,
                run_models,
                run_sources,
                run_hours,
                run_contracts,
                Mode.PAID.value,
                CONTRACT_VERSION,
                now,
                MIN_ELEVATION_M,
                MAX_ELEVATION_M,
                now,
            ],
        )
        for source_id, starts_at, meta, raw_masks in cursor.fetchall():
            _record_hosted_coverage(covered, Source(source_id), starts_at, meta, raw_masks)
    return covered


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


def claim_dispatch(run: Run, now: datetime, *, allow_waiting: bool = False) -> bool:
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
                   OR weather_centres_centrerunstate.next_ask_at IS NULL
                   OR weather_centres_centrerunstate.next_ask_at <= %s)
              AND (weather_centres_centrerunstate.dispatched_at IS NULL
                   OR weather_centres_centrerunstate.dispatched_at <= %s)
            RETURNING id
            """,
            [int(run.source), run.starts_at, now, allow_waiting, now, now - DISPATCH_COOL],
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
            VALUES (%s, %s, %s + make_interval(secs => %s), NULL, %s, 1, 'interrupted',
                    NULL, NULL, '{}'::jsonb, '{}'::jsonb)
            ON CONFLICT (source, starts_at) DO UPDATE
            SET broken_answers = weather_centres_centrerunstate.broken_answers + 1,
                last_asked_at = EXCLUDED.last_asked_at,
                dispatched_at = NULL,
                held_at = NULL,
                last_error = 'interrupted',
                next_ask_at = %s + make_interval(
                    secs => (%s::int[])[
                        LEAST(weather_centres_centrerunstate.broken_answers + 1, %s)
                    ]
                )
            WHERE weather_centres_centrerunstate.next_ask_at IS NULL
               OR weather_centres_centrerunstate.next_ask_at <= %s
            RETURNING broken_answers, road_waits, point_refusals
            """,
            [
                int(run.source),
                run.starts_at,
                now,
                _BROKEN_WAIT_SECONDS[0],
                now,
                now,
                _BROKEN_WAIT_SECONDS,
                len(_BROKEN_WAIT_SECONDS),
                now,
            ],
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
