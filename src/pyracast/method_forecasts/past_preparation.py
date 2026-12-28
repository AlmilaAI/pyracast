import logging
from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime, timedelta
from time import monotonic
from typing import cast

from django.db.models import Case, F, Q, Value, When
from django.db.models.functions import Greatest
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
    DayPast,
    WithheldError,
    past_maker,
)
from pyracast.shared_correction.old_readings import last_reading
from pyracast.update_clock import MORNING_UTC

from . import issue, kept_past
from .assemble import WeatherSelection
from .background_admission import BackgroundKind, may_claim_background, may_prepare_past
from .gate import horizons
from .inputs import (
    DayCalculations,
    Prepared,
    SharedWork,
    WeatherSite,
    latest_site_facts,
    prepare,
    undated_plant_facts,
)
from .kept_past import ZONE, Candidate, kept_weather_for, members_key, storage
from .models import KeptPast
from .past_build import BUILD
from .past_codec import DamagedPastError, KeptWeather, StoredPast
from .past_inputs import PastInputs
from .past_schedule import BETWEEN, DAY, ORDINARY, WITH_CENTRES, crossed_full_look

logger = logging.getLogger(__name__)
# A preparation that fails or is cut off leaves the place to the other plants meanwhile.
_RETRY_AFTER = timedelta(minutes=30)
_JUDGE_RETRY = timedelta(minutes=1)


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


def _judge(candidate: Candidate, prepared: Prepared) -> bool | None:
    day = candidate.source.day
    started = monotonic()
    answer = candidate.applied(prepared)
    if answer is None or not kept_past.begin_judge(candidate.plant):
        return None
    applied = issue.forecast(
        answer[0], replace(prepared, days=DayCalculations(applied={day: answer})), (day,)
    ).days[0]
    apply_seconds = monotonic() - started
    calculation = issue.at_the_age_of_the_readings(issue.SERVED[0], prepared, day)
    start = monotonic()
    full = issue.forecast(calculation, prepared, (day,)).days[0]
    seconds = monotonic() - start
    morning = candidate.source.site.slot.date()
    difference = kept_past.compare(candidate.plant, full, applied, morning=morning)
    logger.info(
        "past_judge morning=%s plant=%s day=%s comparison=%s apply_s=%.4f full_s=%.4f",
        morning,
        candidate.plant,
        full.day,
        difference or "equal",
        apply_seconds,
        seconds,
    )
    return not difference


def _existing(candidate: Candidate, members: DayMembers) -> tuple[KeptPast, StoredPast] | None:
    with storage():
        row = candidate.rows().filter(members=members_key(members)).first()
    if not (
        row
        and row.prepared_at
        and row.build == BUILD
        and row.inputs == candidate.fingerprint.past
        and row.selection == candidate.selection
    ):
        return None
    try:
        stored = kept_past.restore(row, candidate.tenant)
    except DamagedPastError:
        return None
    return row, stored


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


def _day_maker(
    prepared: Prepared, day: date
) -> tuple[Callable[[DayMembers], DayPast], date | None, KeptWeather]:
    record = prepared.record_for(day)
    if record.base.record_days(record.world.days.index(day)) < MIN_METER_DAYS:
        raise WithheldError("short_record")
    last = last_reading(record, day, prepared.unlearnt_hours)
    weather = kept_weather_for(prepared, day)
    make = past_maker(
        OPEN_BLEND_V7,
        record,
        prepared.centre(day, OPEN_BLEND_V7),
        day,
        last_read=last,
    )
    return make, last, weather


def _refresh_weather(
    candidate: Candidate,
    prepared: Prepared,
    existing: tuple[KeptPast, StoredPast],
    selection_digest: str,
    weather: KeptWeather | None,
) -> KeptWeather | None:
    row, stored = existing
    if stored.weather.history_sha256(selection_digest, prepared.first_weather_day) is None:
        weather = weather or kept_weather_for(prepared, candidate.source.day)
        candidate.keep(stored.past, row.last_read, weather)
    return weather


def _prepare_day(candidate: Candidate, prepared: Prepared, members: tuple[DayMembers, ...]) -> bool:
    day = candidate.source.day
    selection = cast(WeatherSelection, prepared.weather_selection)
    selection_digest = selection.digest(prepared.plant.timezone)
    make: Callable[[DayMembers], DayPast] | None = None
    last: date | None = None
    weather: KeptWeather | None = None
    for variant in members:
        if not may_prepare_past(timezone.now()):
            return False
        existing = _existing(candidate, variant)
        if existing is not None:
            weather = _refresh_weather(candidate, prepared, existing, selection_digest, weather)
            continue
        if make is None or weather is None:
            make, last, weather = _day_maker(prepared, day)
        past = make(variant)
        if past.latest.with_centres is None:
            raise WithheldError("short_record")
        candidate.keep(past, last, weather)
    return True


def prepare_plant(plant_id: int, now: datetime) -> bool:
    judge = kept_past.judge_due(plant_id, now)
    for candidate, prepared, members in _read(plant_id, now):
        if not _prepare_day(candidate, prepared, members):
            return False
        if not judge:
            continue
        if not may_prepare_past(timezone.now()):
            return False
        matched = _judge(candidate, prepared)
        if matched is None:
            continue
        if matched:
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
            ended = timezone.now()
            next_due = (
                F("due_at")
                if crossed_full_look(now, ended)
                else Greatest(F("due_at"), Value(ended + BETWEEN))
            )
            KeptPast.objects.filter(pk=claimed.pk).update(
                finished_at=ended,
                due_at=Case(
                    When(Q(due_at=claimed.due_at) | Q(due_at__isnull=True), then=Value(None)),
                    default=next_due,
                ),
            )
        else:
            KeptPast.objects.filter(pk=claimed.pk, due_at=claimed.due_at).update(due_at=now)


def _retry_judgement(claimed: KeptPast) -> None:
    with storage():
        KeptPast.objects.filter(pk=claimed.pk, due_at=claimed.due_at).update(
            due_at=timezone.now() + _JUDGE_RETRY
        )


def _prepare_claimed(claimed: KeptPast, now: datetime) -> None:
    try:
        done = prepare_plant(claimed.plant_id, now)
    except WithheldError:
        done = True
    except Exception:
        if kept_past.judging_plant() == claimed.plant_id:
            _retry_judgement(claimed)
        raise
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
