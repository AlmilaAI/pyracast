import hashlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time

from django.core.signing import BadSignature, TimestampSigner
from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone

from pyracast.accounts.authorization import Platform
from pyracast.accounts.models import Tenant
from pyracast.errors import ConflictError, DomainError, ErrorCode
from pyracast.forecast_method.contract import Member
from pyracast.hosted_weather.contracts import VALUE_ARRAYS
from pyracast.hosted_weather.models import (
    HostedRun,
    WeatherFeed,
    WeatherPointSpend,
    WithdrawalReplacementState,
)
from pyracast.hosted_weather.models import HostedRunWithdrawal as HostedRunWithdrawal
from pyracast.hosted_weather.points import coordinate_decimal, coordinate_decimal_sql
from pyracast.hosted_weather.selection import summaries, summary
from pyracast.hosted_weather.withdrawals import (
    disposition,
    lock_observation,
    point_of,
    record_run_withdrawal,
)
from pyracast.plants.capacity import history_start, local_day
from pyracast.plants.models import (
    ImpactMailStatus,
    ImpactUsageKind,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    Plant,
    PlantCapacity,
    PlantMethodFacts,
    WithdrawalIssueImpact,
    active_plant,
)
from pyracast.regions.models import Region
from pyracast.regions.review import update_start

from . import intraday
from .assemble import CoverageIndex, daylight_starts, hours_on
from .gate import history_candidates, horizons
from .inputs import recorded_call, site_epoch_facts_queryset
from .operator import (
    _select_facts_source,
    active_facts_source,
    configured_facts_mode,
    reassess_system_facts,
)
from .retrospective import latest_inputs
from .weather_authority import lock_weather_operator
from .weather_feeds import active_feeds

type MailStatuses = Callable[
    [Sequence[WithdrawalIssueImpact], datetime], dict[int, ImpactMailStatus]
]


@dataclass(frozen=True)
class WithdrawalPreview:
    run: HostedRun
    state: str
    impacts: tuple[WithdrawalIssueImpact, ...]
    changes: tuple[PlantMethodFacts, ...]
    survivor: tuple[int, float] | None
    token: str


def _history_used(issue: MethodIssue, run: HostedRun) -> bool:
    if run.pk not in issue.inputs.get("weather_ids", []) or "site" not in issue.inputs:
        return False
    call = recorded_call(issue)
    site = call.site
    zone = site.plant.timezone
    first = history_start(site.facts.history_from, site.capacity)
    lead = horizons(site.slot, zone)[0]
    end = min(lead, call.target_days[0]) if call.target_days else lead
    member = Member(run.model)
    rows = HostedRun.objects.filter(pk__in=call.weather_ids, model=run.model)
    index = CoverageIndex(map(summary, summaries(rows)))
    for day in CoverageIndex([summary(run)]).history_days(first, end, zone):
        starts = hours_on(day, zone)
        named = next(
            index.complete(
                member,
                history_candidates(member, site.slot, day, lead),
                daylight_starts(site.plant.site, starts),
            ),
            None,
        )
        if named is not None:
            if named.id == run.pk:
                return True
        elif any(row.id == run.pk for row in index.overlapping(member, starts)):
            return True
    return False


def _usage(issue: MethodIssue, run: HostedRun) -> ImpactUsageKind | None:
    uses = []
    if any(target["id"] == run.pk for target in issue.inputs.get("target_runs", {}).values()):
        uses.append(ImpactUsageKind.TARGET)
    if active_facts_source(issue.facts, issue.issued_at) == run.pk:
        uses.append(ImpactUsageKind.FACTS)
    if _history_used(issue, run):
        uses.append(ImpactUsageKind.HISTORY)
    if len(uses) > 1:
        return ImpactUsageKind.MULTIPLE
    return uses[0] if uses else None


def _candidates(run: HostedRun) -> QuerySet[MethodIssue]:
    return (
        MethodIssue.objects.customer_visible()
        .filter(
            Q(facts__source_run=run)
            | Q(facts__validities__source_run=run)
            | Q(inputs__weather_ids__contains=[run.pk])
            | Q(inputs__target_runs__contains={run.model: {"id": run.pk}}),
            status=MethodIssueStatus.ISSUED,
            plant__region__purge_started_at=None,
        )
        .distinct()
    )


def _impacts(
    run: HostedRun, now: datetime, mail_statuses: MailStatuses
) -> tuple[WithdrawalIssueImpact, ...]:
    rows = (
        _candidates(run)
        .select_related("plant__region__tenant", "facts", "capacity", "configuration")
        .order_by("pk")
    )
    impacts = []
    for issue in rows:
        current = issue.origin == MethodIssueOrigin.LIVE
        if current and issue.target_date < local_day(now, issue.plant.region.timezone):
            continue
        if not (usage := _usage(issue, run)):
            continue
        impacts.append(
            WithdrawalIssueImpact(
                withdrawal_id=run.pk,
                plant=issue.plant,
                recorded_issue_id=issue.pk,
                issue_origin=issue.origin,
                target_date=issue.target_date,
                slot_at=issue.slot_at,
                usage_kind=usage,
                mail_status=ImpactMailStatus.NONE,
            )
        )
    live = [row for row in impacts if row.issue_origin == MethodIssueOrigin.LIVE]
    statuses = mail_statuses(live, now)
    for row in live:
        row.mail_status = statuses[row.recorded_issue_id]
    return tuple(impacts)


def _changes(run: HostedRun, now: datetime) -> tuple[PlantMethodFacts, ...]:
    rows = site_epoch_facts_queryset().filter(
        active_plant("plant__"), plant_id__in=_plants(run).values("pk")
    )
    latest = (
        rows.select_related("plant__region__tenant")
        .order_by("plant_id", "-revision")
        .distinct("plant_id")
    )
    return tuple(facts for facts in latest if active_facts_source(facts, now) == run.pk)


def _looks_using(run: HostedRun) -> QuerySet[MethodIssue]:
    return MethodIssue.objects.filter(
        origin=MethodIssueOrigin.RETROSPECTIVE,
        plant__region__purge_started_at=None,
        diagnostics__intraday__inputs__weather_ids__contains=[run.pk],
    )


def _plants(run: HostedRun) -> QuerySet[Plant]:
    return Plant.objects.alias(
        cell_lat=coordinate_decimal_sql("region__latitude"),
        cell_lon=coordinate_decimal_sql("region__longitude"),
    ).filter(
        Q(cell_lat=run.latitude, cell_lon=run.longitude)
        | Q(pk__in=_candidates(run).values("plant_id"))
        | Q(pk__in=_looks_using(run).values("plant_id"))
        | Q(
            pk__in=PlantMethodFacts.objects.filter(
                Q(source_run=run) | Q(validities__source_run=run)
            ).values("plant_id")
        ),
        region__purge_started_at=None,
    )


def _lock_plants(run: HostedRun) -> None:
    ids = list(_plants(run).values_list("pk", "region_id", "region__tenant_id"))
    list(Tenant.objects.filter(pk__in=[row[2] for row in ids]).order_by("pk").select_for_update())
    list(Region.objects.filter(pk__in=[row[1] for row in ids]).order_by("pk").select_for_update())
    list(Plant.objects.filter(pk__in=[row[0] for row in ids]).order_by("pk").select_for_update())
    if _plants(run).exclude(pk__in=[row[0] for row in ids]).exists():
        raise ConflictError(ErrorCode.CONFLICT)


def _feed(run: HostedRun) -> QuerySet[WeatherFeed]:
    return (
        active_feeds()
        .filter(latitude=run.latitude, longitude=run.longitude, mode=run.mode)
        .order_by("pk")
    )


def _signer() -> TimestampSigner:
    return TimestampSigner(salt="weather-withdrawal")


def _preview(
    run: HostedRun,
    feed: WeatherFeed | None,
    actor_id: int,
    now: datetime,
    mail_statuses: MailStatuses,
) -> WithdrawalPreview:
    impacts = _impacts(run, now, mail_statuses)
    changes = _changes(run, now)
    survivor = (
        _select_facts_source(point_of(run), as_of=now, mode=configured_facts_mode(), exclude=run.pk)
        if changes
        else None
    )
    state = disposition(run, feed, now)
    affected = [
        (
            row.plant_id,
            row.plant.name,
            row.plant.region.tenant_id,
            row.plant.region.tenant.name,
            row.recorded_issue_id,
            row.target_date,
            row.slot_at,
            row.usage_kind,
            row.mail_status,
        )
        for row in impacts
    ]
    revisions = [(facts.plant_id, facts.plant.region.revision, facts.pk) for facts in changes]
    digest = hashlib.sha256(
        repr((actor_id, run.pk, run.sha256, state, affected, revisions, survivor)).encode()
    ).hexdigest()
    return WithdrawalPreview(run, state, impacts, changes, survivor, _signer().sign(digest))


@transaction.atomic
def preview_run_withdrawal(
    access: Platform, run_id: int, *, now: datetime, mail_statuses: MailStatuses
) -> WithdrawalPreview:
    actor = lock_weather_operator(access, now)
    run = HostedRun.objects.select_related("withdrawal__actor", "evidence").get(pk=run_id)
    feed = _feed(run).first()
    if hasattr(run, "withdrawal"):
        rows = run.withdrawal.issue_impacts.select_related("plant__region__tenant").order_by(
            "recorded_issue_id"
        )
        return WithdrawalPreview(run, disposition(run, feed, now), tuple(rows), (), None, "")
    return _preview(run, feed, actor.pk, now, mail_statuses)


@transaction.atomic
def withdraw_hosted_run(
    access: Platform,
    run_id: int,
    *,
    reason: str,
    preview_token: str,
    now: datetime,
    mail_statuses: MailStatuses,
) -> HostedRunWithdrawal:
    actor = lock_weather_operator(access, now)
    if not 1 <= len(reason.strip()) <= 500:
        raise DomainError(ErrorCode.INVALID_REQUEST)
    try:
        expected = _signer().unsign(preview_token, max_age=900)
    except BadSignature as error:
        raise ConflictError(ErrorCode.CONFLICT) from error
    run = HostedRun.objects.get(pk=run_id)
    _lock_plants(run)
    feed = _feed(run).select_for_update().first()
    spend = (
        WeatherPointSpend.objects.select_for_update()
        .filter(latitude=feed.latitude, longitude=feed.longitude, mode=feed.mode)
        .first()
        if feed
        else None
    )
    run, receipt = lock_observation(run)
    preview = _preview(run, feed, actor.pk, now, mail_statuses)
    if _signer().unsign(preview.token) != expected:
        raise ConflictError(ErrorCode.CONFLICT)
    decision = record_run_withdrawal(
        run, receipt, actor, reason.strip(), preview.state, feed, now, spend=spend
    )
    WithdrawalIssueImpact.objects.bulk_create(preview.impacts)
    looks = _looks_using(run).order_by("pk").select_for_update(of=("self",))
    for parent in looks.iterator(chunk_size=50):
        del parent.diagnostics["intraday"]
        intraday.store(parent)
    if preview.survivor:
        for facts in preview.changes:
            reassess_system_facts(facts, *preview.survivor, now)
    return decision


def observations(
    *,
    run_id: int | None,
    latitude: float | None,
    longitude: float | None,
    model: str,
    kind: str,
    status: str,
    first: date | None,
    last: date | None,
) -> QuerySet[HostedRun]:
    rows = HostedRun.objects.select_related("withdrawal").defer("request", *VALUE_ARRAYS)
    if run_id:
        rows = rows.filter(pk=run_id)
    if latitude is not None:
        rows = rows.filter(latitude=coordinate_decimal(latitude))
    if longitude is not None:
        rows = rows.filter(longitude=coordinate_decimal(longitude))
    if first:
        rows = rows.filter(first_hour__gte=datetime.combine(first, time.min, UTC))
    if last:
        rows = rows.filter(first_hour__lte=datetime.combine(last, time.max, UTC))
    if model:
        rows = rows.filter(model=model)
    if kind:
        rows = rows.filter(kind=kind)
    if status == "gap":
        now = timezone.now()
        gaps = [
            run.pk
            for run in rows.filter(withdrawal__isnull=False)
            if disposition(run, _feed(run).first(), now)
            not in (WithdrawalReplacementState.COVERED, WithdrawalReplacementState.REPAIR_QUEUED)
        ]
        rows = rows.filter(pk__in=gaps)
    elif status:
        rows = rows.filter(withdrawal__isnull=status == "active")
    return rows.order_by("-first_hour", "-pk")


@dataclass(frozen=True)
class PastEstimates:
    plant: Plant
    dates: tuple[date, ...]
    inputs: tuple[PlantMethodFacts, PlantCapacity] | None


def affected_estimates(preview: WithdrawalPreview, now: datetime) -> list[PastEstimates]:
    grouped: dict[Plant, list[WithdrawalIssueImpact]] = {}
    for row in preview.impacts:
        if row.issue_origin == MethodIssueOrigin.RETROSPECTIVE:
            grouped.setdefault(row.plant, []).append(row)
    existing = set(
        MethodIssue.objects.filter(
            pk__in=[row.recorded_issue_id for rows in grouped.values() for row in rows]
        ).values_list("pk", flat=True)
    )
    return [
        PastEstimates(
            plant,
            tuple(sorted({r.target_date for r in rows})),
            latest_inputs(plant, now)
            if not preview.token
            and update_start(plant.region)
            and any(r.recorded_issue_id in existing for r in rows)
            else None,
        )
        for plant, rows in grouped.items()
    ]
