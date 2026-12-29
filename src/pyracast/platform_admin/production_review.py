from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Literal, cast
from zoneinfo import ZoneInfo

from django.db.models import Exists, Func, JSONField, OuterRef, Q
from django.db.models.functions import TruncDate
from django.utils.formats import date_format
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from pyracast.accounts.acting import ActingRole
from pyracast.errors import MESSAGES, ErrorCode
from pyracast.metering.code_state import (
    SettlementContradiction,
    reviewed_market_code_from_review,
)
from pyracast.metering.models import (
    EpiasConnection,
    EpiasJobError,
)
from pyracast.metering.operations import (
    RECHECK_BLOCKED_BY_PROPOSAL,
    VerifiedMeter,
    evidence_head,
    plan_connection_write,
)
from pyracast.metering.plant_codes import (
    AcceptedProposal,
    CheckingProposal,
    FoundProposal,
    LiveConnection,
    NeedsReviewProposal,
    NoProposal,
    NotFoundProposal,
    PlantCodeState,
    code_review,
)
from pyracast.metering.status import connection_reading_days, unread_market_days
from pyracast.plants.approval import ReviewedMarketCode
from pyracast.plants.known_plants.review import EpiasCardState
from pyracast.plants.models import Plant, PlantEvent, PlantEventAction, ProductionObservation
from pyracast.plants.observations import manual_observation_scope
from pyracast.plants.operations import configuration_is_current

type RecoveryAction = Literal[
    "epias_connect",
    "epias_resolve_contradiction",
    "epias_connect_proposal",
    "epias_reconnect",
    "epias_retry",
]


type ApprovalSummaryState = Literal["connected", "accepted", "matched", "not_connected"]


@dataclass(frozen=True, slots=True)
class Recovery:
    action: RecoveryAction
    proposal_id: int | None = None
    realtime_id: int | None = None
    settlement_id: int | None = None
    candidate_name: str = ""
    directory: str = ""
    code: str = ""
    is_switch: bool = False
    contradiction_id: int | None = None
    resolution_label: str = ""


@dataclass(frozen=True, slots=True)
class PendingReplacementSummary:
    code: str
    registered_name: str
    state: str


@dataclass(frozen=True, slots=True)
class ProductionReview:
    state: str
    version: str = ""
    eic: str = ""
    detail: str = ""
    recovery: tuple[Recovery, ...] = ()
    imported: str = ""
    unread: str = ""
    contradiction: SettlementContradiction | None = None
    notice: str = ""
    error: str = ""
    reviews_connection: bool = False
    shows_connection_status: bool = False
    can_recheck: bool = False
    recheck_blocked_message: str = ""
    can_remove_held: bool = False
    held_code: str = ""
    connection: EpiasConnection | None = None
    approval_market_code: ReviewedMarketCode | None = None
    approval_summary_state: ApprovalSummaryState = "not_connected"
    pending_replacement: PendingReplacementSummary | None = None
    card_state: EpiasCardState = "not_connected"
    pending_replacement_data: dict[str, str] | None = None


def _approval_summary_state(code_state: PlantCodeState) -> ApprovalSummaryState:
    live = code_state.connection
    if isinstance(live, LiveConnection) and live.state == "connected":
        return "connected"
    if isinstance(code_state.proposal, AcceptedProposal):
        return "accepted"
    if isinstance(code_state.proposal, FoundProposal):
        return "matched"
    return "not_connected"


def card_epias_state(
    code_state: PlantCodeState, market_code: ReviewedMarketCode | None
) -> tuple[str, EpiasCardState, dict[str, str] | None]:
    live = code_state.connection
    proposal = code_state.proposal
    pending: dict[str, str] | None = None
    if (
        isinstance(live, LiveConnection)
        and live.state == "connected"
        and not isinstance(proposal, NoProposal)
        and proposal.code != live.code
    ):
        pending = {
            "code": proposal.code,
            "registered_name": getattr(proposal, "registered_name", ""),
            "state": proposal.state,
        }
    eic = (
        market_code.code
        if market_code is not None
        else (
            live.code
            if isinstance(live, LiveConnection) and live.state == "connected"
            else (
                proposal.code
                if not isinstance(proposal, NoProposal)
                else (live.code if isinstance(live, LiveConnection) else "")
            )
        )
    )
    if market_code is not None and (
        market_code.kind == "connection" or market_code.proposal_state == "accepted"
    ):
        state: EpiasCardState = "automatic"
    elif market_code is not None and market_code.proposal_state == "found":
        state = "awaiting_customer"
    elif isinstance(proposal, CheckingProposal):
        state = "checking"
    elif isinstance(proposal, (NotFoundProposal, NeedsReviewProposal)):
        state = "needs_check"
    else:
        state = "not_connected"
    return eic, state, pending


def _imported_days(plant: Plant) -> list[date]:
    configuration = plant.current_configuration
    if configuration is None:
        return []
    observation_id = Func(OuterRef("pk"), function="JSONB_BUILD_ARRAY", output_field=JSONField())
    evidence = PlantEvent.objects.filter(plant=plant).filter(
        Q(action=PlantEventAction.OBSERVATIONS_IMPORTED, details__ids__contains=observation_id)
        | Q(
            action=PlantEventAction.PRODUCTION_CHANGED,
            details__origin="csv_import",
            details__created_ids__contains=observation_id,
        )
    )
    heads = ProductionObservation.objects.filter(
        manual_observation_scope(plant.pk, configuration.measurement_basis),
        is_current=True,
        is_reverted=False,
    )
    imported = heads
    for run in heads.order_by("code_run").values_list("code_run", flat=True).distinct()[1:]:
        later = heads.filter(
            code_run=run, starts_at__lt=OuterRef("ends_at"), ends_at__gt=OuterRef("starts_at")
        )
        imported = imported.exclude(Q(code_run__lt=run) & Exists(later))
    return list(
        imported.filter(Q(production_import__isnull=False) | Exists(evidence))
        .annotate(day=TruncDate("starts_at", tzinfo=ZoneInfo(configuration.timezone)))
        .order_by("day")
        .values_list("day", flat=True)
        .distinct()
    )


def _imported_text(days: list[date]) -> str:
    if not days:
        return ""
    return ngettext(
        "%(count)s day from file, the last %(last)s",
        "%(count)s days from file, the last %(last)s",
        len(days),
    ) % {"count": len(days), "last": date_format(days[-1], "j M Y")}


def _unread_text(plant: Plant) -> str:
    """The days EPİAŞ answered for with values that could not be used."""
    return ", ".join(
        date_format(first, "j M Y")
        if first == last
        else f"{date_format(first, 'j M Y')} - {date_format(last, 'j M Y')}"
        for first, last in unread_market_days(plant.pk)
    )


def _connected_detail(connection: EpiasConnection, now: datetime) -> str:
    days = connection_reading_days(connection, now)
    count = len(days)
    if not days:
        return _("Waiting for production readings")
    return ngettext(
        "%(count)s day · latest %(date)s", "%(count)s days · latest %(date)s", count
    ) % {
        "count": count,
        "date": date_format(max(days), "j M Y"),
    }


def _manual_error_text(code: str) -> str:
    if not code:
        return ""
    if code == EpiasJobError.PROVIDER_FAILURE:
        return _("EPİAŞ is currently unavailable. Try connecting again later.")
    return str(MESSAGES[ErrorCode(code)]) if code in MESSAGES else ""


def _candidate_choices(proposal: NeedsReviewProposal) -> tuple[Recovery, ...]:
    realtime = [row for row in proposal.candidates if row["directory"] == "realtime"]
    settlement = [row for row in proposal.candidates if row["directory"] == "settlement"]
    if len(realtime) > 1:
        choices = [
            Recovery(
                "epias_connect",
                proposal_id=proposal.id,
                realtime_id=row["id"],
                candidate_name=row["name"],
                directory="realtime",
                code=proposal.code,
            )
            for row in realtime
        ]
    elif len(realtime) == 1 and len(settlement) > 1:
        choices = [
            Recovery(
                "epias_connect",
                proposal_id=proposal.id,
                realtime_id=realtime[0]["id"],
                settlement_id=row["id"],
                candidate_name=row["name"],
                directory="settlement",
                code=proposal.code,
            )
            for row in settlement
        ]
    elif len(realtime) == 1:
        choices = [
            Recovery(
                "epias_connect",
                proposal_id=proposal.id,
                realtime_id=realtime[0]["id"],
                settlement_id=settlement[0]["id"] if settlement else None,
                candidate_name=realtime[0]["name"],
                directory="realtime",
                code=proposal.code,
            )
        ]
    elif settlement and proposal.realtime_id is not None:
        choices = [
            Recovery(
                "epias_connect",
                proposal_id=proposal.id,
                realtime_id=proposal.realtime_id,
                settlement_id=row["id"],
                candidate_name=row["name"],
                directory="settlement",
                code=proposal.code,
            )
            for row in settlement
        ]
    else:
        choices = []
    return tuple(choices)


def _connect_proposal_option(
    code_state: PlantCodeState,
    proposal: NeedsReviewProposal,
    connection: EpiasConnection | None,
) -> Recovery:
    is_switch = (
        isinstance(code_state.connection, LiveConnection)
        and code_state.connection.code != proposal.code
    )
    if proposal.realtime_id is None:
        raise ValueError("A verified proposal needs a real-time identity.")
    plan = plan_connection_write(
        connection,
        VerifiedMeter(
            proposal.code, proposal.realtime_id, proposal.settlement_id, proposal.registered_name
        ),
        prior=evidence_head(connection),
    )
    return Recovery(
        "epias_connect_proposal",
        proposal_id=proposal.id,
        realtime_id=proposal.realtime_id,
        settlement_id=plan.settlement_plant_id,
        candidate_name=proposal.registered_name,
        directory="realtime",
        code=proposal.code,
        is_switch=is_switch,
    )


def _proposal_review(
    code_state: PlantCodeState,
    connection: EpiasConnection | None,
) -> ProductionReview | None:
    proposal = code_state.proposal
    match proposal:
        case NoProposal():
            return None
        case CheckingProposal():
            if proposal.agreed_registered_name:
                label = _(
                    "Checking EIC · Agreed to %(name)s; "
                    "nothing more is asked of the customer if it matches"
                )
                return ProductionReview(
                    label % {"name": proposal.agreed_registered_name},
                    eic=proposal.code,
                )
            return ProductionReview(_("Checking EIC"), eic=proposal.code)
        case FoundProposal():
            return ProductionReview(
                _("EIC matched: %(name)s") % {"name": proposal.registered_name},
                eic=proposal.code,
            )
        case AcceptedProposal():
            return ProductionReview(
                _("EIC accepted: %(name)s") % {"name": proposal.registered_name},
                eic=proposal.code,
            )
        case NotFoundProposal():
            return ProductionReview(
                _("EIC not found"),
                eic=proposal.code,
                recovery=(Recovery("epias_connect", proposal_id=proposal.id, code=proposal.code),),
            )
        case needs_review:
            return _needs_review(code_state, needs_review, connection)


def _needs_review(
    code_state: PlantCodeState,
    proposal: NeedsReviewProposal,
    connection: EpiasConnection | None,
) -> ProductionReview:
    reason = proposal.review_reason
    if reason == "unnamed":
        return ProductionReview(
            _("EIC matched without a registered name"),
            eic=proposal.code,
            recovery=(Recovery("epias_retry", proposal_id=proposal.id, code=proposal.code),),
        )
    if reason == "not_found":
        return ProductionReview(
            _("EIC not found"),
            eic=proposal.code,
            recovery=(Recovery("epias_connect", proposal_id=proposal.id, code=proposal.code),),
        )
    if reason == "ambiguous":
        choices = _candidate_choices(proposal) or (
            Recovery("epias_connect", proposal_id=proposal.id, code=proposal.code),
        )
        same_connected = (
            isinstance(code_state.connection, LiveConnection)
            and code_state.connection.state == "connected"
            and code_state.connection.code == proposal.code
        )
        return ProductionReview(
            _("Connected · Review EIC match")
            if same_connected
            else _("EIC matches several plants"),
            eic=proposal.code,
            recovery=choices,
            reviews_connection=same_connected,
        )
    if reason == "manual_error":
        candidate_choices = _candidate_choices(proposal)
        if candidate_choices:
            manual_choices = candidate_choices
        elif proposal.manual_only and proposal.manual_error == EpiasJobError.PROVIDER_FAILURE:
            manual_choices = (Recovery("epias_retry", proposal_id=proposal.id, code=proposal.code),)
        elif proposal.manual_error == EpiasJobError.PROVIDER_FAILURE:
            provider_choices = [
                Recovery("epias_retry", proposal_id=proposal.id, code=proposal.code)
            ]
            if proposal.realtime_id is not None:
                provider_choices.append(
                    Recovery(
                        "epias_connect",
                        proposal_id=proposal.id,
                        realtime_id=proposal.realtime_id,
                        settlement_id=proposal.settlement_id,
                        candidate_name=proposal.registered_name,
                        directory="realtime",
                        code=proposal.code,
                    )
                )
            provider_choices.append(
                Recovery("epias_connect", proposal_id=proposal.id, code=proposal.code)
            )
            manual_choices = tuple(provider_choices)
        else:
            manual_choices = (
                Recovery("epias_connect", proposal_id=proposal.id, code=proposal.code),
            )
        state = (
            _("EIC matches several plants")
            if len(candidate_choices) > 1
            else (
                _("EIC not found")
                if proposal.manual_error == ErrorCode.EPIAS_PLANT_IDENTITY_MISMATCH
                and not proposal.candidates
                else _("EIC verification failed")
            )
        )
        return ProductionReview(
            state,
            eic=proposal.code,
            recovery=manual_choices,
            error=_manual_error_text(proposal.manual_error),
        )
    option = _connect_proposal_option(code_state, proposal, connection)
    if reason == "identity_differs":
        return ProductionReview(
            _("Connected · Review EIC match"),
            eic=proposal.code,
            recovery=(option,),
            reviews_connection=True,
        )
    if reason == "stopped_by_pyracast":
        return ProductionReview(
            _("EIC matched: %(name)s") % {"name": proposal.registered_name},
            eic=proposal.code,
            recovery=(option,),
        )
    return ProductionReview(
        _("EIC matched: %(name)s") % {"name": proposal.registered_name},
        eic=proposal.code,
        recovery=(option,),
    )


def _production_summary(
    code_state: PlantCodeState,
    proposal_part: ProductionReview | None,
    detail: str,
    connection_recovery: tuple[Recovery, ...],
    reviews_connection: bool,
    shows_connection_status: bool,
) -> ProductionReview:
    if proposal_part is not None:
        live = code_state.connection
        if (
            isinstance(live, LiveConnection)
            and live.state == "connected"
            and proposal_part.eic != live.code
        ):
            pending = PendingReplacementSummary(
                proposal_part.eic,
                getattr(code_state.proposal, "registered_name", ""),
                proposal_part.state,
            )
            proposal_part = replace(
                proposal_part, state=_("Connected"), eic=live.code, pending_replacement=pending
            )
        return replace(
            proposal_part,
            detail=detail,
            shows_connection_status=shows_connection_status,
            reviews_connection=proposal_part.reviews_connection or reviews_connection,
        )
    if isinstance(code_state.connection, LiveConnection):
        if code_state.connection.state == "connected":
            state_label = (
                _("Connected · Review EIC match") if reviews_connection else _("Connected")
            )
            return ProductionReview(
                state_label,
                eic=code_state.connection.code,
                detail=detail,
                recovery=connection_recovery,
                reviews_connection=reviews_connection,
                shows_connection_status=True,
            )
        else:
            return ProductionReview(
                _("Disconnected"),
                eic=code_state.connection.code,
                shows_connection_status=True,
            )
    return ProductionReview(_("Not connected"))


def _resolution_options(
    state: PlantCodeState, hold: SettlementContradiction
) -> tuple[Recovery, ...]:
    if not hold.resolution_available:
        return ()
    proposal = state.proposal
    realtime = [hold.realtime_id]
    settlements: list[int | None] = [row["id"] for row in hold.candidates]
    if isinstance(proposal, CheckingProposal):
        return ()
    if isinstance(proposal, NeedsReviewProposal) and proposal.manual_only and proposal.candidates:
        realtime = [row["id"] for row in proposal.candidates if row["directory"] == "realtime"]
        settlements = [
            row["id"] for row in proposal.candidates if row["directory"] == "settlement"
        ] or [None]
    current = hold.realtime_id, hold.retained_settlement_id
    choices = dict.fromkeys([current, *((rt, st) for rt in realtime for st in settlements)])
    return tuple(
        Recovery(
            "epias_resolve_contradiction",
            realtime_id=rt,
            settlement_id=st,
            directory="realtime",
            code=hold.eic,
            contradiction_id=hold.evidence_id,
            resolution_label=_("Verify and close hold")
            if hold.connection_released
            else (
                _("Verify and keep current pair")
                if (rt, st) == current
                else _("Verify and switch to this pair")
            ),
        )
        for rt, st in choices
    )


def production_review(plant: Plant | None, now: datetime) -> ProductionReview:
    if plant is None:
        return ProductionReview(_("Not connected"))
    reviewed = code_review(plant)
    code_state, connection = reviewed.state, reviewed.connection
    approved = plant.current_configuration is not None and configuration_is_current(
        plant.current_configuration
    )
    detail = ""
    shows_connection_status = False
    connection_recovery: tuple[Recovery, ...] = ()
    reviews_connection = False
    can_recheck = False
    recheck_blocked_message = ""
    can_remove_held = False
    held_code = ""

    match code_state.connection:
        case LiveConnection(state="connected") as live:
            detail = _connected_detail(cast(EpiasConnection, connection), now)
            shows_connection_status = True
            if live.settlement_candidates and isinstance(code_state.proposal, NoProposal):
                reviews_connection = True
                connection_recovery = tuple(
                    Recovery(
                        "epias_connect",
                        realtime_id=live.realtime_id,
                        settlement_id=entry["id"],
                        candidate_name=entry["name"],
                        directory="settlement",
                        code=live.code,
                    )
                    for entry in live.settlement_candidates
                )
            if approved:
                other = reviewed.proposal
                if (
                    other is not None
                    and other.eic != live.code
                    and other.origin != ActingRole.PLATFORM
                ):
                    recheck_blocked_message = str(RECHECK_BLOCKED_BY_PROPOSAL)
                elif not (
                    isinstance(code_state.proposal, CheckingProposal)
                    and code_state.proposal.manual_only
                    and code_state.proposal.code == live.code
                ):
                    can_recheck = True
        case LiveConnection(state="held") as live:
            shows_connection_status = True
            can_remove_held = True
            held_code = live.code
            if approved and not (
                isinstance(code_state.proposal, CheckingProposal)
                and code_state.proposal.manual_only
                and code_state.proposal.code == live.code
            ):
                can_recheck = True
        case _:
            pass

    hold = code_state.contradiction
    notice = ""
    if hold:
        if connection and connection.enabled:
            notice = _(
                "Settlement ID contradiction — settlement collection is paused while real-time "
                "collection continues. Retained: %(retained)s · Found: %(found)s. "
                "Verify both identities to resolve."
            )
        elif hold.resolution_available:
            notice = _(
                "Settlement ID contradiction. The connection is inactive. "
                "Retained: %(retained)s · Found: %(found)s. Verify both identities to resolve."
            )
        else:
            notice = _(
                "Settlement ID contradiction. The connection is inactive. "
                "Retained: %(retained)s · Found: %(found)s. "
                "This plant's connection history is incomplete and may need a repair "
                "before the plant can be reconnected."
            )
        notice = notice % {
            "retained": hold.retained_settlement_id,
            "found": ", ".join(str(row["id"]) for row in hold.candidates),
        }
        can_recheck = can_remove_held = False
    elif (
        isinstance(code_state.connection, LiveConnection)
        and code_state.connection.state == "connected"
        and code_state.connection.settlement_outcome == "absent"
        and code_state.connection.settlement_id
    ):
        notice = _(
            "Settlement collection is paused (retained ID %(retained)s is currently "
            "absent in EPİAŞ). Real-time collection continues."
        ) % {
            "retained": code_state.connection.settlement_id,
        }
    proposal = code_state.proposal
    resolving = hold is not None and (isinstance(proposal, NoProposal) or proposal.code == hold.eic)
    verification_feedback = isinstance(proposal, CheckingProposal) or (
        isinstance(proposal, NeedsReviewProposal) and proposal.manual_error
    )
    proposal_part = (
        _proposal_review(code_state, connection)
        if not resolving or (hold and hold.pending_reactivation) or verification_feedback
        else None
    )
    review = _production_summary(
        code_state,
        proposal_part,
        detail,
        connection_recovery,
        reviews_connection,
        shows_connection_status,
    )
    recovery = review.recovery
    if hold and resolving:
        recovery = () if hold.pending_reactivation else _resolution_options(code_state, hold)
    if not approved:
        recovery = tuple(choice for choice in recovery if choice.action == "epias_retry")
    market_code = reviewed_market_code_from_review(plant, reviewed)
    _eic, card_state, pending_data = card_epias_state(code_state, market_code)
    return replace(
        review,
        version=code_state.version,
        approval_market_code=market_code,
        approval_summary_state=_approval_summary_state(code_state),
        card_state=card_state,
        pending_replacement_data=pending_data,
        recovery=recovery,
        imported=_imported_text(_imported_days(plant)),
        unread=_unread_text(plant),
        contradiction=hold,
        notice=notice,
        can_recheck=can_recheck,
        recheck_blocked_message=recheck_blocked_message,
        can_remove_held=can_remove_held,
        held_code=held_code,
        connection=connection,
    )
