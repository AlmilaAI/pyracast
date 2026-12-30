"""Single-snapshot evidence reader assembling verified hourly data for sales packs."""

from calendar import monthrange
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal

from django.db.models import Max

from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.incidents.capacity_in_service import partial_outages
from pyracast.incidents.capacity_timeline import CapacityInService
from pyracast.incidents.evidence import IncidentEvidence, proven_stops, select_incidents
from pyracast.incidents.models import IncidentKind
from pyracast.local_time import local_day_bounds
from pyracast.metering.models import (
    EpiasConnection,
    EpiasSourceKind,
    MeterReceipt,
    MeterReceiptOutcome,
)
from pyracast.method_forecasts.as_issued_reads import (
    day_evidence,
    span_truth,
)
from pyracast.method_forecasts.as_issued_scores import Meter
from pyracast.method_forecasts.kgup_reads import KgupDay, kgup_forecast_days
from pyracast.method_forecasts.stored_light import stored_satellite_light
from pyracast.outreach.figures import Hour as OutreachHour
from pyracast.outreach.figures import PowerOut
from pyracast.outreach.moved_output import stands_an_hour_off
from pyracast.outreach.pack_copy import format_tr_period
from pyracast.outreach.pack_guardrails import (
    MIN_DAY_COVERAGE_SHARE,
    MIN_PAIRED_HOURS_SHARE,
    detect_unverified_zero_runs,
    required_paired_days,
    settlement_calendar,
)
from pyracast.outreach.pack_types import (
    ForecastOrigin,
    MeterStatus,
    PackHour,
    PackRefusal,
    ProvenanceSummary,
    SettlementCalendar,
)
from pyracast.plants.capacity import Row as CapacityRow
from pyracast.plants.capacity import in_force, plant_capacity
from pyracast.plants.compared_hours import as_decimal
from pyracast.plants.measurements import meter_hours_by_source
from pyracast.plants.models import (
    LicenceKind,
    MeasurementBasis,
    ObservationQuality,
    Plant,
    PlantConfiguration,
)
from pyracast.plants.production_import_clock import WARNED_MINUTES, time_shift
from pyracast.plants.reading_checks import day_conditions
from pyracast.plants.regime import RegimeRow, plant_regime
from pyracast.plants.sensor_readings import Site
from pyracast.solar import daylight_window

_HOUR = timedelta(hours=1)
_ORIGIN_MAP: dict[str, ForecastOrigin] = {
    "live_on_time": ForecastOrigin.LIVE_ON_TIME,
    "live_late": ForecastOrigin.LIVE_LATE,
    "recalculated": ForecastOrigin.RECALCULATED,
    "missing": ForecastOrigin.MISSING,
    "invalid_forecast": ForecastOrigin.INVALID,
    "provisional_forecast": ForecastOrigin.PROVISIONAL,
}


@dataclass(frozen=True, slots=True)
class _MeteredReading:
    starts_at: datetime
    day: date
    energy_mwh: Decimal
    quality: str = ObservationQuality.VALID

    @property
    def ends_at(self) -> datetime:
        return self.starts_at + _HOUR


@dataclass(frozen=True, slots=True)
class PeriodSnapshot:
    hours: tuple[PackHour, ...]
    provenance: ProvenanceSummary
    regime_rows: tuple[RegimeRow, ...]
    capacity_rows: tuple[CapacityRow, ...]
    ac_mw_by_day: Mapping[date, Decimal]
    dc_mw_by_day: Mapping[date, Decimal]
    has_settlement_readings: bool
    has_provisional_readings: bool
    has_any_plan: bool
    has_any_live_on_time: bool
    clock_shifted: bool
    clock_verified: bool
    undeclared_proven_stops: int
    unverified_zero_runs: tuple[tuple[datetime, ...], ...]
    capacity_changed_in_period: bool
    annualization_eligible: bool
    measured_period_mwh: Decimal | None
    last_12_settled_mwh: Decimal | None
    last_12_period_label: str | None


def plant_supported_for_packs(
    plant: Plant,
    days: Sequence[date],
    regime_rows: Sequence[RegimeRow],
    capacity_rows: Sequence[CapacityRow],
) -> tuple[bool, bool]:
    """Return (plant_supported, capacity_known) over every day in `days`."""
    configuration = plant.current_configuration
    if configuration is None or plant.region.timezone != MARKET_ZONE.key:
        return False, False
    for day in days:
        active_regime = in_force(regime_rows, day)
        if active_regime is not None and active_regime.licence_kind != LicenceKind.LICENSED:
            return False, True
        active_cap = in_force(capacity_rows, day)
        if active_cap is not None and (
            active_cap.storage.present is True or active_cap.other_generation.present is True
        ):
            return False, True
    capacity_known = all(
        (cap := in_force(capacity_rows, day)) is not None
        and cap.dc_capacity_mw > 0
        and _effective_ac_mw(cap) > 0
        for day in days
    )
    return True, capacity_known


def _effective_ac_mw(row: CapacityRow) -> Decimal:
    """Inverter AC capacity (MWe), falling back to export limit only if inverter MW is absent."""
    if row.inverter_capacity_mw is not None:
        return as_decimal(row.inverter_capacity_mw)
    if row.export_limit_mw is not None:
        return as_decimal(row.export_limit_mw)
    return Decimal(0)


def _months_in_span(first_day: date, last_day: date) -> tuple[date, ...]:
    months: list[date] = []
    cursor = first_day.replace(day=1)
    end_month = last_day.replace(day=1)
    while cursor <= end_month:
        months.append(cursor)
        cursor = (cursor + timedelta(days=31)).replace(day=1)
    return tuple(months)


def _settlement_receipt_read(
    plant: Plant,
    first_day: date,
    last_day: date,
    now: datetime,
) -> tuple[datetime | None, bool]:
    """Return (latest_receipt_at, all_months_rechecked_after_their_own_review_on)."""
    connection = EpiasConnection.objects.filter(plant_id=plant.pk, enabled=True).first()
    if connection is None or connection.settlement_plant_id is None:
        return None, False
    today = now.astimezone(MARKET_ZONE).date()
    latest_overall: datetime | None = None
    all_rechecked = True
    for month_first in _months_in_span(first_day, last_day):
        month_last = date(
            month_first.year, month_first.month, monthrange(month_first.year, month_first.month)[1]
        )
        cal = settlement_calendar(month_last)
        if isinstance(cal, PackRefusal):
            all_rechecked = False
            continue
        start, _ = local_day_bounds(month_first, MARKET_ZONE.key)
        _, end = local_day_bounds(month_last, MARKET_ZONE.key)
        latest: datetime | None = MeterReceipt.objects.filter(
            outcome=MeterReceiptOutcome.ADMITTED,
            edition__isnull=False,
            request__product=EpiasSourceKind.SETTLEMENT_INJECTION,
            request__provider_identifier=connection.settlement_plant_id,
            request__period_start__lt=end,
            request__period_end__gt=start,
            acquired_at__lte=now,
        ).aggregate(latest=Max("acquired_at"))["latest"]
        if latest is not None and (latest_overall is None or latest > latest_overall):
            latest_overall = latest
        review_cutoff = datetime.combine(cal.review_on, time(), MARKET_ZONE).astimezone(UTC)
        if today < cal.review_on or latest is None or latest < review_cutoff:
            all_rechecked = False
    return latest_overall, all_rechecked


def _resolve_meter_status(
    *,
    has_settlement: bool,
    rechecked_after_review: bool,
    review_reached: bool,
    final_confirmation_ref: str | None,
) -> MeterStatus:
    if not has_settlement:
        return MeterStatus.REALTIME_PROVISIONAL
    if (
        rechecked_after_review
        and review_reached
        and final_confirmation_ref
        and final_confirmation_ref.strip()
    ):
        return MeterStatus.FINAL_CONFIRMED
    if rechecked_after_review:
        return MeterStatus.SETTLEMENT_RECHECKED
    return MeterStatus.SETTLEMENT_PRELIMINARY


def _is_zero_export_stop(row: IncidentEvidence, measurement_basis: str) -> bool:
    return row.grid_limit_mw == 0 and measurement_basis == MeasurementBasis.NET_EXPORT


def _power_out(
    day: date,
    outages: Sequence[IncidentEvidence],
    capacity_rows: Sequence[CapacityRow],
    *,
    limited: bool,
    measurement_basis: str = MeasurementBasis.NET_EXPORT,
) -> PowerOut | None:
    if not outages and not limited:
        return None
    installed = in_force(capacity_rows, day)
    partial = partial_outages(outages)
    stopped = any(
        row.stops_plant or _is_zero_export_stop(row, measurement_basis) for row in outages
    )
    if installed is None or (not stopped and (limited or len(partial) < len(outages))):
        return PowerOut()
    share = 1 if stopped else CapacityInService(day, installed, partial).share_out
    return PowerOut(
        mwp=as_decimal(round(share * installed.dc_capacity_mw, 3)),
        share=as_decimal(round(share, 6)),
    )


def _check_clock(
    configuration: PlantConfiguration,
    days: Sequence[date],
    hours: Sequence[PackHour],
    production: Mapping[datetime, float],
    capacity_rows: Sequence[CapacityRow],
) -> tuple[bool, bool]:
    """Return (clock_shifted, clock_verified)."""
    readings: dict[date, list[_MeteredReading]] = {}
    for day in days:
        start, end = local_day_bounds(day, configuration.timezone)
        day_rows = [
            _MeteredReading(moment, day, as_decimal(energy))
            for index in range((end - start) // _HOUR)
            if (moment := start + index * _HOUR) in production
            and (energy := production[moment]) is not None
        ]
        if day_rows:
            readings[day] = day_rows
    if not readings:
        return False, False

    outreach_hours = [
        OutreachHour(
            day=hour.day,
            start=hour.start,
            production=hour.actual_mwh,
            plan=hour.plan_mwh,
            forecast=hour.forecast_mwh,
        )
        for hour in hours
    ]
    if stands_an_hour_off(outreach_hours, production):
        return True, False

    installed = {day: row for day in readings if (row := in_force(capacity_rows, day)) is not None}
    if len(installed) < len(readings):
        return False, False
    site = Site(
        configuration.timezone,
        float(configuration.latitude),
        float(configuration.longitude),
    )
    conditions = day_conditions(
        configuration, installed, site.timezone, site.latitude, site.longitude
    )
    shift = time_shift(readings, conditions, site)
    if shift is None:
        return False, False
    if abs(shift.minutes) >= WARNED_MINUTES:
        return True, False
    return False, True


def _undeclared_stops_count(
    plant_id: int,
    first_day: date,
    last_day: date,
    now: datetime,
    measurement_basis: str,
) -> int:
    """Count proven full stops not explained by a whole-plant stop or net-export zero limit."""
    start, _ = local_day_bounds(first_day, MARKET_ZONE.key)
    _, end = local_day_bounds(last_day, MARKET_ZONE.key)
    stops = proven_stops(plant_id, start, end, now)
    if not stops:
        return 0
    incidents = [
        row
        for row in select_incidents(plant_id, start, end, now)
        if row.stops_plant or row.effect_unknown or _is_zero_export_stop(row, measurement_basis)
    ]
    count = 0
    for stop in stops:
        proven_in_span = [moment for moment in stop.proven if start <= moment < end]
        if not proven_in_span:
            continue
        explained = all(
            any(row.overlaps(moment, moment + _HOUR) for row in incidents)
            for moment in proven_in_span
        ) or (stop.recorded and any(row.called and row.overlaps(*stop.span) for row in incidents))
        if not explained:
            count += 1
    return count


def _daylight_hours_for_span(
    first_day: date, last_day: date, latitude: float, longitude: float
) -> dict[date, tuple[datetime, ...]]:
    by_day: dict[date, tuple[datetime, ...]] = {}
    for offset in range((last_day - first_day).days + 1):
        day = first_day + timedelta(days=offset)
        start, end = local_day_bounds(day, MARKET_ZONE.key)
        windows = daylight_window(day, MARKET_ZONE.key, latitude, longitude).windows
        by_day[day] = tuple(
            moment
            for index in range((end - start) // _HOUR)
            if any(
                begin < (moment := start + index * _HOUR) + _HOUR and finish > moment
                for begin, finish in windows
            )
        )
    return by_day


def _last_12_settled_energy(
    plant: Plant,
    configuration: PlantConfiguration,
    last_production_day: date,
    now: datetime,
) -> tuple[Decimal | None, str | None]:
    """Sum settled daylight energy over 12 complete, post-review rechecked calendar months."""
    today = now.astimezone(MARKET_ZONE).date()
    end_month = last_production_day.replace(day=1)
    end_month_last = date(
        end_month.year, end_month.month, monthrange(end_month.year, end_month.month)[1]
    )
    if last_production_day < end_month_last:
        end_month = (end_month - timedelta(days=1)).replace(day=1)
    # Step back at most one month if end_month's settlement review day is not reached yet.
    for _ in range(2):
        candidate_last = date(
            end_month.year, end_month.month, monthrange(end_month.year, end_month.month)[1]
        )
        cal = settlement_calendar(candidate_last)
        if isinstance(cal, PackRefusal):
            return None, None
        if cal.review_on <= today:
            break
        end_month = (end_month - timedelta(days=1)).replace(day=1)
    else:
        return None, None

    months: list[date] = []
    cursor = end_month
    for _ in range(12):
        months.insert(0, cursor)
        cursor = (cursor - timedelta(days=1)).replace(day=1)
    first_day = months[0]
    last_day = date(end_month.year, end_month.month, monthrange(end_month.year, end_month.month)[1])
    _, all_rechecked = _settlement_receipt_read(plant, first_day, last_day, now)
    if not all_rechecked:
        return None, None

    start, _ = local_day_bounds(first_day, MARKET_ZONE.key)
    _, end = local_day_bounds(last_day, MARKET_ZONE.key)
    meters = meter_hours_by_source(plant, start, end, now)
    if not meters.settlement:
        return None, None

    expected_by_day = _daylight_hours_for_span(
        first_day, last_day, float(configuration.latitude), float(configuration.longitude)
    )
    expected_by_month: dict[date, int] = defaultdict(int)
    measured_by_month: dict[date, int] = defaultdict(int)
    total = Decimal(0)
    for day, daylight_hours in expected_by_day.items():
        bucket = day.replace(day=1)
        expected_by_month[bucket] += len(daylight_hours)
        for moment in daylight_hours:
            if (value := meters.settlement.get(moment)) is not None:
                measured_by_month[bucket] += 1
                total += as_decimal(value)

    if any(
        expected_by_month[month] == 0
        or Decimal(measured_by_month[month])
        < MIN_PAIRED_HOURS_SHARE * Decimal(expected_by_month[month])
        for month in months
    ):
        return None, None
    if total <= 0:
        return None, None
    return total, format_tr_period(first_day, last_day)


def _left_out_reason(
    *,
    actual: Decimal | None,
    false_zero: bool,
    provisional_only_disallowed: bool,
    plan: Decimal | None,
    forecast_origin: ForecastOrigin,
    forecast: Decimal | None,
    require_plan: bool,
) -> str | None:
    if actual is None:
        return "provisional_meter" if provisional_only_disallowed else "no_production"
    if false_zero:
        return "wrong_reading"
    if require_plan and plan is None:
        return "no_plan"
    if forecast_origin == ForecastOrigin.LIVE_LATE:
        return "late_forecast"
    if forecast_origin == ForecastOrigin.RECALCULATED:
        return "recalculated_forecast"
    if forecast_origin in (ForecastOrigin.INVALID, ForecastOrigin.PROVISIONAL):
        return (
            "invalid_forecast"
            if forecast_origin == ForecastOrigin.INVALID
            else "provisional_forecast"
        )
    if forecast is None:
        return "no_forecast"
    return None


def read_period_snapshot(
    plant: Plant,
    configuration: PlantConfiguration,
    *,
    first_day: date,
    last_day: date,
    now: datetime,
    settlement: SettlementCalendar,
    allow_provisional: bool,
    require_plan: bool,
    final_confirmation_ref: str | None,
    include_annual_energy: bool = False,
) -> PeriodSnapshot:
    days = [first_day + timedelta(days=offset) for offset in range((last_day - first_day).days + 1)]
    loaded_regime = plant_regime(plant)
    regime_rows: tuple[RegimeRow, ...] = () if loaded_regime is None else loaded_regime[1]
    _, capacity_rows = plant_capacity(plant)

    ac_mw_by_day: dict[date, Decimal] = {}
    dc_mw_by_day: dict[date, Decimal] = {}
    cap_signatures: set[tuple[float | None, float | None, float]] = set()
    all_days_have_capacity = True
    for day in days:
        cap = in_force(capacity_rows, day)
        if cap is not None:
            ac = _effective_ac_mw(cap)
            dc = as_decimal(cap.dc_capacity_mw)
            ac_mw_by_day[day] = ac
            dc_mw_by_day[day] = dc
            cap_signatures.add((cap.inverter_capacity_mw, cap.export_limit_mw, cap.dc_capacity_mw))
        else:
            all_days_have_capacity = False

    truth = span_truth(plant, first_day, last_day, now)
    forecasts: Mapping[date, KgupDay] = kgup_forecast_days(plant, first_day, last_day, now)

    has_settlement = bool(truth.meters.settlement)
    has_provisional = bool(truth.meters.provisional)
    active_meter: Meter = "settlement" if has_settlement else "provisional"
    production = (
        truth.meters.settlement if active_meter == "settlement" else truth.meters.provisional
    )

    latest_receipt, rechecked_after_review = _settlement_receipt_read(
        plant, first_day, last_day, now
    )
    today = now.astimezone(MARKET_ZONE).date()
    review_reached = today >= settlement.review_on
    meter_status = _resolve_meter_status(
        has_settlement=has_settlement,
        rechecked_after_review=rechecked_after_review,
        review_reached=review_reached,
        final_confirmation_ref=final_confirmation_ref,
    )

    use_active_meter = has_settlement or allow_provisional
    hours: list[PackHour] = []
    live_on_time_days = live_late_days = recalculated_days = missing_days = 0
    for day in days:
        day_fc = forecasts[day]
        origin = _ORIGIN_MAP[day_fc.status]
        if origin == ForecastOrigin.LIVE_ON_TIME:
            live_on_time_days += 1
        elif origin == ForecastOrigin.LIVE_LATE:
            live_late_days += 1
        else:
            missing_days += 1
        if day_fc.has_recalculated:
            recalculated_days += 1

        ev = day_evidence(truth, day, None, day_fc.forecast)
        plan_map = ev.plan or {}
        wrong_hours = ev.false_zero_hours.get(active_meter, frozenset())

        for start in ev.scored_hours:
            raw_actual = production.get(start) if use_active_meter else None
            actual = as_decimal(raw_actual) if raw_actual is not None else None
            raw_plan = plan_map.get(start)
            plan = as_decimal(raw_plan) if raw_plan is not None else None
            raw_fc = ev.forecast.get(start) if origin == ForecastOrigin.LIVE_ON_TIME else None
            forecast = as_decimal(raw_fc) if raw_fc is not None else None

            outages = truth.outages_in(active_meter, start)
            limited = start in ev.curtailed_hours
            power_out, reported = (
                _power_out(
                    day,
                    rows,
                    capacity_rows,
                    limited=limited,
                    measurement_basis=configuration.measurement_basis,
                )
                for rows in (outages, [row for row in outages if not row.called])
            )
            dispatch = any(row.kind == IncidentKind.GRID for row in outages)
            is_false_zero = start in wrong_hours

            reason = _left_out_reason(
                actual=actual,
                false_zero=is_false_zero,
                provisional_only_disallowed=(
                    not use_active_meter and start in truth.meters.provisional
                ),
                plan=plan,
                forecast_origin=origin,
                forecast=forecast,
                require_plan=require_plan,
            )
            hours.append(
                PackHour(
                    day=day,
                    start=start,
                    end=start + _HOUR,
                    actual_mwh=actual,
                    plan_mwh=plan,
                    forecast_mwh=forecast,
                    forecast_available_at=day_fc.available_at,
                    forecast_origin=origin,
                    meter_status=meter_status if actual is not None else None,
                    declared_stop=reported is not None and reported.is_stop,
                    called_stop=any(row.called for row in outages),
                    power_out_mwp=power_out.mwp if power_out is not None else None,
                    power_out_unknown=power_out is not None and power_out.mwp is None,
                    curtailed=limited,
                    dispatch=dispatch,
                    false_zero=is_false_zero,
                    clock_shifted=False,
                    left_out_reason=reason,
                )
            )

    clock_shifted, clock_verified = _check_clock(
        configuration, days, hours, production, capacity_rows
    )

    if clock_shifted:
        hours = [
            PackHour(
                day=hour.day,
                start=hour.start,
                end=hour.end,
                actual_mwh=hour.actual_mwh,
                plan_mwh=hour.plan_mwh,
                forecast_mwh=hour.forecast_mwh,
                forecast_available_at=hour.forecast_available_at,
                forecast_origin=hour.forecast_origin,
                meter_status=hour.meter_status,
                declared_stop=hour.declared_stop,
                called_stop=hour.called_stop,
                power_out_mwp=hour.power_out_mwp,
                power_out_unknown=hour.power_out_unknown,
                curtailed=hour.curtailed,
                dispatch=hour.dispatch,
                false_zero=hour.false_zero,
                clock_shifted=True,
                left_out_reason="clock",
            )
            for hour in hours
        ]

    undeclared_stops = _undeclared_stops_count(
        plant.pk, first_day, last_day, now, configuration.measurement_basis
    )

    first_utc = local_day_bounds(first_day, MARKET_ZONE.key)[0].date()
    last_utc = local_day_bounds(last_day, MARKET_ZONE.key)[1].date()
    sat_light = stored_satellite_light(
        float(configuration.latitude),
        float(configuration.longitude),
        first_utc,
        last_utc,
    )
    zero_runs = detect_unverified_zero_runs(
        hours,
        ac_mw_by_day=ac_mw_by_day,
        dc_mw_by_day=dc_mw_by_day,
        latitude=float(configuration.latitude),
        longitude=float(configuration.longitude),
        satellite_light=sat_light,
    )

    measured_by_day: dict[date, int] = defaultdict(int)
    expected_by_day: dict[date, int] = defaultdict(int)
    measured_values: list[Decimal] = []
    for hour in hours:
        expected_by_day[hour.day] += 1
        if hour.actual_mwh is not None and not hour.false_zero and not hour.clock_shifted:
            measured_by_day[hour.day] += 1
            measured_values.append(hour.actual_mwh)
    qualified_measured_days = sum(
        1
        for day, expected in expected_by_day.items()
        if Decimal(measured_by_day[day]) >= MIN_DAY_COVERAGE_SHARE * Decimal(expected)
    )
    annualization_eligible = (
        all_days_have_capacity
        and not clock_shifted
        and clock_verified
        and len(hours) > 0
        and Decimal(len(measured_values)) >= MIN_PAIRED_HOURS_SHARE * Decimal(len(hours))
        and qualified_measured_days >= required_paired_days(len(days))
    )
    measured_period_mwh = sum(measured_values, Decimal(0)) if measured_values else None
    last_12_mwh, last_12_label = (
        _last_12_settled_energy(plant, configuration, last_day, now)
        if include_annual_energy
        else (None, None)
    )

    provenance = ProvenanceSummary(
        meter_status=meter_status,
        meter_last_read_at=latest_receipt,
        rechecked_after_review=rechecked_after_review,
        final_confirmation_ref=(
            final_confirmation_ref.strip()
            if meter_status == MeterStatus.FINAL_CONFIRMED
            and final_confirmation_ref
            and final_confirmation_ref.strip()
            else None
        ),
        live_on_time_days=live_on_time_days,
        live_late_days=live_late_days,
        recalculated_days=recalculated_days,
        missing_forecast_days=missing_days,
    )
    return PeriodSnapshot(
        hours=tuple(hours),
        provenance=provenance,
        regime_rows=regime_rows,
        capacity_rows=capacity_rows,
        ac_mw_by_day=ac_mw_by_day,
        dc_mw_by_day=dc_mw_by_day,
        has_settlement_readings=has_settlement,
        has_provisional_readings=has_provisional,
        has_any_plan=any(hour.plan_mwh is not None for hour in hours),
        has_any_live_on_time=live_on_time_days > 0,
        clock_shifted=clock_shifted,
        clock_verified=clock_verified,
        undeclared_proven_stops=undeclared_stops,
        unverified_zero_runs=zero_runs,
        capacity_changed_in_period=len(cap_signatures) > 1 or not all_days_have_capacity,
        annualization_eligible=annualization_eligible,
        measured_period_mwh=measured_period_mwh,
        last_12_settled_mwh=last_12_mwh,
        last_12_period_label=last_12_label,
    )
