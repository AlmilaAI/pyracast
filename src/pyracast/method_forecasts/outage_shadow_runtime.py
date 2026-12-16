import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from django.db import transaction
from django.db.models import (
    DateField,
    DateTimeField,
    Exists,
    ExpressionWrapper,
    F,
    Func,
    JSONField,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    Value,
)
from django.db.models.functions import Cast
from django.db.models.lookups import IsNull
from django.utils import timezone
from dramatiq import Actor

from pyracast.accounts.fairness import preferred
from pyracast.background.deadlines import DISPATCH_RESERVATION, LEASE
from pyracast.background.failures import BACK_OFF, log_failure, queue_full
from pyracast.db import read_snapshot
from pyracast.incidents.candidates import with_evidence_meter
from pyracast.incidents.models import OutageCandidateEvidence
from pyracast.method_forecasts.models import OutageShadowSample
from pyracast.method_forecasts.outage_shadow import evaluate_outage_shadow, with_outage_scope
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    Plant,
    active_plant,
)
from pyracast.regions.models import RegionStatus
from pyracast.update_clock import update_windows

logger = logging.getLogger(__name__)
BATCH = 20
MAX_ATTEMPTS = 4
EARLIEST_TARGET = timedelta(days=8)
LATEST_TARGET = timedelta(days=2)


def _active() -> QuerySet[Plant]:
    return Plant.objects.active().filter(
        region__status=RegionStatus.APPROVED, current_configuration__isnull=False
    )


def _new_pairs(now: datetime) -> list[tuple[int, date]]:
    today = now.astimezone(UTC).date()
    ref_day = Cast(
        Func(
            F("configuration__timezone"),
            F("reference_at"),
            function="TIMEZONE",
            output_field=DateTimeField(),
        ),
        DateField(),
    )
    day_before = ExpressionWrapper(F("target_date") - Value(1), output_field=DateField())
    issues = (
        MethodIssue.objects.filter(
            active_plant("plant__"),
            plant__region__status=RegionStatus.APPROVED,
            plant__current_configuration__isnull=False,
            origin=MethodIssueOrigin.LIVE,
            status=MethodIssueStatus.ISSUED,
            mode="paid",
            configuration__isnull=False,
            configuration__measurement_basis=F("plant__current_configuration__measurement_basis"),
            issued_at__lt=F("cutoff_at"),
            issued_at__lte=now,
            target_date__range=(today - EARLIEST_TARGET, today - LATEST_TARGET),
        )
        .alias(ref_day=ref_day)
        .filter(ref_day=day_before)
    )
    latest = (
        issues.filter(plant_id=OuterRef("plant_id"), target_date=OuterRef("target_date"))
        .order_by("-slot_at", "-issued_at", "-pk")
        .values("pk")[:1]
    )
    enrolled = OutageShadowSample.objects.filter(
        plant_id=OuterRef("plant_id"), target_date=OuterRef("target_date")
    )
    latest_evidence = (
        OutageCandidateEvidence.objects.filter(
            candidate_id=OuterRef("candidate_id"),
            recorded_at__lt=OuterRef(OuterRef("reference_at")),
        )
        .order_by("-revision")
        .values("pk")[:1]
    )
    pending = with_evidence_meter(
        OutageCandidateEvidence.objects.filter(
            pk=Subquery(latest_evidence),
            candidate__plant_id=OuterRef("plant_id"),
            candidate__tracked_from__lt=OuterRef("reference_at"),
            candidate__evidence__configuration_id=Func(
                OuterRef("configuration_id"), function="TO_JSONB", output_field=JSONField()
            ),
            recorded_at__lt=OuterRef("reference_at"),
        )
        .filter(
            Q(candidate__reviewed_at__isnull=True)
            | Q(candidate__reviewed_at__gte=OuterRef("reference_at"))
        )
        .filter(
            Q(candidate__retired_at__isnull=True)
            | Q(candidate__retired_at__gte=OuterRef("reference_at"))
        )
        .filter(
            Q(
                candidate__evidence__reference_source=Func(
                    OuterRef("outage_reference_source"),
                    function="TO_JSONB",
                    output_field=JSONField(),
                )
            )
            | IsNull(OuterRef("outage_reference_source"), True)
        )
        .exclude(support=[]),
        OuterRef("outage_meter_identity_id"),
    )
    return list(
        with_outage_scope(issues)
        .filter(~Exists(enrolled), Exists(pending), pk=Subquery(latest))
        .order_by("target_date", "plant_id")
        .values_list("plant_id", "target_date")[:BATCH]
    )


def _available_samples(now: datetime) -> QuerySet[OutageShadowSample]:
    return (
        OutageShadowSample.objects.filter(evaluated_at__isnull=True, next_attempt_at__lte=now)
        .filter(Q(reserved_until__isnull=True) | Q(reserved_until__lte=now))
        .filter(Q(claimed_until__isnull=True) | Q(claimed_until__lte=now))
    )


def _due_samples(now: datetime) -> QuerySet[OutageShadowSample]:
    return _available_samples(now).filter(
        active_plant("plant__"),
        plant__region__status=RegionStatus.APPROVED,
        plant__current_configuration__isnull=False,
    )


def dispatch_outage_shadow(actor: Actor[[int], None], *, now: datetime) -> int:
    if update_windows(now, LEASE) or queue_full(actor, logger):
        return 0
    OutageShadowSample.objects.bulk_create(
        [
            OutageShadowSample(plant_id=plant_id, target_date=day, next_attempt_at=now)
            for plant_id, day in _new_pairs(now)
        ],
        ignore_conflicts=True,
    )
    due = preferred(_due_samples(now), "plant__region__tenant__is_internal")
    sent = 0
    for pk in due.order_by("next_attempt_at", "pk").values_list("pk", flat=True)[:BATCH]:
        # Keep the lease predicates on the UPDATE target for concurrent reservations.
        if _available_samples(now).filter(pk=pk).update(reserved_until=now + DISPATCH_RESERVATION):
            actor.send(pk)
            sent += 1
    return sent


@dataclass(frozen=True)
class Claim:
    sample_id: int
    plant_id: int
    target_date: date
    lease_until: datetime
    attempt: int


def _failed(now: datetime) -> dict[str, object]:
    return {
        "evaluated_at": now.isoformat(),
        "summary": {"status": "evaluation_failed"},
    }


@transaction.atomic
def _claim(sample_id: int, now: datetime) -> Claim | None:
    row = (
        OutageShadowSample.objects.select_for_update(of=("self",), skip_locked=True)
        .filter(
            active_plant("plant__"),
            plant__region__status=RegionStatus.APPROVED,
            plant__current_configuration__isnull=False,
            pk=sample_id,
            evaluated_at__isnull=True,
            next_attempt_at__lte=now,
            reserved_until__gt=now,
        )
        .filter(Q(claimed_until__isnull=True) | Q(claimed_until__lte=now))
        .first()
    )
    if row is None:
        return None
    row.reserved_until = None
    if (
        row.plant.region.tenant.is_internal
        and _due_samples(now).filter(plant__region__tenant__is_internal=False).exists()
    ):
        row.save(update_fields=("reserved_until",))
        return None
    if row.attempts >= MAX_ATTEMPTS:
        row.claimed_until = None
        row.evaluated_at = now
        row.result = _failed(now)
        row.save(update_fields=("reserved_until", "claimed_until", "evaluated_at", "result"))
        return None
    row.claimed_until = now + LEASE
    row.attempts += 1
    row.save(update_fields=("reserved_until", "claimed_until", "attempts"))
    return Claim(row.pk, row.plant_id, row.target_date, row.claimed_until, row.attempts)


@transaction.atomic
def _finish(claim: Claim, now: datetime, result: dict[str, object] | None) -> None:
    if not _active().select_for_update(of=("self",)).filter(pk=claim.plant_id).exists():
        return
    held = OutageShadowSample.objects.filter(
        pk=claim.sample_id,
        plant_id=claim.plant_id,
        evaluated_at__isnull=True,
        claimed_until=claim.lease_until,
        claimed_until__gt=now,
    )
    if result is None and claim.attempt < MAX_ATTEMPTS:
        held.update(claimed_until=None, next_attempt_at=now + BACK_OFF)
    else:
        held.update(
            claimed_until=None,
            evaluated_at=now,
            result=_failed(now) if result is None else result,
        )


def deliver_outage_shadow(sample_id: int) -> None:
    now = timezone.now()
    if update_windows(now, LEASE):
        return
    claim = _claim(sample_id, now)
    if claim is None:
        return
    try:
        with read_snapshot():
            plant = _active().select_related("region").get(pk=claim.plant_id)
            result = evaluate_outage_shadow(plant, claim.target_date, claim.target_date, now)
    except Plant.DoesNotExist:
        return
    except Exception as error:
        log_failure(logger, "outage_shadow_failed", error, sample_id=sample_id)
        _finish(claim, timezone.now(), None)
    else:
        _finish(claim, timezone.now(), result)
