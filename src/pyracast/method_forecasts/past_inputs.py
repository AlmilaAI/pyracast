"""What can change a plant's past between selection and publication."""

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


def _readings(first: str, last: str, start: str, end: str) -> tuple[str, str]:
    return (
        f"""s.id, s.attempt, s.target_date, s.source_kind, s.provider_plant, s.endpoint,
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
           WHERE j.plant_id=%(plant)s AND s.target_date BETWEEN %({first})s AND %({last})s
           AND s.available_at<=%(cutoff)s AND s.collected_at<=%(cutoff)s""",
        f"""o.* FROM plants_productionobservation o WHERE o.plant_id=%(plant)s
           AND o.created_at<=%(cutoff)s AND o.ends_at>%({start})s AND o.starts_at<%({end})s""",
    )


# The large arrays have stored content digests. Include their physical row version too
# (even a same-id rewrite invalidates it). Binary records distinguish nulls, field
# boundaries and every floating point bit. Two independent sums retain 128 bits per row
# without cancellation or bigint overflow.
# Core past rows whose change always invalidates a kept past.
_PAST_SOURCES = (
    """p.id, p.region_id, p.current_configuration_id, p.parameters_revision,
       p.forecast_interval_minutes, r.*, t.*
       FROM plants_plant p JOIN regions_region r ON r.id=p.region_id
       JOIN accounts_tenant t ON t.id=r.tenant_id WHERE p.id=%(plant)s""",
    """l.* FROM regions_regionlocationchangerequest l
       JOIN plants_plant p ON l.region_id=p.region_id WHERE p.id=%(plant)s""",
    """c.* FROM plants_plantconfiguration c
       WHERE c.plant_id=%(plant)s AND c.created_at<=%(cutoff)s""",
    """f.*, w.* FROM plants_plantmethodfacts f
       LEFT JOIN hosted_weather_hostedrunwithdrawal w ON w.run_id=f.source_run_id
       AND w.withdrawn_at<=%(known)s WHERE f.plant_id=%(plant)s""",
    """v.*, w.* FROM plants_plantfactsvalidity v
       LEFT JOIN hosted_weather_hostedrunwithdrawal w ON w.run_id=v.source_run_id
       AND w.withdrawn_at<=%(known)s WHERE v.plant_id=%(plant)s AND v.confirmed_at<=%(known)s""",
    """e.*, e.created_at<=%(cutoff)s FROM plants_plantevent e WHERE e.plant_id=%(plant)s
       AND e.action IN ('epias_connected','epias_disconnected')""",
    """c.* FROM metering_epiasconnection c WHERE c.plant_id=%(plant)s""",
    """r.* FROM metering_epiasconnectionrevision r
       JOIN metering_epiasconnection c ON c.id=r.connection_id
       WHERE c.plant_id=%(plant)s AND r.connected_at<=%(cutoff)s""",
    """e.* FROM metering_epiasmeterevidence e
       JOIN metering_epiasconnection c ON c.id=e.connection_id
       WHERE c.plant_id=%(plant)s AND e.effective_at<=%(cutoff)s AND e.known_at<=%(cutoff)s""",
    *_readings("first", "last", "start", "end"),
    """s.*, s.withdrawn_at<=%(cutoff)s, s.decided_at<=%(cutoff)s FROM incidents_stopdecision s
       WHERE s.plant_id=%(plant)s""",
    """c.*, c.reviewed_at<=%(cutoff)s FROM incidents_outagecandidate c
       WHERE c.plant_id=%(plant)s""",
    """r.id, r.xmin, r.sha256, r.model, r.mode, r.kind, r.first_hour, r.hour_count, r.run_time,
       r.fetched_at, r.version, r.elevation_m, r.cell_latitude, r.cell_longitude,
       pg_column_size(r.ghi), pg_column_size(r.dhi), pg_column_size(r.dni),
       pg_column_size(r.temperature_2m), pg_column_size(r.wind_speed_10m),
       e.*, a.*, w.* FROM hosted_weather_hostedrun r
       JOIN hosted_weather_hostedrunevidence e ON e.run_id=r.id
       JOIN hosted_weather_hostedrunavailability a ON a.run_id=r.id
       LEFT JOIN hosted_weather_hostedrunwithdrawal w ON w.run_id=r.id
       WHERE r.latitude=%(lat)s AND r.longitude=%(lon)s AND r.mode=%(mode)s
       AND a.available_at<=%(known)s AND (w.run_id IS NULL OR w.withdrawn_at>%(known)s)
       AND ((r.kind='fixed_24h' AND r.first_hour<%(end)s)
         OR (r.kind='single_run' AND r.first_hour<=%(latest)s))
       AND r.first_hour>=%(oldest)s""",
    """c.id, c.xmin, c.ctid, c.sha256, pg_column_size(c.content), c.source, c.starts_at, c.day,
       c.road, c.layout, c.first_seen_at, c.downloaded_bytes, c.seconds, c.part, c.gap,
       c.published_at, c.read_at FROM weather_centres_centrerun c
       WHERE c.day BETWEEN %(first)s AND %(last)s
       AND c.gap='' AND c.published_at<=%(known)s AND (c.read_at<=%(known)s OR c.part=0)""",
)

# Capacity and outage rows are judged by their effect on the learnt period when selecting a kept
# past, and still checked in full at publication.
_EFFECT_SOURCES = (
    """c.*, r.* FROM plants_plantcapacity c
       LEFT JOIN plants_plantcapacityrow r ON r.capacity_id=c.id WHERE c.plant_id=%(plant)s""",
    """a.* FROM plants_plantcapacityarray a
       JOIN plants_plantcapacityrow r ON r.id=a.row_id
       JOIN plants_plantcapacity c ON c.id=r.capacity_id WHERE c.plant_id=%(plant)s""",
    """a.* FROM plants_plantcapacitystation a
       JOIN plants_plantcapacityrow r ON r.id=a.row_id
       JOIN plants_plantcapacity c ON c.id=r.capacity_id WHERE c.plant_id=%(plant)s""",
    """i.*, r.*, r.created_at<=%(cutoff)s FROM incidents_plantincident i
       LEFT JOIN incidents_incidentrevision r ON r.incident_id=i.id WHERE i.plant_id=%(plant)s""",
)


# Newer readings do not enter the past, but they can show that a stop has ended.
_NEWER_READINGS = _readings("next", "newest", "end", "newest_end")


def _statement() -> str:
    selects = []
    for index, source in enumerate((*_PAST_SOURCES, *_EFFECT_SOURCES, *_NEWER_READINGS)):
        columns, tables = " ".join(source.split()).split(" FROM ", 1)
        selects.append(
            f"SELECT {index} AS source, encode(sha256(record_send(ROW({columns}))), 'hex') AS h "  # noqa: S608
            f"FROM {tables}"
        )
    return (
        "WITH hashes AS MATERIALIZED ("  # noqa: S608 -- Only fixed projections above.
        + " UNION ALL ".join(selects)
        + """)
        SELECT source, count(*), sum(('x'||left(h,16))::bit(64)::bigint),
               sum(('x'||substr(h,17,16))::bit(64)::bigint)
        FROM hashes GROUP BY source ORDER BY source"""
    )


QUESTION = _statement()


@dataclass(frozen=True)
class Fingerprint:
    past: bytes
    publication: bytes


@dataclass(frozen=True)
class PastInputs:
    site: WeatherSite
    day: date
    known: datetime
    cutoff: datetime

    def parameters(self) -> dict[str, int | str | Decimal | date]:
        site = self.site
        tomorrow = horizons(site.slot, site.plant.timezone)[0]
        first = site.facts.history_from
        last = self.day - timedelta(days=METER_LAG_DAYS)
        start, _ = local_day_bounds(first, site.plant.timezone)
        _, end = local_day_bounds(last, site.plant.timezone)
        newest = tomorrow - timedelta(days=1)
        _, newest_end = local_day_bounds(newest, site.plant.timezone)
        return {
            "plant": site.facts.plant_id,
            "mode": site.mode.value,
            "lat": coordinate_decimal(site.point.latitude),
            "lon": coordinate_decimal(site.point.longitude),
            "first": first,
            "last": last,
            "start": start,
            "end": end,
            "next": last + timedelta(days=1),
            "newest": newest,
            "newest_end": newest_end,
            "oldest": min(
                t for m in Member for t in history_candidates(m, site.slot, first, tomorrow)
            ),
            "latest": max(
                t for m in Member for t in history_candidates(m, site.slot, last, tomorrow)
            ),
            "known": self.known,
            "cutoff": self.cutoff,
        }

    def fingerprint(self) -> Fingerprint:
        with connection.cursor() as cursor:
            cursor.execute(QUESTION, self.parameters())
            rows = cursor.fetchall()
        past = [row for row in rows if row[0] < len(_PAST_SOURCES)]
        publication = [row for row in rows if row[0] >= len(_PAST_SOURCES)]
        return Fingerprint(
            sha256(repr(past).encode()).digest(),
            sha256(repr(publication).encode()).digest(),
        )
