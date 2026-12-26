import hashlib
import json
from collections.abc import Collection, Sequence
from copy import copy
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Literal

from pyracast.errors import ConflictError, ErrorCode
from pyracast.metering.meter_periods import unresolved_contradictions
from pyracast.metering.models import (
    EpiasConnection,
    EpiasConnectionRevision,
    EpiasMeterEvidence,
)
from pyracast.metering.plant_code_models import (
    DirectoryCandidate,
    EicVerification,
    LookupOutcome,
    PlantCodeProposal,
    ProposalOrigin,
    ProposalResolution,
)
from pyracast.plants.approval import ReviewedMarketCode
from pyracast.plants.events import DisconnectCause
from pyracast.plants.models import Plant
from pyracast.plants.operations import configuration_is_current

type ReviewReason = Literal[
    "ambiguous",
    "manual_error",
    "not_found",
    "unnamed",
    "identity_differs",
    "verified_choice",
    "stopped_by_pyracast",
]

CONSOLE_CONNECTABLE_REASONS: frozenset[ReviewReason] = frozenset(
    {
        "stopped_by_pyracast",
        "identity_differs",
        "verified_choice",
    }
)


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
    settlement_outcome: str = ""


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
    agreed_registered_name: str = ""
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
    proposal_agreed: bool = False


@dataclass(frozen=True)
class SettlementContradiction:
    evidence_id: int
    eic: str
    realtime_id: int
    retained_settlement_id: int
    candidates: tuple[DirectoryCandidate, ...]
    observed_at: datetime
    known_at: datetime
    connection_released: bool
    pending_reactivation: bool
    resolution_available: bool


@dataclass(frozen=True)
class PlantCodeState:
    connection: ConnectionState
    proposal: ProposalState
    version: str
    contradiction: SettlementContradiction | None = None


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
        and connection.eic == proposal.eic
        and (
            connection.enabled or unresolved_contradictions().filter(connection=connection).exists()
        )
    )


def is_released_connection(connection: EpiasConnection) -> bool:
    return not connection.enabled and not connection.reconnect_required


def has_applicable_current_evidence(
    connection: EpiasConnection,
    revision: EpiasConnectionRevision | None,
    latest: EpiasMeterEvidence | None,
) -> bool:
    return (
        revision is not None
        and revision.revision == connection.revision
        and latest is not None
        and latest.settlement_plant_id == connection.settlement_plant_id
    )


def hold_resolution_available(connection: EpiasConnection) -> bool:
    if not is_released_connection(connection):
        return True
    revision = (
        EpiasConnectionRevision.objects.filter(connection=connection).order_by("-revision").first()
    )
    if revision is None or revision.revision != connection.revision:
        return False
    latest = (
        EpiasMeterEvidence.objects.filter(connection_revision=revision)
        .order_by("-known_at", "-pk")
        .first()
    )
    return has_applicable_current_evidence(connection, revision, latest)


def is_bin_reservation(connection: EpiasConnection | None) -> bool:
    return (
        connection is not None
        and not connection.enabled
        and connection.reconnect_required
        and connection.disconnect_cause == DisconnectCause.BIN
    )


def is_operator_hold(connection: EpiasConnection | None) -> bool:
    return (
        connection is not None
        and not connection.enabled
        and connection.reconnect_required
        and connection.disconnect_cause != DisconnectCause.BIN
    )


def _canonical_candidates(
    candidates: Sequence[DirectoryCandidate],
) -> list[list[object]]:
    ordered = sorted(candidates, key=lambda row: (row["directory"], row["id"], row["name"]))
    return [[row["directory"], row["id"], row["name"]] for row in ordered]


def _connection_state(connection: EpiasConnection | None) -> ConnectionState:
    if connection is None or (not connection.enabled and not is_operator_hold(connection)):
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


def realtime_only_match(proposal: PlantCodeProposal) -> bool:
    # The returned directory stays the same even if the stored identity later drifts.
    match proposal.candidates:
        case [{"directory": "realtime"}]:
            return proposal.outcome == LookupOutcome.MATCHED
        case _:
            return False


def intact_identity(proposal: PlantCodeProposal) -> bool:
    retained = (
        proposal.resolution == ProposalResolution.CONNECTED
        and proposal.settlement_plant_id is None
        and (
            proposal.accepted_settlement_id == proposal.offer_settlement_id
            if proposal.accepted_origin == ProposalOrigin.PLATFORM
            else realtime_only_match(proposal)
        )
    )
    if (
        proposal.offer_realtime_id != proposal.provider_plant_id
        or proposal.offer_registered_name != proposal.epias_name
        or (not retained and proposal.offer_settlement_id != proposal.settlement_plant_id)
    ):
        return False
    return proposal.accepted_at is None or (
        proposal.accepted_eic == proposal.eic
        and proposal.accepted_realtime_id == proposal.provider_plant_id
        and proposal.accepted_registered_name == proposal.epias_name
        and proposal.accepted_settlement_id in (None, proposal.offer_settlement_id)
    )


def _proposal_state(
    plant: Plant,
    connection: EpiasConnection | None,
    proposal: PlantCodeProposal | None,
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
            agreed_registered_name=proposal.agreed_registered_name,
        )
    candidates = () if realtime_only_match(proposal) else tuple(proposal.candidates)
    if proposal.manual_error:
        return NeedsReviewProposal(
            id=proposal.pk,
            code=proposal.eic,
            review_reason="manual_error",
            registered_name=proposal.epias_name,
            realtime_id=proposal.provider_plant_id,
            settlement_id=proposal.settlement_plant_id,
            candidates=tuple(proposal.manual_candidates) or candidates,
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
            candidates=candidates,
            manual_only=proposal.manual_only,
        )
    if (
        proposal.outcome != LookupOutcome.MATCHED
        or proposal.provider_plant_id is None
        or (
            (proposal.offer_realtime_id is not None or proposal.epias_name.strip())
            and not intact_identity(proposal)
        )
    ):
        return NeedsReviewProposal(
            id=proposal.pk,
            code=proposal.eic,
            review_reason="manual_error",
            manual_only=proposal.manual_only,
        )
    reason = _matched_review_reason(connection, proposal)
    if reason is not None:
        return NeedsReviewProposal(
            id=proposal.pk,
            code=proposal.eic,
            review_reason=reason,
            registered_name=proposal.epias_name,
            realtime_id=proposal.provider_plant_id,
            settlement_id=proposal.settlement_plant_id,
            candidates=candidates,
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
) -> ReviewReason | None:
    if not proposal.epias_name.strip():
        return "unnamed"
    if _identity_differs(connection, proposal):
        return "identity_differs"
    if stopped_by_pyracast(connection, proposal.eic):
        return "stopped_by_pyracast"
    if proposal.operator_verified or proposal.manual_only:
        return "verified_choice"
    return None


def workspace_code_payload(
    connection_state: ConnectionState, proposal_state: ProposalState
) -> dict[str, Any]:
    match connection_state:
        case NoConnection():
            connection: dict[str, Any] = {"state": "none"}
        case live:
            connection = {
                "state": live.state,
                "code": live.code,
                "registered_name": live.registered_name,
                "revision": live.revision,
            }
    match proposal_state:
        case NoProposal():
            proposal: dict[str, Any] = {"state": "none"}
        case CheckingProposal():
            proposal = {"id": proposal_state.id, "code": proposal_state.code, "state": "checking"}
            if proposal_state.agreed_registered_name:
                proposal["agreed_registered_name"] = proposal_state.agreed_registered_name
        case NotFoundProposal():
            proposal = {
                "id": proposal_state.id,
                "code": proposal_state.code,
                "state": "not_found",
            }
        case NeedsReviewProposal():
            # Workspace roles receive no result, owner, candidate or error detail on review.
            proposal = {
                "id": proposal_state.id,
                "code": proposal_state.code,
                "state": "needs_review",
            }
        case FoundProposal():
            proposal = {
                "id": proposal_state.id,
                "code": proposal_state.code,
                "state": "found",
                "registered_name": proposal_state.registered_name,
            }
        case accepted:
            proposal = {
                "id": accepted.id,
                "code": accepted.code,
                "state": "accepted",
                "registered_name": accepted.registered_name,
                "awaits_approval": accepted.awaits_approval,
            }
    return {"connection": connection, "proposal": proposal}


def _version_digest(payload: dict[str, object]) -> bytes:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).digest()


def _state_version(
    connection: ConnectionState,
    proposal: ProposalState,
    hold: SettlementContradiction | None = None,
) -> str:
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
            if live.settlement_outcome in ("absent", "ambiguous") and live.settlement_id:
                conn_payload["paused"] = live.settlement_outcome
    if hold:
        conn_payload["contradiction"] = hold.evidence_id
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
                "registered_name": proposal.agreed_registered_name,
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
    return _version_digest({"connection": conn_payload, "proposal": prop_payload}).hex()


@dataclass(frozen=True)
class CodeReview:
    state: PlantCodeState
    connection: EpiasConnection | None
    proposal: PlantCodeProposal | None


def _load_connection_and_proposal(
    plant: Plant, *, lock: bool = False
) -> tuple[EpiasConnection | None, PlantCodeProposal | None]:
    connections = EpiasConnection.objects.filter(plant=plant)
    proposals = PlantCodeProposal.objects.open().select_related("verification").filter(plant=plant)
    if lock:
        connections = connections.select_for_update()
        proposals = proposals.select_for_update(of=("self",))
    connection = connections.first()
    if connection is not None:
        connection.plant = plant
    return connection, proposals.first()


def code_review(plant: Plant, *, lock: bool = False) -> CodeReview:
    connection, proposal = _load_connection_and_proposal(plant, lock=lock)
    live = _connection_state(connection)
    offer = _proposal_state(plant, connection, proposal, as_unaccepted=False)
    hold = None
    if connection:
        row = (
            unresolved_contradictions()
            .filter(connection=connection)
            .select_related("connection_revision")
            .first()
        )
        if row and row.settlement_plant_id is not None:
            released = is_released_connection(connection)
            hold = SettlementContradiction(
                row.pk,
                row.connection_revision.eic,
                row.connection_revision.provider_plant_id,
                row.settlement_plant_id,
                tuple(row.settlement_candidates),
                row.observed_at,
                row.known_at,
                connection_released=released,
                pending_reactivation=(
                    released
                    and proposal is not None
                    and proposal.eic == row.connection_revision.eic
                    and not proposal.manual_only
                ),
                resolution_available=hold_resolution_available(connection),
            )
        if isinstance(live, LiveConnection):
            outcome = (
                EpiasMeterEvidence.objects.filter(
                    connection=connection, connection_revision__revision=connection.revision
                )
                .order_by("-effective_at", "-known_at", "-pk")
                .values_list("outcome", flat=True)
                .first()
            )
            live = replace(live, settlement_outcome=outcome or "")
    state = PlantCodeState(live, offer, _state_version(live, offer, hold), hold)
    return CodeReview(state, connection, proposal)


def plant_code_state(plant: Plant) -> PlantCodeState:
    return code_review(plant).state


def receipt_digest(version: str, proposal: FoundProposal) -> bytes:
    displayed = workspace_code_payload(NoConnection(), proposal)["proposal"]
    return _version_digest({"version": version, "proposal": displayed})


def _legacy_version_matches(
    live: ConnectionState, proposal: PlantCodeProposal, state: FoundProposal
) -> bool:
    return proposal.accepted_version in (
        _workspace_version(live, state),
        _state_version(live, replace(state, settlement_id=proposal.accepted_settlement_id)),
    )


def _legacy_root_connections(connection: EpiasConnection | None) -> tuple[ConnectionState, ...]:
    live = _connection_state(connection)
    if connection is not None and is_bin_reservation(connection):
        return (
            live,
            LiveConnection(
                state="connected",
                code=connection.eic,
                registered_name=connection.name,
                revision=connection.revision,
                realtime_id=connection.provider_plant_id,
                settlement_id=connection.settlement_plant_id,
                settlement_candidates=tuple(connection.settlement_candidates),
            ),
        )
    return (live,)


@dataclass(frozen=True)
class RootReceiptCheck:
    matches: bool
    reproduced_digest: bytes | None = None


def verify_root_receipt(
    connection: EpiasConnection | None, root: PlantCodeProposal
) -> RootReceiptCheck:
    if root.accepted_origin == ProposalOrigin.PLATFORM:
        return RootReceiptCheck(
            root.resolution == ProposalResolution.CONNECTED
            and root.accepted_receipt_digest is None
            and root.outcome == LookupOutcome.MATCHED
            and root.provider_plant_id is not None
            and bool(root.epias_name.strip())
            and (root.accepted_realtime_id is None or intact_identity(root))
        )
    valid_outcome = root.outcome == LookupOutcome.MATCHED or (
        root.outcome == LookupOutcome.PENDING and root.resolution == ProposalResolution.SUPERSEDED
    )
    if (
        root.accepted_origin not in (ProposalOrigin.WORKSPACE, ProposalOrigin.SUPPORT_VISIT)
        or not root.accepted_version
        or root.resolution not in (ProposalResolution.CONNECTED, ProposalResolution.SUPERSEDED)
        or not valid_outcome
        or root.manual_only
        or root.operator_verified
        or root.manual_error
        or root.provider_plant_id is None
        or not root.epias_name.strip()
        or (root.accepted_realtime_id is not None and not intact_identity(root))
        or (root.resolution == ProposalResolution.SUPERSEDED and root.accepted_realtime_id is None)
    ):
        return RootReceiptCheck(False)
    displayed = FoundProposal(
        id=root.pk,
        code=root.eic,
        registered_name=root.epias_name,
        realtime_id=root.provider_plant_id,
        settlement_id=root.settlement_plant_id,
    )
    expected = receipt_digest(root.accepted_version, displayed)
    if root.accepted_receipt_digest is not None:
        return RootReceiptCheck(root.accepted_receipt_digest == expected)
    # Earlier connected rows predate receipt digests and may have replaced an earlier connection.
    if root.resolution == ProposalResolution.CONNECTED:
        return RootReceiptCheck(True)
    if any(
        _legacy_version_matches(live, root, displayed)
        for live in _legacy_root_connections(connection)
    ):
        return RootReceiptCheck(True, reproduced_digest=expected)
    return RootReceiptCheck(False)


def acceptance_matches(
    plant: Plant, connection: EpiasConnection | None, proposal: PlantCodeProposal
) -> bool:
    # A retry keeps the last match and its decision until another lookup completes.
    if proposal.outcome == LookupOutcome.PENDING:
        proposal = copy(proposal)
        proposal.outcome = LookupOutcome.MATCHED
    state = _proposal_state(plant, connection, proposal, as_unaccepted=True)
    if not isinstance(state, FoundProposal) or not intact_identity(proposal):
        return False
    if not proposal.accepted_version:
        return True
    if proposal.accepted_origin not in (
        ProposalOrigin.WORKSPACE,
        ProposalOrigin.SUPPORT_VISIT,
    ):
        return False
    if proposal.accepted_receipt_digest is not None:
        return proposal.accepted_receipt_digest == receipt_digest(proposal.accepted_version, state)
    # Older receipts must still be reproducible. Migrated versions included private IDs.
    return _legacy_version_matches(_connection_state(connection), proposal, state)


def _workspace_version(connection: ConnectionState, proposal: ProposalState) -> str:
    return _version_digest(workspace_code_payload(connection, proposal)).hex()


def workspace_code_state(plant: Plant) -> PlantCodeState:
    connection, proposal = _load_connection_and_proposal(plant)
    visible = None if is_hidden_operator_check(connection, proposal) else proposal
    live = _connection_state(connection)
    offer = _proposal_state(plant, connection, visible, as_unaccepted=False)
    return PlantCodeState(live, offer, _workspace_version(live, offer))


def reviewed_market_code_from_review(plant: Plant, review: CodeReview) -> ReviewedMarketCode | None:
    live = review.state.connection
    if isinstance(live, LiveConnection) and live.state == "connected":
        if not live.registered_name.strip():
            return None
        return ReviewedMarketCode(
            "connection",
            live.code,
            live.realtime_id,
            live.settlement_id,
            live.registered_name,
            connection_revision=live.revision,
        )
    proposal = review.state.proposal
    if plant.current_configuration_id is not None or not isinstance(
        proposal, (FoundProposal, AcceptedProposal)
    ):
        return None
    return ReviewedMarketCode(
        "proposal",
        proposal.code,
        proposal.realtime_id,
        proposal.settlement_id,
        proposal.registered_name,
        proposal_id=proposal.id,
        proposal_state=proposal.state,
        accepted_origin=review.proposal.accepted_origin if review.proposal else "",
    )


def reviewed_market_code(plant: Plant) -> ReviewedMarketCode | None:
    return reviewed_market_code_from_review(plant, code_review(plant))


def locked_reviewed_market_code(plant: Plant | None) -> ReviewedMarketCode | None:
    if plant is None:
        return None
    return reviewed_market_code_from_review(plant, code_review(plant, lock=True))


def batched_workspace_code_readiness(
    plants: Sequence[Plant], proposal_plants: Collection[int]
) -> dict[int, MarketCodeReadiness]:
    by_id = {plant.pk: plant for plant in plants}
    links = {pk: getattr(plant, "epiasconnection", None) for pk, plant in by_id.items()}
    proposals = (
        PlantCodeProposal.objects.open()
        .filter(plant_id__in=proposal_plants)
        .select_related("verification")
    )
    result = {pk: MarketCodeReadiness(_connection_state(links.get(pk)).state) for pk in by_id}
    for proposal in proposals:
        pk = proposal.plant_id
        plant = by_id[pk]
        link = links.get(pk)
        if is_hidden_operator_check(link, proposal):
            continue
        # The batch already knows approval. Avoid a query per accepted code.
        state = _proposal_state(plant, link, proposal, as_unaccepted=True)
        result[pk] = MarketCodeReadiness(
            result[pk].connection_state,
            "accepted"
            if isinstance(state, FoundProposal) and proposal.accepted_at is not None
            else state.state,
            proposal_agreed=isinstance(state, CheckingProposal)
            and bool(state.agreed_registered_name),
        )
    return result
