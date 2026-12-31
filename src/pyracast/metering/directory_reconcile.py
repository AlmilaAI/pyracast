import logging
from collections.abc import Callable, Sequence
from datetime import datetime

from django.db import models, transaction
from django.db.models import Exists, F, Max, OuterRef, Q, QuerySet, Window
from django.db.models.functions import RowNumber
from django.utils import timezone

from pyracast.accounts.authorization import ActedBy, lock_platform_operator
from pyracast.background.failures import BACK_OFF, Deferrals, ItemsFailedError, isolate
from pyracast.epias import TIMEZONE
from pyracast.errors import ErrorCode
from pyracast.metering.collection_models import (
    CollectionState,
    EpiasSourceKind,
    Fault,
    MeterCollection,
    MeterRequirement,
    RequirementState,
)
from pyracast.metering.directory_models import (
    DirectoryConflict,
    DirectoryEdition,
    DirectoryEntry,
    DirectoryHead,
    DirectoryRefresh,
    DirectoryRefreshStatus,
    DirectoryScope,
)
from pyracast.metering.market_directory import (
    NEGATIVE_RECHECK,
    edition_is_fresh_for_positive,
    edition_proves_absence,
    entries,
    lock_directory_heads_for_share,
    negative_recheck_allowed,
    request_directory_refresh,
)
from pyracast.metering.models import EpiasConnection, MeterEvidenceSource
from pyracast.metering.operations import (
    RegionBusyError,
    VerifiedMeter,
    _apply_connection_write,
    _retire_proposal,
    evidence_head,
    locked_connection,
    locked_metering_plant,
    locked_open_proposal,
    metering_configuration_is_current,
    plan_connection_write,
    verification_is_current,
)
from pyracast.metering.plant_code_models import (
    DirectoryCandidate,
    EicVerification,
    LookupOutcome,
    PlantCodeProposal,
    ProposalResolution,
    VerificationAction,
)
from pyracast.metering.plant_codes import (
    AutomaticResult,
    DirectoryMatches,
    automatic_result,
    recheck_carried_acceptance,
    record_proposal_result,
)
from pyracast.metering.requirements import open_meter_incidents, seed_collection
from pyracast.metering.scheduler import _open_night
from pyracast.plants.models import Plant, active_plant
from pyracast.regions.models import approved_at_current_revision

RT = DirectoryScope.REALTIME
ST = DirectoryScope.SETTLEMENT
DIRECTORY_FAULTS = (Fault.OMITTED, Fault.AMBIGUOUS, Fault.CONTRADICTION)
SCOPE_KIND = {
    RT: EpiasSourceKind.REALTIME_GENERATION,
    ST: EpiasSourceKind.SETTLEMENT_INJECTION,
}
LOCAL_VERIFICATION_BATCH = 25
LOCAL_PROPOSAL_BATCH = 50
LOCAL_CONNECTION_BATCH = 50
OMISSION_RECHECK_LIMIT = 3
logger = logging.getLogger(__name__)
_proposal_errors = Deferrals(BACK_OFF)
_connection_errors = Deferrals(BACK_OFF)
_feed_errors = Deferrals(BACK_OFF)
type Heads = dict[DirectoryScope, DirectoryEdition]


def directory_fault(
    expected_eic: str,
    provider_plant_id: int,
    matched_ids: Sequence[int],
    provider_match_key: str | None,
) -> Fault | None:
    if len(matched_ids) == 1 and matched_ids[0] == provider_plant_id:
        return None
    normalized = provider_match_key.strip() if provider_match_key is not None else ""
    if normalized and normalized != expected_eic:
        return Fault.CONTRADICTION
    if len(matched_ids) > 1:
        return Fault.AMBIGUOUS
    if len(matched_ids) == 1:
        return Fault.CONTRADICTION
    return Fault.OMITTED


def feed_directory_fault(
    edition: DirectoryEdition, eic: str, provider_plant_id: int
) -> Fault | None:
    matched_ids = [row.id for row in entries(edition, eic)]
    if len(matched_ids) == 1 and matched_ids[0] == provider_plant_id:
        return None
    by_id = (
        DirectoryEntry.objects.filter(
            content_id=edition.content_id,
            provider_plant_id=provider_plant_id,
        )
        .values_list("match_eic", flat=True)
        .first()
    )
    return directory_fault(eic, provider_plant_id, matched_ids, by_id)


def block_feed_for_directory(feed: MeterCollection, fault: Fault, now: datetime) -> None:
    if feed.status != CollectionState.BLOCKED_DIRECTORY or feed.block_reason != fault:
        feed.status = CollectionState.BLOCKED_DIRECTORY
        feed.block_reason = fault
        feed.stopped_at = None
        feed.stopped_reason = ""
        feed.state_version += 1
        feed.save(
            update_fields=(
                "status",
                "block_reason",
                "stopped_at",
                "stopped_reason",
                "state_version",
            )
        )
    MeterRequirement.objects.filter(
        period__collection=feed, status=RequirementState.PENDING, dispatched_at__isnull=False
    ).update(dispatched_at=None)
    incidents = open_meter_incidents().filter(
        collection=feed,
        period__isnull=True,
        required_edition=feed.public_scope_key,
        fault_kind__in=DIRECTORY_FAULTS,
    )
    incidents.exclude(fault_kind=fault).update(resolved_at=now)
    incidents.get_or_create(
        collection=feed,
        period=None,
        required_edition=feed.public_scope_key,
        fault_kind=fault,
        defaults={"opened_at": now},
    )


@transaction.atomic
def _reconcile_feed(feed: MeterCollection) -> None:
    scope = ST if feed.source_kind == EpiasSourceKind.SETTLEMENT_INJECTION else RT
    heads = lock_directory_heads_for_share()
    now = timezone.now()
    edition = _fresh(heads, now).get(scope)
    locked = (
        MeterCollection.objects.select_for_update()
        .filter(
            pk=feed.pk,
            status__in=(CollectionState.ACTIVE, CollectionState.BLOCKED_DIRECTORY),
        )
        .first()
        if edition is not None
        else None
    )
    if edition is None or locked is None:
        return
    fault = feed_directory_fault(edition, locked.eic, locked.provider_plant_id)
    if fault is not None:
        block_feed_for_directory(locked, fault, now)
        return
    incidents = open_meter_incidents().filter(
        collection=locked,
        period__isnull=True,
        required_edition=locked.public_scope_key,
        fault_kind__in=DIRECTORY_FAULTS,
    )
    if locked.status == CollectionState.BLOCKED_DIRECTORY:
        cutoff = incidents.aggregate(latest=Max("opened_at"))["latest"] or locked.opened_at
        if edition.acquired_at <= cutoff:
            return
        locked.status = CollectionState.ACTIVE
        locked.block_reason = ""
        locked.state_version += 1
        locked.save(update_fields=("status", "block_reason", "state_version"))
        incidents.update(resolved_at=now)
        seed_collection(locked, now, reopen=True)
    else:
        incidents.filter(opened_at__lt=edition.acquired_at).update(resolved_at=now)


def _fresh(heads: Heads, now: datetime) -> Heads:
    return {
        scope: edition
        for scope, edition in heads.items()
        if edition_is_fresh_for_positive(edition, now)
    }


def _eligible() -> Q:
    return (
        active_plant("plant__")
        & approved_at_current_revision("plant__region__")
        & Q(
            plant__current_configuration__region_revision=F("plant__region__approved_revision"),
            plant__current_configuration__region_id=F("plant__region_id"),
            plant__current_configuration__plant_id=F("plant_id"),
        )
    )


def _connections() -> QuerySet[EpiasConnection]:
    return EpiasConnection.objects.filter(_eligible(), enabled=True)


def _proposals() -> QuerySet[PlantCodeProposal]:
    return PlantCodeProposal.objects.open().filter(active_plant("plant__"))


def _different(heads: Heads) -> Q:
    changed = ~Q(realtime_edition__content_id=heads[RT].content_id)
    if ST in heads:
        changed |= Q(provider_plant_id__isnull=False) & ~Q(
            settlement_edition__content_id=heads[ST].content_id
        )
    return changed


def _matching(heads: Heads) -> QuerySet[PlantCodeProposal]:
    rt = DirectoryEntry.objects.filter(content_id=heads[RT].content_id, match_eic=OuterRef("eic"))
    rows = _proposals().alias(
        _rt=Exists(rt),
        _ambiguous=Exists(rt[1:]),
        _chosen=Exists(rt.filter(provider_plant_id=OuterRef("verification__provider_plant_id"))),
    )
    if ST in heads:
        st = DirectoryEntry.objects.filter(
            content_id=heads[ST].content_id, match_eic=OuterRef("eic")
        )
        rows = rows.alias(
            _st=Exists(st),
            _selected=Exists(
                st.filter(provider_plant_id=OuterRef("verification__settlement_plant_id"))
            ),
        )
    return rows


def _confirmed_by_directory(now: datetime) -> Q:
    heads = _fresh(_current_heads(), now)
    if RT not in heads or ST not in heads:
        return Q(pk__in=[])
    rt = DirectoryEntry.objects.filter(content_id=heads[RT].content_id, match_eic=OuterRef("eic"))
    st = DirectoryEntry.objects.filter(content_id=heads[ST].content_id, match_eic=OuterRef("eic"))
    realtime_only = Q(settlement_plant_id=None) | Q(
        candidates__contains=[{"directory": "realtime"}],
        candidates__1__isnull=True,
    )
    return (
        Q(
            Exists(
                rt.filter(
                    provider_plant_id=OuterRef("provider_plant_id"),
                    name=OuterRef("epias_name"),
                )
            )
        )
        & ~Exists(rt[1:])
        & (
            (realtime_only & ~Exists(st))
            | (
                ~realtime_only
                & Exists(st.filter(provider_plant_id=OuterRef("settlement_plant_id")))
                & ~Exists(st[1:])
            )
        )
    )


def _identity_mismatch() -> Q:
    return (
        Q(epias_name__regex=r"^\s*$")
        | ~Q(offer_registered_name=F("epias_name"))
        | Q(offer_realtime_id__isnull=True)
        | Q(provider_plant_id__isnull=True)
        | (
            Q(offer_realtime_id__isnull=False, provider_plant_id__isnull=False)
            & ~Q(offer_realtime_id=F("provider_plant_id"))
        )
        | Q(offer_settlement_id__isnull=True, settlement_plant_id__isnull=False)
        | Q(offer_settlement_id__isnull=False, settlement_plant_id__isnull=True)
        | (
            Q(offer_settlement_id__isnull=False, settlement_plant_id__isnull=False)
            & ~Q(offer_settlement_id=F("settlement_plant_id"))
        )
        | ~Q(accepted_eic=F("eic"))
        | ~Q(accepted_registered_name=F("epias_name"))
        | Q(accepted_realtime_id__isnull=True)
        | (
            Q(accepted_realtime_id__isnull=False, provider_plant_id__isnull=False)
            & ~Q(accepted_realtime_id=F("provider_plant_id"))
        )
        | (
            Q(accepted_settlement_id__isnull=False)
            & (
                Q(offer_settlement_id__isnull=True)
                | (
                    Q(offer_settlement_id__isnull=False)
                    & ~Q(accepted_settlement_id=F("offer_settlement_id"))
                )
            )
        )
    )


def activation_candidates(now: datetime) -> QuerySet[PlantCodeProposal]:
    waiting = _proposals().filter(
        accepted_at__isnull=False, verification__isnull=True, available_at__lte=now
    )
    if not waiting.exists():
        # Most cycles end here, without reading the directories.
        return waiting.none()
    # A genuine retry drops both edition stamps and keeps its decision until a result arrives.
    invalid = (
        Q(outcome__in=(LookupOutcome.AMBIGUOUS, LookupOutcome.NOT_FOUND))
        | Q(outcome=LookupOutcome.PENDING, realtime_edition__isnull=False)
        | Q(outcome=LookupOutcome.MATCHED)
        & (
            Q(manual_only=True)
            | Q(operator_verified=True)
            | ~Q(manual_error="")
            | _identity_mismatch()
        )
    )
    ready = Q(outcome=LookupOutcome.MATCHED, manual_error="") & _confirmed_by_directory(now)
    return waiting.filter(_eligible(), invalid | ready)


def _requires_settlement() -> Q:
    return (
        (Q(verification__action=VerificationAction.CONNECT) & Q(_chosen=True))
        | Q(verification__action=VerificationAction.RESOLVE_CONTRADICTION)
        | (
            (Q(verification__isnull=True) | Q(verification__action=VerificationAction.RECONNECT))
            & Q(_rt=True, _ambiguous=False)
        )
        | Q(verification__isnull=True, operator_verified=True, _rt=True)
        | Q(verification__isnull=True, manual_only=True)
    )


def _waiting_for_realtime(rt: DirectoryEdition) -> Q:
    return Q(verification__isnull=True, requested_at__gt=rt.acquired_at, _rt=False) | (
        Q(verification__requested_at__gt=rt.acquired_at)
        & (
            Q(
                verification__action__in=(
                    VerificationAction.CONNECT,
                    VerificationAction.RESOLVE_CONTRADICTION,
                ),
                _chosen=False,
            )
            | Q(verification__action=VerificationAction.RECONNECT, _rt=False)
        )
    )


def _waiting_for_settlement(st: DirectoryEdition) -> Q:
    return Q(verification__isnull=True, requested_at__gt=st.acquired_at, _st=False) | (
        Q(verification__requested_at__gt=st.acquired_at)
        & (
            Q(verification__settlement_plant_id__isnull=True, _st=False)
            | Q(verification__settlement_plant_id__isnull=False, _selected=False)
        )
    )


def _actionable(heads: Heads) -> QuerySet[PlantCodeProposal]:
    if RT not in heads:
        return _proposals().none()
    rows = _matching(heads).exclude(_waiting_for_realtime(heads[RT]))
    if ST not in heads:
        return rows.exclude(_requires_settlement())
    return rows.exclude(_requires_settlement() & _waiting_for_settlement(heads[ST]))


def _needs_decision() -> Q:
    return Q(outcome=LookupOutcome.PENDING, manual_only=False) | Q(verification__isnull=False)


def _needs_recheck(heads: Heads) -> Q:
    return (
        ~Q(outcome=LookupOutcome.PENDING)
        & _different(heads)
        & (Q(manual_only=False) | Q(proposed_by__isnull=False))
    )


def _omission_recheck_scopes(now: datetime, heads: Heads) -> dict[DirectoryScope, datetime]:
    omitted = (
        open_meter_incidents()
        .filter(
            period__isnull=True,
            fault_kind=Fault.OMITTED,
            collection__status=CollectionState.BLOCKED_DIRECTORY,
            collection__block_reason=Fault.OMITTED,
        )
        .values("collection__source_kind")
        .annotate(latest_opened=Max("opened_at"))
    )
    due: dict[DirectoryScope, datetime] = {}
    for row in omitted:
        scope = ST if row["collection__source_kind"] == EpiasSourceKind.SETTLEMENT_INJECTION else RT
        opened_at = row["latest_opened"]
        editions_after = DirectoryEdition.objects.filter(
            scope=scope, acquired_at__gt=opened_at
        ).count()
        failed_after = DirectoryRefresh.objects.filter(
            scope=scope, status=DirectoryRefreshStatus.FAILED, requested_at__gte=opened_at
        ).count()
        if editions_after + failed_after < OMISSION_RECHECK_LIMIT:
            head = heads.get(scope)
            due[scope] = max(now, head.acquired_at + NEGATIVE_RECHECK) if head is not None else now
    return due


def enqueue_directory_refreshes(now: datetime, heads: Heads) -> None:
    fresh = _fresh(heads, now)
    demand: set[DirectoryScope] = set()
    if len(fresh) < 2:
        eligible = (
            PlantCodeProposal.objects.open()
            .filter(
                _eligible(),
                verification__isnull=True,
                outcome=LookupOutcome.MATCHED,
                manual_error="",
                provider_plant_id__isnull=False,
            )
            .exclude(epias_name__regex=r"^\s*$")
        )
        if (eligible.filter(accepted_at__isnull=False) | eligible.needs_review()).exists():
            demand.update(set(DirectoryScope) - fresh.keys())
        zones = _connections().values_list("plant__region__timezone", flat=True).distinct()
        for zone in zones:
            window = _open_night(zone, now)
            if window:
                demand.update(
                    scope
                    for scope in DirectoryScope
                    if scope not in fresh
                    and (scope not in heads or heads[scope].acquired_at < window[0])
                )
        if market_window := _open_night(TIMEZONE.key, now):
            feed_kinds = set(
                MeterCollection.objects.filter(
                    status=CollectionState.BLOCKED_DIRECTORY
                ).values_list("source_kind", flat=True)
            )
            demand.update(
                scope
                for scope, kind in SCOPE_KIND.items()
                if kind in feed_kinds
                and scope not in fresh
                and (scope not in heads or heads[scope].acquired_at < market_window[0])
            )
    if RT not in fresh:
        if _proposals().filter(_needs_decision()).exists():
            demand.add(RT)
    else:
        rows = _matching(fresh)
        pending = rows.filter(_needs_decision())
        if (
            negative_recheck_allowed(fresh[RT], now)
            and pending.filter(_waiting_for_realtime(fresh[RT])).exists()
        ):
            demand.add(RT)
        settlement_checks = rows.filter(
            _needs_decision() | _needs_recheck(fresh),
            _requires_settlement(),
        )
        if ST not in fresh:
            if settlement_checks.exists():
                demand.add(ST)
        elif (
            negative_recheck_allowed(fresh[ST], now)
            and settlement_checks.filter(_waiting_for_settlement(fresh[ST])).exists()
        ):
            demand.add(ST)
    if demand:
        request_directory_refresh(demand, now, observed=heads)
    for scope, ready_at in _omission_recheck_scopes(now, heads).items():
        if scope not in demand:
            request_directory_refresh((scope,), now, observed=heads, available_at=ready_at)


def _fair[M: models.Model](rows: QuerySet[M], limit: int, order: str) -> list[M]:
    return list(
        rows.alias(
            _rank=Window(
                RowNumber(),
                partition_by=[F("plant__region__tenant_id")],
                order_by=[F(order).asc(), F("pk").asc()],
            )
        ).order_by("_rank", order, "pk")[:limit]
    )


def _recheck_manual_choice(
    proposal: PlantCodeProposal, matches: DirectoryMatches, now: datetime
) -> None:
    if not proposal.manual_error and matches.confirms(proposal):
        proposal.save(update_fields=("realtime_edition", "settlement_edition"))
        return
    proposal.operator_verified = False
    proposal.manual_error = ErrorCode.EPIAS_PLANT_IDENTITY_MISMATCH
    proposal.manual_candidates = matches.candidates()
    proposal.looked_up_at = now
    proposal.save(
        update_fields=(
            "realtime_edition",
            "settlement_edition",
            "operator_verified",
            "manual_error",
            "manual_candidates",
            "looked_up_at",
        )
    )
    proposal.clear_acceptance()


def _record_match(
    plant: Plant,
    connection: EpiasConnection | None,
    proposal: PlantCodeProposal,
    intent: EicVerification | None,
    heads: Heads,
    now: datetime,
) -> None:
    rt = heads.get(RT)
    if not rt:
        return
    requested = intent.requested_at if intent else proposal.requested_at
    realtime = entries(rt, proposal.eic)
    resolving = intent is not None and intent.action == VerificationAction.RESOLVE_CONTRADICTION
    selecting = intent is not None and (intent.action == VerificationAction.CONNECT or resolving)
    selected = (
        any(row.id == intent.provider_plant_id for row in realtime)
        if intent and selecting
        else bool(realtime)
    )
    if not selected and not edition_proves_absence(rt, now, requested):
        return
    manual_review = intent is None and proposal.manual_only
    needs_settlement = (
        manual_review
        or resolving
        or (
            selected
            and (selecting or len(realtime) == 1 or (intent is None and proposal.operator_verified))
        )
    )
    st = heads.get(ST) if needs_settlement else None
    if needs_settlement and st is None:
        return
    settlement = entries(st, proposal.eic) if st else ()
    if (
        st
        and not any(
            intent is None or intent.settlement_plant_id in (None, row.id) for row in settlement
        )
        and not edition_proves_absence(st, now, requested)
    ):
        return
    matches = DirectoryMatches(realtime, settlement)
    recheck_carried_acceptance(plant, connection, proposal)
    proposal.realtime_edition = rt
    proposal.settlement_edition = st
    if manual_review:
        _recheck_manual_choice(proposal, matches, now)
        return
    proposal.save(update_fields=("realtime_edition", "settlement_edition"))
    if intent is None:
        if proposal.operator_verified:
            if matches.confirms(proposal):
                return
        elif automatic_result(matches) == AutomaticResult(
            LookupOutcome(proposal.outcome),
            proposal.provider_plant_id,
            proposal.settlement_plant_id,
            proposal.epias_name,
            tuple(proposal.candidates),
        ):
            return
    record_proposal_result(plant, connection, proposal, matches, now, verification=intent)


@transaction.atomic
def _apply_proposal(request: PlantCodeProposal) -> None:
    assigned = getattr(request, "verification", None)
    operator = lock_platform_operator(assigned.operator_id) if assigned else None
    plant = locked_metering_plant(request.plant_id, nowait=True)
    if plant is None:
        return
    connection = locked_connection(plant)
    proposal = locked_open_proposal(plant)
    if proposal is None or proposal.pk != request.pk or proposal.eic != request.eic:
        return
    intent = EicVerification.objects.select_for_update().filter(lookup=proposal).first()
    if assigned:
        if intent is None or (intent.pk, intent.operator_id) != (assigned.pk, assigned.operator_id):
            return
        if operator is None or not verification_is_current(intent, proposal, plant, connection):
            intent.delete()
            return
    elif intent or proposal.requested_at != request.requested_at:
        return
    heads = lock_directory_heads_for_share()
    now = timezone.now()
    _record_match(plant, connection, proposal, intent, _fresh(heads, now), now)


def _review_identity(
    plant: Plant,
    connection: EpiasConnection,
    proposal: PlantCodeProposal | None,
    matches: DirectoryMatches,
    now: datetime,
    *,
    consistent: bool,
) -> None:
    if proposal and (
        not proposal.manual_only
        or proposal.proposed_by_id is not None
        or proposal.eic != connection.eic
        or hasattr(proposal, "verification")
    ):
        return
    if consistent:
        if proposal:
            _retire_proposal(proposal, ProposalResolution.SUPERSEDED, now)
        return
    if proposal is None:
        proposal = PlantCodeProposal(
            plant=plant, eic=connection.eic, manual_only=True, requested_at=now, available_at=now
        )
    proposal.realtime_edition = connection.realtime_edition
    proposal.settlement_edition = connection.settlement_edition
    if proposal.operator_verified:
        _recheck_manual_choice(proposal, matches, now)
        return
    result = automatic_result(matches)
    proposal.outcome = result.outcome
    proposal.provider_plant_id = result.provider_plant_id
    proposal.settlement_plant_id = result.settlement_plant_id
    proposal.epias_name = result.name
    proposal.looked_up_at = now
    if result.outcome == LookupOutcome.MATCHED and result.name.strip():
        proposal.freeze_offer()
    else:
        proposal.offer_realtime_id = None
        proposal.offer_settlement_id = None
        proposal.offer_registered_name = ""
    if result.outcome == LookupOutcome.MATCHED and (
        result.settlement_plant_id is not None or connection.settlement_plant_id is None
    ):
        proposal.manual_error = ""
        proposal.manual_candidates = []
    else:
        proposal.manual_error = ErrorCode.EPIAS_PLANT_IDENTITY_MISMATCH
        proposal.manual_candidates = matches.candidates()
    proposal.save()


def reconcile_established_identity(
    plant: Plant,
    connection: EpiasConnection,
    open_proposal: PlantCodeProposal | None,
    *,
    realtime_edition: DirectoryEdition,
    settlement_edition: DirectoryEdition,
    matches: DirectoryMatches,
    now: datetime,
) -> None:
    rt, st = matches.realtime, matches.settlement
    same = len(rt) == 1 and rt[0].id == connection.provider_plant_id
    known = connection.settlement_plant_id
    confirmed = len(st) == 1 and st[0].id == known
    previous = (connection.settlement_plant_id, connection.settlement_candidates)
    connection.realtime_edition = realtime_edition
    connection.settlement_edition = settlement_edition
    if same or known is not None:
        connection.save(update_fields=("realtime_edition", "settlement_edition"))
        prior = evidence_head(connection)
        identifier = st[0].id if len(st) == 1 else None
        candidates = tuple(
            DirectoryCandidate(directory="settlement", id=match.id, name=match.name)
            for match in sorted(st, key=lambda item: item.id)
            if len(st) > 1 or known not in (None, identifier)
        )
        meter = VerifiedMeter(
            connection.eic, connection.provider_plant_id, identifier, connection.name
        )
        source = MeterEvidenceSource.SCHEDULED_SETTLEMENT
        plan = plan_connection_write(
            connection, meter, prior=prior, source=source, candidates=candidates
        )
        _apply_connection_write(
            plant,
            connection,
            meter,
            plan,
            ActedBy.system(),
            source=source,
            observed_at=settlement_edition.acquired_at,
            now=now,
        )
        if (
            open_proposal is not None
            and open_proposal.accepted_at is not None
            and (connection.settlement_plant_id, connection.settlement_candidates) != previous
            and connection.settlement_plant_id is not None
            and open_proposal.eic == connection.eic
            and (
                open_proposal.settlement_plant_id not in (None, connection.settlement_plant_id)
                or open_proposal.offer_settlement_id not in (None, connection.settlement_plant_id)
            )
        ):
            open_proposal.clear_acceptance()
    else:
        connection.settlement_checked_at = settlement_edition.acquired_at
        connection.save(
            update_fields=(
                "realtime_edition",
                "settlement_edition",
                "settlement_checked_at",
            )
        )
    _review_identity(
        plant,
        connection,
        open_proposal,
        matches,
        now,
        consistent=same and (known is None or confirmed),
    )


@transaction.atomic
def _apply_connection(request: EpiasConnection) -> None:
    plant = locked_metering_plant(request.plant_id, region_id=request.plant.region_id, nowait=True)
    if plant is None:
        return
    connection = locked_connection(plant)
    if (
        connection is None
        or connection.pk != request.pk
        or not connection.enabled
        or connection.revision != request.revision
        or connection.eic != request.eic
        or connection.provider_plant_id != request.provider_plant_id
        or plant.current_configuration_id != request.plant.current_configuration_id
        or not metering_configuration_is_current(plant)
    ):
        return
    connection.plant = plant
    proposal = locked_open_proposal(plant)
    heads = lock_directory_heads_for_share()
    now = timezone.now()
    if len(_fresh(heads, now)) != 2:
        return
    rt, st = heads[RT], heads[ST]
    reconcile_established_identity(
        plant,
        connection,
        proposal,
        realtime_edition=rt,
        settlement_edition=st,
        matches=DirectoryMatches(entries(rt, connection.eic), entries(st, connection.eic)),
        now=now,
    )


def _batch[M: models.Model](
    rows: list[M], apply: Callable[[M], None], errors: Deferrals, now: datetime
) -> int:
    try:
        isolate(
            rows,
            apply,
            logger=logger,
            event="market_directory_application_failed",
            name=lambda row: str(row.pk),
            back_off=lambda row: errors.defer(row.pk, now),
        )
    except ItemsFailedError as error:
        return error.count
    return 0


type Target = EpiasConnection | PlantCodeProposal


def _version(row: Target) -> list[int | str | None]:
    applied = [row.realtime_edition_id, row.settlement_edition_id]
    if isinstance(row, EpiasConnection):
        return [row.revision, row.plant.current_configuration_id, *applied]
    intent = getattr(row, "verification", None)
    return [row.requested_at.isoformat(), intent.pk if intent else None, row.outcome, *applied]


def _obsolete_conflicts(conflicts: Sequence[DirectoryConflict], now: datetime) -> list[int]:
    if not conflicts:
        return []
    proposals = (
        _proposals()
        .filter(pk__in=[c.target_id for c in conflicts if not c.is_connection])
        .select_related("verification")
    )
    connections = (
        _connections()
        .filter(pk__in=[c.target_id for c in conflicts if c.is_connection])
        .select_related("plant")
    )
    # A skipped pass or an expired head cannot prove that earlier work is obsolete.
    fresh = _fresh(_current_heads(), now)
    if len(fresh) == 2:
        connections = connections.filter(_different(fresh))
        proposals = proposals.filter(_needs_decision() | _needs_recheck(fresh))
    current = {(False, row.pk): _version(row) for row in proposals}
    current.update({(True, row.pk): _version(row) for row in connections})
    # Compare the version actually applied by the writer, even when no directory is fresh.
    return [c.pk for c in conflicts if c.version != current.get((c.is_connection, c.target_id))]


def _discard_obsolete_conflicts(now: datetime) -> None:
    if obsolete := _obsolete_conflicts(list(DirectoryConflict.objects.all()), now):
        DirectoryConflict.objects.filter(pk__in=obsolete).delete()


@transaction.atomic
def _record_conflict(row: Target, *, full_pass: bool) -> None:
    conflict, created = DirectoryConflict.objects.select_for_update().get_or_create(
        is_connection=isinstance(row, EpiasConnection),
        target_id=row.pk,
        version=_version(row),
        defaults={"passes": int(full_pass)},
    )
    if _obsolete_conflicts([conflict], timezone.now()):
        conflict.delete()
        return
    if full_pass and not created and conflict.passes < 2:
        conflict.passes += 1
        conflict.save(update_fields=("passes",))
    logger.info(
        "market_directory_region_busy target=%s item=%s passes=%s",
        row._meta.model_name,
        row.pk,
        conflict.passes,
    )


def _apply_fair[M: Target](
    rows: QuerySet[M],
    limit: int,
    order: str,
    apply: Callable[[M], None],
    errors: Deferrals,
    now: datetime,
    *,
    full_pass: bool = True,
) -> int:
    attempted: set[int] = set()
    failed = 0

    def attempt(row: M) -> None:
        nonlocal limit
        try:
            apply(row)
        except RegionBusyError:
            limit += 1
            _record_conflict(row, full_pass=full_pass)

    while limit:
        batch = _fair(rows.exclude(pk__in=attempted), limit, order)
        if not batch:
            break
        filled = len(batch) == limit
        attempted.update(row.pk for row in batch)
        limit -= len(batch)
        failed += _batch(batch, attempt, errors, now)
        if not filled:
            break
    return failed


def _current_heads() -> Heads:
    return {
        DirectoryScope(row.scope): row.current_edition
        for row in DirectoryHead.objects.select_related("current_edition")
        if row.current_edition is not None
    }


def reconcile_pending_proposals(now: datetime) -> None:
    """Resolve newly submitted code proposals between slow dispatcher rounds."""
    pending = _proposals().filter(
        verification__isnull=True,
        outcome=LookupOutcome.PENDING,
        manual_only=False,
    )
    if not pending.exists():
        return
    heads = _current_heads()
    fresh = _fresh(heads, now)
    failed = 0
    if RT in fresh:
        rows = (
            _actionable(fresh)
            .filter(
                verification__isnull=True,
                outcome=LookupOutcome.PENDING,
                manual_only=False,
            )
            .exclude(pk__in=_proposal_errors.active(now))
        )
        failed += _apply_fair(
            rows.select_related("verification"),
            LOCAL_PROPOSAL_BATCH,
            "requested_at",
            _apply_proposal,
            _proposal_errors,
            now,
            full_pass=False,
        )
        _discard_obsolete_conflicts(now)
    enqueue_directory_refreshes(now, heads)
    if failed:
        raise ItemsFailedError(failed)


def _feeds_to_reconcile(fresh: Heads) -> Q:
    """Every feed for which `_reconcile_feed` would write."""
    faults = open_meter_incidents().filter(
        collection_id=OuterRef("pk"), period__isnull=True, fault_kind__in=DIRECTORY_FAULTS
    )
    needed = Q(status=CollectionState.BLOCKED_DIRECTORY) | Q(Exists(faults))
    for scope, edition in fresh.items():
        matches = DirectoryEntry.objects.filter(
            content_id=edition.content_id, match_eic=OuterRef("eic")
        )
        expected = matches.filter(provider_plant_id=OuterRef("provider_plant_id"))
        needed |= Q(source_kind=SCOPE_KIND[scope]) & (~Exists(expected) | Exists(matches[1:]))
    return needed


def reconcile_market_directory(now: datetime) -> None:
    heads = _current_heads()
    fresh = _fresh(heads, now)
    failed = 0
    if fresh:
        feed_rows = list(
            MeterCollection.objects.filter(
                _feeds_to_reconcile(fresh),
                source_kind__in=[SCOPE_KIND[scope] for scope in fresh],
                status__in=(CollectionState.ACTIVE, CollectionState.BLOCKED_DIRECTORY),
            )
            .exclude(pk__in=_feed_errors.active(now))
            .order_by("pk")
        )
        failed += _batch(feed_rows, _reconcile_feed, _feed_errors, now)
    available = _actionable(fresh)
    invalid = (
        ~Q(
            verification__operator__is_active=True,
            verification__operator__is_staff=True,
            verification__operator__is_superuser=True,
        )
        | ~_eligible()
        | ~Q(eic=F("verification__expected_eic"))
    )
    manual = (
        _proposals().filter(verification__isnull=False).exclude(pk__in=_proposal_errors.active(now))
    )
    ready = Q(pk__in=available.values("pk")) if RT in fresh else Q(pk__in=[])
    failed += _apply_fair(
        manual.filter(invalid | ready).select_related("verification"),
        LOCAL_VERIFICATION_BATCH,
        "verification__requested_at",
        _apply_proposal,
        _proposal_errors,
        now,
    )
    if RT in fresh:
        automatic = (
            available.filter(verification__isnull=True)
            .exclude(pk__in=_proposal_errors.active(now))
            .filter(Q(outcome=LookupOutcome.PENDING, manual_only=False) | _needs_recheck(fresh))
        )
        failed += _apply_fair(
            automatic.select_related("verification"),
            LOCAL_PROPOSAL_BATCH,
            "requested_at",
            _apply_proposal,
            _proposal_errors,
            now,
        )
    if len(fresh) == 2:
        rows = (
            _connections()
            .filter(_different(fresh))
            .exclude(pk__in=_connection_errors.active(now))
            .select_related("plant")
        )
        failed += _apply_fair(
            rows, LOCAL_CONNECTION_BATCH, "pk", _apply_connection, _connection_errors, now
        )
    _discard_obsolete_conflicts(now)
    enqueue_directory_refreshes(now, heads)
    if failed:
        raise ItemsFailedError(failed)
