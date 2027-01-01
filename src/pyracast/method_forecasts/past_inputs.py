"""What can change a plant's past between selection and publication."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256

from django.db import connection

from pyracast.forecast_method.contract import Member
from pyracast.forecast_method.levels import METER_LAG_DAYS
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.local_time import local_day_bounds

from .gate import history_candidates, horizons
from .inputs import WeatherSite

# The large arrays have stored content digests. Include their physical row version too
# (even a same-id rewrite invalidates it). Binary records distinguish nulls, field
# boundaries and every floating point bit. Two independent sums retain 128 bits per row
# without cancellation or bigint overflow.
# Source numbers keep the exact split between learnt-past rows (< _PAST_COUNT) and
# publication-only rows (>= _PAST_COUNT).
_PAST_COUNT = 15
_PAST_SNAPSHOTS = 9
_PAST_OBSERVATIONS = 10
_HOSTED_WEATHER = 13
_CENTRE_WEATHER = 14
_NEWER_SNAPSHOTS = 19
_NEWER_OBSERVATIONS = 20

_SHARED_SOURCES: tuple[tuple[int, str], ...] = (
    (
        0,
        """p.id, p.region_id, p.current_configuration_id, p.parameters_revision,
           p.forecast_interval_minutes, r.*, t.*
           FROM plants_plant p JOIN regions_region r ON r.id=p.region_id
           JOIN accounts_tenant t ON t.id=r.tenant_id WHERE p.id=%(plant)s""",
    ),
    (
        1,
        """l.* FROM regions_regionlocationchangerequest l
           JOIN plants_plant p ON l.region_id=p.region_id WHERE p.id=%(plant)s""",
    ),
    (
        2,
        """c.* FROM plants_plantconfiguration c
           WHERE c.plant_id=%(plant)s AND c.created_at<=%(cutoff)s""",
    ),
    (
        3,
        """f.*, w.* FROM plants_plantmethodfacts f
           LEFT JOIN hosted_weather_hostedrunwithdrawal w ON w.run_id=f.source_run_id
           AND w.withdrawn_at<=%(known)s WHERE f.plant_id=%(plant)s""",
    ),
    (
        4,
        """v.*, w.* FROM plants_plantfactsvalidity v
           LEFT JOIN hosted_weather_hostedrunwithdrawal w ON w.run_id=v.source_run_id
           AND w.withdrawn_at<=%(known)s
           WHERE v.plant_id=%(plant)s AND v.confirmed_at<=%(known)s""",
    ),
    (
        5,
        """e.*, e.created_at<=%(cutoff)s FROM plants_plantevent e WHERE e.plant_id=%(plant)s
           AND e.action IN ('epias_connected','epias_disconnected')""",
    ),
    (6, """c.* FROM metering_epiasconnection c WHERE c.plant_id=%(plant)s"""),
    (
        7,
        """r.* FROM metering_epiasconnectionrevision r
           JOIN metering_epiasconnection c ON c.id=r.connection_id
           WHERE c.plant_id=%(plant)s AND r.connected_at<=%(cutoff)s""",
    ),
    (
        8,
        """e.* FROM metering_epiasmeterevidence e
           JOIN metering_epiasconnection c ON c.id=e.connection_id
           WHERE c.plant_id=%(plant)s AND e.effective_at<=%(cutoff)s AND e.known_at<=%(cutoff)s""",
    ),
    (
        11,
        """s.*, s.withdrawn_at<=%(cutoff)s, s.decided_at<=%(cutoff)s FROM incidents_stopdecision s
           WHERE s.plant_id=%(plant)s""",
    ),
    (
        12,
        """c.*, c.reviewed_at<=%(cutoff)s FROM incidents_outagecandidate c
           WHERE c.plant_id=%(plant)s""",
    ),
    # Capacity and outage rows are judged by their effect on the learnt period when selecting a
    # kept past, and still checked in full at publication.
    (
        15,
        """c.*, r.* FROM plants_plantcapacity c
           LEFT JOIN plants_plantcapacityrow r ON r.capacity_id=c.id WHERE c.plant_id=%(plant)s""",
    ),
    (
        16,
        """a.* FROM plants_plantcapacityarray a
           JOIN plants_plantcapacityrow r ON r.id=a.row_id
           JOIN plants_plantcapacity c ON c.id=r.capacity_id WHERE c.plant_id=%(plant)s""",
    ),
    (
        17,
        """a.* FROM plants_plantcapacitystation a
           JOIN plants_plantcapacityrow r ON r.id=a.row_id
           JOIN plants_plantcapacity c ON c.id=r.capacity_id WHERE c.plant_id=%(plant)s""",
    ),
    (
        18,
        """i.*, r.*, r.created_at<=%(cutoff)s FROM incidents_plantincident i
           LEFT JOIN incidents_incidentrevision r ON r.incident_id=i.id
           WHERE i.plant_id=%(plant)s""",
    ),
)

_SNAPSHOT_SOURCE = """s.id, s.attempt, s.target_date, s.source_kind, s.provider_plant, s.endpoint,
    s.normalization_policy, s.collected_at, s.available_at, s.content_sha256,
    s.complete, s.configuration_id, s.connection_id, s.job_id, s.meter_publication_id,
    s.xmin, pg_column_size(s.readings), j.*, p.*, e.id, e.provider, e.product, e.market_zone,
    e.provider_identifier, e.energy_unit, e.edition_key, e.supplied_revision,
    e.content_sha256, e.normalization_contract, e.wire_start_day, e.wire_end_day,
    e.period_start, e.period_end, e.period_complete, e.day_completeness, e.expected_hours,
    e.reported_hours, e.first_acquired_at, w.*
    FROM metering_epiassnapshot s JOIN metering_epiascollectionjob j ON j.id=s.job_id
    LEFT JOIN metering_meterpublication p ON p.id=s.meter_publication_id
    LEFT JOIN metering_meteredition e ON e.id=p.edition_id
    LEFT JOIN metering_meterwithdrawal w ON w.edition_id=e.id AND w.effective_at<=%(cutoff)s
    WHERE j.plant_id=%(plant)s AND s.available_at<=%(cutoff)s AND s.collected_at<=%(cutoff)s
    AND ((s.target_date BETWEEN %(first)s AND %(max_last)s)
      OR (s.target_date BETWEEN %(min_next)s AND %(newest)s))"""

_OBSERVATION_SOURCE = """o.* FROM plants_productionobservation o
    WHERE o.plant_id=%(plant)s AND o.created_at<=%(cutoff)s
    AND ((o.ends_at>%(start)s AND o.starts_at<%(max_end)s)
      OR (o.ends_at>%(min_end)s AND o.starts_at<%(newest_end)s))"""

_HOSTED_SOURCE = """r.id, r.xmin, r.sha256, r.model, r.mode, r.kind, r.first_hour, r.hour_count,
    r.run_time, r.fetched_at, r.version, r.elevation_m, r.cell_latitude, r.cell_longitude,
    pg_column_size(r.ghi), pg_column_size(r.dhi), pg_column_size(r.dni),
    pg_column_size(r.temperature_2m), pg_column_size(r.wind_speed_10m),
    e.*, a.*, w.* FROM hosted_weather_hostedrun r
    JOIN hosted_weather_hostedrunevidence e ON e.run_id=r.id
    JOIN hosted_weather_hostedrunavailability a ON a.run_id=r.id
    LEFT JOIN hosted_weather_hostedrunwithdrawal w ON w.run_id=r.id
    WHERE r.latitude=%(lat)s AND r.longitude=%(lon)s AND r.mode=%(mode)s
    AND a.available_at<=%(known)s AND (w.run_id IS NULL OR w.withdrawn_at>%(known)s)
    AND ((r.kind='fixed_24h' AND r.first_hour<%(max_end)s)
      OR (r.kind='single_run' AND r.first_hour<=%(max_latest)s))
    AND r.first_hour>=%(oldest)s"""

_CENTRE_SOURCE = """c.id, c.xmin, c.ctid, c.sha256, pg_column_size(c.content), c.source,
    c.starts_at, c.day, c.road, c.layout_sha256, pg_column_size(c.layout), c.first_seen_at,
    c.downloaded_bytes, c.seconds, c.part, c.gap, c.published_at, c.read_at
    FROM weather_centres_centrerun c
    WHERE c.day BETWEEN %(first)s AND %(max_last)s
    AND c.starts_at<=(c.day-1)::timestamp AT TIME ZONE 'UTC'
    AND c.gap='' AND c.published_at<=%(known)s AND (c.read_at<=%(known)s OR c.part=0)"""

_AGG = "count(*), sum(substr(h, 1, 8)::bigint), sum(substr(h, 9, 8)::bigint)"


def _split(source: str) -> tuple[str, str]:
    columns, tables = " ".join(source.split()).split(" FROM ", 1)
    return columns, tables


def _hashed_cte(name: str, keys: str, source: str) -> str:
    columns, tables = _split(source)
    return (
        f"{name} AS MATERIALIZED ("  # noqa: S608 -- Only fixed projections above.
        f"SELECT {keys}, sha256(record_send(ROW({columns}))) AS h FROM {tables})"
    )


def _day_branch(cte: str, source: int, condition: str) -> str:
    return (
        f"SELECT d.day, {source} AS source, {_AGG} "  # noqa: S608 -- Fixed CTE and predicate.
        f"FROM {cte} r JOIN days d ON {condition} GROUP BY d.day"
    )


def _statement() -> str:
    shared_selects = []
    for index, source in _SHARED_SOURCES:
        columns, tables = _split(source)
        shared_selects.append(
            f"SELECT {index} AS source, sha256(record_send(ROW({columns}))) AS h "  # noqa: S608
            f"FROM {tables}"
        )
    # MATERIALIZED keeps sha256() evaluated once per physical row across both 64-bit sums
    # and across all requested target days.
    ctes = (
        """days(day, last_day, end_at, next_day, latest_at) AS MATERIALIZED (
               SELECT * FROM unnest(
                   %(days)s::date[],
                   %(lasts)s::date[],
                   %(ends)s::timestamptz[],
                   %(nexts)s::date[],
                   %(latests)s::timestamptz[]
               )
           )""",
        "shared_hashes AS MATERIALIZED (" + " UNION ALL ".join(shared_selects) + ")",
        _hashed_cte("snapshot_hashes", "s.target_date", _SNAPSHOT_SOURCE),
        _hashed_cte("observation_hashes", "o.starts_at, o.ends_at", _OBSERVATION_SOURCE),
        _hashed_cte("hosted_hashes", "r.kind, r.first_hour", _HOSTED_SOURCE),
        _hashed_cte("centre_hashes", "c.day", _CENTRE_SOURCE),
    )
    branches = (
        f"SELECT NULL::date AS day, source, {_AGG} FROM shared_hashes GROUP BY source",  # noqa: S608
        _day_branch(
            "snapshot_hashes", _PAST_SNAPSHOTS, "r.target_date BETWEEN %(first)s AND d.last_day"
        ),
        _day_branch(
            "snapshot_hashes", _NEWER_SNAPSHOTS, "r.target_date BETWEEN d.next_day AND %(newest)s"
        ),
        _day_branch(
            "observation_hashes",
            _PAST_OBSERVATIONS,
            "r.ends_at>%(start)s AND r.starts_at<d.end_at",
        ),
        _day_branch(
            "observation_hashes",
            _NEWER_OBSERVATIONS,
            "r.ends_at>d.end_at AND r.starts_at<%(newest_end)s",
        ),
        _day_branch(
            "hosted_hashes",
            _HOSTED_WEATHER,
            "(r.kind='fixed_24h' AND r.first_hour<d.end_at) "
            "OR (r.kind='single_run' AND r.first_hour<=d.latest_at)",
        ),
        _day_branch("centre_hashes", _CENTRE_WEATHER, "r.day BETWEEN %(first)s AND d.last_day"),
    )
    return "WITH " + ", ".join(ctes) + " " + " UNION ALL ".join(branches)


QUESTION = _statement()


@dataclass(frozen=True)
class Fingerprint:
    past: bytes
    publication: bytes


@dataclass(frozen=True)
class _DayWindow:
    day: date
    last: date
    end: datetime
    next: date
    latest: datetime


def _day_window(
    site: WeatherSite, day: date, tomorrow: date, read_through: date | None
) -> _DayWindow:
    last = read_through or day - timedelta(days=METER_LAG_DAYS)
    _, end = local_day_bounds(last, site.plant.timezone)
    latest = max(t for m in Member for t in history_candidates(m, site.slot, last, tomorrow))
    return _DayWindow(day, last, end, last + timedelta(days=1), latest)


def _parameters(
    site: WeatherSite,
    days: tuple[date, ...],
    known: datetime,
    cutoff: datetime,
    read_through: date | None = None,
) -> dict[str, int | str | Decimal | date | datetime | list[date] | list[datetime]]:
    tomorrow = horizons(site.slot, site.plant.timezone)[0]
    first = site.facts.history_from
    start, _ = local_day_bounds(first, site.plant.timezone)
    newest = tomorrow - timedelta(days=1)
    _, newest_end = local_day_bounds(newest, site.plant.timezone)
    windows = [_day_window(site, day, tomorrow, read_through) for day in days]
    return {
        "plant": site.facts.plant_id,
        "mode": site.mode.value,
        "lat": coordinate_decimal(site.point.latitude),
        "lon": coordinate_decimal(site.point.longitude),
        "first": first,
        "start": start,
        "newest": newest,
        "newest_end": newest_end,
        "oldest": min(t for m in Member for t in history_candidates(m, site.slot, first, tomorrow)),
        "known": known,
        "cutoff": cutoff,
        "days": [w.day for w in windows],
        "lasts": [w.last for w in windows],
        "ends": [w.end for w in windows],
        "nexts": [w.next for w in windows],
        "latests": [w.latest for w in windows],
        "max_last": max(w.last for w in windows),
        "min_next": min(w.next for w in windows),
        "max_end": max(w.end for w in windows),
        "min_end": min(w.end for w in windows),
        "max_latest": max(w.latest for w in windows),
    }


def _digest(rows: list[tuple[int, int, Decimal, Decimal]]) -> Fingerprint:
    ordered = sorted(rows, key=lambda row: row[0])
    past = [row for row in ordered if row[0] < _PAST_COUNT]
    publication = [row for row in ordered if row[0] >= _PAST_COUNT]
    return Fingerprint(
        sha256(repr(past).encode()).digest(),
        sha256(repr(publication).encode()).digest(),
    )


def fingerprints(
    site: WeatherSite,
    days: Sequence[date],
    known: datetime,
    cutoff: datetime,
    *,
    read_through: date | None = None,
) -> dict[date, Fingerprint]:
    """`read_through` is the newest day that teaches them, where it is not the ordinary one."""
    unique = tuple(dict.fromkeys(days))
    if not unique:
        return {}
    with connection.cursor() as cursor:
        cursor.execute(QUESTION, _parameters(site, unique, known, cutoff, read_through))
        rows = cursor.fetchall()
    shared: list[tuple[int, int, Decimal, Decimal]] = []
    by_day: dict[date, list[tuple[int, int, Decimal, Decimal]]] = {day: [] for day in unique}
    for day, source, count, first_half, second_half in rows:
        entry = (source, count, first_half, second_half)
        if day is None:
            shared.append(entry)
        else:
            by_day[day].append(entry)
    return {day: _digest([*shared, *by_day[day]]) for day in unique}


@dataclass(frozen=True)
class PastInputs:
    site: WeatherSite
    day: date
    known: datetime
    cutoff: datetime
    read_through: date | None = None

    def fingerprint(self) -> Fingerprint:
        return fingerprints(
            self.site, (self.day,), self.known, self.cutoff, read_through=self.read_through
        )[self.day]
