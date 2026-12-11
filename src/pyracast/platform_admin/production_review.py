from dataclasses import dataclass, replace
from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo

from django.db.models import Exists, Func, JSONField, OuterRef, Q
from django.db.models.functions import TruncDate
from django.utils.formats import date_format
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from pyracast.errors import MESSAGES, ErrorCode
from pyracast.metering.lookup import current_eic_lookup
from pyracast.metering.models import EicLookup, EpiasConnection, EpiasJobError
from pyracast.metering.operations import EicOwnership, eic_ownership, verification_is_current
from pyracast.metering.status import connection_reading_days
from pyracast.plants.models import Plant, PlantEvent, PlantEventAction, ProductionObservation
from pyracast.plants.operations import configuration_is_current
from pyracast.plants.parameters import declaration

type RecoveryAction = Literal["epias_connect", "epias_reconnect", "epias_retry"]


@dataclass(frozen=True, slots=True)
class Recovery:
    action: RecoveryAction
    realtime_id: int | None = None
    settlement_id: int | None = None
    candidate_name: str = ""
    directory: str = ""


@dataclass(frozen=True, slots=True)
class ProductionReview:
    state: str
    eic: str = ""
    detail: str = ""
    related: tuple[Plant, ...] = ()
    recovery: tuple[Recovery, ...] = ()
    imported: str = ""
    error: str = ""
    reviews_connection: bool = False
    shows_connection_status: bool = False


def _imported_days(plant: Plant) -> int:
    configuration = plant.current_configuration
    if configuration is None:
        return 0
    observation_id = Func(OuterRef("pk"), function="JSONB_BUILD_ARRAY", output_field=JSONField())
    evidence = PlantEvent.objects.filter(plant=plant).filter(
        Q(action=PlantEventAction.OBSERVATIONS_IMPORTED, details__ids__contains=observation_id)
        | Q(
            action=PlantEventAction.PRODUCTION_CHANGED,
            details__origin="csv_import",
            details__created_ids__contains=observation_id,
        )
    )
    return (
        ProductionObservation.objects.filter(
            Exists(evidence), configuration=configuration, is_current=True, is_reverted=False
        )
        .annotate(day=TruncDate("starts_at", tzinfo=ZoneInfo(configuration.timezone)))
        .values("day")
        .distinct()
        .count()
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


def _choices(lookup: EicLookup, action: RecoveryAction) -> tuple[Recovery, ...]:
    return tuple(
        Recovery(
            action,
            realtime_id=(
                candidate["id"]
                if candidate["directory"] == "realtime"
                else lookup.provider_plant_id
            ),
            settlement_id=candidate["id"] if candidate["directory"] == "settlement" else None,
            candidate_name=candidate["name"],
            directory=candidate["directory"],
        )
        for candidate in lookup.candidates
    )


def _review_manual_candidates(lookup: EicLookup) -> ProductionReview:
    realtime = [
        candidate for candidate in lookup.manual_candidates if candidate["directory"] == "realtime"
    ]
    settlement = [
        candidate
        for candidate in lookup.manual_candidates
        if candidate["directory"] == "settlement"
    ]
    if not realtime:
        return ProductionReview(_("EIC not found"), recovery=(Recovery("epias_connect"),))
    if len(realtime) == 1 and len(settlement) <= 1:
        [candidate] = realtime
        return ProductionReview(
            _("EIC matched: %(name)s") % {"name": candidate["name"]},
            recovery=(
                Recovery(
                    "epias_connect",
                    candidate["id"],
                    settlement[0]["id"] if settlement else None,
                    candidate["name"],
                    "realtime",
                ),
            ),
        )
    if len(realtime) == 1:
        choices = tuple(
            Recovery(
                "epias_connect", realtime[0]["id"], candidate["id"], candidate["name"], "settlement"
            )
            for candidate in settlement
        )
    else:
        choices = tuple(
            Recovery(
                "epias_connect",
                candidate["id"],
                candidate_name=candidate["name"],
                directory="realtime",
            )
            for candidate in realtime
        )
    return ProductionReview(_("EIC matches several plants"), recovery=choices)


def _manual_error(lookup: EicLookup | None) -> str:
    if lookup is None or not lookup.manual_error:
        return ""
    if lookup.manual_error == EpiasJobError.PROVIDER_FAILURE:
        return _("EPİAŞ is currently unavailable. Try connecting again later.")
    return str(MESSAGES[ErrorCode(lookup.manual_error)]) if lookup.manual_error in MESSAGES else ""


def _connected_review(
    connection: EpiasConnection, lookup: EicLookup | None, eic: str, now: datetime
) -> ProductionReview:
    review = ProductionReview(
        _("Connected"), detail=_connected_detail(connection, now), shows_connection_status=True
    )
    if connection.settlement_candidates:
        return replace(
            review,
            state=_("Connected · Review EIC match"),
            reviews_connection=True,
            recovery=tuple(
                Recovery(
                    "epias_connect" if eic else "epias_reconnect",
                    connection.provider_plant_id,
                    entry["id"],
                    entry["name"],
                    "settlement",
                )
                for entry in connection.settlement_candidates
            ),
        )
    if lookup is None or lookup.eic != connection.eic or not eic:
        return review
    realtime_id, settlement_id = lookup.provider_plant_id, lookup.settlement_plant_id
    realtime_conflict = realtime_id is not None and realtime_id != connection.provider_plant_id
    settlement_conflict = settlement_id is not None and connection.settlement_plant_id not in {
        None,
        settlement_id,
    }
    settlement_choices = tuple(
        choice for choice in _choices(lookup, "epias_connect") if choice.directory == "settlement"
    )
    if realtime_conflict or settlement_conflict or settlement_choices:
        choices = settlement_choices or (
            Recovery("epias_connect", realtime_id, settlement_id, lookup.epias_name, "realtime"),
        )
        return replace(
            review,
            state=_("Connected · Review EIC match"),
            recovery=choices,
            reviews_connection=True,
        )
    return review


def _disconnected_review(
    connection: EpiasConnection, lookup: EicLookup | None, eic: str
) -> ProductionReview:
    choices: tuple[Recovery, ...] = ()
    if lookup is not None and lookup.manual_error == ErrorCode.EPIAS_PLANT_IDENTITY_MISMATCH:
        choices = tuple(
            replace(option, action="epias_reconnect")
            if option.realtime_id == connection.provider_plant_id
            else option
            for option in _review_manual_candidates(lookup).recovery
            if option.realtime_id is not None
            and (eic or option.realtime_id == connection.provider_plant_id)
        )
    return ProductionReview(
        _("Disconnected"),
        recovery=choices or (Recovery("epias_reconnect"),),
        shows_connection_status=True,
    )


def _connection_review(
    connection: EpiasConnection | None,
    lookup: EicLookup | None,
    eic: str,
    ownership: EicOwnership | None,
    now: datetime,
) -> ProductionReview | None:
    if connection is not None and connection.enabled:
        return _connected_review(connection, lookup, eic, now)
    if ownership is not None and ownership.owner is not None:
        return ProductionReview(_("EIC connected to another plant:"), related=(ownership.owner,))
    held = connection if connection is not None and connection.reconnect_required else None
    if held is not None and eic in ("", held.eic):
        return _disconnected_review(held, lookup, eic)
    return None


def _proposal_review(
    lookup: EicLookup | None,
    eic: str,
    ownership: EicOwnership | None,
) -> ProductionReview:
    if ownership is not None and ownership.competing:
        return ProductionReview(
            _("EIC also declared for:"),
            related=ownership.competing,
            recovery=(Recovery("epias_connect", lookup.provider_plant_id if lookup else None),),
        )
    if not eic:
        return ProductionReview(_("Not connected"))
    if lookup is None:
        return ProductionReview(_("Checking EIC"))
    if lookup.manual_error == ErrorCode.EPIAS_PLANT_IDENTITY_MISMATCH:
        return _review_manual_candidates(lookup)
    if lookup.outcome == "pending":
        return ProductionReview(_("Checking EIC"))
    if lookup.outcome == "matched":
        if ownership is not None and ownership.previous_workspace:
            return ProductionReview(
                _("Review previous connection"),
                recovery=(
                    Recovery("epias_connect", lookup.provider_plant_id, lookup.settlement_plant_id),
                ),
            )
        return ProductionReview(_("EIC matched: %(name)s") % {"name": lookup.epias_name})
    if lookup.outcome == "not_found":
        return ProductionReview(_("EIC not found"), recovery=(Recovery("epias_connect"),))
    if lookup.outcome == "ambiguous":
        return ProductionReview(
            _("EIC matches several plants"), recovery=_choices(lookup, "epias_connect")
        )
    return ProductionReview(_("EIC check failed"), recovery=(Recovery("epias_retry"),))


def _state(
    plant: Plant,
    connection: EpiasConnection | None,
    lookup: EicLookup | None,
    eic: str,
    now: datetime,
) -> ProductionReview:
    if lookup is not None:
        intent = getattr(lookup, "verification", None)
        if intent is not None and verification_is_current(intent, lookup, plant, connection):
            return ProductionReview(_("Checking EIC"))
    ownership: EicOwnership | None = None
    if connection is None or not connection.enabled:
        held = connection if connection is not None and connection.reconnect_required else None
        ownership_eic = eic or (held.eic if held is not None else "")
        ownership = eic_ownership(plant, ownership_eic) if ownership_eic else None
    review = _connection_review(connection, lookup, eic, ownership, now)
    if review is not None:
        return review
    return _proposal_review(lookup, eic, ownership)


def production_review(
    plant: Plant | None, connection: EpiasConnection | None, now: datetime
) -> ProductionReview:
    if plant is None:
        return ProductionReview(_("Not connected"))
    record = declaration(plant)
    eic = record.eic if record else ""
    lookup = current_eic_lookup(plant)
    review = _state(plant, connection, lookup, eic, now)
    configuration = plant.current_configuration
    recovery = review.recovery
    if configuration is None or not configuration_is_current(configuration):
        recovery = tuple(choice for choice in recovery if choice.action == "epias_retry")
    days = _imported_days(plant)
    imported = (
        ngettext("%(count)s day from file", "%(count)s days from file", days) % {"count": days}
        if days
        else ""
    )
    return replace(
        review,
        eic=eic,
        recovery=recovery,
        imported=imported,
        error=_manual_error(lookup) if recovery else "",
    )
