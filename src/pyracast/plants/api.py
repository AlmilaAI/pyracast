import logging
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from io import BytesIO
from math import ceil
from threading import Lock
from typing import Any, cast

from django.db.models import Model, Q, QuerySet
from django.http import FileResponse, HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.http import content_disposition_header
from django.utils.translation import gettext
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework.exceptions import Throttled
from rest_framework.generics import GenericAPIView
from rest_framework.negotiation import DefaultContentNegotiation
from rest_framework.request import Request
from rest_framework.response import Response

from pyracast.accounts.authorization import (
    WorkspaceAccess,
    access_of,
    authorize,
    is_workspace_administrator,
)
from pyracast.accounts.session_cookie import finish_with_session
from pyracast.api.errors import current_on_conflict
from pyracast.api.parsers import DecimalJSONParser
from pyracast.background.failures import limited_read
from pyracast.change_requests.queries import with_own_pending_requests
from pyracast.db import read_snapshot
from pyracast.epias import TIMEZONE
from pyracast.error_cost import Direction
from pyracast.incidents.evidence import (
    plant_incident_revisions,
    select_incidents_from_revisions,
    select_pinned_incidents_from_revisions,
)
from pyracast.incidents.models import IncidentRevision, IncidentStatus, PlantIncident
from pyracast.market_rules.catalog import RULES
from pyracast.market_rules.rates import day_rates as resolve_day_rates
from pyracast.market_rules.register import history as market_rule_history
from pyracast.market_rules.register import timeline as market_rule_timeline
from pyracast.metering.code_state import is_operator_hold
from pyracast.metering.market_calls import EpiasJobError, EpiasJobStatus
from pyracast.metering.market_price_models import MarketPrice, PriceSeries, SystemDirection
from pyracast.metering.models import EpiasConnection, OfficialScheduleJob
from pyracast.metering.official_schedules import (
    official_schedule_configured,
    official_schedule_hours,
    official_schedule_spans,
)
from pyracast.method_forecasts.assumed_state import assumed_state_payload, reduced_states
from pyracast.method_forecasts.capacity_save import (
    UNSET,
    revise_plant_declaration,
    save_capacity,
)
from pyracast.method_forecasts.forecast_update_scope import due_call_keys
from pyracast.method_forecasts.issue_basis import (
    forecast_basis_payload,
    forecast_basis_with_latest_production,
)
from pyracast.method_forecasts.other_figure import (
    safe_day_outages,
    safe_other_figure,
    safe_return_hour_states,
    safe_return_hours_available,
)
from pyracast.method_forecasts.outlook_readings import outlook_readings
from pyracast.method_forecasts.readiness import plants_notices, with_readiness
from pyracast.method_forecasts.refresh_status import day_refresh_state
from pyracast.notifications.forecast_export import (
    forecast_return_hour_trial,
    forecast_workbook,
)
from pyracast.outreach.last_mail import last_mail_line
from pyracast.plants import operations, snow_clearing
from pyracast.plants.capacity import CapacityConflictError, local_day
from pyracast.plants.comparison_workbook import (
    comparison_filename,
    comparison_workbook,
)
from pyracast.plants.error_cost_month import (
    DayRatesLookup,
    ErrorCostDayRates,
    MarketHourPrice,
    OutageHistory,
    OutageRecord,
    PlanPublicationEvidence,
    UsedRule,
    error_cost_payload,
    plant_month_error_cost,
)
from pyracast.plants.error_cost_workbook import error_cost_filename, error_cost_workbook
from pyracast.plants.history import plant_outlook
from pyracast.plants.models import Plant
from pyracast.plants.performance import comparison_payload, plant_production_comparison
from pyracast.plants.plan_source import OfficialPlanRead
from pyracast.plants.plant_days import plant_days
from pyracast.plants.plant_export import ExportMarketCode, ExportOutage, plant_export_data
from pyracast.plants.plant_export_workbook import (
    plant_export_filename,
    write_plant_export_workbook,
)
from pyracast.plants.production import production_history
from pyracast.plants.production_changes import (
    ProductionChange,
    change_production,
    preview_production_changes,
)
from pyracast.plants.regime import RegimeConflictError, save_regime
from pyracast.plants.regime_api import RegimeOperationInput
from pyracast.plants.registration import register_plant
from pyracast.plants.serializers import (
    CapacityOperationInput,
    ErrorCostOutput,
    ErrorCostQuery,
    ObservationImportOutput,
    PerformanceOutput,
    PerformanceQuery,
    PlantConflict,
    PlantDaysOutput,
    PlantExportQuery,
    PlantForecastExportQuery,
    PlantForecastIntervalInput,
    PlantForecastOutput,
    PlantForecastQuery,
    PlantOutput,
    PlantRegistrationInput,
    PlantReturnHoursQuery,
    PlantRevisionInput,
    ProductionChangesPreviewInput,
    ProductionChangesPreviewOutput,
    ProductionCommitInput,
    ProductionHistoryOutput,
    ProductionQuery,
    ReturnHoursEnvelopeOutput,
    SnowClearingInput,
    SnowClearingOutput,
)
from pyracast.plants.site_api import propose_registration_eic
from pyracast.regions.models import Region
from pyracast.update_clock import morning_of
from pyracast.xlsx import XLSX_MIME

OFFICIAL_PLAN_READ = OfficialPlanRead(
    official_schedule_configured, official_schedule_hours, official_schedule_spans
)


def _read_market_prices(start: datetime, end: datetime) -> dict[datetime, MarketHourPrice]:
    ptf_by_hour: dict[datetime, Decimal] = {}
    smf_by_hour: dict[datetime, Decimal] = {}
    for row in (
        MarketPrice.objects.filter(
            series__in=(PriceSeries.DAY_AHEAD, PriceSeries.SYSTEM_MARGINAL),
            starts_at__gte=start,
            starts_at__lt=end,
        )
        .order_by("series", "starts_at", "-publication")
        .distinct("series", "starts_at")
    ):
        hour = row.starts_at.astimezone(UTC)
        if row.series == PriceSeries.DAY_AHEAD:
            ptf_by_hour[hour] = row.price
        else:
            smf_by_hour[hour] = row.price
    directions = {
        row.starts_at.astimezone(UTC): Direction(row.direction)
        for row in SystemDirection.objects.filter(starts_at__gte=start, starts_at__lt=end)
        .order_by("starts_at", "-publication")
        .distinct("starts_at")
    }
    hours = set(ptf_by_hour) | set(smf_by_hour) | set(directions)
    return {
        hour: MarketHourPrice(
            day_ahead=ptf_by_hour.get(hour),
            balancing=smf_by_hour.get(hour),
            direction=directions.get(hour),
        )
        for hour in hours
    }


def _read_day_rates() -> DayRatesLookup:
    lines = market_rule_timeline(market_rule_history())
    cache: dict[date, ErrorCostDayRates] = {}

    def lookup(day: date) -> ErrorCostDayRates:
        if day not in cache:
            resolved = resolve_day_rates(lines, day)
            used_rules = tuple(
                UsedRule(
                    code=code,
                    title=gettext(RULES[code].title),
                    unit=RULES[code].unit,
                    value=value,
                    first_day=entry.decision.first_day,
                    decision_id=entry.decision.pk,
                    decision_title=entry.decision.title,
                    article=entry.decision.article,
                    gazette_url=entry.decision.gazette_url,
                    is_final=entry.decision.is_final,
                )
                for code, entry in resolved.used_entries.items()
                if code in RULES and (value := entry.values.get(code)) is not None
            )
            cache[day] = ErrorCostDayRates(
                quarter_hour=resolved.quarter_hour,
                formula=resolved.formula,
                imbalance_terms=resolved.imbalance_terms,
                deviation_terms=resolved.deviation_terms,
                many_faults_threshold=resolved.many_faults_threshold,
                many_faults_coefficient=resolved.many_faults_coefficient,
                used_rules=used_rules,
            )
        return cache[day]

    return lookup


class _RevisionOutageHistory:
    def __init__(self, revisions: Mapping[int, tuple[IncidentRevision, ...]]) -> None:
        self._revisions = revisions
        self._by_id = {rev.pk: rev for rows in revisions.values() for rev in rows}

    def active_in(
        self, start: datetime, end: datetime, known_at: datetime
    ) -> tuple[OutageRecord, ...]:
        return tuple(
            OutageRecord(
                kind=item.kind,
                effect=item.effect.value,
                stations_out=item.stations_out,
                available_dc_mw=item.available_dc_mw,
                grid_limit_mw=item.grid_limit_mw,
            )
            for item in select_incidents_from_revisions(self._revisions, start, end, known_at)
        )

    def pinned_in(
        self, start: datetime, end: datetime, revision_ids: Sequence[int]
    ) -> tuple[OutageRecord, ...]:
        return tuple(
            OutageRecord(
                kind=item.kind,
                effect=item.effect.value,
                stations_out=item.stations_out,
                available_dc_mw=item.available_dc_mw,
                grid_limit_mw=item.grid_limit_mw,
            )
            for item in select_pinned_incidents_from_revisions(
                self._by_id, revision_ids, start, end
            )
        )


def _read_outage_history(plant_id: int, known_at: datetime) -> OutageHistory:
    return _RevisionOutageHistory(plant_incident_revisions(plant_id, known_at))


def _read_plan_publication(
    plant: Plant, start_day: date, end_day: date, known_by: datetime
) -> PlanPublicationEvidence:
    window_start = datetime.combine(start_day, time(), TIMEZONE).astimezone(UTC)
    window_end = datetime.combine(end_day + timedelta(days=1), time(), TIMEZONE).astimezone(UTC)
    any_published = bool(
        official_schedule_hours(plant, window_start, window_end, known_by=known_by)
    )
    unpublished_days = frozenset(
        OfficialScheduleJob.objects.filter(
            mapping__plant_id=plant.pk,
            target_date__range=(start_day, end_day),
            status=EpiasJobStatus.AWAITING_PUBLICATION,
            last_error=EpiasJobError.UNPUBLISHED_DATA,
        ).values_list("target_date", flat=True)
    )
    return PlanPublicationEvidence(any_published, unpublished_days)


class ScopedView[ModelT: Model](GenericAPIView[ModelT]):
    def plant_queryset(self) -> QuerySet[Plant]:
        region = get_object_or_404(
            Region.objects.active(),
            pk=self.kwargs["region_id"],
            tenant_id=self.kwargs["tenant_id"],
        )
        return (
            Plant.objects.filter(region=region)
            .select_related("current_configuration", "submission", "region")
            .order_by("id")
        )

    def plant(self) -> Plant:
        return get_object_or_404(self.plant_queryset(), pk=self.kwargs["plant_id"])

    def scope(self) -> tuple[WorkspaceAccess, int, int, int]:
        plant = self.plant()
        return (
            access_of(self.request._request),
            self.kwargs["tenant_id"],
            self.kwargs["region_id"],
            plant.pk,
        )

    def heavy_read_scope(self) -> tuple[WorkspaceAccess, int, int, int]:
        """The scope of a read that takes seconds; ends the request's use of the session, so that
        the person's other requests run beside it."""
        scope = self.scope()
        finish_with_session(self.request._request)
        return scope


class PlantsView(ScopedView[Plant]):
    serializer_class = PlantOutput

    def get_queryset(self) -> QuerySet[Plant]:
        return self.plant_queryset()

    @extend_schema(responses=PlantOutput(many=True))
    def get(self, request: Request, **_kwargs: Any) -> Response:
        now = timezone.now()
        page = cast(list[Plant], self.paginate_queryset(with_readiness(self.get_queryset(), now)))
        reasons = plants_notices(page, now=now)
        return self.get_paginated_response(
            PlantOutput(
                page,
                many=True,
                context={
                    "forecast_reasons": reasons,
                    "include_regime_warnings": is_workspace_administrator(request._request),
                },
            ).data
        )

    @extend_schema(request=PlantRegistrationInput, responses={201: PlantOutput})
    def post(self, request: Request, **kwargs: Any) -> Response:
        self.get_queryset()
        data = PlantRegistrationInput(data=request.data)
        data.is_valid(raise_exception=True)
        access = access_of(request._request)
        plant = register_plant(
            access,
            kwargs["tenant_id"],
            data.registration_answers(),
            region_id=kwargs["region_id"],
            on_plant_created=propose_registration_eic(access, kwargs["tenant_id"]),
        )
        return Response(PlantOutput(plant).data, status=201)


class PlantView(ScopedView[Plant]):
    serializer_class = PlantOutput

    @extend_schema(request=PlantRevisionInput, responses={200: PlantOutput, 409: PlantConflict})
    def put(self, request: Request, **_kwargs: Any) -> Response:
        scope = self.scope()
        data = PlantRevisionInput(data=request.data)
        data.is_valid(raise_exception=True)
        with current_on_conflict(
            operations.StaleParametersError, lambda stale: PlantOutput(stale.current).data
        ):
            validated = data.validated_data
            plant = revise_plant_declaration(
                *scope,
                data.parameters(),
                expected_revision=validated["expected_revision"],
                mounting_type=validated.get("mounting_type", UNSET),
                inverter_capacity_mw=validated.get("inverter_capacity_mw", UNSET),
            ).plant
        return Response(PlantOutput(plant).data)


class SnowClearingView(ScopedView[Plant]):
    @extend_schema(responses=SnowClearingOutput)
    def get(self, request: Request, **_kwargs: Any) -> Response:
        with read_snapshot():
            details = snow_clearing.clearing_details(self.plant())
        return Response(SnowClearingOutput(details).data)

    @extend_schema(request=SnowClearingInput, responses=SnowClearingOutput)
    def put(self, request: Request, **_kwargs: Any) -> Response:
        scope = self.scope()
        data = SnowClearingInput(data=request.data)
        data.is_valid(raise_exception=True)
        details = snow_clearing.set_snow_clearing(*scope, **data.validated_data)
        return Response(SnowClearingOutput(details).data)


class PlantForecastIntervalView(ScopedView[Plant]):
    serializer_class = PlantOutput

    @extend_schema(request=PlantForecastIntervalInput, responses=PlantOutput)
    def put(self, request: Request, **_kwargs: Any) -> Response:
        scope = self.scope()
        data = PlantForecastIntervalInput(data=request.data)
        data.is_valid(raise_exception=True)
        plant = operations.set_plant_forecast_interval(
            *scope, data.validated_data["forecast_interval_minutes"]
        )
        return Response(PlantOutput(plant).data)


class CapacityView(ScopedView[Plant]):
    serializer_class = PlantOutput

    @extend_schema(request=CapacityOperationInput, responses={200: PlantOutput, 409: PlantConflict})
    def post(self, request: Request, **_kwargs: Any) -> Response:
        scope = self.scope()
        data = CapacityOperationInput(data=request.data)
        data.is_valid(raise_exception=True)
        with current_on_conflict(
            CapacityConflictError, lambda stale: PlantOutput(stale.current).data
        ):
            plant = save_capacity(*scope, data.validated_data["revision"], data.change())
        return Response(PlantOutput(plant).data)


class RegimeView(ScopedView[Plant]):
    serializer_class = PlantOutput

    @extend_schema(request=RegimeOperationInput, responses={200: PlantOutput, 409: PlantConflict})
    def post(self, request: Request, **_kwargs: Any) -> Response:
        scope = self.scope()
        data = RegimeOperationInput(data=request.data)
        data.is_valid(raise_exception=True)
        with current_on_conflict(
            RegimeConflictError, lambda stale: PlantOutput(stale.current).data
        ):
            plant = save_regime(*scope, data.validated_data["revision"], data.change())
        return Response(PlantOutput(plant).data)


class ProductionView(ScopedView[Plant]):
    @extend_schema(parameters=[ProductionQuery], responses=ProductionHistoryOutput)
    def get(self, request: Request, **_kwargs: Any) -> Response:
        plant = self.plant()
        data = ProductionQuery(data=request.query_params)
        data.is_valid(raise_exception=True)
        authority = authorize(access_of(request._request), self.kwargs["tenant_id"])
        result = with_own_pending_requests(
            authority,
            plant.pk,
            production_history(plant, authority=authority, **data.validated_data),
        )
        return Response(ProductionHistoryOutput(result).data)


class ProductionChangesView(ScopedView[Plant]):
    parser_classes = (DecimalJSONParser,)

    @extend_schema(request=ProductionCommitInput, responses=ObservationImportOutput)
    def post(self, request: Request, **_kwargs: Any) -> Response:
        scope = self.scope()
        data = ProductionCommitInput(data=request.data)
        data.is_valid(raise_exception=True)
        values = data.validated_data
        result = change_production(
            *scope,
            configuration_id=values["configuration_id"],
            unit=values["unit"],
            changes=[ProductionChange(**row) for row in values["changes"]],
            confirm_implausible=values["confirm_implausible"],
        )
        return Response(result)


class ProductionChangesPreviewView(ScopedView[Plant]):
    parser_classes = (DecimalJSONParser,)

    @extend_schema(request=ProductionChangesPreviewInput, responses=ProductionChangesPreviewOutput)
    def post(self, request: Request, **_kwargs: Any) -> Response:
        scope = self.scope()
        data = ProductionChangesPreviewInput(data=request.data)
        data.is_valid(raise_exception=True)
        values = data.validated_data
        result = preview_production_changes(
            *scope,
            configuration_id=values["configuration_id"],
            unit=values["unit"],
            changes=[ProductionChange(**row) for row in values["changes"]],
        )
        return Response(ProductionChangesPreviewOutput(result).data)


class PerformanceView(ScopedView[Plant]):
    @extend_schema(parameters=[PerformanceQuery], responses=PerformanceOutput)
    def get(self, request: Request, **_kwargs: Any) -> Response:
        scope = self.heavy_read_scope()
        data = PerformanceQuery(data=request.query_params)
        data.is_valid(raise_exception=True)
        result = plant_production_comparison(
            *scope,
            official_plan_read=OFFICIAL_PLAN_READ,
            pending_calls=due_call_keys,
            reduced_states=reduced_states,
            **data.validated_data,
        )
        return Response(PerformanceOutput(comparison_payload(result)).data)


class WorkbookNegotiation(DefaultContentNegotiation):
    def get_accept_list(self, request: Request) -> list[str]:
        # The file is an HttpResponse. DRF renders validation and access errors as JSON.
        return [
            "application/json" if media_type.partition(";")[0].strip() == XLSX_MIME else media_type
            for media_type in super().get_accept_list(request)
        ]


class PerformanceExportView(ScopedView[Plant]):
    content_negotiation_class = WorkbookNegotiation

    @extend_schema(parameters=[PerformanceQuery], responses={(200, XLSX_MIME): OpenApiTypes.BINARY})
    def get(self, request: Request, **_kwargs: Any) -> HttpResponse:
        scope = self.heavy_read_scope()
        query = PerformanceQuery(data=request.query_params)
        query.is_valid(raise_exception=True)
        result = plant_production_comparison(
            *scope,
            official_plan_read=OFFICIAL_PLAN_READ,
            pending_calls=due_call_keys,
            **query.validated_data,
        )
        return HttpResponse(
            comparison_workbook(result),
            content_type=XLSX_MIME,
            headers={
                "Content-Disposition": content_disposition_header(
                    True, comparison_filename(result)
                ),
                "Cache-Control": "private, no-store",
            },
        )


class ErrorCostView(ScopedView[Plant]):
    @extend_schema(parameters=[ErrorCostQuery], responses=ErrorCostOutput)
    def get(self, request: Request, **_kwargs: Any) -> Response:
        scope = self.heavy_read_scope()
        query = ErrorCostQuery(data=request.query_params)
        query.is_valid(raise_exception=True)
        result = plant_month_error_cost(
            *scope,
            month=query.validated_data.get("month"),
            official_plan_read=OFFICIAL_PLAN_READ,
            pending_calls=due_call_keys,
            market_prices_read=_read_market_prices,
            day_rates_read=_read_day_rates,
            outage_history_read=_read_outage_history,
            plan_publication_read=_read_plan_publication,
        )
        return Response(ErrorCostOutput(error_cost_payload(result)).data)


class ErrorCostExportView(ScopedView[Plant]):
    content_negotiation_class = WorkbookNegotiation

    @extend_schema(parameters=[ErrorCostQuery], responses={(200, XLSX_MIME): OpenApiTypes.BINARY})
    def get(self, request: Request, **_kwargs: Any) -> HttpResponse:
        scope = self.heavy_read_scope()
        query = ErrorCostQuery(data=request.query_params)
        query.is_valid(raise_exception=True)
        result = plant_month_error_cost(
            *scope,
            month=query.validated_data.get("month"),
            official_plan_read=OFFICIAL_PLAN_READ,
            pending_calls=due_call_keys,
            market_prices_read=_read_market_prices,
            day_rates_read=_read_day_rates,
            outage_history_read=_read_outage_history,
            plan_publication_read=_read_plan_publication,
        )
        return HttpResponse(
            error_cost_workbook(result),
            content_type=XLSX_MIME,
            headers={
                "Content-Disposition": content_disposition_header(
                    True, error_cost_filename(result)
                ),
                "Cache-Control": "private, no-store",
            },
        )


logger = logging.getLogger(__name__)

LAST_MAIL_LIMIT = timedelta(seconds=1)


def _last_mail(region_id: int, zone: str) -> dict[str, str] | None:
    """The page is complete without it."""
    line = limited_read(
        lambda: last_mail_line(region_id, local_day(timezone.now(), zone)),
        None,
        limit=LAST_MAIL_LIMIT,
        logger=logger,
        event="last_mail_day_read_failed",
        region_id=region_id,
    )
    return line.as_dict() if line else None


class PlantForecastView(ScopedView[Plant]):
    @extend_schema(parameters=[PlantForecastQuery], responses=PlantForecastOutput)
    def get(self, request: Request, **_kwargs: Any) -> Response:
        scope = self.scope()
        data = PlantForecastQuery(data=request.query_params)
        data.is_valid(raise_exception=True)
        values = data.validated_data
        result = plant_outlook(
            *scope,
            assumed_state=assumed_state_payload,
            other_figure=safe_other_figure,
            return_hours_available=safe_return_hours_available,
            day_outages=safe_day_outages,
            forecast_basis=forecast_basis_payload,
            readings=outlook_readings,
            pending_calls=due_call_keys,
            official_plan_read=OFFICIAL_PLAN_READ,
            refresh_state=lambda plant, day, at: day_refresh_state(plant, day, morning_of(at), at),
            target_date=values["date"],
            resolution_minutes=values.get("resolution_minutes"),
            forecast_id=values.get("forecast_id"),
            mode=values.get("selection_mode", "auto"),
            as_issued=values["as_issued"],
        )
        result["last_mail"] = _last_mail(
            cast(int, result["region_id"]), cast(str, result["timezone"])
        )
        response = Response(PlantForecastOutput(result).data)
        update = cast(dict[str, Any], result["forecast_update"])
        if retry_at := update.get("retry_at"):
            response["Retry-After"] = max(0, ceil((retry_at - timezone.now()).total_seconds()))
        return response


class PlantForecastReturnHoursView(ScopedView[Plant]):
    @extend_schema(
        parameters=[PlantReturnHoursQuery],
        responses={
            200: ReturnHoursEnvelopeOutput,
            409: {"$ref": "#/components/schemas/Error"},
        },
    )
    def get(self, request: Request, **_kwargs: Any) -> Response:
        scope = self.scope()
        data = PlantReturnHoursQuery(data=request.query_params)
        data.is_valid(raise_exception=True)
        values = data.validated_data
        result = plant_outlook(
            *scope,
            other_figure=safe_other_figure,
            return_hours=safe_return_hour_states,
            include_export_details=True,
            expected_stamp=values.get("expected_stamp"),
            pending_calls=due_call_keys,
            official_plan_read=OFFICIAL_PLAN_READ,
            target_date=values["date"],
            resolution_minutes=values.get("resolution_minutes"),
            forecast_id=values.get("forecast_id"),
            mode=values.get("selection_mode", "auto"),
            as_issued=values["as_issued"],
        )
        trial = forecast_return_hour_trial(
            result, values.get("return_at"), getattr(request, "LANGUAGE_CODE", "en") or "en"
        )
        return Response(
            ReturnHoursEnvelopeOutput(
                {"figure_stamp": result.get("figure_stamp"), "trial": trial}
            ).data
        )


class PlantForecastExportView(ScopedView[Plant]):
    content_negotiation_class = WorkbookNegotiation

    @extend_schema(
        parameters=[PlantForecastExportQuery],
        responses={
            (200, XLSX_MIME): OpenApiTypes.BINARY,
            409: {"$ref": "#/components/schemas/Error"},
        },
    )
    def get(self, request: Request, **_kwargs: Any) -> HttpResponse:
        scope = self.scope()
        data = PlantForecastExportQuery(data=request.query_params)
        data.is_valid(raise_exception=True)
        values = data.validated_data
        result = plant_outlook(
            *scope,
            assumed_state=assumed_state_payload,
            other_figure=safe_other_figure,
            return_hours=safe_return_hour_states,
            day_outages=safe_day_outages,
            include_export_details=True,
            expected_stamp=values.get("expected_stamp"),
            pending_calls=due_call_keys,
            official_plan_read=OFFICIAL_PLAN_READ,
            target_date=values["date"],
            resolution_minutes=values.get("resolution_minutes"),
            forecast_id=values.get("forecast_id"),
            mode=values.get("selection_mode", "auto"),
            as_issued=values["as_issued"],
        )
        content, filename = forecast_workbook(result)
        return HttpResponse(
            content,
            content_type=XLSX_MIME,
            headers={
                "Content-Disposition": content_disposition_header(True, filename),
                "Cache-Control": "private, no-store",
            },
        )


# One days read at a time leaves the process's other thread (deploy/gunicorn_conf.py) to the rest.
_days_read = Lock()
DAYS_READ_RETRY_SECONDS = 5


# One plant export at a time leaves the process's other thread (deploy/gunicorn_conf.py) free.
_plant_export = Lock()
PLANT_EXPORT_RETRY_SECONDS = 5


def _incident_status(row: PlantIncident, now: datetime) -> str:
    if row.cancelled_at is not None:
        return IncidentStatus.CANCELLED
    if row.ends_at is not None and row.ends_at <= now:
        return IncidentStatus.RESOLVED
    if row.starts_at > now:
        return IncidentStatus.PLANNED
    return IncidentStatus.ACTIVE


def _export_outages(
    plant_id: int,
    start_utc: datetime | None,
    end_utc: datetime | None,
    now: datetime,
) -> tuple[ExportOutage, ...]:
    rows = PlantIncident.objects.filter(plant_id=plant_id)
    if start_utc is not None and end_utc is not None:
        rows = rows.filter(starts_at__lt=end_utc).filter(
            Q(ends_at__isnull=True) | Q(ends_at__gt=start_utc)
        )
    return tuple(
        ExportOutage(
            title=row.title,
            kind=row.kind,
            status=_incident_status(row, now),
            starts_at=row.starts_at,
            ends_at=row.ends_at,
            effect=row.effect,
            stations_out=tuple(row.stations_out),
            available_dc_mw=row.available_dc_mw,
            grid_limit_mw=row.grid_limit_mw,
            notes=row.notes,
        )
        for row in rows.order_by("starts_at", "pk")
    )


def _export_market_code(plant: Plant) -> ExportMarketCode | None:
    try:
        connection = plant.epiasconnection
    except EpiasConnection.DoesNotExist:
        return None
    if not connection.enabled and not is_operator_hold(connection):
        return None
    return ExportMarketCode(code=connection.eic, registered_name=connection.name)


class PlantExportView(ScopedView[Plant]):
    content_negotiation_class = WorkbookNegotiation

    @extend_schema(parameters=[PlantExportQuery], responses={(200, XLSX_MIME): OpenApiTypes.BINARY})
    def get(self, request: Request, **_kwargs: Any) -> FileResponse:
        if not _plant_export.acquire(blocking=False):
            raise Throttled(wait=PLANT_EXPORT_RETRY_SECONDS)
        output = BytesIO()
        try:
            scope = self.heavy_read_scope()
            query = PlantExportQuery(data=request.query_params)
            query.is_valid(raise_exception=True)
            result = plant_export_data(
                *scope,
                official_plan_read=OFFICIAL_PLAN_READ,
                pending_calls=due_call_keys,
                outages_reader=_export_outages,
                market_code_reader=_export_market_code,
                **query.validated_data,
            )
            write_plant_export_workbook(result, output)
            output.seek(0)
        finally:
            _plant_export.release()
        response = FileResponse(
            output,
            as_attachment=True,
            filename=plant_export_filename(result),
            content_type=XLSX_MIME,
        )
        response["Cache-Control"] = "private, no-store"
        return response


class PlantDaysView(ScopedView[Plant]):
    @extend_schema(responses=PlantDaysOutput)
    def get(self, _request: Request, **_kwargs: Any) -> Response:
        if not _days_read.acquire(blocking=False):
            raise Throttled(wait=DAYS_READ_RETRY_SECONDS)
        try:
            data = PlantDaysOutput(
                plant_days(
                    *self.heavy_read_scope(),
                    day_outages=safe_day_outages,
                    assumed_state=assumed_state_payload,
                    forecast_basis=forecast_basis_with_latest_production(),
                    other_figure=safe_other_figure,
                    pending_calls=due_call_keys,
                    official_plan_read=OFFICIAL_PLAN_READ,
                )
            ).data
        finally:
            _days_read.release()
        return Response(data)
