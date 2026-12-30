import logging
from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime
from time import monotonic
from typing import cast

from django.utils import timezone

from pyracast.db import read_snapshot
from pyracast.forecast_method.contract import Member
from pyracast.forecast_method.levels import MIN_METER_DAYS
from pyracast.openmeteo.access import Mode
from pyracast.plants.capacity import capacity_rows, latest_capacity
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

from . import issue, kept_past, yesterday
from .assemble import WeatherSelection
from .calculation import shared_fit_applies
from .gate import horizons
from .inputs import (
    DayCalculations,
    Prepared,
    SharedWork,
    WeatherSite,
    for_target,
    latest_site_facts,
    prepare,
    undated_plant_facts,
)
from .kept_past import ZONE, Candidate, kept_weather_for, members_key, storage
from .models import KeptPast
from .past_build import BUILD
from .past_codec import DamagedPastError, KeptWeather, StoredPast
from .past_schedule import DAY, ORDINARY, WITH_CENTRES

logger = logging.getLogger(__name__)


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


def _judge(candidate: Candidate, prepared: Prepared) -> bool:
    day = candidate.source.day
    started = monotonic()
    answer = candidate.applied(prepared)
    if answer is None:
        return False
    judgement = kept_past.begin_judge(candidate.plant)
    applied = issue.forecast(
        answer[0], replace(prepared, days=DayCalculations(applied={day: answer})), (day,)
    ).days[0]
    apply_seconds = monotonic() - started
    calculation = issue.at_the_age_of_the_readings(issue.SERVED[0], prepared, day)
    start = monotonic()
    full = issue.forecast(calculation, prepared, (day,)).days[0]
    seconds = monotonic() - start
    morning = candidate.source.site.slot.date()
    difference = kept_past.compare(judgement, full, applied, morning=morning)
    logger.info(
        "past_judge morning=%s plant=%s day=%s comparison=%s apply_s=%.4f full_s=%.4f",
        morning,
        candidate.plant,
        full.day,
        difference or "equal",
        apply_seconds,
        seconds,
    )
    return True


def _existing(candidate: Candidate, members: DayMembers) -> tuple[KeptPast, StoredPast] | None:
    with storage():
        key = members_key(members, candidate.source.read_through)
        row = candidate.rows().filter(members=key).first()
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


type _Work = tuple[Candidate, Prepared, tuple[DayMembers, ...]]


def _read(plant_id: int, now: datetime) -> list[_Work]:
    with read_snapshot():
        site = _site(plant_id, now)
        if site is None:
            return []
        tomorrow, day_after = horizons(site.slot, site.plant.timezone)
        shared = SharedWork()
        # After the morning a renewal reads the records of now, no longer those of the morning.
        renewal = now if now > site.slot else None
        cutoff = renewal or site.slot
        groups: tuple[dict[date, tuple[DayMembers, ...]], ...] = (
            {tomorrow: _TOMORROW, day_after: _DAY_AFTER},
            {tomorrow - DAY: _TODAY},
        )
        selected_days: list[tuple[date, Prepared, tuple[DayMembers, ...]]] = []
        rows = capacity_rows(site.capacity)
        for group in groups:
            eligible = [day for day in group if shared_fit_applies(rows, day)]
            if not eligible:
                continue
            # Preserve the original call window for the eligible days' meter cutoffs.
            prepared = prepare(
                site, now, {}, target_days=tuple(group), meter_known_by=renewal, shared=shared
            )
            for day in eligible:
                selected = for_target(prepared, day)
                selected.centre(day, OPEN_BLEND_V7)
                selected_days.append((day, selected, group[day]))
        candidates = Candidate.of_group(
            site,
            tuple((day, selected) for day, selected, _ in selected_days),
            now,
            cutoff,
        )
        work = [(candidates[day], selected, members) for day, selected, members in selected_days]
        # Last, because the morning rests on the others.
        return [*work, *_knowing_yesterday(site, tomorrow - DAY, now, renewal, cutoff, shared)]


def _knowing_yesterday(
    site: WeatherSite,
    today: date,
    now: datetime,
    renewal: datetime | None,
    cutoff: datetime,
    shared: SharedWork,
) -> list[_Work]:
    last = yesterday.teaches(site, today, now)
    if last is None:
        return []
    prepared = prepare(
        site,
        now,
        {},
        target_days=(today,),
        meter_known_by=renewal,
        read_through=last,
        shared=shared,
    )
    if yesterday.unreadable(prepared):
        return []
    prepared.centre(today, OPEN_BLEND_V7)
    candidates = Candidate.of_group(site, ((today, prepared),), now, cutoff)
    return [(candidates[today], prepared, _TODAY)]


def _day_maker(
    prepared: Prepared, day: date
) -> tuple[Callable[[DayMembers], DayPast], date | None]:
    record = prepared.record_for(day)
    if record.base.record_days(record.world.days.index(day)) < MIN_METER_DAYS:
        raise WithheldError("short_record")
    lag = (day - prepared.learnt_until(day)).days
    last = last_reading(record, day, prepared.unlearnt_hours, lag=lag)
    make = past_maker(
        OPEN_BLEND_V7,
        record,
        prepared.centre(day, OPEN_BLEND_V7),
        day,
        last_read=last,
        lag=lag,
    )
    accept = yesterday.judgement(prepared, day)
    if accept is None:
        return make, last

    def accepted(members: DayMembers) -> DayPast:
        past = make(members)
        accept(past)
        return past

    return accepted, last


def _prepare_day(
    candidate: Candidate,
    prepared: Prepared,
    members: tuple[DayMembers, ...],
    *,
    may_continue: Callable[[datetime], bool] | None = None,
) -> bool:
    day = candidate.source.day
    selection = cast(WeatherSelection, prepared.weather_selection)
    selection_digest = selection.digest(prepared.plant.timezone)
    make: Callable[[DayMembers], DayPast] | None = None
    last: date | None = None
    weather: KeptWeather | None = None
    for variant in members:
        if may_continue is not None and not may_continue(timezone.now()):
            return False
        existing = _existing(candidate, variant)
        if existing is not None:
            row, stored = existing
            if (
                stored.weather.history_sha256(selection_digest, prepared.first_weather_day)
                is not None
            ):
                continue
            weather = weather or kept_weather_for(prepared, day)
            if candidate.refresh_weather(row, stored.past, weather):
                continue
        if make is None:
            make, last = _day_maker(prepared, day)
        past = make(variant)
        if past.latest.with_centres is None:
            raise WithheldError("short_record")
        weather = weather or kept_weather_for(prepared, day)
        candidate.keep(past, last, weather)
    return True


def prepare_plant(
    plant_id: int,
    now: datetime,
    *,
    may_continue: Callable[[datetime], bool] | None = None,
) -> bool:
    if not kept_past.enabled():
        return False
    judge = kept_past.judge_due(plant_id, now)
    for candidate, prepared, members in _read(plant_id, now):
        try:
            if not _prepare_day(candidate, prepared, members, may_continue=may_continue):
                return False
        except yesterday.YesterdayRefusedError:
            continue
        if not judge:
            continue
        if may_continue is not None and not may_continue(timezone.now()):
            return False
        if _judge(candidate, prepared):
            judge = False
    return True
