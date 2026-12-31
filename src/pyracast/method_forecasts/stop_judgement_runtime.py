import logging
from collections import defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from functools import partial
from statistics import fmean
from typing import cast
from zoneinfo import ZoneInfo

from django.db import OperationalError, transaction
from django.db.models import Exists, OuterRef, QuerySet
from django.db.models.functions import TruncDate
from django.utils import timezone
from dramatiq import Actor
from psycopg.errors import LockNotAvailable

from pyracast import provider_retry
from pyracast.accounts.fairness import preferred
from pyracast.background.claims import claim_unless_contended, left_unclaimed
from pyracast.background.clock import Clock
from pyracast.background.deadlines import DISPATCH_RESERVATION, LEASE
from pyracast.background.failures import log_failure, queue_full
from pyracast.epias import TIMEZONE
from pyracast.hosted_weather.points import rounded_point
from pyracast.hosted_weather.satellite_light import LightHours, light_days, light_hours
from pyracast.incidents.stop_decisions import (
    DAY,
    PlantReadings,
    decide_stops,
    judged_from,
    light_that_proved,
    stop_waiting_for_light,
    unproven_stops,
)
from pyracast.local_time import local_day_bounds
from pyracast.metering.models import EpiasSnapshot
from pyracast.metering.subscriptions import readings_are_returning
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.satellite import HOUR, LIGHT_DELAY, LIGHT_MODELS, in_satellite_area
from pyracast.openmeteo.series import Point
from pyracast.outage_engine.stops import Output, Proof, Reading, Span, find_stops
from pyracast.plants.capacity import Row, capacity_rows, current_capacity, in_force
from pyracast.plants.forecasting import physical_power_ceiling_mw
from pyracast.plants.measurements import Measurement, select_production_measurements
from pyracast.plants.models import (
    Plant,
    PlantCapacity,
    PlantConfiguration,
    ProductionObservation,
    active_plant,
)
from pyracast.plants.standing import produced
from pyracast.solar import daylight_window, sun_degrees

from .runtime import lock_plant_for_forecast
from .stop_light import LATE_LIGHT, LIGHT_KEPT, ask_for_late_light, fetch_missing_light
from .weather_requests import morning_forecast_active

logger = logging.getLogger(__name__)

DISPATCH_LIMIT = 12
ASK_LIGHT_AGAIN = timedelta(hours=6)
PROVIDER_RETRY = timedelta(hours=1)
LOOK_FOR_READINGS_AGAIN = timedelta(minutes=5)
# A stop that the satellites stay silent about is given up after LATE_LIGHT and its mark cleared.
UNJUDGED_ALARM_AFTER = LATE_LIGHT - DAY


@dataclass(frozen=True, slots=True)
class _Claim:
    plant: Plant
    configuration: PlantConfiguration
    since: datetime
    held_until: datetime

    def day_of(self, moment: datetime) -> date:
        return moment.astimezone(ZoneInfo(self.configuration.timezone)).date()

    def start_of(self, day: date) -> datetime:
        return local_day_bounds(day, self.configuration.timezone)[0]


def _due(now: datetime) -> QuerySet[Plant]:
    return Plant.objects.filter(
        active_plant(),
        current_configuration__isnull=False,
        stop_judgement_due_at__lte=now,
    )


def regions_with_stops_unjudged(now: datetime) -> QuerySet[Plant, int]:
    """Plants whose first unjudged day was stored long enough ago to have been judged.

    The mark says which day waits, not since when: a late file or a new location moves it back.
    """
    judged_by_now = now - UNJUDGED_ALARM_AFTER
    entered_since = ProductionObservation.objects.filter(
        plant_id=OuterRef("pk"),
        is_current=True,
        starts_at__gte=OuterRef("stops_unjudged_since"),
        starts_at__lt=OuterRef("stops_unjudged_since") + DAY,
        created_at__gt=judged_by_now,
    )
    # A day that the market leaves partial is stored again at every read, mostly unchanged.
    known_before = EpiasSnapshot.objects.filter(
        connection_id=OuterRef("connection_id"),
        target_date=OuterRef("target_date"),
        readings=OuterRef("readings"),
        available_at__lte=judged_by_now,
    )
    metered_since = EpiasSnapshot.objects.filter(
        ~Exists(known_before),
        connection__plant_id=OuterRef("pk"),
        target_date=OuterRef("unjudged_day"),
        available_at__gt=judged_by_now,
    )
    return (
        Plant.objects.active()
        .annotate(unjudged_day=TruncDate("stops_unjudged_since", tzinfo=TIMEZONE))
        .filter(
            in_satellite_area("current_configuration"),
            ~Exists(entered_since),
            ~Exists(metered_since),
            stops_unjudged_since__lte=judged_by_now,
            current_configuration__created_at__lte=judged_by_now,
        )
        .values_list("region_id", flat=True)
    )


def dispatch_stop_judgements(actor: Actor[[int], None], *, now: datetime) -> int:
    if not _due(now).exists() or morning_forecast_active(now, LEASE) or queue_full(actor, logger):
        return 0
    due = preferred(_due(now), "region__tenant__is_internal")
    with transaction.atomic():
        reserved = list(
            due.select_for_update(of=("self",), skip_locked=True)
            .order_by("stop_judgement_due_at", "pk")
            .values_list("pk", flat=True)[:DISPATCH_LIMIT]
        )
        Plant.objects.filter(pk__in=reserved).update(
            stop_judgement_due_at=now + DISPATCH_RESERVATION,
            stop_judgement_dispatched_at=now,
        )
    for pk in reserved:
        actor.send(pk)
    return len(reserved)


def deliver_stop_judgement(plant_id: int) -> None:
    clock = Clock(timezone.now())
    claim = claim_unless_contended(
        "stop_judgement", plant_id, partial(_claim, plant_id, clock.now())
    )
    if claim is None:
        return
    today = claim.day_of(clock.now())
    days = _whole_days(claim, claim.since, today)
    point = rounded_point(claim.configuration.latitude, claim.configuration.longitude)
    utc_days = sorted({utc_day for day in days for utc_day in _lit_utc_days(claim, day)})
    try:
        all_asked = fetch_missing_light(point, utc_days, clock)
    except OperationalError as error:
        if not isinstance(error.__cause__, LockNotAvailable):
            raise
        left_unclaimed(error, "stop_judgement", plant_id)
        _look_again(claim, provider_retry.next_retry_at(clock.now(), 0))
        return
    except OpenMeteoError as error:
        if error.code == "processing_busy":
            _look_again(claim, provider_retry.next_retry_at(clock.now(), 0))
            return
        log_failure(logger, "stop_light_unavailable", error, plant_id=plant_id, **error.log_fields)
        _look_again(claim, clock.now() + PROVIDER_RETRY)
        return
    if not all_asked:
        _look_again(claim, clock.now())
        return
    if claim_unless_contended(
        "stop_judgement", plant_id, partial(_publish, claim, point, days, clock.now())
    ):
        _look_at_old_stops(claim, point, clock)


def _look_at_old_stops(claim: _Claim, point: Point, clock: Clock) -> None:
    """Judges again from the first old stop that the light held by now proves. The new day is
    stored before; whatever fails here leaves every decision as it is."""
    plant_id = claim.plant.pk
    stops = unproven_stops(plant_id, clock.now() - LIGHT_KEPT + DAY)
    if not stops:
        return
    utc_days = sorted({day for stop in stops for day in _utc_days(stop)})
    try:
        claim_unless_contended(
            "late_light", plant_id, partial(ask_for_late_light, point, utc_days, clock)
        )
    except OpenMeteoError as error:
        log_failure(logger, "late_light_unavailable", error, plant_id=plant_id, **error.log_fields)
    light = _light(claim, point, utc_days)
    first = next((stop[0] for stop in stops if _proven_by(light, claim, stop)), None)
    if first is not None:
        claim_unless_contended(
            "late_stops", plant_id, partial(_publish_late, claim, point, first, clock.now())
        )


@transaction.atomic
def _claim(plant_id: int, now: datetime) -> _Claim | None:
    plant = (
        Plant.objects.select_for_update(of=("self",))
        .filter(
            active_plant(),
            pk=plant_id,
            current_configuration__isnull=False,
            stops_unjudged_since__isnull=False,
        )
        .select_related("region", "current_configuration")
        .first()
    )
    if plant is None or plant.stops_unjudged_since is None:
        Plant.objects.filter(pk=plant_id, stop_judgement_dispatched_at__isnull=False).update(
            stop_judgement_dispatched_at=None
        )
        return None
    configuration = cast(PlantConfiguration, plant.current_configuration)
    # Judged on a part of them, an open question would be asked again and an answer would spread.
    if readings_are_returning(plant, configuration, (now - LIGHT_KEPT).date(), now):
        Plant.objects.filter(pk=plant_id).update(
            stop_judgement_due_at=now + LOOK_FOR_READINGS_AGAIN,
            stop_judgement_dispatched_at=None,
        )
        return None
    held_until = now + LEASE
    Plant.objects.filter(pk=plant_id).update(
        stop_judgement_due_at=held_until,
        stop_judgement_dispatched_at=None,
    )
    return _Claim(plant, configuration, plant.stops_unjudged_since, held_until)


def _look_again(claim: _Claim, at: datetime) -> None:
    """Newer readings moved the due time themselves and are not put off."""
    Plant.objects.filter(pk=claim.plant.pk, stop_judgement_due_at=claim.held_until).update(
        stop_judgement_due_at=at
    )


def _locked(claim: _Claim) -> Plant | None:
    region = claim.plant.region
    plant = lock_plant_for_forecast(region.tenant_id, region.pk, claim.plant.pk)
    if plant is None or plant.current_configuration_id != claim.configuration.pk:
        return None
    return plant


@transaction.atomic
def _publish(claim: _Claim, point: Point, days: Sequence[date], now: datetime) -> bool:
    plant = _locked(claim)
    if plant is None or plant.stop_judgement_due_at != claim.held_until:
        return False
    today_has_begun = _decide(claim, point, days, now)
    since = due = None
    if waiting := stop_waiting_for_light(plant.pk, now - LATE_LIGHT):
        since, due = waiting, now + ASK_LIGHT_AGAIN
    elif today_has_begun:
        today = days[-1] + DAY
        since, due = claim.start_of(today), claim.start_of(today + DAY) + LIGHT_DELAY
    Plant.objects.filter(pk=plant.pk).update(
        stops_unjudged_since=since, stop_judgement_due_at=due, stop_evidence_changed_since=None
    )
    return True


@transaction.atomic
def _publish_late(claim: _Claim, point: Point, since: datetime, now: datetime) -> None:
    if _locked(claim) is not None:
        _decide(claim, point, _whole_days(claim, since, claim.day_of(now)), now)


def _decide(claim: _Claim, point: Point, days: Sequence[date], now: datetime) -> bool:
    """Whether today's readings have begun to arrive. The caller holds the plant lock, so that
    nothing a decision rests on changes between its reading and its writing."""
    light = _light(
        claim, point, _utc_days((claim.start_of(days[0]), claim.start_of(days[-1] + DAY)))
    )
    measured, today_has_begun = _plant_readings(
        claim, current_capacity(claim.plant.pk), days, light, now
    )
    decide_stops(claim.plant.pk, measured, now)
    return today_has_begun


def _light(claim: _Claim, point: Point, utc_days: Sequence[date]) -> LightHours:
    """What the satellites saw. Where one is silent now, an hour by which a stop was proven keeps
    the light that proved it."""
    rows = light_days(point, utc_days).values()
    light = {hour: seen for row in rows for hour, seen in light_hours(row).items()}
    since = datetime.combine(utc_days[0], time(), UTC)
    for hour, before in light_that_proved(claim.plant.pk, since).items():
        now = light.get(hour, (None,) * len(LIGHT_MODELS))
        light[hour] = tuple(
            old if new is None else new for new, old in zip(now, before, strict=True)
        )
    return light


def _proven_by(light: LightHours, claim: _Claim, stop: Span) -> bool:
    """Whether the rule itself would prove a plant that stood through all of these hours."""
    standing = [
        _reading(claim, claim.day_of(start), start, end, Output.STANDING, light)
        for start, end, _ in _slots((), *stop)
    ]
    return any(found.proof is Proof.PROVEN for found in find_stops(standing))


def _whole_days(claim: _Claim, since: datetime, today: date) -> list[date]:
    """From the day of `since`, or of a stop that it would cut, to yesterday."""
    oldest = claim.start_of(today - LIGHT_KEPT + DAY)
    start = claim.start_of(claim.day_of(max(since, oldest)))
    first_day = claim.day_of(max(judged_from(claim.plant.pk, start), oldest))
    return [first_day + index * DAY for index in range((today - first_day).days)]


def _utc_days(span: Span) -> list[date]:
    first, last = (moment.astimezone(UTC).date() for moment in span)
    return [first + index * DAY for index in range((last - first).days + 1)]


def _lit_utc_days(claim: _Claim, day: date) -> Iterator[date]:
    place = claim.configuration
    for begin, end in daylight_window(day, place.timezone, place.latitude, place.longitude).windows:
        yield begin.astimezone(UTC).date()
        yield end.astimezone(UTC).date()


def _plant_readings(
    claim: _Claim,
    capacity: PlantCapacity,
    days: Sequence[date],
    light: LightHours,
    now: datetime,
) -> tuple[PlantReadings, bool]:
    """The days as an unbroken row of readings, and whether today's have begun to arrive."""
    rows: defaultdict[date, list[Measurement]] = defaultdict(list)
    measured = select_production_measurements(
        claim.plant, claim.configuration, claim.start_of(days[0]), now, now
    )
    for row in measured.selection.effective:
        rows[claim.day_of(row.starts_at)].append(row)
    known = [(row.starts_at, row.ends_at) for row in measured.selection.effective]
    known += [(head.starts_at, head.ends_at) for head in measured.heads if head.is_reverted]
    installations = capacity_rows(capacity)
    readings: list[Reading] = []
    energy: dict[datetime, tuple[float, float]] = {}
    shared: set[date] = set()
    for day in days:
        installed = in_force(installations, day)
        if installed and (installed.storage.present or installed.other_generation.present):
            shared.add(day)
        for start, end, slot in _slots(rows[day], claim.start_of(day), claim.start_of(day + DAY)):
            measured_mwh = slot.energy_mwh if slot and slot.quality != "invalid" else None
            output = _output(measured_mwh, (end - start) / HOUR, installed)
            reading = _reading(claim, day, start, end, output, light)
            readings.append(reading)
            energy[start] = (measured_mwh or 0.0, _possible_mwh(reading, installed))
    return PlantReadings(readings, energy, frozenset(shared), known), claim.day_of(now) in rows


def _reading(
    claim: _Claim, day: date, start: datetime, end: datetime, output: Output, light: LightHours
) -> Reading:
    place = claim.configuration
    sun = sun_degrees(place.latitude, place.longitude, start + (end - start) / 2)
    return Reading(start, end, day, output, _light_over(light, start, end), sun)


def _slots(
    rows: Sequence[Measurement], start: datetime, end: datetime
) -> Iterator[tuple[datetime, datetime, Measurement | None]]:
    """The day's readings in order, with an empty slot for each hour that none of them covers."""
    for row in (*rows, None):
        until = end if row is None else row.starts_at
        while start < until:
            stop = min(start + HOUR, until)
            yield start, stop, None
            start = stop
        if row is not None and row.starts_at == start:
            yield start, row.ends_at, row
            start = row.ends_at


def _output(energy_mwh: float | None, hours: float, installed: Row | None) -> Output:
    if energy_mwh is None or installed is None:
        return Output.MISSING
    return Output.PRODUCING if produced(energy_mwh / hours, installed) else Output.STANDING


def _light_over(light: LightHours, start: datetime, end: datetime) -> tuple[float | None, ...]:
    """The least light each satellite saw in the UTC hours that the reading touches."""
    hour = start.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    touched = []
    while hour < end:
        touched.append(light.get(hour, (None,) * len(LIGHT_MODELS)))
        hour += HOUR
    least = []
    for values in zip(*touched, strict=True):
        seen = [value for value in values if value is not None]
        least.append(min(seen) if len(seen) == len(values) else None)
    return tuple(least)


def _possible_mwh(reading: Reading, installed: Row | None) -> float:
    """What the panels could have made at their rated efficiency in the light of the reading."""
    if installed is None or not reading.witnesses:
        return 0.0
    power_mw = installed.dc_capacity_mw * fmean(reading.witnesses) / 1000
    hours = (reading.ends_at - reading.starts_at) / HOUR
    return min(power_mw, physical_power_ceiling_mw(installed)) * hours
