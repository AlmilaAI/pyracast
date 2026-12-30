# ruff: noqa: RUF001
"""Authorized application entry points for Evidence and CFO Trial Approval packs."""

from calendar import monthrange
from datetime import date, datetime, timedelta
from decimal import Decimal

from django.db import OperationalError
from django.http import Http404
from django.utils import timezone

from pyracast.accounts.authorization import (
    Member,
    Platform,
    WorkspaceAccess,
    authorize,
    platform_actor,
)
from pyracast.accounts.models import WorkspaceRole
from pyracast.db import limited_savepoint, no_query_after, read_snapshot
from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.errors import DomainError, ErrorCode, ForbiddenError
from pyracast.method_forecasts.deleted_days import days_without_their_forecast
from pyracast.outreach.pack_copy import format_refusal_message, format_tr_period
from pyracast.outreach.pack_costs import evaluate_paired_costs
from pyracast.outreach.pack_evidence import plant_supported_for_packs, read_period_snapshot
from pyracast.outreach.pack_guardrails import (
    default_settled_month,
    evaluate_evidence_guardrails,
    settlement_calendar,
    validate_period,
)
from pyracast.outreach.pack_metrics import (
    compute_breakeven,
    compute_coverage,
    compute_paired_mae,
    compute_trial_mae,
    evidence_verdict,
    rank_days_and_hours,
    validate_annual_price,
    worst_trial_day,
)
from pyracast.outreach.pack_types import (
    EvidencePack,
    EvidenceRequest,
    PackKind,
    PackRefusal,
    PackRefusalCode,
    PackRefused,
    PackScope,
    TrialPack,
    TrialRequest,
    TrialRunSummary,
)
from pyracast.plants.capacity import plant_capacity, with_latest_capacity
from pyracast.plants.models import Plant
from pyracast.plants.regime import plant_regime, with_latest_regime

READ_LIMIT = timedelta(seconds=15)


def _resolve_period(
    *,
    month: str | None,
    first_day: date | None,
    last_day: date | None,
    today: date,
) -> tuple[date, date] | PackRefusal:
    if month is not None:
        if first_day is not None or last_day is not None:
            return PackRefusal(
                PackRefusalCode.INVALID_PERIOD,
                format_refusal_message(PackRefusalCode.INVALID_PERIOD),
            )
        parts = month.split("-")
        if len(parts) != 2 or len(parts[0]) != 4 or len(parts[1]) != 2:
            return PackRefusal(
                PackRefusalCode.INVALID_PERIOD,
                format_refusal_message(PackRefusalCode.INVALID_PERIOD),
            )
        try:
            year, month_num = int(parts[0]), int(parts[1])
            start = date(year, month_num, 1)
        except ValueError:
            return PackRefusal(
                PackRefusalCode.INVALID_PERIOD,
                format_refusal_message(PackRefusalCode.INVALID_PERIOD),
            )
        end = date(year, month_num, monthrange(year, month_num)[1])
    elif first_day is not None or last_day is not None:
        if first_day is None or last_day is None:
            return PackRefusal(
                PackRefusalCode.INVALID_PERIOD,
                format_refusal_message(PackRefusalCode.INVALID_PERIOD),
            )
        start, end = first_day, last_day
    else:
        resolved = default_settled_month(today)
        if isinstance(resolved, PackRefusal):
            return resolved
        start, end = resolved

    invalid = validate_period(start, end, today)
    return invalid if invalid is not None else (start, end)


def _load_scoped_plant(scope: PackScope) -> Plant:
    qs = with_latest_regime(
        with_latest_capacity(
            Plant.objects.active().select_related("region__tenant", "current_configuration")
        )
    )
    filters: dict[str, int] = {"pk": scope.plant_id, "region__tenant_id": scope.tenant_id}
    if scope.region_id is not None:
        filters["region_id"] = scope.region_id
    plant = qs.filter(**filters).first()
    if plant is None:
        raise Http404("Plant not found in scope.")
    return plant


def _refused(
    kind: PackKind,
    plant: Plant,
    first_day: date | None,
    last_day: date | None,
    now: datetime,
    refusals: tuple[PackRefusal, ...],
) -> PackRefused:
    return PackRefused(
        kind=kind,
        tenant_id=plant.region.tenant_id,
        plant_id=plant.pk,
        plant_name=plant.name,
        first_day=first_day,
        last_day=last_day,
        generated_at=now,
        refusals=refusals,
    )


def _deleted_days(plant: Plant, first_day: date, last_day: date) -> tuple[PackRefusal, ...]:
    """What is left of a period would count better than the period was."""
    if not days_without_their_forecast(plant.pk, first_day, last_day):
        return ()
    code = PackRefusalCode.DELETED_DAYS
    return (PackRefusal(code, format_refusal_message(code)),)


def _authorize_evidence(access: WorkspaceAccess) -> None:
    if not isinstance(access, Platform):
        raise ForbiddenError(ErrorCode.PLATFORM_ADMIN_REQUIRED)
    platform_actor(access)


def _authorize_trial(access: WorkspaceAccess, tenant_id: int) -> bool:
    """Return True for Platform access, False for non-internal workspace admin; refuse all else."""
    if isinstance(access, Platform):
        platform_actor(access)
        return True
    if isinstance(access, Member):
        authorize(access, tenant_id, role=WorkspaceRole.ADMIN)
        return False
    raise ForbiddenError(ErrorCode.PERMISSION_DENIED)


def build_evidence_pack(
    access: WorkspaceAccess,
    scope: PackScope,
    request: EvidenceRequest,
    *,
    now: datetime | None = None,
) -> EvidencePack | PackRefused:
    """Build a verified 1-page pre-call Evidence Pack (platform super-admin ONLY)."""
    _authorize_evidence(access)
    moment = now or timezone.now()
    today = moment.astimezone(MARKET_ZONE).date()

    try:
        with read_snapshot(), limited_savepoint(READ_LIMIT), no_query_after(READ_LIMIT):
            plant = _load_scoped_plant(scope)
            period = _resolve_period(
                month=request.month,
                first_day=request.first_day,
                last_day=request.last_day,
                today=today,
            )
            if isinstance(period, PackRefusal):
                return _refused(
                    PackKind.EVIDENCE, plant, request.first_day, request.last_day, moment, (period,)
                )
            first_day, last_day = period
            cal = settlement_calendar(last_day)
            if isinstance(cal, PackRefusal):
                return _refused(PackKind.EVIDENCE, plant, first_day, last_day, moment, (cal,))
            if deleted := _deleted_days(plant, first_day, last_day):
                return _refused(PackKind.EVIDENCE, plant, first_day, last_day, moment, deleted)

            days = [
                first_day + timedelta(days=offset)
                for offset in range((last_day - first_day).days + 1)
            ]
            loaded_regime = plant_regime(plant)
            regime_rows = () if loaded_regime is None else loaded_regime[1]
            _, capacity_rows = plant_capacity(plant)
            supported, capacity_known = plant_supported_for_packs(
                plant, days, regime_rows, capacity_rows
            )
            pre_refusals: list[PackRefusal] = []
            if not supported:
                pre_refusals.append(
                    PackRefusal(
                        PackRefusalCode.UNSUPPORTED_PLANT,
                        format_refusal_message(PackRefusalCode.UNSUPPORTED_PLANT),
                    )
                )
            if not capacity_known:
                pre_refusals.append(
                    PackRefusal(
                        PackRefusalCode.CAPACITY_UNKNOWN,
                        format_refusal_message(PackRefusalCode.CAPACITY_UNKNOWN),
                    )
                )
            if pre_refusals:
                return _refused(
                    PackKind.EVIDENCE, plant, first_day, last_day, moment, tuple(pre_refusals)
                )

            configuration = plant.current_configuration
            assert configuration is not None  # noqa: S101 -- guaranteed by plant_supported_for_packs.
            snapshot = read_period_snapshot(
                plant,
                configuration,
                first_day=first_day,
                last_day=last_day,
                now=moment,
                settlement=cal,
                allow_provisional=request.allow_provisional,
                require_plan=True,
                final_confirmation_ref=request.final_confirmation_ref,
            )
            refusals = evaluate_evidence_guardrails(
                period_days=len(days),
                hours=snapshot.hours,
                meter_status=snapshot.provenance.meter_status,
                allow_provisional=request.allow_provisional,
                has_settlement_readings=snapshot.has_settlement_readings,
                has_provisional_readings=snapshot.has_provisional_readings,
                rechecked_after_review=snapshot.provenance.rechecked_after_review,
                review_reached=today >= cal.review_on,
                has_any_plan=snapshot.has_any_plan,
                has_any_live_on_time=snapshot.has_any_live_on_time,
                clock_shifted=snapshot.clock_shifted,
                clock_verified=snapshot.clock_verified,
                undeclared_proven_stops=snapshot.undeclared_proven_stops,
                unverified_zero_runs=snapshot.unverified_zero_runs,
            )
            if refusals:
                return _refused(PackKind.EVIDENCE, plant, first_day, last_day, moment, refusals)

            coverage = compute_coverage(snapshot.hours, period_days=len(days))
            forecast_mae, kgup_mae, mae_lead = compute_paired_mae(snapshot.hours)
            strongest, worst_days, worst_hours = rank_days_and_hours(snapshot.hours)
            costs = evaluate_paired_costs(
                snapshot.hours,
                timezone_name=plant.region.timezone,
                first_day=first_day,
                last_day=last_day,
                regime_rows=snapshot.regime_rows,
                capacity_rows=snapshot.capacity_rows,
            )
            return EvidencePack(
                tenant_id=plant.region.tenant_id,
                workspace_name=plant.region.tenant.name,
                region_id=plant.region_id,
                plant_id=plant.pk,
                plant_name=plant.name,
                is_internal=plant.region.tenant.is_internal,
                first_day=first_day,
                last_day=last_day,
                generated_at=moment,
                settlement=cal,
                provenance=snapshot.provenance,
                coverage=coverage,
                forecast_mae_mwh=forecast_mae,
                kgup_mae_mwh=kgup_mae,
                mae_lead_mwh=mae_lead,
                verdict_code=evidence_verdict(snapshot.hours),
                costs=costs,
                strongest_days=strongest,
                worst_days=worst_days,
                worst_hours=worst_hours,
                hours=snapshot.hours,
            )
    except OperationalError as error:
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            "Reading this plant took too long. Try again.",
            status=503,
        ) from error


def _resolve_trial_capacities(
    request: TrialRequest,
    ac_mw_by_day: dict[date, Decimal],
    dc_mw_by_day: dict[date, Decimal],
    last_day: date,
) -> tuple[Decimal | None, Decimal | None, str]:
    ac_override = request.capacity_ac_mw_override
    dc_override = request.capacity_dc_mw_override
    for label, value in (
        ("capacity_ac_mw_override", ac_override),
        ("capacity_dc_mw_override", dc_override),
    ):
        if value is not None and (not value.is_finite() or value <= Decimal(0)):
            raise DomainError(
                ErrorCode.INVALID_REQUEST,
                "Capacity override must be a finite positive number.",
                field=label,
            )
    if ac_override is not None or dc_override is not None:
        source = (
            request.capacity_source_note.strip()
            if request.capacity_source_note and request.capacity_source_note.strip()
            else "Kullanıcı tarafından girilen kapasite"
        )
        return (
            ac_override if ac_override is not None else ac_mw_by_day.get(last_day),
            dc_override if dc_override is not None else dc_mw_by_day.get(last_day),
            source,
        )
    return ac_mw_by_day.get(last_day), dc_mw_by_day.get(last_day), "Santral kapasite kaydı"


def build_trial_pack(
    access: WorkspaceAccess,
    scope: PackScope,
    request: TrialRequest,
    *,
    now: datetime | None = None,
) -> TrialPack | PackRefused:
    """Build a 1-page CFO Trial Approval Pack (platform super-admin OR own workspace admin)."""
    validate_annual_price(request.annual_price_tl)
    moment = now or timezone.now()
    today = moment.astimezone(MARKET_ZONE).date()

    try:
        with read_snapshot(), limited_savepoint(READ_LIMIT), no_query_after(READ_LIMIT):
            is_platform = _authorize_trial(access, scope.tenant_id)
            plant = _load_scoped_plant(scope)
            if not is_platform and plant.region.tenant.is_internal:
                raise ForbiddenError(ErrorCode.PERMISSION_DENIED)

            period = _resolve_period(
                month=request.month,
                first_day=request.first_day,
                last_day=request.last_day,
                today=today,
            )
            if isinstance(period, PackRefusal):
                return _refused(
                    PackKind.TRIAL, plant, request.first_day, request.last_day, moment, (period,)
                )
            first_day, last_day = period
            cal = settlement_calendar(last_day)
            if isinstance(cal, PackRefusal):
                return _refused(PackKind.TRIAL, plant, first_day, last_day, moment, (cal,))
            if deleted := _deleted_days(plant, first_day, last_day):
                return _refused(PackKind.TRIAL, plant, first_day, last_day, moment, deleted)

            days = [
                first_day + timedelta(days=offset)
                for offset in range((last_day - first_day).days + 1)
            ]
            loaded_regime = plant_regime(plant)
            regime_rows = () if loaded_regime is None else loaded_regime[1]
            _, capacity_rows = plant_capacity(plant)
            supported, _ = plant_supported_for_packs(plant, days, regime_rows, capacity_rows)
            if not supported:
                return _refused(
                    PackKind.TRIAL,
                    plant,
                    first_day,
                    last_day,
                    moment,
                    (
                        PackRefusal(
                            PackRefusalCode.UNSUPPORTED_PLANT,
                            format_refusal_message(PackRefusalCode.UNSUPPORTED_PLANT),
                        ),
                    ),
                )

            configuration = plant.current_configuration
            assert configuration is not None  # noqa: S101 -- guaranteed by plant_supported_for_packs.
            snapshot = read_period_snapshot(
                plant,
                configuration,
                first_day=first_day,
                last_day=last_day,
                now=moment,
                settlement=cal,
                allow_provisional=True,
                require_plan=False,
                final_confirmation_ref=request.final_confirmation_ref,
                include_annual_energy=True,
            )
            ac_mw, dc_mw, cap_source = _resolve_trial_capacities(
                request,
                dict(snapshot.ac_mw_by_day),
                dict(snapshot.dc_mw_by_day),
                last_day,
            )
            breakeven = compute_breakeven(
                annual_price_tl=request.annual_price_tl,
                vat_included=request.vat_included,
                capacity_ac_mw=ac_mw,
                capacity_dc_mw=dc_mw,
                capacity_source=cap_source,
                last_12_settled_mwh=snapshot.last_12_settled_mwh,
                last_12_period_label=snapshot.last_12_period_label,
                measured_period_mwh=snapshot.measured_period_mwh,
                measured_days=len(days),
                measured_period_label=format_tr_period(first_day, last_day),
                allow_annualized_period=request.allow_annualized_period,
                annualization_eligible=snapshot.annualization_eligible,
                capacity_changed_in_period=snapshot.capacity_changed_in_period,
                annual_yield_mwh_per_mw=request.annual_yield_mwh_per_mw,
                annual_yield_basis=request.annual_yield_basis,
                annual_yield_source=request.annual_yield_source,
            )

            expected_hours = len(snapshot.hours)
            paired_hours = sum(1 for hour in snapshot.hours if hour.paired_forecast_only)
            paired_days = len({hour.day for hour in snapshot.hours if hour.paired_forecast_only})
            declared_stops = sum(1 for hour in snapshot.hours if hour.declared_stop)
            coverage_pct = (
                Decimal(100) * Decimal(paired_hours) / Decimal(expected_hours)
                if expected_hours > 0
                else Decimal(0)
            )
            forecast_mae, paired_plan_hours, paired_fc_mae, kgup_mae = compute_trial_mae(
                snapshot.hours
            )
            trial_run = TrialRunSummary(
                expected_days=len(days),
                on_time_days=snapshot.provenance.live_on_time_days,
                late_days=snapshot.provenance.live_late_days,
                missed_days=snapshot.provenance.missing_forecast_days,
                recalculated_days=snapshot.provenance.recalculated_days,
                declared_stop_hours=declared_stops,
                paired_days=paired_days,
                paired_hours=paired_hours,
                expected_hours=expected_hours,
                coverage_percent=coverage_pct.quantize(Decimal("0.1")),
                forecast_mae_mwh=forecast_mae,
                paired_plan_hours=paired_plan_hours,
                paired_forecast_mae_mwh=paired_fc_mae,
                kgup_mae_mwh=kgup_mae,
                worst_day=worst_trial_day(snapshot.hours),
            )
            costs = evaluate_paired_costs(
                snapshot.hours,
                timezone_name=plant.region.timezone,
                first_day=first_day,
                last_day=last_day,
                regime_rows=snapshot.regime_rows,
                capacity_rows=snapshot.capacity_rows,
            )
            return TrialPack(
                tenant_id=plant.region.tenant_id,
                workspace_name=plant.region.tenant.name,
                region_id=plant.region_id,
                plant_id=plant.pk,
                plant_name=plant.name,
                is_internal=plant.region.tenant.is_internal,
                first_day=first_day,
                last_day=last_day,
                generated_at=moment,
                settlement=cal,
                is_review_day_reached=today >= cal.review_on,
                provenance=snapshot.provenance,
                breakeven=breakeven,
                trial_run=trial_run,
                costs=costs,
                hours=snapshot.hours,
            )
    except OperationalError as error:
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            "Reading this plant took too long. Try again.",
            status=503,
        ) from error
