import logging
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from datetime import date, datetime, timedelta
from decimal import Decimal
from functools import partial
from typing import Any, cast

from django.db.models import Q, QuerySet
from django.utils import timezone
from django.utils.formats import number_format
from django.utils.translation import gettext
from drf_spectacular.utils import extend_schema, extend_schema_field
from rest_framework import serializers
from rest_framework.request import Request
from rest_framework.response import Response

from pyracast.accounts.attribution import shown_actor
from pyracast.accounts.authorization import Authority, WorkspaceAccess, access_of, authorize
from pyracast.api import errors
from pyracast.api.serializers import FiniteFloat, InputSerializer
from pyracast.background.failures import log_failure
from pyracast.change_requests.queries import (
    OwnPendingOutage,
    outage_proposal,
    outages_proposed_at,
    own_pending_outages,
)
from pyracast.errors import UNEXPECTED, ConflictError, DomainError, ErrorCode
from pyracast.incidents import operations
from pyracast.incidents.acknowledgements import (
    AcknowledgementStatus,
    OutageAcknowledgementSummary,
    is_revision_author,
    outage_acknowledgement_summaries,
)
from pyracast.incidents.capacity_timeline import CapacityInService, PartialOutage
from pyracast.incidents.dbp_notice import DbpNotice, dbp_notices_for_list
from pyracast.incidents.models import (
    ONLY_SEEN,
    PARTIAL_EFFECTS,
    IncidentKind,
    IncidentStatus,
    OutageEffect,
    PlantIncident,
)
from pyracast.incidents.open_losses import (
    OpenLossQuestionKind,
    OpenLossQuestionState,
    ongoing_or_asked,
    open_loss_states_for_incidents,
    return_is_awaited,
)
from pyracast.incidents.price_calls import (
    LEARNED_LIMIT,
    PriceCall,
    price_calls_of,
    price_stop_setting,
)
from pyracast.market_rules.rates import day_ahead_ceiling
from pyracast.method_forecasts import price_stop_costs
from pyracast.method_forecasts.capacity_save import StatedStations, with_stated_stations
from pyracast.method_forecasts.forecast_update_impact import (
    LARGE_UPDATE_CONFIRMATION_THRESHOLD,
    ForecastUpdateImpact,
    TomorrowForecast,
    created_incidents_impact,
    incident_impact_for_write,
    incidents_impact_for_write,
    tomorrow_forecast,
)
from pyracast.method_forecasts.price_stop_inputs import chosen_mode
from pyracast.method_forecasts.price_stop_limits import expects_stops
from pyracast.method_forecasts.price_stop_rule import Limit
from pyracast.notifications.change_follow_up import NextEmail, change_follow_up
from pyracast.plants.api import ScopedView
from pyracast.plants.capacity import Row, in_force, local_day, plant_capacity
from pyracast.plants.models import MOST_INVERTER_STATIONS, Plant
from pyracast.plants.production import plant_today
from pyracast.plants.regime import market_pays
from pyracast.plants.serializers import AwareDateTime
from pyracast.regions.zones import ISTANBUL_ZONE

# A day holds at most twelve separate spells of whole hours.
MOST_FURTHER_PERIODS = 11


class ForecastUpdateImpactOutput(serializers.Serializer[dict[str, Any]]):
    changed_days = serializers.IntegerField()
    first_date = serializers.DateField()
    last_date = serializers.DateField()


class ChangeFollowUpOutput(serializers.Serializer[dict[str, Any]]):
    email = serializers.ChoiceField(choices=NextEmail.choices)
    leaves_at = serializers.TimeField(format="%H:%M", allow_null=True)
    files_plan = serializers.BooleanField()
    all_day_reaches = serializers.BooleanField()
    misses_open_hours = serializers.BooleanField()


def change_receipts(plant: Plant, impacts: Sequence[ForecastUpdateImpact]) -> dict[str, Any]:
    """What a saved change does to the forecast and who hears of it, once it is committed."""
    if not impacts:
        return {}
    (impact,) = impacts
    return {
        "forecast_update": impact.receipt(),
        "change_follow_up": change_follow_up(plant, impact.ahead, timezone.now()),
    }


def outage_receipts(
    plant: Plant, row: PlantIncident, impacts: Sequence[ForecastUpdateImpact]
) -> dict[str, Any]:
    """The outage is read again: readings may have ended an open stop right after it was saved."""
    current = PlantIncident.objects.get(pk=row.pk)
    return {
        **change_receipts(plant, impacts),
        "tomorrow_forecast": tomorrow_forecast(plant, current, impacts, timezone.now()),
    }


def impact_checker[T: (PlantIncident, Sequence[PlantIncident])](
    impact_of: Callable[[Plant, T, datetime], ForecastUpdateImpact],
    *,
    confirm_large_update: bool,
    holder: list[ForecastUpdateImpact],
) -> Callable[[Plant, T], None]:
    def check(plant: Plant, change: T) -> None:
        impact = impact_of(plant, change, timezone.now())
        if not confirm_large_update and impact.changed_days > LARGE_UPDATE_CONFIRMATION_THRESHOLD:
            raise ConflictError(
                ErrorCode.OUTAGE_UPDATE_CONFIRMATION_REQUIRED,
                details=impact.confirmation_details(),
            )
        holder.append(impact)

    return check


class IncidentInput(InputSerializer):
    kind = serializers.ChoiceField(choices=IncidentKind.choices)
    title = serializers.CharField(max_length=200, allow_blank=True)
    notes = serializers.CharField(max_length=2000, allow_blank=True, default="")
    starts_at = AwareDateTime()
    ends_at = AwareDateTime(allow_null=True, default=None)
    effect = serializers.ChoiceField(choices=OutageEffect.choices)
    stations_out = serializers.ListField(
        child=serializers.IntegerField(min_value=1, max_value=MOST_INVERTER_STATIONS),
        max_length=MOST_INVERTER_STATIONS,
        default=list,
    )
    grid_limit_mw = FiniteFloat(min_value=0, allow_null=True, default=None)
    available_dc_mw = FiniteFloat(min_value=0, allow_null=True, default=None)

    def validate_stations_out(self, value: list[int]) -> list[int]:
        return sorted(set(value))


class PeriodInput(InputSerializer):
    starts_at = AwareDateTime()
    ends_at = AwareDateTime()


class StatedStationsInput(InputSerializer):
    inverter_station_count = serializers.IntegerField(min_value=1, max_value=MOST_INVERTER_STATIONS)
    inverter_capacity_mw = FiniteFloat(min_value=0, above=0, allow_null=True, default=None)


class IncidentWrite(IncidentInput):
    """What an administrator writes; it may say how many stations the plant has."""

    stations = StatedStationsInput(required=False)
    confirm_large_update = serializers.BooleanField(default=False)


def stated_stations(values: dict[str, Any]) -> StatedStations | None:
    stated = values.pop("stations", None)
    if stated is None:
        return None
    if values["effect"] == OutageEffect.GRID_LIMIT:
        raise DomainError(ErrorCode.INVALID_REQUEST, UNEXPECTED, field="stations")
    return StatedStations(stated["inverter_station_count"], stated["inverter_capacity_mw"])


class IncidentCreate(IncidentWrite):
    further_periods = serializers.ListField(
        child=PeriodInput(), max_length=MOST_FURTHER_PERIODS, default=list
    )
    idempotency_key = serializers.UUIDField(required=False)


class IncidentUpdate(IncidentWrite):
    expected_revision = serializers.IntegerField(min_value=1)


class RevisionInput(InputSerializer):
    expected_revision = serializers.IntegerField(min_value=1)


class CancelInput(RevisionInput):
    confirm_large_update = serializers.BooleanField(default=False)


class ResolveInput(CancelInput):
    ends_at = AwareDateTime()
    # Left out when everything the record names is back.
    stations_back = serializers.ListField(
        child=serializers.IntegerField(min_value=1, max_value=MOST_INVERTER_STATIONS),
        min_length=1,
        max_length=MOST_INVERTER_STATIONS,
        required=False,
    )

    # The new total of a record of panels, left out when all are back.
    available_dc_mw = FiniteFloat(min_value=0, required=False)

    def validate_stations_back(self, value: list[int]) -> list[int]:
        return sorted(set(value))


class StillOpenInput(CancelInput):
    question = serializers.ChoiceField(choices=OpenLossQuestionKind.choices)
    previous_answer_id = serializers.IntegerField(min_value=1, allow_null=True, default=None)
    # Those the question named.
    stations = serializers.ListField(
        child=serializers.IntegerField(min_value=1, max_value=MOST_INVERTER_STATIONS),
        min_length=1,
        max_length=MOST_INVERTER_STATIONS,
        required=False,
    )
    # Until when a loss that outlasted its stated end went on, null while it still does.
    ends_at = AwareDateTime(allow_null=True, default=None)


@extend_schema_field(ForecastUpdateImpactOutput(allow_null=True))
class _OptionalForecastUpdateField(serializers.Field[Any, Any, Any, Any]):
    def get_attribute(self, instance: Any) -> Any:
        return self.context.get("forecast_update")

    def to_representation(self, value: Any) -> dict[str, Any] | None:
        return ForecastUpdateImpactOutput(value).data


@extend_schema_field(ChangeFollowUpOutput(allow_null=True))
class _OptionalChangeFollowUpField(serializers.Field[Any, Any, Any, Any]):
    def get_attribute(self, instance: Any) -> Any:
        return self.context.get("change_follow_up")

    def to_representation(self, value: Any) -> dict[str, Any] | None:
        return ChangeFollowUpOutput(value).data


@extend_schema_field(serializers.ChoiceField(choices=TomorrowForecast.choices, allow_null=True))
class _OptionalTomorrowForecastField(serializers.Field[Any, Any, Any, Any]):
    def get_attribute(self, instance: Any) -> Any:
        return self.context.get("tomorrow_forecast")

    def to_representation(self, value: TomorrowForecast) -> str:
        return value.value


RECEIPT_FIELDS = ("forecast_update", "change_follow_up", "tomorrow_forecast")


class IncidentOutput(serializers.ModelSerializer[PlantIncident]):
    declared_configuration_id = serializers.IntegerField()
    status = serializers.SerializerMethodField()
    forecast_update = _OptionalForecastUpdateField(required=False, allow_null=True)
    change_follow_up = _OptionalChangeFollowUpField(required=False, allow_null=True)
    tomorrow_forecast = _OptionalTomorrowForecastField(required=False, allow_null=True)

    @extend_schema_field(serializers.ChoiceField(choices=IncidentStatus.choices))
    def get_status(self, obj: PlantIncident) -> str:
        now = timezone.now()
        if obj.cancelled_at:
            return IncidentStatus.CANCELLED
        if obj.starts_at > now:
            return IncidentStatus.PLANNED
        ended = obj.ends_at is not None and obj.ends_at <= now
        return IncidentStatus.RESOLVED if ended else IncidentStatus.ACTIVE

    class Meta:
        model = PlantIncident
        fields: tuple[str, ...] = (
            "id",
            "revision",
            "kind",
            "title",
            "notes",
            "starts_at",
            "ends_at",
            "planned",
            "ended_from_production",
            "effect",
            "stations_out",
            "available_dc_mw",
            "grid_limit_mw",
            "declared_configuration_id",
            "status",
            "created_at",
            "updated_at",
            *RECEIPT_FIELDS,
        )
        read_only_fields = tuple(f for f in fields if f not in RECEIPT_FIELDS)


class DbpCapacityRowOutput(serializers.Serializer[dict[str, Any]]):
    starts_at = serializers.DateTimeField()
    ends_at = serializers.DateTimeField(allow_null=True)
    available_mw = serializers.FloatField(allow_null=True)
    unavailable_mw = serializers.FloatField(allow_null=True)


class DbpNoticeOutput(serializers.Serializer[dict[str, Any]]):
    certainty = serializers.ChoiceField(choices=("required", "possible"))
    filer = serializers.ChoiceField(choices=("plant", "aggregator"))
    planned = serializers.BooleanField()
    overlaps = serializers.BooleanField()
    facility = serializers.CharField()
    eic = serializers.CharField(allow_null=True)
    uevcb = serializers.CharField(allow_null=True)
    rows = DbpCapacityRowOutput(many=True)


@extend_schema_field(DbpNoticeOutput(allow_null=True))
class _OptionalDbpNoticeField(serializers.Field[Any, Any, Any, Any]):
    def get_attribute(self, instance: Any) -> Any:
        notices: Mapping[int, DbpNotice] | None = self.context.get("dbp_notices")
        notice = notices.get(instance.pk) if notices is not None else None
        if notice is None:
            raise serializers.SkipField()
        return notice

    def to_representation(self, value: Any) -> dict[str, Any]:
        return DbpNoticeOutput(value).data


class OpenLossContradictionOutput(serializers.Serializer[dict[str, Any]]):
    starts_at = serializers.DateTimeField()
    ends_at = serializers.DateTimeField()
    peak_mw = serializers.FloatField()
    remaining_cap_mw = serializers.FloatField()
    recorded_stations_out_count = serializers.IntegerField(allow_null=True)


@extend_schema_field(OpenLossContradictionOutput(allow_null=True))
class _OptionalContradictionField(serializers.Field[Any, Any, Any, Any]):
    def get_attribute(self, instance: Any) -> Any:
        states: dict[int, OpenLossQuestionState] = self.context["open_loss_states"]
        state = states.get(instance.pk)
        if state is None or state.contradiction is None:
            raise serializers.SkipField()
        return {
            "starts_at": state.contradiction.starts_at,
            "ends_at": state.contradiction.ends_at,
            "peak_mw": state.contradiction.peak_mw,
            "remaining_cap_mw": state.contradiction.remaining_cap_mw,
            "recorded_stations_out_count": state.contradiction.recorded_stations_out_count,
        }

    def to_representation(self, value: Any) -> dict[str, Any]:
        return OpenLossContradictionOutput(value).data


class AcknowledgedByOutput(serializers.Serializer[dict[str, Any]]):
    name = serializers.CharField()


class IncidentListAcknowledgementOutput(serializers.Serializer[dict[str, Any]]):
    revision_acknowledged = serializers.IntegerField()
    acknowledged_by = AcknowledgedByOutput()
    acknowledged_at = serializers.DateTimeField()
    is_revision_author = serializers.BooleanField()


class PriceCallOutput(serializers.Serializer[PriceCall]):
    """Final prices of the hours of a stop that the system entered, in TL/MWh."""

    lowest_price = serializers.SerializerMethodField()
    highest_price = serializers.SerializerMethodField()
    # Where the plant's own stops set the limit.
    learned_limit = serializers.SerializerMethodField()

    @extend_schema_field(serializers.FloatField())
    def get_lowest_price(self, call: PriceCall) -> float:
        return float(min(price for _, price in call.prices))

    @extend_schema_field(serializers.FloatField())
    def get_highest_price(self, call: PriceCall) -> float:
        return float(max(price for _, price in call.prices))

    @extend_schema_field(serializers.FloatField(allow_null=True))
    def get_learned_limit(self, call: PriceCall) -> float | None:
        return float(call.limit) if call.basis == LEARNED_LIMIT else None


class IncidentListOutput(IncidentOutput):
    dbp_notice = _OptionalDbpNoticeField(required=False, allow_null=True)
    open_loss_contradiction = _OptionalContradictionField(required=False, allow_null=True)
    acknowledgement_status = serializers.SerializerMethodField()
    acknowledgement = serializers.SerializerMethodField()
    price_call = serializers.SerializerMethodField()
    pending_request_id = serializers.SerializerMethodField()
    pending_return_request_id = serializers.SerializerMethodField()
    open_loss_question = serializers.SerializerMethodField()
    open_loss_next_ask_on = serializers.SerializerMethodField()
    open_loss_answer_id = serializers.SerializerMethodField()
    open_loss_recorded_by = serializers.SerializerMethodField()
    open_loss_confirmed_on = serializers.SerializerMethodField()
    open_loss_stations_back = serializers.SerializerMethodField()
    open_loss_reopened_from = serializers.SerializerMethodField()

    def _acknowledgement(self, obj: PlantIncident) -> OutageAcknowledgementSummary | None:
        summaries: Mapping[int, OutageAcknowledgementSummary] = self.context.get(
            "acknowledgements", {}
        )
        return summaries.get(obj.pk)

    @extend_schema_field(serializers.ChoiceField(choices=AcknowledgementStatus.choices))
    def get_acknowledgement_status(self, obj: PlantIncident) -> str:
        summary = self._acknowledgement(obj)
        return AcknowledgementStatus.PENDING.value if summary is None else summary.status.value

    @extend_schema_field(IncidentListAcknowledgementOutput(allow_null=True))
    def get_acknowledgement(self, obj: PlantIncident) -> dict[str, Any] | None:
        summary = self._acknowledgement(obj)
        if (
            summary is None
            or summary.status != AcknowledgementStatus.ACKNOWLEDGED
            or summary.acknowledgement is None
        ):
            return None
        ack = summary.acknowledgement
        return IncidentListAcknowledgementOutput(
            {
                "revision_acknowledged": ack.revision.revision,
                "acknowledged_by": {"name": shown_actor(ack.acknowledged_by)},
                "acknowledged_at": ack.acknowledged_at,
                "is_revision_author": is_revision_author(ack),
            }
        ).data

    @extend_schema_field(PriceCallOutput(allow_null=True))
    def get_price_call(self, obj: PlantIncident) -> dict[str, Any] | None:
        calls: Mapping[int, PriceCall] = self.context["price_calls"]
        return PriceCallOutput(calls[obj.pk]).data if obj.pk in calls else None

    def _pending(self, obj: PlantIncident) -> OwnPendingOutage:
        pending: dict[int, OwnPendingOutage] = self.context["pending"]
        return pending.get(obj.pk, OwnPendingOutage())

    def _open_loss(self, obj: PlantIncident) -> OpenLossQuestionState | None:
        states: dict[int, OpenLossQuestionState] = self.context["open_loss_states"]
        return states.get(obj.pk)

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_pending_request_id(self, obj: PlantIncident) -> int | None:
        return self._pending(obj).latest

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_pending_return_request_id(self, obj: PlantIncident) -> int | None:
        if not return_is_awaited(obj, timezone.now()):
            return None
        return self._pending(obj).latest_return

    @extend_schema_field(
        serializers.ChoiceField(choices=OpenLossQuestionKind.choices, allow_null=True)
    )
    def get_open_loss_question(self, obj: PlantIncident) -> str | None:
        state = self._open_loss(obj)
        return None if state is None or state.kind is None else state.kind.value

    @extend_schema_field(serializers.DateField(allow_null=True))
    def get_open_loss_next_ask_on(self, obj: PlantIncident) -> str | None:
        state = self._open_loss(obj)
        return None if state is None or state.next_ask_on is None else state.next_ask_on.isoformat()

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_open_loss_answer_id(self, obj: PlantIncident) -> int | None:
        state = self._open_loss(obj)
        return None if state is None else state.latest_answer_id

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_open_loss_recorded_by(self, obj: PlantIncident) -> str | None:
        if self._open_loss(obj) is None or obj.created_by is None:
            return None
        return shown_actor(obj.created_by)

    @extend_schema_field(serializers.DateField(allow_null=True))
    def get_open_loss_confirmed_on(self, obj: PlantIncident) -> str | None:
        state = self._open_loss(obj)
        return (
            None
            if state is None or state.latest_answer_on is None
            else state.latest_answer_on.isoformat()
        )

    @extend_schema_field(serializers.ListField(child=serializers.IntegerField()))
    def get_open_loss_stations_back(self, obj: PlantIncident) -> list[int]:
        state = self._open_loss(obj)
        return [] if state is None else list(state.stations_back)

    @extend_schema_field(serializers.DateTimeField(allow_null=True))
    def get_open_loss_reopened_from(self, obj: PlantIncident) -> datetime | None:
        state = self._open_loss(obj)
        return None if state is None else state.reopened_from

    class Meta(IncidentOutput.Meta):
        fields = (
            *(f for f in IncidentOutput.Meta.fields if f not in RECEIPT_FIELDS),
            "pending_request_id",
            "pending_return_request_id",
            "open_loss_question",
            "open_loss_next_ask_on",
            "open_loss_answer_id",
            "open_loss_recorded_by",
            "open_loss_confirmed_on",
            "open_loss_stations_back",
            "open_loss_reopened_from",
            "open_loss_contradiction",
            "dbp_notice",
            "acknowledgement_status",
            "acknowledgement",
            "price_call",
        )
        read_only_fields = tuple(
            f for f in fields if f not in ("dbp_notice", "open_loss_contradiction")
        )


class StillOpenOutput(IncidentListOutput):
    class Meta(IncidentListOutput.Meta):
        fields = (*IncidentListOutput.Meta.fields, *RECEIPT_FIELDS)


class IncidentConflict(serializers.Serializer[dict[str, Any]]):
    code = serializers.ChoiceField(choices=ErrorCode.choices)
    message = serializers.CharField()
    current = IncidentListOutput(required=False)
    changed_days = serializers.IntegerField(required=False)
    first_date = serializers.DateField(required=False)
    last_date = serializers.DateField(required=False)


def _reduced_dc_mw(today: date, row: Row, losses: Sequence[PartialOutage]) -> float | None:
    if not losses:
        return None
    dc_mw = CapacityInService(today, row, tuple(losses)).dc_mw
    return dc_mw if dc_mw < row.dc_capacity_mw - 1e-9 else None


def _active_in_service(plant: Plant, now: datetime) -> tuple[float | None, dict[str, float | None]]:
    today = local_day(now, plant.region.timezone)
    row = in_force(plant_capacity(plant)[1], today)
    if row is None:
        return None, {}
    active = [
        (item.pk, operations.partial_outage(item))
        for item in PlantIncident.objects.filter(
            plant=plant,
            cancelled_at__isnull=True,
            effect__in=PARTIAL_EFFECTS,
            starts_at__lte=now,
        ).filter(Q(ends_at__isnull=True) | Q(ends_at__gt=now))
    ]
    if not active:
        return None, {}
    total = _reduced_dc_mw(today, row, [loss for _, loss in active])
    without_each = {
        str(pk): _reduced_dc_mw(today, row, [loss for other_pk, loss in active if other_pk != pk])
        for pk, _ in active
    }
    return total, without_each


logger = logging.getLogger(__name__)


def _safe_dbp_notices(
    plant: Plant, rows: Sequence[PlantIncident], now: datetime
) -> dict[int, DbpNotice]:
    try:
        return dbp_notices_for_list(plant, rows, now=now, proposed_at=outages_proposed_at)
    except Exception as error:
        log_failure(logger, "dbp_notice_failed", error, plant_id=plant.pk)
        return {}


def outage_rows(
    authority: Authority,
    plant: Plant,
    rows: list[PlantIncident],
    *,
    open_loss_states: dict[int, OpenLossQuestionState] | None = None,
    receipts: Mapping[str, Any] | None = None,
    dbp_notices: Mapping[int, DbpNotice] | None = None,
) -> list[dict[str, Any]]:
    pending = own_pending_outages(authority, plant.pk, [row.pk for row in rows])
    if open_loss_states is None:
        open_loss_states = open_loss_states_for_incidents(plant, rows, timezone.now())
    acknowledgements = {
        summary.incident.pk: summary for summary in outage_acknowledgement_summaries(rows)
    }
    output = serializers.ListSerializer(
        rows,
        child=IncidentListOutput() if receipts is None else StillOpenOutput(),
        context={
            "pending": pending,
            "open_loss_states": open_loss_states,
            "plant_timezone": plant.region.timezone,
            "dbp_notices": dbp_notices,
            "acknowledgements": acknowledgements,
            "price_calls": price_calls_of(rows),
            **(receipts or {}),
        },
    )
    return output.data


def current_on_conflict(access: WorkspaceAccess, tenant_id: int) -> AbstractContextManager[None]:
    """A stale outage write answers with the outage it lost to as the actor's outage list shows
    it; the caller is already authorized."""
    return errors.current_on_conflict(
        operations.StaleIncidentError,
        lambda stale: outage_rows(
            authorize(access, tenant_id),
            Plant.objects.select_related("region").get(pk=stale.current.plant_id),
            [stale.current],
        )[0],
    )


class IncidentListQuery(InputSerializer):
    page = serializers.IntegerField(min_value=1, required=False)
    scope = serializers.ChoiceField(choices=("all", "open_loss"), default="all")


class PriceStopsInput(InputSerializer):
    automatic = serializers.BooleanField()
    # TL/MWh. The firm's own; without it the system finds the limit.
    limit = serializers.DecimalField(
        max_digits=8, decimal_places=2, allow_null=True, default=None, coerce_to_string=False
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        limit: Decimal | None = attrs["limit"]
        if limit is None:
            return attrs
        if not attrs["automatic"]:
            raise serializers.ValidationError({"limit": UNEXPECTED})
        ceiling = day_ahead_ceiling(local_day(timezone.now(), ISTANBUL_ZONE) + timedelta(days=1))
        if not 0 < limit <= ceiling:
            highest = number_format(ceiling.normalize(), force_grouping=True)
            message = gettext("Enter a price above 0, at most %(highest)s TL/MWh.")
            raise serializers.ValidationError({"limit": message % {"highest": highest}})
        return attrs


class PriceStopsOutput(serializers.Serializer[dict[str, Any]]):
    # Whether the system enters stops for the price at all.
    automatic = serializers.BooleanField()
    limit = serializers.FloatField(allow_null=True)


class LowPriceLossOutput(serializers.Serializer[price_stop_costs.Loss]):
    hours = serializers.IntegerField()
    mwh = serializers.FloatField()
    tl = serializers.IntegerField()


class RunsAtLowPricesOutput(serializers.Serializer[price_stop_costs.RunsAtLowPrices]):
    """Of the last twelve months; the grid fee is tomorrow's, in TL/MWh."""

    grid_fee = serializers.FloatField(allow_null=True)
    loss = LowPriceLossOutput(allow_null=True)
    always_ran = serializers.BooleanField()


class ListedPriceStopsOutput(PriceStopsOutput):
    # Else the system enters no stops without the firm's own limit.
    market_paid = serializers.BooleanField()
    # None while the system itself would enter no stop: below the firm's own limit its word stands
    # alone, without advice from the grid fee.
    runs = RunsAtLowPricesOutput(allow_null=True)


class IncidentPage(serializers.Serializer[dict[str, Any]]):
    count = serializers.IntegerField()
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    can_propose = serializers.BooleanField()
    proposal_unavailable_reason = serializers.CharField(allow_null=True)
    in_service_dc_mw = serializers.FloatField(allow_null=True, required=False)
    other_in_service_dc_mw = serializers.DictField(
        child=serializers.FloatField(allow_null=True), required=False
    )
    price_stops = ListedPriceStopsOutput(required=False)
    results = IncidentListOutput(many=True)


def _price_stops(plant: Plant, now: datetime) -> dict[str, Any]:
    mode = chosen_mode(price_stop_setting(plant.pk))
    market_paid = market_pays(plant, plant_today(plant, now) + timedelta(days=1)) is True
    automatic = expects_stops(mode, market_paid)
    limit = mode.tl_per_mwh if isinstance(mode, Limit) else None
    return ListedPriceStopsOutput(
        {
            "automatic": automatic,
            "limit": limit,
            "market_paid": market_paid,
            "runs": price_stop_costs.runs_at_low_prices(plant, now)
            if automatic and limit is None
            else None,
        }
    ).data


class PriceStopsView(ScopedView[PlantIncident]):
    @extend_schema(request=PriceStopsInput, responses=PriceStopsOutput)
    def put(self, request: Request, **_kwargs: Any) -> Response:
        scope = self.scope()
        data = PriceStopsInput(data=request.data)
        data.is_valid(raise_exception=True)
        chosen = data.validated_data
        operations.set_price_stops(*scope, automatic=chosen["automatic"], own_limit=chosen["limit"])
        return Response(PriceStopsOutput(chosen).data)


class IncidentsView(ScopedView[PlantIncident]):
    serializer_class = IncidentOutput

    @extend_schema(
        operation_id="tenants_regions_plants_outages_list",
        parameters=[IncidentListQuery],
        responses=IncidentPage,
    )
    def get(self, request: Request, **_kwargs: Any) -> Response:
        plant = self.plant()
        authority = authorize(access_of(request._request), self.kwargs["tenant_id"])
        query = IncidentListQuery(data=request.query_params)
        query.is_valid(raise_exception=True)
        now = timezone.now()
        rows = (
            PlantIncident.objects.filter(plant=plant)
            # What the system took back itself was nobody's outage.
            .exclude(ONLY_SEEN | Q(automatic=True, cancelled_at__isnull=False))
            .select_related("created_by", "declared_configuration")
            .order_by("-starts_at", "-id")
        )
        listed: QuerySet[PlantIncident] | list[PlantIncident] = rows
        open_loss_states = None
        if query.validated_data["scope"] == "open_loss":
            listed, open_loss_states = ongoing_or_asked(plant, rows, now)
        page = cast(list[PlantIncident], self.paginate_queryset(listed))
        response = self.get_paginated_response(
            outage_rows(
                authority,
                plant,
                page,
                open_loss_states=open_loss_states,
                dbp_notices=_safe_dbp_notices(plant, page, now),
            )
        )
        response.data.update(outage_proposal(authority, plant))
        if query.validated_data.get("page", 1) == 1 and query.validated_data["scope"] == "all":
            in_service_dc_mw, other_in_service = _active_in_service(plant, now)
            response.data["in_service_dc_mw"] = in_service_dc_mw
            if other_in_service:
                response.data["other_in_service_dc_mw"] = other_in_service
            response.data["price_stops"] = _price_stops(plant, now)
        return response

    @extend_schema(
        request=IncidentCreate,
        responses={201: IncidentOutput, 409: IncidentConflict},
    )
    def post(self, request: Request, **_kwargs: Any) -> Response:
        scope = self.scope()
        data = IncidentCreate(data=request.data)
        data.is_valid(raise_exception=True)
        values = data.validated_data.copy()
        confirm = values.pop("confirm_large_update")
        first = {"starts_at": values.pop("starts_at"), "ends_at": values.pop("ends_at")}
        periods = [
            (period["starts_at"], period["ends_at"])
            for period in (first, *values.pop("further_periods"))
        ]
        stations = stated_stations(values)
        impacts: list[ForecastUpdateImpact] = []
        with with_stated_stations(*scope, stations, *periods[0]) as before_capacity:
            rows = operations.create_incidents(
                *scope,
                periods=periods,
                check_impact=impact_checker(
                    lambda plant, change, now: created_incidents_impact(
                        plant, change, now, before_capacity=before_capacity
                    ),
                    confirm_large_update=confirm,
                    holder=impacts,
                ),
                **values,
            )
        plant = self.plant()
        if not impacts:
            # A repeated request: its first answer may never have reached the person.
            impacts.append(created_incidents_impact(plant, rows, timezone.now()))
        return Response(
            IncidentOutput(rows[0], context=outage_receipts(plant, rows[0], impacts)).data,
            status=201,
        )


class IncidentView(ScopedView[PlantIncident]):
    serializer_class = IncidentOutput

    @extend_schema(request=IncidentUpdate, responses={200: IncidentOutput, 409: IncidentConflict})
    def put(self, request: Request, **kwargs: Any) -> Response:
        scope = self.scope()
        data = IncidentUpdate(data=request.data)
        data.is_valid(raise_exception=True)
        values = data.validated_data.copy()
        confirm = values.pop("confirm_large_update")
        stations = stated_stations(values)
        impacts: list[ForecastUpdateImpact] = []
        with (
            current_on_conflict(access_of(request._request), kwargs["tenant_id"]),
            with_stated_stations(
                *scope, stations, values["starts_at"], values["ends_at"]
            ) as before_capacity,
        ):
            row = operations.save_incident(
                *scope,
                incident_id=kwargs["incident_id"],
                check_impact=impact_checker(
                    lambda plant, change, now: incident_impact_for_write(
                        plant, change, now, before_capacity=before_capacity
                    ),
                    confirm_large_update=confirm,
                    holder=impacts,
                ),
                **values,
            )
        return Response(
            IncidentOutput(row, context=outage_receipts(self.plant(), row, impacts)).data
        )


class ResolveView(ScopedView[PlantIncident]):
    serializer_class = IncidentOutput

    @extend_schema(request=ResolveInput, responses={200: IncidentOutput, 409: IncidentConflict})
    def post(self, request: Request, **kwargs: Any) -> Response:
        scope = self.scope()
        data = ResolveInput(data=request.data)
        data.is_valid(raise_exception=True)
        values = data.validated_data.copy()
        confirm = values.pop("confirm_large_update")
        impacts: list[ForecastUpdateImpact] = []
        stations_back = values.pop("stations_back", None)
        panels_mw = values.pop("available_dc_mw", None)
        with current_on_conflict(access_of(request._request), kwargs["tenant_id"]):
            if stations_back is not None or panels_mw is not None:
                change = (
                    partial(operations.return_stations, stations_back=stations_back)
                    if panels_mw is None
                    else partial(operations.change_panels, available_dc_mw=panels_mw)
                )
                row = change(
                    *scope,
                    incident_id=kwargs["incident_id"],
                    check_impact=impact_checker(
                        incidents_impact_for_write, confirm_large_update=confirm, holder=impacts
                    ),
                    **values,
                )
            else:
                row = operations.finish_incident(
                    *scope,
                    incident_id=kwargs["incident_id"],
                    check_impact=impact_checker(
                        incident_impact_for_write, confirm_large_update=confirm, holder=impacts
                    ),
                    **values,
                )
        return Response(
            IncidentOutput(row, context=outage_receipts(self.plant(), row, impacts)).data
        )


class CancelView(ScopedView[PlantIncident]):
    serializer_class = IncidentOutput

    @extend_schema(request=CancelInput, responses={200: IncidentOutput, 409: IncidentConflict})
    def post(self, request: Request, **kwargs: Any) -> Response:
        scope = self.scope()
        data = CancelInput(data=request.data)
        data.is_valid(raise_exception=True)
        values = data.validated_data.copy()
        confirm = values.pop("confirm_large_update")
        impacts: list[ForecastUpdateImpact] = []
        with current_on_conflict(access_of(request._request), kwargs["tenant_id"]):
            row = operations.finish_incident(
                *scope,
                incident_id=kwargs["incident_id"],
                cancel=True,
                check_impact=impact_checker(
                    incident_impact_for_write, confirm_large_update=confirm, holder=impacts
                ),
                **values,
            )
        return Response(
            IncidentOutput(row, context=outage_receipts(self.plant(), row, impacts)).data
        )


class StillOpenView(ScopedView[PlantIncident]):
    serializer_class = StillOpenOutput

    @extend_schema(
        request=StillOpenInput,
        responses={200: StillOpenOutput, 409: IncidentConflict},
    )
    def post(self, request: Request, **kwargs: Any) -> Response:
        plant = self.plant()
        access = access_of(request._request)
        data = StillOpenInput(data=request.data)
        data.is_valid(raise_exception=True)
        values = data.validated_data.copy()
        # Our rule: "still out" answers our own question, changes no issued forecast and can be
        # taken back in the record, so it needs no second confirmation.
        confirm = values.pop("confirm_large_update") or values["ends_at"] is None
        impacts: list[ForecastUpdateImpact] = []
        with current_on_conflict(access, kwargs["tenant_id"]):
            recorded = operations.record_open_loss_answer(
                access,
                kwargs["tenant_id"],
                kwargs["region_id"],
                plant.pk,
                incident_id=kwargs["incident_id"],
                check_impact=impact_checker(
                    incident_impact_for_write, confirm_large_update=confirm, holder=impacts
                ),
                **values,
            )
        authority = authorize(access, kwargs["tenant_id"])
        return Response(
            outage_rows(
                authority,
                plant,
                [recorded.incident],
                open_loss_states={recorded.incident.pk: recorded.state},
                receipts=outage_receipts(plant, recorded.incident, impacts),
            )[0]
        )
