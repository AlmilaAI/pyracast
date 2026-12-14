import hashlib
import json
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Literal

from django.db.models import Q

from pyracast.errors import ConflictError, ErrorCode
from pyracast.metering.models import EpiasConnection, EpiasConnectionRevision
from pyracast.metering.plant_code_models import (
    DirectoryCandidate,
    EicVerification,
    LookupOutcome,
    PlantCodeProposal,
    PlantCodeProposalQuerySet,
)
from pyracast.plants.events import DisconnectCause
from pyracast.plants.models import Plant
from pyracast.plants.operations import configuration_is_current

type ReviewReason = Literal[
    "ambiguous",
    "failed",
    "manual_error",
    "not_found",
    "unnamed",
    "identity_differs",
    "verified_choice",
    "owner",
    "competing",
    "previous_workspace",
    "stopped_by_pyracast",
]

CONSOLE_CONNECTABLE_REASONS: frozenset[ReviewReason] = frozenset(
    {
        "competing",
        "previous_workspace",
        "stopped_by_pyracast",
        "identity_differs",
        "verified_choice",
    }
)


@dataclass(frozen=True)
class EicOwnership:
    owner: Plant | None
    competing: tuple[Plant, ...]
    previous_workspace: bool


@dataclass(frozen=True)
class NoConnection:
    state: Literal["none"] = "none"


@dataclass(frozen=True)
class LiveConnection:
    state: Literal["connected", "held"]
    code: str
    registered_name: str
    revision: int
    realtime_id: int
    settlement_id: int | None
    settlement_candidates: tuple[DirectoryCandidate, ...] = ()


type ConnectionState = NoConnection | LiveConnection


@dataclass(frozen=True)
class NoProposal:
    state: Literal["none"] = "none"


@dataclass(frozen=True)
class CheckingProposal:
    id: int
    code: str
    manual_only: bool
    verification_action: str = ""
    state: Literal["checking"] = "checking"


@dataclass(frozen=True)
class FoundProposal:
    id: int
    code: str
    registered_name: str
    realtime_id: int
    settlement_id: int | None
    state: Literal["found"] = "found"


@dataclass(frozen=True)
class AcceptedProposal:
    id: int
    code: str
    registered_name: str
    realtime_id: int
    settlement_id: int | None
    awaits_approval: bool
    state: Literal["accepted"] = "accepted"


@dataclass(frozen=True)
class NotFoundProposal:
    id: int
    code: str
    state: Literal["not_found"] = "not_found"


@dataclass(frozen=True)
class NeedsReviewProposal:
    id: int
    code: str
    review_reason: ReviewReason
    registered_name: str = ""
    realtime_id: int | None = None
    settlement_id: int | None = None
    candidates: tuple[DirectoryCandidate, ...] = ()
    manual_error: str = ""
    manual_only: bool = False
    state: Literal["needs_review"] = "needs_review"

    @property
    def connectable_by_console(self) -> bool:
        return (
            self.review_reason in CONSOLE_CONNECTABLE_REASONS
            and self.realtime_id is not None
            and bool(self.registered_name.strip())
        )


type ProposalState = (
    NoProposal
    | CheckingProposal
    | FoundProposal
    | AcceptedProposal
    | NotFoundProposal
    | NeedsReviewProposal
)


def allows_manual_selection(proposal: ProposalState) -> bool:
    """Whether the platform console may queue manual directory verification for `proposal`."""
    match proposal:
        case NotFoundProposal():
            return True
        case NeedsReviewProposal(review_reason="not_found" | "ambiguous" | "manual_error"):
            return True
        case _:
            return False


@dataclass(frozen=True)
class MarketCodeReadiness:
    connection_state: Literal["none", "connected", "held"] = "none"
    proposal_state: Literal[
        "none", "checking", "found", "accepted", "not_found", "needs_review"
    ] = "none"


@dataclass(frozen=True)
class _OwnershipFlags:
    other_owner: bool
    competing: bool
    previous_workspace: bool


@dataclass(frozen=True)
class PlantCodeState:
    connection: ConnectionState
    proposal: ProposalState
    version: str


class StalePlantCodeError(ConflictError):
    def __init__(self, current: PlantCodeState) -> None:
        super().__init__(ErrorCode.PLANT_CODE_CHANGED)
        self.current = current


def stopped_by_pyracast(connection: EpiasConnection | None, code: str) -> bool:
    return (
        connection is not None
        and connection.eic == code
        and not connection.enabled
        and connection.disconnect_cause == DisconnectCause.OPERATOR
    )


def is_hidden_operator_check(
    connection: EpiasConnection | None, proposal: PlantCodeProposal | None
) -> bool:
    return (
        proposal is not None
        and proposal.manual_only
        and connection is not None
        and connection.enabled
        and connection.eic == proposal.eic
    )


def eic_ownership(plant: Plant, eic: str) -> EicOwnership:
    # Owner matches epiasconnection_held_code_uniq (enabled or held, any plant, binned included).
    owner = (
        Plant.objects.select_related("region")
        .filter(
            Q(epiasconnection__enabled=True) | Q(epiasconnection__reconnect_required=True),
            epiasconnection__eic=eic,
        )
        .exclude(pk=plant.pk)
        .order_by("name", "pk")
        .first()
    )
    claimants = (
        PlantCodeProposal.objects.open()
        .filter(eic=eic, outcome=LookupOutcome.MATCHED, manual_only=False)
        .values("plant_id")
    )
    competing = tuple(
        Plant.objects.active().filter(pk__in=claimants).exclude(pk=plant.pk).order_by("name", "pk")
    )
    last_workspace = (
        EpiasConnectionRevision.objects.filter(eic=eic)
        .order_by("-pk")
        .values_list("connection__plant__region__tenant_id", flat=True)
        .first()
    )
    return EicOwnership(owner, competing, last_workspace not in (None, plant.region.tenant_id))


def _canonical_candidates(
    candidates: Sequence[DirectoryCandidate],
) -> list[list[object]]:
    ordered = sorted(candidates, key=lambda row: (row["directory"], row["id"], row["name"]))
    return [[row["directory"], row["id"], row["name"]] for row in ordered]


def _connection_state(connection: EpiasConnection | None) -> ConnectionState:
    if connection is None or (not connection.enabled and not connection.reconnect_required):
        return NoConnection()
    state: Literal["connected", "held"] = "connected" if connection.enabled else "held"
    return LiveConnection(
        state=state,
        code=connection.eic,
        registered_name=connection.name,
        revision=connection.revision,
        realtime_id=connection.provider_plant_id,
        settlement_id=connection.settlement_plant_id,
        settlement_candidates=tuple(connection.settlement_candidates),
    )


def _verification_of(proposal: PlantCodeProposal) -> EicVerification | None:
    try:
        return proposal.verification
    except EicVerification.DoesNotExist:
        return None


def _identity_differs(connection: EpiasConnection | None, proposal: PlantCodeProposal) -> bool:
    if (
        connection is None
        or not (connection.enabled or connection.reconnect_required)
        or connection.eic != proposal.eic
    ):
        return False
    if proposal.provider_plant_id != connection.provider_plant_id:
        return True
    return (
        connection.settlement_plant_id is not None
        and proposal.settlement_plant_id is not None
        and proposal.settlement_plant_id != connection.settlement_plant_id
    )


def _is_approved(plant: Plant) -> bool:
    configuration = plant.current_configuration
    return configuration is not None and configuration_is_current(configuration)


def _proposal_state(
    plant: Plant,
    connection: EpiasConnection | None,
    proposal: PlantCodeProposal | None,
    ownership: EicOwnership | _OwnershipFlags | None,
    *,
    as_unaccepted: bool,
) -> ProposalState:
    if proposal is None:
        return NoProposal()
    verification = _verification_of(proposal)
    if verification is not None:
        return CheckingProposal(
            id=proposal.pk,
            code=proposal.eic,
            manual_only=proposal.manual_only,
            verification_action=verification.action,
        )
    if (
        not proposal.manual_only
        and proposal.outcome == LookupOutcome.PENDING
        and not proposal.manual_error
    ):
        return CheckingProposal(
            id=proposal.pk,
            code=proposal.eic,
            manual_only=False,
        )
    if proposal.manual_error:
        candidates = tuple(proposal.manual_candidates or proposal.candidates)
        return NeedsReviewProposal(
            id=proposal.pk,
            code=proposal.eic,
            review_reason="manual_error",
            registered_name=proposal.epias_name,
            realtime_id=proposal.provider_plant_id,
            settlement_id=proposal.settlement_plant_id,
            candidates=candidates,
            manual_error=proposal.manual_error,
            manual_only=proposal.manual_only,
        )
    if proposal.outcome == LookupOutcome.NOT_FOUND:
        if proposal.manual_only:
            return NeedsReviewProposal(
                id=proposal.pk,
                code=proposal.eic,
                review_reason="not_found",
                manual_only=True,
            )
        return NotFoundProposal(id=proposal.pk, code=proposal.eic)
    if proposal.outcome == LookupOutcome.AMBIGUOUS:
        return NeedsReviewProposal(
            id=proposal.pk,
            code=proposal.eic,
            review_reason="ambiguous",
            registered_name=proposal.epias_name,
            realtime_id=proposal.provider_plant_id,
            settlement_id=proposal.settlement_plant_id,
            candidates=tuple(proposal.candidates),
            manual_only=proposal.manual_only,
        )
    if proposal.outcome == LookupOutcome.FAILED:
        return NeedsReviewProposal(
            id=proposal.pk,
            code=proposal.eic,
            review_reason="failed",
            manual_only=proposal.manual_only,
        )
    if proposal.outcome != LookupOutcome.MATCHED or proposal.provider_plant_id is None:
        return NeedsReviewProposal(
            id=proposal.pk,
            code=proposal.eic,
            review_reason="manual_error",
            manual_only=proposal.manual_only,
        )
    resolved_ownership = ownership if ownership is not None else eic_ownership(plant, proposal.eic)
    reason = _matched_review_reason(connection, proposal, resolved_ownership)
    if reason is not None:
        return NeedsReviewProposal(
            id=proposal.pk,
            code=proposal.eic,
            review_reason=reason,
            registered_name=proposal.epias_name,
            realtime_id=proposal.provider_plant_id,
            settlement_id=proposal.settlement_plant_id,
            candidates=tuple(proposal.candidates),
            manual_only=proposal.manual_only,
        )
    if proposal.accepted_at is not None and not as_unaccepted:
        return AcceptedProposal(
            id=proposal.pk,
            code=proposal.eic,
            registered_name=proposal.epias_name,
            realtime_id=proposal.provider_plant_id,
            settlement_id=proposal.settlement_plant_id,
            awaits_approval=not _is_approved(plant),
        )
    return FoundProposal(
        id=proposal.pk,
        code=proposal.eic,
        registered_name=proposal.epias_name,
        realtime_id=proposal.provider_plant_id,
        settlement_id=proposal.settlement_plant_id,
    )


def _matched_review_reason(
    connection: EpiasConnection | None,
    proposal: PlantCodeProposal,
    ownership: EicOwnership | _OwnershipFlags,
) -> ReviewReason | None:
    if isinstance(ownership, EicOwnership):
        ownership = _OwnershipFlags(
            ownership.owner is not None, bool(ownership.competing), ownership.previous_workspace
        )
    if ownership.other_owner:
        return "owner"
    if not proposal.epias_name.strip():
        return "unnamed"
    if _identity_differs(connection, proposal):
        return "identity_differs"
    if stopped_by_pyracast(connection, proposal.eic):
        return "stopped_by_pyracast"
    if proposal.operator_verified:
        return "verified_choice"
    if ownership.competing:
        return "competing"
    if ownership.previous_workspace:
        return "previous_workspace"
    if proposal.manual_only:
        return "verified_choice"
    return None


def _state_version(connection: ConnectionState, proposal: ProposalState) -> str:
    match connection:
        case NoConnection():
            conn_payload: dict[str, object] = {"state": "none"}
        case live:
            conn_payload = {
                "state": live.state,
                "code": live.code,
                "revision": live.revision,
                "realtime_id": live.realtime_id,
                "settlement_id": live.settlement_id,
                "registered_name": live.registered_name,
                "settlement_candidates": _canonical_candidates(live.settlement_candidates),
            }
    match proposal:
        case NoProposal():
            prop_payload: dict[str, object] = {"state": "none"}
        case CheckingProposal():
            prop_payload = {
                "state": "checking",
                "id": proposal.id,
                "code": proposal.code,
                "realtime_id": None,
                "settlement_id": None,
                "registered_name": "",
                "candidates": [],
                "manual_error": "",
                "accepted": False,
                "review_reason": "",
            }
        case FoundProposal():
            prop_payload = {
                "state": "found",
                "id": proposal.id,
                "code": proposal.code,
                "realtime_id": proposal.realtime_id,
                "settlement_id": proposal.settlement_id,
                "registered_name": proposal.registered_name,
                "candidates": [],
                "manual_error": "",
                "accepted": False,
                "review_reason": "",
            }
        case AcceptedProposal():
            prop_payload = {
                "state": "accepted",
                "id": proposal.id,
                "code": proposal.code,
                "realtime_id": proposal.realtime_id,
                "settlement_id": proposal.settlement_id,
                "registered_name": proposal.registered_name,
                "candidates": [],
                "manual_error": "",
                "accepted": True,
                "review_reason": "",
            }
        case NotFoundProposal():
            prop_payload = {
                "state": "not_found",
                "id": proposal.id,
                "code": proposal.code,
                "realtime_id": None,
                "settlement_id": None,
                "registered_name": "",
                "candidates": [],
                "manual_error": "",
                "accepted": False,
                "review_reason": "",
            }
        case needs_review:
            prop_payload = {
                "state": "needs_review",
                "id": needs_review.id,
                "code": needs_review.code,
                "realtime_id": needs_review.realtime_id,
                "settlement_id": needs_review.settlement_id,
                "registered_name": needs_review.registered_name,
                "candidates": _canonical_candidates(needs_review.candidates),
                "manual_error": needs_review.manual_error,
                "accepted": False,
                "review_reason": needs_review.review_reason,
            }
    encoded = json.dumps(
        {"connection": conn_payload, "proposal": prop_payload},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class CodeReview:
    state: PlantCodeState
    ownership: EicOwnership | None
    connection: EpiasConnection | None


def _load_connection_and_proposal(
    plant: Plant,
) -> tuple[EpiasConnection | None, PlantCodeProposal | None]:
    connection = EpiasConnection.objects.filter(plant=plant).first()
    if connection is not None:
        connection.plant = plant
    proposal = (
        PlantCodeProposal.objects.open().select_related("verification").filter(plant=plant).first()
    )
    return connection, proposal


def code_review(plant: Plant) -> CodeReview:
    connection, proposal = _load_connection_and_proposal(plant)
    code_for_ownership = (
        proposal.eic
        if proposal is not None
        else (
            connection.eic
            if connection is not None and (connection.enabled or connection.reconnect_required)
            else ""
        )
    )
    ownership = eic_ownership(plant, code_for_ownership) if code_for_ownership else None
    conn_state = _connection_state(connection)
    prop_state = _proposal_state(
        plant,
        connection,
        proposal,
        ownership if proposal is not None else None,
        as_unaccepted=False,
    )
    return CodeReview(
        PlantCodeState(conn_state, prop_state, _state_version(conn_state, prop_state)),
        ownership,
        connection,
    )


def plant_code_state(plant: Plant, *, as_unaccepted: bool = False) -> PlantCodeState:
    connection, proposal = _load_connection_and_proposal(plant)
    ownership = eic_ownership(plant, proposal.eic) if proposal is not None else None
    conn_state = _connection_state(connection)
    prop_state = _proposal_state(
        plant, connection, proposal, ownership, as_unaccepted=as_unaccepted
    )
    return PlantCodeState(conn_state, prop_state, _state_version(conn_state, prop_state))


def workspace_code_state(plant: Plant, *, as_unaccepted: bool = False) -> PlantCodeState:
    connection, proposal = _load_connection_and_proposal(plant)
    visible_proposal = None if is_hidden_operator_check(connection, proposal) else proposal
    ownership = eic_ownership(plant, visible_proposal.eic) if visible_proposal is not None else None
    conn_state = _connection_state(connection)
    prop_state = _proposal_state(
        plant, connection, visible_proposal, ownership, as_unaccepted=as_unaccepted
    )
    return PlantCodeState(conn_state, prop_state, _state_version(conn_state, prop_state))


def batched_workspace_code_readiness(
    plants: Sequence[Plant], proposal_plants: Collection[int]
) -> dict[int, MarketCodeReadiness]:
    by_id = {plant.pk: plant for plant in plants}
    links = {pk: getattr(plant, "epiasconnection", None) for pk, plant in by_id.items()}
    annotations = PlantCodeProposalQuerySet.ownership_annotations()
    proposals = (
        PlantCodeProposal.objects.open()
        .filter(plant_id__in=proposal_plants)
        .select_related("verification")
        .annotate(
            other_owner=annotations["_other_owner"],
            competing=annotations["_competing"],
            last_tenant=annotations["_last_code_tenant"],
        )
    )
    result = {pk: MarketCodeReadiness(_connection_state(links.get(pk)).state) for pk in by_id}
    for proposal in proposals:
        pk = proposal.plant_id
        plant = by_id[pk]
        link = links.get(pk)
        if is_hidden_operator_check(link, proposal):
            continue
        flags = _OwnershipFlags(
            proposal.other_owner,
            proposal.competing,
            proposal.last_tenant not in (None, plant.region.tenant_id),
        )
        # The batch already knows approval. Avoid a query per accepted code.
        state = _proposal_state(plant, link, proposal, flags, as_unaccepted=True)
        result[pk] = MarketCodeReadiness(
            result[pk].connection_state,
            "accepted"
            if isinstance(state, FoundProposal) and proposal.accepted_at is not None
            else state.state,
        )
    return result
