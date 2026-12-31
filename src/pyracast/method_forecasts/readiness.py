from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from itertools import groupby
from math import isfinite
from operator import attrgetter
from typing import TYPE_CHECKING, TypedDict, TypeGuard

from django.db.models import (
    BigIntegerField,
    Exists,
    F,
    Max,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    TextChoices,
    Value,
    Window,
)
from django.db.models.functions import Coalesce
from django.utils import timezone

from pyracast.db import JsonPathExists
from pyracast.forecast_method import blend, levels
from pyracast.incidents.open_losses import plants_with_equipment_out
from pyracast.local_time import local_day_bounds
from pyracast.metering.code_state import MarketCodeReadiness, batched_workspace_code_readiness
from pyracast.metering.models import PlantCodeProposal
from pyracast.plants.capacity import (
    Row,
    begun_by,
    in_force,
    local_day,
    plant_capacity,
    with_latest_capacity,
)
from pyracast.plants.issued_forecasts import issue_at_current_basis, issue_at_current_location
from pyracast.plants.layout import (
    LAYOUT_REFUSALS,
    last_forecast_day,
    layout_filters,
    layout_refusal,
    with_latest_capacity_id,
)
from pyracast.plants.models import (
    OPEN_IMPORT_STATUSES,
    LicenceKind,
    MeasurementBasis,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    MethodIssueVersion,
    MountKind,
    Plant,
    ProductionImportJob,
    ProductionImportJobStatus,
    ProductionObservation,
    StorageCoupling,
)
from pyracast.plants.parameters import declaration
from pyracast.plants.past_start import earliest_learning_start
from pyracast.plants.regime import plant_regime, with_latest_regime
from pyracast.plants.registration_rules import BuiltRegistration
from pyracast.regions.models import RegionStatus
from pyracast.update_clock import QUALIFIED_ZONES, qualified_zone

from .inputs import valid_site_facts_queryset
from .power_level import WARNED_LEVEL, mean_level, warned_level
from .weather_history_eligibility import (
    ANNUAL_WINDOW,
    MeterEvidenceWindow,
    batched_meter_evidence,
    with_meter_period,
)

if TYPE_CHECKING:
    from django_stubs_ext import WithAnnotations


# A check covers its own day and the two after it.
_CHECKED_AHEAD = timedelta(days=2)


class ForecastWaitCode(TextChoices):
    MISSING_INVERTER_CAPACITY = "missing_inverter_capacity"
    EXPORT_LIMIT_NOT_KNOWN = "export_limit_not_known"
    UNDECLARED_ARRAY_DIRECTION = "undeclared_array_direction"
    UNSUPPORTED_MOUNTING = "unsupported_mounting"
    EXPORT_LIMIT_ZERO = "export_limit_zero"
    EXPORT_LIMIT_BELOW_INVERTER_CAPACITY = "export_limit_below_inverter_capacity"
    UNSUPPORTED_SITE_EQUIPMENT = "unsupported_site_equipment"
    NO_PRODUCTION_DATA = "no_production_data"
    IN_REVIEW = "in_review"
    WAITING_FOR_WEATHER_DATA = "waiting_for_weather_data"
    GATHERING_HISTORY = "gathering_history"
    PRODUCTION_ABOVE_POWER = "production_above_power"
    PRODUCTION_ABOVE_OUTAGE = "production_above_outage"


class ForecastReasonActor(TextChoices):
    WORKSPACE_ADMIN = "workspace_admin"
    PLATFORM_ADMIN = "platform_admin"
    NONE = "none"


class ProductionDataRemedy(TextChoices):
    MARKET_CODE = "market_code"
    PRODUCTION_FILE = "production_file"
    PRODUCTION_FILE_OR_MARKET_CODE = "production_file_or_market_code"
    PRODUCTION_FILE_RECEIVED = "production_file_received"
    MARKET_CODE_CONNECT = "market_code_connect"
    MARKET_CODE_CORRECT = "market_code_correct"
    MARKET_CODE_REVIEW = "market_code_review"
    MARKET_CODE_HELD = "market_code_held"
    MARKET_CODE_CHECKING = "market_code_checking"
    MARKET_CODE_CHECKING_AGREED = "market_code_checking_agreed"
    MARKET_CODE_CONNECTING = "market_code_connecting"
    AWAITING_MARKET_READINGS = "awaiting_market_readings"


class MissingPowerField(TextChoices):
    LICENCE_POWER = "licence_power"
    AGREEMENT_POWER = "agreement_power"
    EXPORT_LIMIT = "export_limit"
    INVERTER_CAPACITY = "inverter_capacity"


class ProgressBasis(TextChoices):
    MEASURED = "measured"
    PRELIMINARY = "preliminary"


@dataclass(frozen=True)
class StoredHistoryProgress:
    basis: ProgressBasis
    member_meter_counts: tuple[tuple[int, int], ...]
    as_of: date


@dataclass(frozen=True)
class HistoryProgress:
    basis: ProgressBasis
    meter_days: int
    required_meter_days: int
    meter_hours: int
    required_meter_hours: int
    as_of: date

    @property
    def is_short(self) -> bool:
        return (
            self.meter_days < self.required_meter_days
            or self.meter_hours < self.required_meter_hours
        )


@dataclass(frozen=True)
class ForecastReason:
    code: ForecastWaitCode
    actor: ForecastReasonActor = ForecastReasonActor.NONE
    first_day: date | None = None
    missing_field: MissingPowerField | None = None
    mount_kind: MountKind | None = None
    other_description: str | None = None
    storage_present: bool | None = None
    other_generation_present: bool | None = None
    remedy: ProductionDataRemedy | None = None
    after_approval: bool | None = None
    progress: HistoryProgress | None = None
    mean_level: float | None = None


@dataclass(frozen=True, kw_only=True)
class PlantReadinessInput:
    timezone_name: str
    measurement_basis: str | None
    rows: tuple[Row, ...]
    licence_kind: str | None = None
    feeds_consumer_at_connection_point: bool | None = None
    preview: bool = False
    preview_has_eic: bool = False
    region_status: str | None = None
    has_configuration: bool = False
    has_meter_evidence: bool = False
    has_confirmed_file: bool = False
    market_code: MarketCodeReadiness = field(default_factory=MarketCodeReadiness)
    has_ever_issued: bool = False
    has_facts_in_cell: bool = False
    stored_progress: StoredHistoryProgress | None = None
    refused_level: float | None = None
    warned_level: float | None = None
    # Whether a record of stations or panels out runs, read only where a level is above its limit.
    equipment_out: bool = False

    @property
    def has_live_forecast(self) -> bool:
        return self.region_status == RegionStatus.APPROVED and self.has_ever_issued

    @property
    def production_comes_by_file(self) -> bool:
        return self.measurement_basis == MeasurementBasis.AC_GENERATION or (
            self.market_code.connection_state == "none"
            and self.market_code.proposal_state != "accepted"
        )


def select_joint_member_progress(
    member_counts: Sequence[tuple[int, int]],
    *,
    required_days: int,
    required_hours: int,
    min_members: int,
) -> tuple[int, int]:
    if not 0 < min_members <= len(member_counts):
        return 0, 0

    def rank(pair: tuple[int, int]) -> tuple[bool, float, float, int, int]:
        days, hours = pair
        d = days / required_days if required_days > 0 else 1.0
        h = hours / required_hours if required_hours > 0 else 1.0
        return days >= required_days and hours >= required_hours, min(d, h), max(d, h), days, hours

    return sorted(member_counts, key=rank, reverse=True)[min_members - 1]


def build_history_progress(stored: StoredHistoryProgress) -> HistoryProgress:
    days, hours = select_joint_member_progress(
        stored.member_meter_counts,
        required_days=levels.MIN_METER_DAYS,
        required_hours=levels.MIN_METER_HOURS,
        min_members=blend.MIN_MEMBERS,
    )
    return HistoryProgress(
        stored.basis,
        days,
        levels.MIN_METER_DAYS,
        hours,
        levels.MIN_METER_HOURS,
        stored.as_of,
    )


def _layout_reasons(state: PlantReadinessInput) -> tuple[ForecastReason, ...]:
    code = ForecastWaitCode
    writer = ForecastReasonActor.WORKSPACE_ADMIN
    net = state.measurement_basis == MeasurementBasis.NET_EXPORT
    own_site = (
        state.licence_kind == LicenceKind.UNLICENSED and state.feeds_consumer_at_connection_point
    )
    reasons: dict[ForecastWaitCode, ForecastReason] = {}

    def add(reason: ForecastReason) -> None:
        reasons.setdefault(reason.code, reason)

    for row in sorted(state.rows, key=lambda r: r.first_day):
        day = row.first_day
        for array in row.arrays:
            if array.mount == MountKind.OTHER:
                description = array.other_description.strip()
                add(
                    ForecastReason(
                        code.UNSUPPORTED_MOUNTING,
                        first_day=day,
                        mount_kind=MountKind(array.mount),
                        other_description=description or None,
                    )
                )
            if array.mount == MountKind.FIXED and (
                array.azimuth is None or array.provenance.get("azimuth") == "assumed"
            ):
                add(
                    ForecastReason(
                        code.UNDECLARED_ARRAY_DIRECTION,
                        writer if state.preview else ForecastReasonActor.PLATFORM_ADMIN,
                        day,
                    )
                )
        limit = row.export_limit_mw
        inverter = row.inverter_capacity_mw
        if not net and (inverter is None or not isfinite(inverter) or inverter <= 0):
            add(
                ForecastReason(
                    code.MISSING_INVERTER_CAPACITY,
                    writer,
                    day,
                    MissingPowerField.INVERTER_CAPACITY,
                )
            )
        if net and limit is None:
            field = {
                LicenceKind.LICENSED.value: MissingPowerField.LICENCE_POWER,
                LicenceKind.UNLICENSED.value: MissingPowerField.AGREEMENT_POWER,
            }.get(state.licence_kind or "", MissingPowerField.EXPORT_LIMIT)
            add(ForecastReason(code.EXPORT_LIMIT_NOT_KNOWN, writer, day, field))
        if limit is not None:
            if isfinite(limit) and limit <= 0:
                add(ForecastReason(code.EXPORT_LIMIT_ZERO, first_day=day))
            elif not net and (
                not isfinite(limit)
                or (inverter is not None and isfinite(inverter) and limit < inverter)
            ):
                add(
                    ForecastReason(
                        code.EXPORT_LIMIT_BELOW_INVERTER_CAPACITY,
                        writer if own_site else ForecastReasonActor.NONE,
                        day,
                    )
                )
        storage = row.storage.present is True
        other = net and row.other_generation.present is True
        if other or (storage and (net or row.storage.coupling != StorageCoupling.AC)):
            add(
                ForecastReason(
                    code.UNSUPPORTED_SITE_EQUIPMENT,
                    first_day=day,
                    storage_present=storage,
                    other_generation_present=other,
                )
            )
    return tuple(reasons.values())


def _production_data_reason(state: PlantReadinessInput) -> ForecastReason | None:
    if state.has_meter_evidence or state.has_live_forecast:
        return None
    approved = state.region_status == RegionStatus.APPROVED
    action = ProductionDataRemedy
    actor = ForecastReasonActor
    owner = actor.WORKSPACE_ADMIN
    after = False
    market = state.market_code
    if (
        state.measurement_basis == MeasurementBasis.AC_GENERATION
        or state.licence_kind == LicenceKind.UNLICENSED
    ):
        remedy = action.PRODUCTION_FILE
        after = state.preview or (not approved and state.has_configuration)
    elif state.preview_has_eic:
        return None
    elif market.connection_state == "connected" or market.proposal_state == "accepted":
        if not approved:
            return None
        owner = actor.NONE
        remedy = (
            action.AWAITING_MARKET_READINGS
            if market.connection_state == "connected"
            else action.MARKET_CODE_CONNECTING
        )
    elif market.proposal_state == "found":
        remedy = action.MARKET_CODE_CONNECT
    elif market.proposal_state == "not_found":
        remedy = action.MARKET_CODE_CORRECT
    elif market.proposal_state == "needs_review":
        remedy, owner = action.MARKET_CODE_REVIEW, actor.PLATFORM_ADMIN
    elif market.proposal_state == "checking":
        remedy, owner = (
            (action.MARKET_CODE_CHECKING_AGREED, actor.NONE)
            if market.proposal_agreed
            else (action.MARKET_CODE_CHECKING, actor.NONE)
        )
    elif market.connection_state == "held":
        remedy, owner = action.MARKET_CODE_HELD, actor.PLATFORM_ADMIN
    else:
        remedy = (
            action.MARKET_CODE
            if state.licence_kind == LicenceKind.LICENSED
            else action.PRODUCTION_FILE_OR_MARKET_CODE
        )
    if state.has_confirmed_file and remedy in (
        action.PRODUCTION_FILE,
        action.PRODUCTION_FILE_OR_MARKET_CODE,
    ):
        remedy, owner = action.PRODUCTION_FILE_RECEIVED, actor.NONE
    return ForecastReason(
        ForecastWaitCode.NO_PRODUCTION_DATA, owner, remedy=remedy, after_approval=after
    )


def _action_order(reason: ForecastReason) -> tuple[int, int]:
    if reason.actor == ForecastReasonActor.WORKSPACE_ADMIN:
        priority = 2 if reason.after_approval else 0
    else:
        priority = 1 if reason.actor == ForecastReasonActor.PLATFORM_ADMIN else 3
    return priority, ForecastWaitCode.values.index(reason.code)


def _approved_waiting[T: (bool, Q)](*, refused: T, computable: T, qualified: T, unissued: T) -> T:
    # Use the same membership rule for a single declaration and the aggregate SQL count.
    return refused | (computable & qualified & unissued)


def _gathering_history(state: PlantReadinessInput) -> ForecastReason:
    """A market meter fills the missing days by itself; a file never does, so a longer one is
    asked for unless one is already on its way."""
    progress = build_history_progress(state.stored_progress) if state.stored_progress else None
    reason = ForecastReason(ForecastWaitCode.GATHERING_HISTORY, progress=progress)
    if (
        progress is not None
        and progress.is_short
        and state.production_comes_by_file
        and not state.has_confirmed_file
    ):
        return replace(
            reason,
            actor=ForecastReasonActor.WORKSPACE_ADMIN,
            remedy=ProductionDataRemedy.PRODUCTION_FILE,
        )
    return reason


def _above_power(level: float, *, equipment_out: bool) -> ForecastReason:
    """Our rule: a running record of a loss is doubted before the details of the plant."""
    return ForecastReason(
        ForecastWaitCode.PRODUCTION_ABOVE_OUTAGE
        if equipment_out
        else ForecastWaitCode.PRODUCTION_ABOVE_POWER,
        ForecastReasonActor.WORKSPACE_ADMIN,
        mean_level=level,
    )


def shown_forecast_reasons(
    issue: MethodIssue, version: MethodIssueVersion | None
) -> tuple[ForecastReason, ...]:
    """What to check about a forecast that is shown or mailed."""
    level = warned_level((version or issue).diagnostics)
    if level is None:
        return ()
    out = plants_with_equipment_out([issue.plant_id], timezone.now())
    return (_above_power(level, equipment_out=bool(out)),)


def _unsorted_forecast_reasons(state: PlantReadinessInput) -> list[ForecastReason]:
    approved = state.region_status == RegionStatus.APPROVED
    if state.measurement_basis is None or (approved and not state.has_configuration):
        return []
    refusal = layout_refusal(state.rows, state.measurement_basis)
    if refusal == MethodIssueStatus.FACTS_INCOMPLETE:
        return []
    reasons = list(_layout_reasons(state)) if refusal else []
    if state.region_status in (RegionStatus.SUSPENDED, RegionStatus.REJECTED):
        return reasons
    if approved and state.refused_level is not None:
        # A layout row that begins on a later day leaves the earlier day's refusal standing.
        return [*reasons, _above_power(state.refused_level, equipment_out=state.equipment_out)]
    if approved and refusal is None and state.has_ever_issued and state.stored_progress:
        return [_gathering_history(state)]
    if approved and not _approved_waiting(
        refused=refusal is not None,
        computable=refusal is None,
        qualified=qualified_zone(state.timezone_name),
        unissued=not state.has_ever_issued,
    ):
        return []
    if production := _production_data_reason(state):
        reasons.append(production)
    if state.region_status == RegionStatus.PENDING:
        reasons.append(
            ForecastReason(ForecastWaitCode.IN_REVIEW, ForecastReasonActor.PLATFORM_ADMIN)
        )
    if approved and refusal is None:
        if not state.has_facts_in_cell:
            reasons.append(ForecastReason(ForecastWaitCode.WAITING_FOR_WEATHER_DATA))
        elif state.has_meter_evidence:
            reasons.append(_gathering_history(state))
    return reasons


def forecast_reasons_for_state(state: PlantReadinessInput) -> tuple[ForecastReason, ...]:
    return tuple(sorted(_unsorted_forecast_reasons(state), key=_action_order))


def _notices_for_state(state: PlantReadinessInput) -> tuple[ForecastReason, ...]:
    reasons = forecast_reasons_for_state(state)
    if (
        state.warned_level is None
        or state.region_status != RegionStatus.APPROVED
        or any(reason.mean_level is not None for reason in reasons)
    ):
        return reasons
    warning = _above_power(state.warned_level, equipment_out=state.equipment_out)
    return tuple(sorted([*reasons, warning], key=_action_order))


def registration_forecast_reasons(
    built: BuiltRegistration, *, timezone_name: str
) -> tuple[ForecastReason, ...]:
    return forecast_reasons_for_state(
        PlantReadinessInput(
            preview=True,
            timezone_name=timezone_name,
            rows=(built.candidate_row,),
            measurement_basis=built.measurement_basis,
            licence_kind=built.licence_kind,
            feeds_consumer_at_connection_point=built.consumer_at_point,
            preview_has_eic=bool(built.eic),
        )
    )


def _live_paid(now: datetime) -> QuerySet[MethodIssue]:
    return MethodIssue.objects.filter(
        origin=MethodIssueOrigin.LIVE,
        mode="paid",
        issued_at__lte=now,
    )


def ever_issued_live_paid(now: datetime) -> QuerySet[MethodIssue]:
    """At any location and meter point the plant has had."""
    return _live_paid(now).filter(plant_id=OuterRef("pk"), status=MethodIssueStatus.ISSUED)


def issued_as_the_plant_is_now(now: datetime) -> QuerySet[MethodIssue]:
    return ever_issued_live_paid(now).filter(issue_at_current_location(), issue_at_current_basis())


def _stored_progress(issue: MethodIssue, zone: str) -> StoredHistoryProgress | None:
    if issue.status not in (
        MethodIssueStatus.SHORT_METER_HISTORY,
        MethodIssueStatus.SHORT_ANALOG_HISTORY,
    ) or not isinstance(issue.diagnostics, dict):
        return None
    measured = "history_progress" in issue.diagnostics
    block = issue.diagnostics.get("history_progress" if measured else "history_coverage")
    if not isinstance(block, dict) or block.get("stage") != issue.status:
        return None
    counts = block.get("member_meter_counts")
    if (
        not isinstance(counts, list)
        or not counts
        or not all(
            isinstance(pair, list)
            and len(pair) == 2
            and all(type(n) is int and n >= 0 for n in pair)
            for pair in counts
        )
    ):
        return None
    return StoredHistoryProgress(
        ProgressBasis.MEASURED if measured else ProgressBasis.PRELIMINARY,
        tuple((d, h) for d, h in counts),
        local_day(issue.issued_at, zone),
    )


class _ShownFields(TypedDict):
    """Of the last version that a corrected record gave an issued day, else of the day itself."""

    shown_capacity: int
    shown_diagnostics: object


type _Check = WithAnnotations[MethodIssue, _ShownFields]


def _refused_level(check: _Check) -> float | None:
    """The mean level that kept a computed day from being issued."""
    if check.status != MethodIssueStatus.FACTS_INCOMPLETE:
        return None
    return mean_level(check.diagnostics)


def _warned_level(check: _Check) -> float | None:
    if check.status != MethodIssueStatus.ISSUED:
        return None
    return warned_level(check.shown_diagnostics)


def _asked_checks(checks: Sequence[_Check], today: date, target_date: date | None) -> list[_Check]:
    """That of the asked day; where it was not checked or none is asked, those of the days to
    come."""
    return [check for check in checks if check.target_date == target_date] or [
        check for check in checks if check.target_date >= today
    ]


def _last_versions(now: datetime) -> QuerySet[MethodIssueVersion]:
    return MethodIssueVersion.objects.filter(
        issue_id=OuterRef("pk"), committed_at__lte=now
    ).order_by("-version_number")


def _latest_checks(now: datetime, ids: Sequence[int]) -> dict[int, list[_Check]]:
    """By plant, the newest check of each of its last days."""
    winners = (
        _live_paid(now)
        .filter(issue_at_current_location(), plant_id__in=ids)
        .alias(last_day=Window(Max("target_date"), partition_by="plant_id"))
        .filter(target_date__gte=F("last_day") - _CHECKED_AHEAD)
        .order_by("plant_id", "target_date", "-reference_at", "-slot_at")
        .distinct("plant_id", "target_date")
        .values("pk")
    )
    checks = (
        MethodIssue.objects.filter(pk__in=winners)
        .order_by("plant_id", "target_date")
        .only(
            "plant_id",
            "target_date",
            "reference_at",
            "slot_at",
            "status",
            "configuration_id",
            "capacity_id",
            "facts_id",
            "issued_at",
            "diagnostics",
        )
        .annotate(
            shown_capacity=Coalesce(
                Subquery(_last_versions(now).values("capacity_id")[:1]),
                F("capacity_id"),
                output_field=BigIntegerField(),
            ),
            shown_diagnostics=Coalesce(
                Subquery(_last_versions(now).values("diagnostics")[:1]), F("diagnostics")
            ),
        )
    )
    return {pk: list(rows) for pk, rows in groupby(checks, key=attrgetter("plant_id"))}


def _first_known[T](values: Iterable[T | None]) -> T | None:
    return next((value for value in values if value is not None), None)


def _judged_day(today: date, target_date: date | None) -> date:
    """A day the next morning forecasts answers for itself, any other for the last of them."""
    last = last_forecast_day(today)
    return target_date if target_date is not None and today <= target_date <= last else last


class _ReadinessFields(TypedDict):
    capacity_pk: int | None
    facts_pk: int | None
    history_start: date | None
    issued: bool
    has_proposal: bool
    has_observations: bool
    has_confirmed_file: bool


def _has_readiness(
    plants: Sequence[Plant],
) -> TypeGuard[Sequence[WithAnnotations[Plant, _ReadinessFields]]]:
    return all(hasattr(plant, "has_observations") for plant in plants)


def confirmed_open_imports() -> QuerySet[ProductionImportJob]:
    return ProductionImportJob.objects.filter(
        status__in=OPEN_IMPORT_STATUSES, confirmed_at__isnull=False
    )


def files_not_counted_yet(now: datetime) -> QuerySet[ProductionImportJob]:
    """Confirmed files that no forecast counts yet: still being saved, or saved since the plant's
    last calculation."""
    calculated = _live_paid(now).filter(plant_id=OuterRef("plant_id")).order_by("-issued_at", "-pk")
    saved_since = Q(
        status=ProductionImportJobStatus.SUCCEEDED,
        sensors_only=False,
        finished_at__gt=Subquery(calculated.values("issued_at")[:1]),
    )
    return ProductionImportJob.objects.filter(
        saved_since | Q(status__in=OPEN_IMPORT_STATUSES, confirmed_at__isnull=False)
    )


def with_readiness(
    plants: QuerySet[Plant], now: datetime
) -> QuerySet[WithAnnotations[Plant, _ReadinessFields]]:
    facts = valid_site_facts_queryset().filter(plant_id=OuterRef("pk")).order_by("-revision")
    plants = with_latest_regime(with_latest_capacity(with_meter_period(plants)))
    return (
        with_latest_capacity_id(plants, now)
        .select_related("region", "current_configuration", "submission")
        .annotate(
            capacity_pk=F("latest_capacity_id"),
            facts_pk=Subquery(facts.values("pk")[:1]),
            history_start=Subquery(facts.values("history_from")[:1]),
            issued=Exists(issued_as_the_plant_is_now(now)),
            has_proposal=Exists(PlantCodeProposal.objects.open().filter(plant_id=OuterRef("pk"))),
            has_observations=Exists(ProductionObservation.objects.filter(plant_id=OuterRef("pk"))),
            has_confirmed_file=Exists(
                files_not_counted_yet(now).filter(plant_id=OuterRef("pk")),
            ),
        )
    )


def _readiness_states(
    plants: Sequence[Plant], *, now: datetime, target_date: date | None
) -> dict[int, PlantReadinessInput]:
    """None for a plant without a declaration or capacity."""
    if not plants:
        return {}
    annotated: Sequence[WithAnnotations[Plant, _ReadinessFields]] = (
        plants
        if _has_readiness(plants)
        else list(with_readiness(Plant.objects.filter(pk__in=[p.pk for p in plants]), now))
    )
    details = {p.pk: p for p in annotated}
    codes = batched_workspace_code_readiness(
        annotated, [p.pk for p in details.values() if p.has_proposal]
    )
    states: dict[int, PlantReadinessInput] = {}
    windows: dict[int, MeterEvidenceWindow] = {}
    # A plant's own facts bound its evidence closer.
    learning = earliest_learning_start()
    for plant in annotated:
        pk = plant.pk
        record = declaration(plant)
        if record is None or plant.capacity_pk is None:
            continue
        zone = plant.region.timezone
        today = local_day(now, zone)
        _, rows = plant_capacity(plant)
        if not rows:
            continue
        regime = plant_regime(plant)
        current = in_force(regime[1], today) if regime else None
        states[pk] = PlantReadinessInput(
            timezone_name=zone,
            region_status=plant.region.status,
            has_configuration=plant.current_configuration_id is not None,
            measurement_basis=record.measurement_basis,
            rows=begun_by(rows, _judged_day(today, target_date)),
            licence_kind=current.licence_kind if current else None,
            feeds_consumer_at_connection_point=current.feeds_consumer_at_connection_point
            if current
            else None,
            has_confirmed_file=plant.has_confirmed_file,
            market_code=codes[pk],
            has_ever_issued=plant.issued,
            has_facts_in_cell=plant.facts_pk is not None,
        )
        if states[pk].has_live_forecast or (
            not plant.has_observations and codes[pk].connection_state != "connected"
        ):
            continue
        first = max(
            min(today - ANNUAL_WINDOW, learning),
            record.production_start,
            rows[0].first_day,
            plant.history_start or rows[0].first_day,
        )
        windows[pk] = MeterEvidenceWindow(
            plant.current_configuration_id,
            record.measurement_basis,
            first,
            today,
            local_day_bounds(first, zone)[0],
            local_day_bounds(today, zone)[1],
        )
    evidence = batched_meter_evidence(windows, now, details)
    for pk, meter in evidence.items():
        states[pk] = replace(
            states[pk],
            has_meter_evidence=meter.has_evidence,
        )
    computed = [
        pk
        for pk, state in states.items()
        if state.has_live_forecast or (state.has_meter_evidence and state.has_facts_in_cell)
    ]
    for pk, checks in _latest_checks(now, computed).items():
        info, zone = details[pk], states[pk].timezone_name
        matching = [
            check
            for check in checks
            if (check.configuration_id, check.shown_capacity, check.facts_id)
            == (info.current_configuration_id, info.capacity_pk, info.facts_pk)
        ]
        newest = max(
            (check for check in checks if check.status not in LAYOUT_REFUSALS),
            key=attrgetter("reference_at", "slot_at", "target_date"),
            default=None,
        )
        asked = _asked_checks(matching, local_day(now, zone), target_date)
        short = asked if states[pk].has_ever_issued else [c for c in matching if c is newest]
        states[pk] = replace(
            states[pk],
            stored_progress=_first_known(_stored_progress(check, zone) for check in short),
            refused_level=_first_known(map(_refused_level, asked)),
            warned_level=_first_known(map(_warned_level, asked)),
        )
    above = [
        pk
        for pk, state in states.items()
        if state.refused_level is not None or state.warned_level is not None
    ]
    for pk in plants_with_equipment_out(above, now) if above else ():
        states[pk] = replace(states[pk], equipment_out=True)
    return states


def plants_forecast_reasons(
    plants: Sequence[Plant], *, now: datetime, target_date: date | None = None
) -> dict[int, tuple[ForecastReason, ...]]:
    states = _readiness_states(plants, now=now, target_date=target_date)
    return {
        plant.pk: forecast_reasons_for_state(states[plant.pk]) if plant.pk in states else ()
        for plant in plants
    }


def plants_notices(
    plants: Sequence[Plant], *, now: datetime
) -> dict[int, tuple[ForecastReason, ...]]:
    """Why a plant has no forecast, or what to check although it has one."""
    states = _readiness_states(plants, now=now, target_date=None)
    return {
        plant.pk: _notices_for_state(states[plant.pk]) if plant.pk in states else ()
        for plant in plants
    }


def plant_readiness(
    plant: Plant, *, now: datetime, target_date: date
) -> PlantReadinessInput | None:
    return _readiness_states([plant], now=now, target_date=target_date).get(plant.pk)


def plant_forecast_reasons(
    plant: Plant, *, now: datetime | None = None, target_date: date | None = None
) -> tuple[ForecastReason, ...]:
    now = now or timezone.now()
    return plants_forecast_reasons([plant], now=now, target_date=target_date)[plant.pk]


def not_forecast_yet_plants(now: datetime) -> QuerySet[Plant]:
    layout = layout_filters()
    waiting = _approved_waiting(
        refused=layout.refusal,
        computable=layout.computable,
        qualified=Q(region__timezone__in=QUALIFIED_ZONES),
        unissued=~Q(Exists(issued_as_the_plant_is_now(now))),
    )
    return with_latest_capacity_id(Plant.objects.active(), now).filter(
        waiting, region__status=RegionStatus.APPROVED
    )


def not_forecast_yet_reasons_by_region(now: datetime) -> dict[int, tuple[ForecastReason, ...]]:
    plants = list(with_readiness(not_forecast_yet_plants(now), now))
    reasons = plants_forecast_reasons(plants, now=now)
    return {plant.region_id: reasons[plant.pk] for plant in plants}


def not_forecast_yet_region_ids(now: datetime) -> QuerySet[Plant, int]:
    return not_forecast_yet_plants(now).values_list("region_id", flat=True)


def forecast_wait_reasons(
    plant: Plant, now: datetime, target_date: date
) -> tuple[ForecastReason, ...]:
    if plant.region.status not in (RegionStatus.APPROVED, RegionStatus.PENDING):
        return ()
    return plant_forecast_reasons(plant, now=now, target_date=target_date)


# Of a mean above the limit at least one level is above it too.
_A_LEVEL_IS_HIGH = JsonPathExists(
    F("diagnostics"), Value(f"$.method.levels.* ? (@ > {WARNED_LEVEL})")
)


def above_power_by_region(now: datetime) -> dict[int, ForecastReason]:
    """The approved plants whose production is higher than their details allow, with a forecast or
    without."""
    # No check of a day still ahead is older.
    since = now - _CHECKED_AHEAD - timedelta(days=1)
    checks = _live_paid(now).filter(
        plant_id=OuterRef("pk"), reference_at__gte=since, target_date__gte=now.date()
    )
    corrected = MethodIssueVersion.objects.filter(_A_LEVEL_IS_HIGH, issue_id=OuterRef("pk"))
    suspected = Plant.objects.active().filter(
        Exists(checks.filter(Q(_A_LEVEL_IS_HIGH) | Q(Exists(corrected)))),
        region__status=RegionStatus.APPROVED,
    )
    plants = list(with_readiness(suspected, now))
    notices = plants_notices(plants, now=now)
    return {
        plant.region_id: reason
        for plant in plants
        for reason in notices[plant.pk]
        if reason.mean_level is not None
    }
