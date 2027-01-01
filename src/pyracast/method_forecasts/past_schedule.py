"""One fleet wake-up. Only a fresh fingerprint authorizes a calculation."""

import logging
from datetime import datetime, time, timedelta

from django.db import DatabaseError, connection
from django.db.models import Q, QuerySet

from pyracast.background.deadlines import DISPATCH_RESERVATION, LEASE
from pyracast.forecast_method.contract import Member
from pyracast.plants.morning_work import issuable_plant
from pyracast.shared_correction.centre_base import ENSEMBLE, MET_OFFICE, WEATHERNEXT
from pyracast.shared_correction.centre_version import DayMembers
from pyracast.update_clock import MORNING_UTC, in_bid_closing_quiet, in_morning_protection

from . import kept_past
from .kept_past import FULL_LOOKS, ZONE, members_key, storage
from .models import KeptPast

logger = logging.getLogger(__name__)
DAY = timedelta(days=1)
ORDINARY = tuple(Member)
WITH_CENTRES = DayMembers(
    ORDINARY, (*(m for m in Member if m != Member.GFS), ENSEMBLE, MET_OFFICE, WEATHERNEXT)
)
# The market's history arrives day by day: every reading wakes its plant, which waits its turn.
BETWEEN = timedelta(hours=1)
_last: datetime | None = None

_WAKE = """
WITH changes AS (
    SELECT plant_id FROM plants_productionobservation
      WHERE created_at>%(since)s AND created_at<=%(now)s
    UNION ALL SELECT j.plant_id FROM metering_epiassnapshot s
      JOIN metering_epiascollectionjob j ON j.id=s.job_id
      WHERE (s.collected_at>%(since)s AND s.collected_at<=%(now)s)
         OR (s.available_at>%(since)s AND s.available_at<=%(now)s)
    UNION ALL SELECT i.plant_id FROM incidents_incidentrevision r
      JOIN incidents_plantincident i ON i.id=r.incident_id
      WHERE r.created_at>%(since)s AND r.created_at<=%(now)s
    UNION ALL SELECT plant_id FROM incidents_stopdecision
      WHERE (decided_at>%(since)s AND decided_at<=%(now)s)
         OR (withdrawn_at>%(since)s AND withdrawn_at<=%(now)s)
    UNION ALL SELECT plant_id FROM incidents_outagecandidate
      WHERE (reviewed_at>%(since)s AND reviewed_at<=%(now)s)
         OR (evaluated_at>%(since)s AND evaluated_at<=%(now)s)
    UNION ALL SELECT plant_id FROM plants_plantevent
      WHERE action IN ('epias_connected','epias_disconnected')
        AND created_at>%(since)s AND created_at<=%(now)s
    UNION ALL SELECT plant_id FROM plants_plantcapacity
      WHERE recorded_at>%(since)s AND recorded_at<=%(now)s
    UNION ALL SELECT plant_id FROM plants_plantmethodfacts
      WHERE recorded_at>%(since)s AND recorded_at<=%(now)s
    UNION ALL SELECT plant_id FROM plants_plantfactsvalidity
      WHERE confirmed_at>%(since)s AND confirmed_at<=%(now)s
    UNION ALL SELECT plant_id FROM plants_plantconfiguration
      WHERE created_at>%(since)s AND created_at<=%(now)s
    UNION ALL SELECT plant_id FROM metering_epiasconnection
      WHERE updated_at>%(since)s AND updated_at<=%(now)s
    UNION ALL SELECT c.plant_id FROM metering_epiasconnectionrevision r
      JOIN metering_epiasconnection c ON c.id=r.connection_id
      WHERE r.connected_at>%(since)s AND r.connected_at<=%(now)s
    UNION ALL SELECT c.plant_id FROM metering_epiasmeterevidence e
      JOIN metering_epiasconnection c ON c.id=e.connection_id
      WHERE (e.known_at>%(since)s AND e.known_at<=%(now)s)
         OR (e.effective_at>%(since)s AND e.effective_at<=%(now)s)
    UNION ALL SELECT c.plant_id FROM metering_meterwithdrawal w
      JOIN metering_meterpublication m ON m.edition_id=w.edition_id
      JOIN metering_epiassnapshot s ON s.meter_publication_id=m.id
      JOIN metering_epiasconnection c ON c.id=s.connection_id
      WHERE w.effective_at>%(since)s AND w.effective_at<=%(now)s
), weather AS (
    SELECT r.latitude, r.longitude FROM hosted_weather_hostedrun r
      JOIN hosted_weather_hostedrunavailability a ON r.id=a.run_id
      WHERE a.available_at>%(since)s AND a.available_at<=%(now)s
        AND r.first_hour<%(start)s + interval '1 day'
    UNION ALL SELECT r.latitude, r.longitude FROM hosted_weather_hostedrunwithdrawal w
      JOIN hosted_weather_hostedrun r ON r.id=w.run_id
      WHERE w.withdrawn_at>%(since)s AND w.withdrawn_at<=%(now)s
), whole AS (
    SELECT j.plant_id FROM metering_epiassnapshot s
      JOIN metering_epiascollectionjob j ON j.id=s.job_id
      WHERE s.target_date=%(yesterday)s AND s.complete AND s.available_at<=%(now)s
    UNION ALL SELECT plant_id FROM plants_productionobservation
      WHERE starts_at>=%(start)s-interval '1 day' AND ends_at<=%(start)s
      AND is_current AND NOT is_reverted AND created_at<=%(now)s GROUP BY plant_id
      HAVING sum(ends_at-starts_at)>=interval '1 day'
), expired AS (
    DELETE FROM method_forecasts_keptpast WHERE target_date<%(yesterday)s
)
INSERT INTO method_forecasts_keptpast
    (plant_id,target_date,members,due_at,build,inputs,selection,body)
SELECT p.id,%(tomorrow)s,%(members)s,%(now)s,''::bytea,''::bytea,''::bytea,''::bytea
FROM plants_plant p JOIN regions_region r ON p.region_id=r.id
WHERE r.status='approved' AND r.approved_revision=r.revision AND r.deleted_at IS NULL
  AND r.timezone='Europe/Istanbul' AND p.current_configuration_id IS NOT NULL
  AND (%(late)s OR p.id IN (SELECT plant_id FROM whole))
  -- Tomorrow is the queue key for three dates. Skip only when none can use a fit.
  AND NOT EXISTS (
    SELECT 1 FROM plants_plantcapacityrow l
    WHERE l.capacity_id=(SELECT id FROM plants_plantcapacity WHERE plant_id=p.id
        AND recorded_at<=%(as_of)s ORDER BY revision DESC LIMIT 1)
      AND l.first_day<=%(tomorrow)s::date+1
      AND (l.first_day>%(today)s OR l.first_day=(
          SELECT max(first_day) FROM plants_plantcapacityrow
          WHERE capacity_id=l.capacity_id AND first_day<=%(today)s))
    HAVING count(*)>0 AND bool_and(EXISTS (
        SELECT FROM plants_plantcapacityarray a WHERE a.row_id=l.id AND a.mount='dual_axis'))
  )
  AND (%(look)s OR p.id IN (SELECT plant_id FROM changes)
    OR EXISTS (SELECT FROM weather_centres_centrerun
               -- Later runs only renew the forecast of their day and teach nothing.
               WHERE day<=%(today)s AND starts_at<=(day-1)::timestamp AT TIME ZONE 'UTC' AND (
                  (read_at>%(since)s AND read_at<=%(now)s)
                  OR (published_at>%(since)s AND published_at<=%(now)s)))
    OR (round(r.latitude::text::numeric,2),round(r.longitude::text::numeric,2))
        IN (SELECT * FROM weather)
    OR NOT EXISTS (SELECT FROM method_forecasts_keptpast k
      WHERE k.plant_id=p.id AND k.target_date=%(tomorrow)s AND k.members=%(members)s))
ON CONFLICT (plant_id,target_date,members) DO UPDATE SET due_at=
    CASE WHEN %(look)s THEN excluded.due_at
    ELSE greatest(excluded.due_at,
        method_forecasts_keptpast.finished_at+%(between)s::interval) END
"""


def crossed_full_look(since: datetime, now: datetime) -> bool:
    day = since.astimezone(ZONE).date()
    last = now.astimezone(ZONE).date()
    while day <= last:
        if any(since < datetime.combine(day, time(hour), ZONE) <= now for hour in FULL_LOOKS):
            return True
        day += DAY
    return False


def fleet_look(now: datetime, previous: datetime | None) -> None:
    local = now.astimezone(ZONE)
    today = local.date()
    since = previous or now
    look = previous is None or crossed_full_look(since, now)
    with connection.cursor() as cursor:
        cursor.execute(
            _WAKE,
            {
                "as_of": max(now, datetime.combine(today, MORNING_UTC)),
                "today": today,
                "yesterday": today - DAY,
                "tomorrow": today + DAY,
                "start": datetime.combine(today, time(), ZONE),
                "late": local.hour >= FULL_LOOKS[0],
                "since": since,
                "look": look,
                "between": f"{int(BETWEEN.total_seconds())} seconds",
                "now": now,
                "members": members_key(WITH_CENTRES),
            },
        )


def wake(now: datetime) -> None:
    global _last
    if not available(now):
        return
    if _last and now.replace(second=0, microsecond=0) == _last.replace(second=0, microsecond=0):
        return
    try:
        with storage():
            fleet_look(now, _last)
        _last = now
    except DatabaseError:
        logger.warning("past_wake_unavailable")


def running(now: datetime) -> QuerySet[KeptPast]:
    return KeptPast.objects.filter(
        Q(dispatched_at__gt=now - DISPATCH_RESERVATION) | Q(lease_expires_at__gt=now)
    )


def waiting(now: datetime) -> QuerySet[KeptPast]:
    return KeptPast.objects.filter(
        issuable_plant("plant__"),
        due_at__lte=now,
        target_date=now.astimezone(ZONE).date() + DAY,
    ).exclude(Q(dispatched_at__gt=now - DISPATCH_RESERVATION) | Q(lease_expires_at__gt=now))


def available(now: datetime) -> bool:
    return (
        kept_past.enabled()
        and not in_morning_protection(now, LEASE)
        and not in_bid_closing_quiet(now, LEASE)
    )
