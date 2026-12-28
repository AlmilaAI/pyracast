import logging
from datetime import date, datetime, timedelta
from time import monotonic

from django.db.models import Case, F, Q, Value, When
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

from . import issue, kept_past
from .background_admission import BackgroundKind, may_claim_background, may_prepare_past
from .gate import horizons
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
from .past_codec import DamagedPastError
from .past_inputs import PastInputs
from .past_schedule import DAY, ORDINARY, WITH_CENTRES

logger = logging.getLogger(__name__)
# A preparation that fails or is cut off leaves the place to the other plants meanwhile.
_RETRY_AFTER = timedelta(minutes=30)


def _without(absent: Member, members: DayMembers) -> DayMembers:
    return DayMembers(
        tuple(m for m in members.ordinary if m != absent),
        tuple(m for m in members.with_centres if m != absent),
    )


_WITHOUT_CENTRES = DayMembers(ORDINARY, ORDINARY)
_WITHOUT_MET_OFFICE = DayMembers(ORDINARY, (*ORDINARY, ENSEMBLE, WEATHERNEXT))
# The weather that a day normally has comes first, then what is left when a run stays away.
_TODAY = (WITH_CENTRES, _without(Member.GFS, WITH_CENTRES))
_TOMORROW = (WITH_CENTRES, _WITHOUT_MET_OFFICE, _without(Member.GFS, WITH_CENTRES))
_DAY_AFTER = (
    _WITHOUT_CENTRES,
    _without(Member.GFS, _WITHOUT_CENTRES),
    _without(Member.ICON_GLOBAL, _WITHOUT_CENTRES),
)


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
    record = prepared.record_for(day)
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
        and (row.inputs == candidate.fingerprint.past and row.selection == candidate.selection)
    ):
        try:
            kept_past.restore(row, candidate.tenant)
        except DamagedPastError:
            pass
        else:
            candidate.ready = row.prepared_at
            return
    _make(candidate, prepared, members)
    candidate.ready = timezone.now()


def _read(plant_id: int, now: datetime) -> list[tuple[Candidate, Prepared, tuple[DayMembers, ...]]]:
    with read_snapshot():
        site = _site(plant_id, now)
        if site is None:
            return []
        tomorrow, day_after = horizons(site.slot, site.plant.timezone)
        shared = SharedWork()
        # After the morning a renewal reads the records of now, no longer those of the morning.
        renewal = now if now > site.slot else None
        days = []
        groups: tuple[dict[date, tuple[DayMembers, ...]], ...] = (
            {tomorrow: _TOMORROW, day_after: _DAY_AFTER},
            {tomorrow - DAY: _TODAY},
        )
        for group in groups:
            prepared = prepare(
                site, now, {}, target_days=tuple(group), meter_known_by=renewal, shared=shared
            )
            for day, members in group.items():
                source = PastInputs(site, day, now, renewal or site.slot)
                prepared.centre(day, OPEN_BLEND_V7)
                days.append((Candidate.of(source, prepared), prepared, members))
        return days


def prepare_plant(plant_id: int, now: datetime) -> bool:
    start = monotonic()
    judge = kept_past.judge_due(plant_id, now)
    for candidate, prepared, members in _read(plant_id, now):
        source = candidate.source
        morning = source.site.slot.date()
        for variant in members:
            if not may_prepare_past(timezone.now()):
                return False
            _ensure(candidate, prepared, variant)
        logger.info(
            "past_ready morning=%s plant=%s day=%s prepare_s=%.4f",
            morning,
            plant_id,
            source.day,
            monotonic() - start,
        )
        if not judge:
            continue
        if not may_prepare_past(timezone.now()):
            return False
        if _judge(candidate, prepared):
            kept_past.approve(plant_id)
            judge = False
    return True


def _claim(pk: int, now: datetime) -> KeptPast | None:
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
            row.due_at = now + _RETRY_AFTER
            row.save(update_fields=["lease_expires_at", "due_at"])
        return row


def _release(claimed: KeptPast) -> None:
    with storage():
        KeptPast.objects.filter(pk=claimed.pk, lease_expires_at=claimed.lease_expires_at).update(
            lease_expires_at=None, dispatched_at=None
        )


def _settle(claimed: KeptPast, now: datetime, *, done: bool) -> None:
    """Clear `due_at` unless a change since the claim has asked for the plant anew."""
    with storage():
        if done:
            KeptPast.objects.filter(pk=claimed.pk).update(
                finished_at=timezone.now(),
                due_at=Case(When(due_at=claimed.due_at, then=Value(None)), default=F("due_at")),
            )
        else:
            KeptPast.objects.filter(pk=claimed.pk, due_at=claimed.due_at).update(due_at=now)


def _prepare_claimed(claimed: KeptPast, now: datetime) -> None:
    try:
        done = prepare_plant(claimed.plant_id, now)
    except WithheldError as reason:
        done = True
        logger.info(
            "past_withheld morning=%s plant=%s reason=%s",
            now.astimezone(ZONE).date(),
            claimed.plant_id,
            reason,
        )
    _settle(claimed, now, done=done)


def deliver_past(pk: int) -> None:
    now = timezone.now()
    try:
        claimed = _claim(pk, now)
        if not claimed:
            return
        try:
            _prepare_claimed(claimed, now)
        finally:
            _release(claimed)
    except Exception as error:
        logger.warning("past_unavailable row=%s reason=%s", pk, type(error).__name__)
