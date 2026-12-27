import logging
from datetime import datetime
from time import monotonic

from django.db.models import Q
from django.utils import timezone

from pyracast.background.admission import try_admission_lock
from pyracast.background.deadlines import LEASE
from pyracast.db import read_snapshot
from pyracast.forecast_method.contract import Member
from pyracast.forecast_method.levels import MIN_METER_DAYS
from pyracast.openmeteo.access import Mode
from pyracast.plants.capacity import latest_capacity
from pyracast.plants.models import Plant, PlantConfiguration
from pyracast.plants.morning_work import issuable_plant
from pyracast.shared_correction.centre_base import ENSEMBLE, WEATHERNEXT
from pyracast.shared_correction.centre_version import (
    OPEN_BLEND_V7,
    DayMembers,
    WithheldError,
    prepare_day_past,
)
from pyracast.shared_correction.old_readings import last_reading
from pyracast.update_clock import MORNING_UTC

from . import issue, kept_past, past_schedule
from .assemble import horizons
from .background_admission import BackgroundKind, may_claim_background
from .inputs import (
    Prepared,
    SharedWork,
    WeatherSite,
    latest_site_facts,
    prepare,
    undated_plant_facts,
)
from .kept_past import ZONE, Candidate, members_key, storage
from .models import KeptPast
from .past_build import BUILD
from .past_inputs import PastInputs
from .past_schedule import DAY, ORDINARY, WITH_CENTRES
from .retrospective_throttle import live_priority

logger = logging.getLogger(__name__)


def _site(plant_id: int, now: datetime) -> WeatherSite | None:
    plant = Plant.objects.filter(issuable_plant()).select_related("region").get(pk=plant_id)
    slot = datetime.combine(now.astimezone(ZONE).date(), MORNING_UTC)
    region = plant.region
    at = max(slot, now)
    facts = latest_site_facts(plant_id, region, as_of=at, withdrawal_as_of=now)
    capacity = latest_capacity(plant_id, as_of=at)
    configuration = (
        PlantConfiguration.objects.filter(
            plant=plant, created_at__lte=at, region_revision=region.revision
        )
        .order_by("-revision")
        .first()
    )
    if not configuration or not facts or not capacity:
        return None
    facts.plant = plant
    base = undated_plant_facts(region.latitude, region.longitude, region.timezone, facts)
    return WeatherSite(base, facts, capacity, slot, Mode.PAID, configuration.measurement_basis)


def _make(candidate: Candidate, prepared: Prepared, members: DayMembers) -> None:
    day = candidate.source.day
    record = prepared.record
    if record.base.record_days(record.world.days.index(day)) < MIN_METER_DAYS:
        raise WithheldError("short_record")
    last = last_reading(record, day, prepared.unlearnt_hours)
    past = prepare_day_past(
        OPEN_BLEND_V7, record, prepared.centre(day, OPEN_BLEND_V7), day, members, last_read=last
    )
    if past.latest.with_centres is None:
        raise WithheldError("short_record")
    candidate.keep(past, last)


def _judge(candidate: Candidate, prepared: Prepared) -> bool:
    started = monotonic()
    answer = candidate.applied(prepared)
    apply_seconds = monotonic() - started
    if answer is None:
        return False
    calculation = issue.at_the_age_of_the_readings(issue.SERVED[0], prepared, candidate.source.day)
    start = monotonic()
    full = issue.forecast(calculation, prepared, (candidate.source.day,)).days[0]
    seconds = monotonic() - start
    difference = kept_past.compare(candidate.plant, full, answer[1])
    logger.info(
        "past_judge morning=%s plant=%s day=%s comparison=%s apply_s=%.4f full_s=%.4f",
        candidate.source.site.slot.date(),
        candidate.plant,
        full.day,
        difference or "equal",
        apply_seconds,
        seconds,
    )
    return not difference


def _ensure(candidate: Candidate, prepared: Prepared, members: DayMembers) -> None:
    with storage():
        row = candidate.rows().filter(members=members_key(members)).first()
    if (
        row
        and row.prepared_at
        and row.build == BUILD
        and (row.inputs == candidate.fingerprint and row.selection == candidate.selection)
    ):
        try:
            kept_past.restore(row, candidate.tenant)
        except ValueError, TypeError, LookupError:
            pass
        else:
            candidate.ready = row.prepared_at
            return
    _make(candidate, prepared, members)
    candidate.ready = timezone.now()


def _read(plant_id: int, now: datetime) -> list[tuple[Candidate, Prepared, DayMembers]]:
    with read_snapshot():
        site = _site(plant_id, now)
        if site is None:
            return []
        ahead = horizons(site.slot, site.plant.timezone)
        shared = SharedWork()
        days = []
        for group in (ahead, (site.slot.date(),)):
            prepared = prepare(site, now, {}, target_days=group, shared=shared)
            for day in group:
                source = PastInputs(site, day, now, max(site.slot, now))
                prepared.centre(day, OPEN_BLEND_V7)
                members = DayMembers(ORDINARY, ORDINARY) if day == ahead[1] else WITH_CENTRES
                days.append((Candidate.of(source, prepared), prepared, members))
        return days


def _variants(expected: DayMembers, tomorrow: bool) -> list[DayMembers]:
    variants = [expected]
    if tomorrow:
        variants.append(DayMembers(ORDINARY, (*ORDINARY, ENSEMBLE, WEATHERNEXT)))
    missing = (Member.GFS,) if expected == WITH_CENTRES else (Member.GFS, Member.ICON_GLOBAL)
    for absent in missing:
        variants.append(
            DayMembers(
                tuple(m for m in ORDINARY if m != absent),
                tuple(m for m in expected.with_centres if m != absent),
            )
        )
    return variants


def prepare_plant(plant_id: int, now: datetime) -> bool:
    start = monotonic()
    judge = kept_past.judge_due(plant_id, now)
    for candidate, prepared, members in _read(plant_id, now):
        source = candidate.source
        morning = source.site.slot.date()
        for variant in _variants(members, source.day == morning + DAY):
            if not past_schedule.available(timezone.now()) or live_priority(timezone.now()):
                return False
            _ensure(candidate, prepared, variant)
        logger.info(
            "past_ready morning=%s plant=%s day=%s prepare_s=%.4f",
            morning,
            plant_id,
            source.day,
            monotonic() - start,
        )
        if judge and _judge(candidate, prepared):
            kept_past.approve(plant_id)
            judge = False
    return True


def _claim(pk: int, now: datetime) -> KeptPast | None:
    if not past_schedule.available(now) or live_priority(now):
        return None
    with storage():
        if not try_admission_lock() or not may_claim_background(now, BackgroundKind.KEPT_PAST, pk):
            return None
        row = (
            KeptPast.objects.select_for_update(skip_locked=True)
            .filter(
                Q(lease_expires_at__isnull=True) | Q(lease_expires_at__lte=now),
                pk=pk,
                due_at__lte=now,
                target_date=now.astimezone(ZONE).date() + DAY,
            )
            .first()
        )
        if row:
            row.lease_expires_at = now + LEASE
            row.save(update_fields=["lease_expires_at"])
        return row


def deliver_past(pk: int) -> None:
    now = timezone.now()
    try:
        row = _claim(pk, now)
        if not row:
            return
        try:
            done = prepare_plant(row.plant_id, now)
        except WithheldError as reason:
            done = True
            logger.info(
                "past_withheld morning=%s plant=%s reason=%s",
                now.astimezone(ZONE).date(),
                row.plant_id,
                reason,
            )
        with storage():
            owned = KeptPast.objects.filter(pk=pk, lease_expires_at=row.lease_expires_at)
            if done:
                owned.filter(due_at=row.due_at).update(due_at=None)
            owned.update(lease_expires_at=None, dispatched_at=None)
    except Exception as error:
        logger.warning("past_unavailable row=%s reason=%s", pk, type(error).__name__)
