"""Deleting a plant's forecasts of past days for good. Calculated estimates and live forecasts go
in separate acts, and either leaves its days empty until somebody calculates them again."""

import json
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from hashlib import sha256
from zoneinfo import ZoneInfo

from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Exists, OuterRef, Q, QuerySet

from pyracast.accounts.authorization import Platform, lock_platform_operator
from pyracast.deletion_record import Counted, Deleted, Deletion, LiveScore, record_deletion
from pyracast.errors import ConflictError, DomainError, ErrorCode, ForbiddenError
from pyracast.plants.intervals import plant_forecast_interval
from pyracast.plants.issue_choice import PlanDays, past_days
from pyracast.plants.issued_forecasts import issue_options
from pyracast.plants.models import (
    ForecastUpdateState,
    ForecastUpdateStatus,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueRefusal,
    MethodIssueStatus,
    MethodIssueVersion,
    Plant,
    wake_forecast_updates,
)
from pyracast.plants.plan_source import OfficialPlanRead
from pyracast.plants.production import plant_today

from .as_issued_reads import live_score
from .models import (
    RequestOrigin,
    RequestStatus,
    RetrospectiveRefusalReason,
    RetrospectiveRequest,
    RetrospectiveUnit,
    UnitOutcome,
    UnitStatus,
)
from .retrospective import day_ahead_slot, selection_plant
from .retrospective_swap import ForgetMails, discard
from .runtime import lock_plant_for_forecast

type NamedInOpenMail = Callable[[Collection[int]], Collection[int]]


class Kept(StrEnum):
    """Why a day keeps its live forecast."""

    ESTIMATE = "estimate"
    FILED_PLAN = "filed_plan"
    OPEN_MAIL = "open_mail"


@dataclass(frozen=True, slots=True)
class EstimateDeletion:
    """`seen` names what a page showed, so that a press never deletes anything else."""

    days: tuple[date, ...]
    shown_live: frozenset[date]
    seen: str


@dataclass(frozen=True, slots=True)
class LiveDeletion:
    days: tuple[date, ...]
    kept: Mapping[Kept, tuple[date, ...]]
    seen: str


def _seen(*parts: Collection[object]) -> str:
    return sha256(json.dumps([sorted(map(str, part)) for part in parts]).encode()).hexdigest()


def _past(plant: Plant, origin: MethodIssueOrigin, now: datetime) -> QuerySet[MethodIssue]:
    return MethodIssue.objects.filter(
        plant=plant, origin=origin, target_date__lt=plant_today(plant, now)
    )


def _span(rows: QuerySet[MethodIssue]) -> tuple[date, date] | None:
    days = rows.order_by("target_date").values_list("target_date", flat=True)
    first, last = days.first(), days.last()
    return None if first is None or last is None else (first, last)


def estimate_span(plant: Plant, now: datetime) -> tuple[date, date] | None:
    return _span(_past(plant, MethodIssueOrigin.RETROSPECTIVE, now))


def live_span(plant: Plant, now: datetime) -> tuple[date, date] | None:
    return _span(_past(plant, MethodIssueOrigin.LIVE, now).filter(status=MethodIssueStatus.ISSUED))


def _shown_live(
    plant: Plant, days: Sequence[date], now: datetime, official_plan_read: OfficialPlanRead
) -> frozenset[date]:
    """The days whose readers are shown a live forecast once no estimate is stored."""
    plans = PlanDays(plant, now, official_plan_read)
    found = issue_options(
        plant.pk,
        days,
        known_by=now,
        today=plant_today(plant, now),
        without_estimates=True,
        include_quarter_intervals=plant_forecast_interval(plant) == 15,
        plan_deadline=plans.deadline,
    )
    judged = past_days(plant, [day for day in days if found.day_ahead(day)], found, plans)
    return frozenset(day for day, row in judged.items() if row.selection.forecast_id is not None)


def estimate_deletion(
    plant: Plant, first: date, last: date, *, now: datetime, official_plan_read: OfficialPlanRead
) -> EstimateDeletion:
    # Exactly the calculated estimates: a shadow row is no customer's forecast, and what was
    # issued live has an act of its own.
    rows = dict(
        _past(plant, MethodIssueOrigin.RETROSPECTIVE, now)
        .filter(target_date__range=(first, last))
        .values_list("pk", "target_date")
    )
    days = tuple(sorted(set(rows.values())))
    shown_live = _shown_live(plant, days, now, official_plan_read)
    return EstimateDeletion(days, shown_live, _seen(rows, shown_live))


def live_deletion(
    plant: Plant, first: date, last: date, *, now: datetime, named_in_open_mail: NamedInOpenMail
) -> LiveDeletion:
    rows = _past(plant, MethodIssueOrigin.LIVE, now).filter(target_date__range=(first, last))
    day_of = dict(rows.values_list("pk", "target_date"))
    forecast = set(
        rows.filter(status=MethodIssueStatus.ISSUED).values_list("target_date", flat=True)
    )
    confirmed = Q(filed_plan_confirmations__isnull=False) | Q(
        versions__filed_plan_confirmations__isnull=False
    )
    blocked = {
        # Deleted first, it would leave the day to an estimate that readers were not shown.
        Kept.ESTIMATE: set(
            _past(plant, MethodIssueOrigin.RETROSPECTIVE, now)
            .filter(target_date__in=forecast)
            .values_list("target_date", flat=True)
        ),
        # What the firm confirmed as its filed plan is a record of the firm.
        Kept.FILED_PLAN: set(rows.filter(confirmed).values_list("target_date", flat=True)),
        Kept.OPEN_MAIL: {day_of[pk] for pk in named_in_open_mail(day_of)},
    }
    days = forecast.difference(*blocked.values())
    kept = {reason: tuple(sorted(found & forecast)) for reason, found in blocked.items()}
    going = [pk for pk, day in day_of.items() if day in days]
    return LiveDeletion(
        tuple(sorted(days)),
        {reason: found for reason, found in kept.items() if found},
        _seen(going),
    )


def _lock(access: Platform, region_id: int) -> tuple[User, Plant]:
    """No calculation of the plant is open or ends while the lock is held."""
    operator = lock_platform_operator(access.user.pk)
    if operator is None:
        raise ForbiddenError(ErrorCode.PLATFORM_ADMIN_REQUIRED)
    found = _plant(region_id)
    plant = lock_plant_for_forecast(found.region.tenant_id, region_id, found.pk)
    if plant is None:
        raise DomainError(ErrorCode.NOT_FOUND, status=404)
    if RetrospectiveRequest.objects.filter(plant=plant, status=RequestStatus.OPEN).exists():
        raise ConflictError(ErrorCode.PENDING_REQUEST_LIMIT)
    return operator, plant


def _plant(region_id: int) -> Plant:
    if (plant := selection_plant(region_id)) is None:
        raise DomainError(ErrorCode.NOT_FOUND, status=404)
    return plant


def _keep_empty(
    operator: User,
    plant: Plant,
    rows: QuerySet[MethodIssue],
    days: Sequence[date],
    reason: RetrospectiveRefusalReason,
    now: datetime,
) -> RetrospectiveRequest:
    """A finished request that calculated nothing: its units hold the days."""
    newest = rows.order_by("-target_date", "-pk")
    [(facts, capacity)] = newest.values_list("facts_id", "capacity_id")[:1]
    zone = ZoneInfo(plant.region.timezone)
    slots = [day_ahead_slot(day) for day in days]
    request = RetrospectiveRequest.objects.create(
        plant=plant,
        actor=operator,
        facts_id=facts,
        capacity_id=capacity,
        origin=RequestOrigin.MANUAL,
        first_day=days[0],
        last_day=days[-1],
        times=sorted({slot.slot_at.astimezone(zone).strftime("%H:%M") for slot in slots}),
        created_at=now,
        status=RequestStatus.FINISHED,
        finished_at=now,
    )
    RetrospectiveUnit.objects.bulk_create(
        RetrospectiveUnit(
            request=request,
            target_date=slot.target_date,
            slot_at=slot.slot_at,
            status=UnitStatus.DONE,
            outcome=UnitOutcome.NOT_COMPUTED,
            reason=reason,
            available_at=now,
            finished_at=now,
        )
        for slot in slots
    )
    return request


def _record(
    operator: User,
    plant: Plant,
    days: Sequence[date],
    kind: Deleted,
    counted: Counted,
    *,
    asked_by: str = "",
    score: LiveScore | None = None,
) -> None:
    record_deletion(
        operator,
        Deletion(
            kind=kind,
            tenant_id=plant.region.tenant_id,
            workspace=plant.region.tenant.name,
            object_id=plant.pk,
            name=plant.name or plant.region.name,
            asked_by=asked_by,
            counts={counted: len(days)},
            first_day=days[0],
            last_day=days[-1],
            live_score=score,
        ),
    )


@transaction.atomic
def delete_estimates(
    access: Platform,
    region_id: int,
    first: date,
    last: date,
    *,
    seen: str,
    now: datetime,
    official_plan_read: OfficialPlanRead,
    forget_mails: ForgetMails,
) -> RetrospectiveRequest | None:
    """None, with nothing deleted, where the days are no longer what the page showed."""
    operator, plant = _lock(access, region_id)
    found = estimate_deletion(plant, first, last, now=now, official_plan_read=official_plan_read)
    if not found.days or found.seen != seen:
        return None
    rows = _past(plant, MethodIssueOrigin.RETROSPECTIVE, now).filter(target_date__in=found.days)
    request = _keep_empty(
        operator, plant, rows, found.days, RetrospectiveRefusalReason.DELETED, now
    )
    discard(rows, forget_mails)
    _record(operator, plant, found.days, Deleted.ESTIMATES, Counted.ESTIMATE_DAYS)
    return request


def delete_live_forecasts(
    access: Platform,
    region_id: int,
    first: date,
    last: date,
    *,
    seen: str,
    asked_by: str,
    now: datetime,
    named_in_open_mail: NamedInOpenMail,
    forget_mails: ForgetMails,
) -> RetrospectiveRequest | None:
    """None, with nothing deleted, where the days are no longer what the page showed."""
    unlocked = _plant(region_id)
    shown = live_deletion(unlocked, first, last, now=now, named_in_open_mail=named_in_open_mail)
    if not shown.days or shown.seen != seen:
        return None
    # The slow read stays outside the lock; the same forecasts are deleted or none.
    score = live_score(unlocked, shown.days, now)
    with transaction.atomic():
        operator, plant = _lock(access, region_id)
        found = live_deletion(plant, first, last, now=now, named_in_open_mail=named_in_open_mail)
        if found.seen != seen:
            return None
        rows = _past(plant, MethodIssueOrigin.LIVE, now).filter(target_date__in=found.days)
        request = _keep_empty(
            operator, plant, rows, found.days, RetrospectiveRefusalReason.LIVE_DELETED, now
        )
        _discard_live(plant, rows, forget_mails, now)
        _record(
            operator,
            plant,
            found.days,
            Deleted.LIVE_FORECASTS,
            Counted.LIVE_DAYS,
            asked_by=asked_by,
            score=score,
        )
        return request


def _discard_live(
    plant: Plant, rows: QuerySet[MethodIssue], forget_mails: ForgetMails, now: datetime
) -> None:
    locked = dict(rows.select_for_update().order_by("pk").values_list("pk", "slot_at"))
    forget_mails(locked.keys())
    MethodIssueRefusal.objects.filter(issue__in=locked).delete()
    MethodIssueVersion.objects.filter(issue__in=locked).delete()
    MethodIssue.objects.filter(pk__in=locked).delete()
    # An update of nothing but deleted forecasts is over; the rest of a call is planned again.
    updates = ForecastUpdateState.objects.filter(plant=plant, slot_at__in=set(locked.values()))
    left = MethodIssue.objects.filter(
        plant=plant,
        origin=MethodIssueOrigin.LIVE,
        slot_at=OuterRef("slot_at"),
        reference_at=OuterRef("reference_at"),
    )
    updates.exclude(Exists(left)).exclude(status=ForecastUpdateStatus.RUNNING).delete()
    if updates.exists():
        wake_forecast_updates(plant.region_id, now)
