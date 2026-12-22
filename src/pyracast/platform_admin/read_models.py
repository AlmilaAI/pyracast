from __future__ import annotations

import math
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, TypedDict
from zoneinfo import ZoneInfo

from django.core.paginator import Paginator
from django.db.models import Count, Exists, Max, OuterRef, Q, QuerySet, Subquery, TextChoices
from django.http import QueryDict
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, gettext_noop

from pyracast.accounts.models import ServiceCursor, Tenant
from pyracast.connections.models import SiteBinding
from pyracast.db import read_snapshot
from pyracast.forecast_method.contract import Member
from pyracast.forecasts.budget import OPEN as OPEN_COLLECTIONS
from pyracast.forecasts.models import (
    CollectionEndpoint,
    CollectionJobError,
    CollectionJobStatus,
    ForecastSnapshot,
    SnapshotSourceKind,
)
from pyracast.incidents.detection_state import OutageReferenceUnresolvedReason
from pyracast.json_transforms import KT
from pyracast.metering.directory_models import DirectoryRefresh, DirectoryRefreshStatus
from pyracast.metering.market_controls import RECHECK_WAIT
from pyracast.metering.market_priority import METER
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasJobError,
    EpiasJobStatus,
    LookupOutcome,
    MarketAccount,
    OfficialRequest,
    OfficialResource,
    PlantCodeProposal,
)
from pyracast.metering.official_schedule_status import ScheduleSteps, schedule_steps
from pyracast.metering.plant_code_models import PlantCodeProposalQuerySet
from pyracast.method_forecasts.forecast_update_reconcile import forecast_update_summary
from pyracast.method_forecasts.grid_cells import grid_review_summary
from pyracast.method_forecasts.outage_reference_runtime import current_unresolved_references
from pyracast.method_forecasts.readiness import (
    ForecastReason,
    ForecastWaitCode,
    HistoryProgress,
    ProductionDataRemedy,
    ProgressBasis,
    not_forecast_yet_reasons_by_region,
)
from pyracast.method_forecasts.scheduler import (
    late_mornings,
    missing_tomorrow_reference,
    unreadable_weather,
)
from pyracast.notifications.models import (
    NotificationDeliveryError,
    NotificationDeliveryStatus,
    PreparedMessageKind,
)
from pyracast.notifications.operations import recipient_limit
from pyracast.notifications.recipients import OPEN_DELIVERIES, delivery_recipient_count
from pyracast.orchestration.delivery_health import (
    DISPATCH_LAG,
    TABLES,
    BindingRequests,
    Check,
    Scope,
    Window,
    check,
    delivery_health,
    listed,
    read_broker,
)
from pyracast.orchestration.waiting_steps import (
    CHECK_KEY,
    WaitingStep,
    approvals_waiting,
    plan_linked_plants,
    waiting_steps,
)
from pyracast.plants.calibration_runs import OPEN_STATUSES as OPEN_CALIBRATIONS
from pyracast.plants.events import DisconnectCause
from pyracast.plants.issued_forecasts import latest_current_issue_at
from pyracast.plants.models import (
    AUTOMATIC_CALIBRATION_ACTIONS,
    OPEN_IMPORT_STATUSES,
    CalibrationError,
    CalibrationStatus,
    MountKind,
    Plant,
    PlantConfiguration,
    PlantEvent,
    PlantEventAction,
    ProductionImportJobStatus,
    ProductionImportStopReason,
    RegimeEvidenceKind,
    active_plant,
)
from pyracast.platform_admin.forms import ReviewDecisionForm, WorkspaceSettingsForm
from pyracast.platform_admin.health import PRESENTATION, presented, summarize_health
from pyracast.platform_admin.plant_names import first_plant_name
from pyracast.platform_admin.records import region_records
from pyracast.regions.models import (
    AuditAction,
    AuditEvent,
    LocationChangeStatus,
    Region,
    RegionLocationChangeRequest,
    RegionStatus,
    active_region,
)
from pyracast.regions.operations import canonical_coordinate_decimal
from pyracast.regions.review import REVIEW_DECISIONS

if TYPE_CHECKING:
    from django_stubs_ext import StrOrPromise, StrPromise, WithAnnotations


@dataclass(frozen=True, slots=True)
class IssueAction:
    label: str
    url: str
    since: datetime | None = None


@dataclass(frozen=True)
class PlantSummary:
    id: int
    name: str
    company: str
    plant_name: str
    status: str
    status_label: StrOrPromise
    revision: int
    created_at: datetime
    latitude: float
    longitude: float
    timezone: str
    connection: str
    latest_issue_at: datetime | None
    review_url: str
    issue_reasons: tuple[str, ...] = ()
    issue_time: datetime | None = None
    issue_actions: tuple[IssueAction, ...] = ()


PLANT_SCOPES: frozenset[Scope] = frozenset({"plants", "sites"})
OPERATION_SCOPES: frozenset[Scope] = frozenset(
    {
        "collections",
        "deliveries",
        "metering",
        "calibrations",
        "production_imports",
        "official_schedules",
    }
)
LISTED_BECAUSE = {
    "meter_identity_contradictions": gettext_lazy(
        "Settlement ID changed in EPİAŞ; settlement collection is paused until both identities "
        "are verified."
    ),
    "invalid_reminder_recipients": gettext_lazy(
        "A saved forecast email recipient is not a valid address."
    ),
    "unvalidated_provider_credentials": gettext_lazy(
        "The provider key changed and the connection is not validated."
    ),
    "blocked_provider_credentials": gettext_lazy("The provider rejected the current key."),
    "weather_key_refused": gettext_lazy("The weather data key was refused at the latest update."),
    "official_schedule_capacity_refused": PRESENTATION["official_schedule_capacity_refused"].help,
    "market_response_changed": gettext_lazy(
        "The latest market answer did not match what the collection reads."
    ),
    "provider_cooldowns": gettext_lazy("Provider delay until"),
    "overdue_method_jobs": gettext_lazy("The morning update is waiting past its time."),
    "interrupted_method_jobs": gettext_lazy("The morning update was interrupted."),
    "failed_method_jobs": gettext_lazy("The morning update failed."),
    "plants_not_forecast_yet": PRESENTATION["plants_not_forecast_yet"].help,
    "outage_reference_unresolved": PRESENTATION["outage_reference_unresolved"].help,
    "delayed_shadow_updates": PRESENTATION["delayed_shadow_updates"].help,
}


def error_label(vocabulary: type[TextChoices], code: str) -> StrOrPromise:
    return vocabulary(code).label if code else ""


def own_check(issue: str, scopes: frozenset[Scope]) -> Check | None:
    """The console check a page filters by; a page ignores the other pages' keys."""
    if issue not in PRESENTATION or (selected := check(issue)).scope not in scopes:
        return None
    return selected


class WorkspaceAnnotations(TypedDict):
    workspace_plant_name: str | None
    workspace_has_provider_history: bool
    workspace_binding_id: int | None
    workspace_binding_health: str | None
    workspace_validated_at: datetime | None
    workspace_validated_revision: int | None
    workspace_credential_revision: int | None
    workspace_account_enabled: bool | None
    workspace_authorized_at: datetime | None
    workspace_authentication_failed_revision: int | None
    workspace_request_blocked_until: datetime | None
    workspace_last_collected_at: datetime | None
    workspace_latest_issue_at: datetime | None


def workspace_regions(
    *, include_current_binding: bool = True
) -> QuerySet[WithAnnotations[Region, WorkspaceAnnotations]]:
    history = SiteBinding.objects.filter(region_id=OuterRef("pk"))
    regions = (
        Region.objects.active()
        .select_related("tenant")
        .annotate(
            workspace_plant_name=Subquery(
                Plant.objects.filter(region_id=OuterRef("pk")).order_by("pk").values("name")[:1]
            ),
            workspace_has_provider_history=Exists(history),
            workspace_latest_issue_at=latest_current_issue_at(OuterRef("pk")),
        )
    )
    binding = history.filter(region_revision=OuterRef("revision"))
    snapshot = ForecastSnapshot.objects.filter(
        binding_id=OuterRef("approved_binding_id"),
        source_kind=SnapshotSourceKind.FORECAST,
        job__status=CollectionJobStatus.SUCCEEDED,
        forecastresult__isnull=False,
    ).order_by("-collected_at", "-pk")
    if not include_current_binding:
        binding = binding.none()
        snapshot = snapshot.none()
    return regions.annotate(
        workspace_binding_id=Subquery(binding.values("pk")[:1]),
        workspace_binding_health=Subquery(binding.values("health")[:1]),
        workspace_validated_at=Subquery(binding.values("validated_at")[:1]),
        workspace_validated_revision=Subquery(binding.values("validated_credential_revision")[:1]),
        workspace_credential_revision=Subquery(
            binding.values("provider_account__credential_revision")[:1]
        ),
        workspace_account_enabled=Subquery(binding.values("provider_account__enabled")[:1]),
        workspace_authorized_at=Subquery(binding.values("provider_account__authorized_at")[:1]),
        workspace_authentication_failed_revision=Subquery(
            binding.values("provider_account__authentication_failed_revision")[:1]
        ),
        workspace_request_blocked_until=Subquery(
            binding.values("provider_account__request_blocked_until")[:1]
        ),
        workspace_last_collected_at=Subquery(snapshot.values("collected_at")[:1]),
    ).order_by("-created_at", "-pk")


def late_weather_reasons(window: Window) -> dict[int, tuple[str, ...]]:
    return {
        region_id: (
            _("Weather data late on %(count)s mornings in the last 14 days: %(models)s")
            % {"count": late.count, "models": ", ".join(late.members)},
        )
        for region_id, late in late_mornings(window.now).items()
    }


def unreadable_reasons(window: Window) -> dict[int, tuple[str, ...]]:
    names = tuple(f"unreadable_{member.value}" for member in Member)
    rows = unreadable_weather(window.now).values_list(
        "job__plant__region_id", "job__plant__region__timezone", "job__slot_at", *names
    )
    result = {}
    for region, zone, reference, *flags in rows:
        day = date_format(reference.astimezone(ZoneInfo(zone)), "j M Y")
        result[region] = tuple(
            _("%(model)s: unreadable at the morning update of %(day)s")
            % {"model": member.value, "day": day}
            for member, flag in zip(Member, flags, strict=True)
            if flag
        )
    return result


def _history_text(progress: HistoryProgress) -> str:
    preliminary = progress.basis == ProgressBasis.PRELIMINARY
    if progress.meter_hours < progress.required_meter_hours:
        template = (
            _(
                "Gathering history (preliminary check, as of %(date)s): up to %(days)s of"
                " %(required_days)s days, %(meter_hours)s of %(required_meter_hours)s "
                "hours."
            )
            if preliminary
            else _(
                "Gathering history: %(days)s of %(required_days)s days, %(meter_hours)s "
                "of %(required_meter_hours)s hours, as of %(date)s."
            )
        )
    elif progress.daylight_hours is not None:
        template = (
            _(
                "Gathering history (preliminary check, as of %(date)s): up to %(hours)s "
                "of %(required_hours)s daylight hours (%(days)s of %(required_days)s "
                "days)."
            )
            if preliminary
            else _(
                "Gathering history: %(days)s of %(required_days)s days, %(hours)s of "
                "%(required_hours)s daylight hours, as of %(date)s."
            )
        )
    else:
        template = (
            _(
                "Gathering history (preliminary check, as of %(date)s): up to %(days)s of"
                " %(required_days)s days."
            )
            if preliminary
            else _("Gathering history: %(days)s of %(required_days)s days, as of %(date)s.")
        )
    return template % {
        "date": date_format(progress.as_of, "j F"),
        "days": min(progress.meter_days, progress.required_meter_days),
        "required_days": progress.required_meter_days,
        "meter_hours": progress.meter_hours,
        "required_meter_hours": progress.required_meter_hours,
        "hours": min(progress.daylight_hours or 0, progress.required_daylight_hours),
        "required_hours": progress.required_daylight_hours,
    }


def _layout_texts(reason: ForecastReason) -> tuple[str, ...]:
    code = ForecastWaitCode
    if reason.code == code.UNSUPPORTED_MOUNTING:
        if reason.mount_kind == MountKind.DUAL_AXIS:
            return (_("Dual-axis tracker is not modelled yet."),)
        if reason.other_description:
            return (
                _("Mount not modelled: %(description)s")
                % {"description": reason.other_description},
            )
        return (_("Mounting type not supported."),)
    if reason.code == code.UNSUPPORTED_SITE_EQUIPMENT:
        texts = []
        if reason.storage_present:
            texts.append(_("Storage is behind the measured meter."))
        if reason.other_generation_present:
            texts.append(_("Other generation shares the net-export meter."))
        return tuple(texts)
    return (
        {
            code.UNDECLARED_ARRAY_DIRECTION: _(
                "Fixed array direction is assumed. Declare the direction the panels face."
            ),
            code.EXPORT_LIMIT_NOT_KNOWN: _("Export limit is not known."),
            code.EXPORT_LIMIT_ZERO: _("Export limit is zero."),
            code.EXPORT_LIMIT_BELOW_INVERTER_CAPACITY: _(
                "Export limit is below declared inverter capacity."
            ),
            code.MISSING_INVERTER_CAPACITY: _(
                "Inverter capacity is not known for this inverter-output meter."
            ),
        }[reason.code],
    )


def console_reason_texts(reason: ForecastReason) -> tuple[str, ...]:
    if reason.first_day is not None:
        return tuple(
            _("From %(date)s: %(reason)s")
            % {"date": date_format(reason.first_day, "j F Y"), "reason": text}
            for text in _layout_texts(reason)
        )
    if reason.remedy is not None:
        return (
            {
                ProductionDataRemedy.MARKET_CODE: _(
                    "No production data yet (market code missing)."
                ),
                ProductionDataRemedy.MARKET_CODE_CONNECT: _(
                    "No production data yet (market code awaiting connection)."
                ),
                ProductionDataRemedy.MARKET_CODE_CORRECT: _(
                    "No production data yet (market code not found)."
                ),
                ProductionDataRemedy.MARKET_CODE_REVIEW: _(
                    "No production data yet (market code in review)."
                ),
                ProductionDataRemedy.MARKET_CODE_HELD: _(
                    "No production data yet (market code connection stopped)."
                ),
                ProductionDataRemedy.MARKET_CODE_CHECKING: _(
                    "No production data yet (checking market code)."
                ),
                ProductionDataRemedy.MARKET_CODE_CONNECTING: _(
                    "No production data yet (connecting market code)."
                ),
                ProductionDataRemedy.AWAITING_MARKET_READINGS: _(
                    "No production data yet (waiting for connected meter readings)."
                ),
                ProductionDataRemedy.PRODUCTION_FILE: _(
                    "No production data yet (no uploaded file)."
                ),
                ProductionDataRemedy.PRODUCTION_FILE_OR_MARKET_CODE: _("No production data yet."),
            }[reason.remedy],
        )
    if reason.progress is not None:
        return (_history_text(reason.progress),)
    return (
        {
            ForecastWaitCode.IN_REVIEW: _("Waiting for approval."),
            ForecastWaitCode.WAITING_FOR_WEATHER_DATA: _("Waiting for weather data."),
            ForecastWaitCode.DOWNLOADING_WEATHER_HISTORY: _("Downloading weather history."),
            ForecastWaitCode.GATHERING_HISTORY: _(
                "Gathering initial history before first forecast."
            ),
        }[reason.code],
    )


def not_forecast_yet_reasons(window: Window) -> dict[int, tuple[str, ...]]:
    return {
        region_id: tuple(text for reason in reasons for text in console_reason_texts(reason))
        for region_id, reasons in not_forecast_yet_reasons_by_region(window.now).items()
    }


OUTAGE_REFERENCE_UNRESOLVED_REASONS: Mapping[OutageReferenceUnresolvedReason, StrPromise] = {
    OutageReferenceUnresolvedReason.FIT_NOT_ESTABLISHED: gettext_lazy(
        "Baseline could not freeze on available history. Check capacity and recorded outages, "
        "or wait for more comparable days."
    ),
    OutageReferenceUnresolvedReason.PAIRED_INCONSISTENT_WEEKS: gettext_lazy(
        "Candidate references disagreed across holdout weeks. Waiting for more comparable weeks."
    ),
    OutageReferenceUnresolvedReason.SINGLE_SOURCE_ACCURACY_REFUSED: gettext_lazy(
        "Holdout error or bias exceeded the acceptance limit. Check capacity and recorded "
        "outages, or wait for cleaner history."
    ),
    OutageReferenceUnresolvedReason.SINGLE_SOURCE_SEASONAL_REFUSED: gettext_lazy(
        "Needs passing holdout coverage from two calendar quarters two apart. Re-checked "
        "automatically as seasons accumulate."
    ),
    OutageReferenceUnresolvedReason.SATELLITE_AREA_UNSUPPORTED: gettext_lazy(
        "Plant location is outside satellite irradiance coverage. An outage reference cannot "
        "be established automatically for this location."
    ),
    OutageReferenceUnresolvedReason.PAIRED_REFERENCE_UNAVAILABLE: gettext_lazy(
        "Bound reference connection is unavailable or unverified. Validate and verify the "
        "reference connection or re-enable its account."
    ),
    OutageReferenceUnresolvedReason.SATELLITE_ACCESS_UNAVAILABLE: gettext_lazy(
        "Satellite irradiance access is unavailable or blocked. Check the weather credential, "
        "account exposure buffer and open weather incidents in Settings."
    ),
}


def outage_reference_unresolved_reasons(_window: Window) -> dict[int, tuple[str, ...]]:
    return {
        region_id: (str(OUTAGE_REFERENCE_UNRESOLVED_REASONS[reason]),)
        for region_id, reason in current_unresolved_references().items()
    }


REASONS: Mapping[str, Callable[[Window], dict[int, tuple[str, ...]]]] = {
    "morning_weather_late": late_weather_reasons,
    "weather_unreadable": unreadable_reasons,
    "plants_not_forecast_yet": not_forecast_yet_reasons,
    "outage_reference_unresolved": outage_reference_unresolved_reasons,
}


def _plan_page(region_id: int, fragment: str) -> str:
    return f"{reverse('admin:workspace_official_schedules', args=(region_id,))}{fragment}"


STEP_ACTIONS: Mapping[WaitingStep, tuple[StrPromise, Callable[[int], str]]] = {
    WaitingStep.PLANT_REVIEW: (
        gettext_lazy("Review the new plant"),
        lambda region_id: reverse("admin:workspace_plant", args=(region_id,)),
    ),
    WaitingStep.LOCATION_CHANGE_REVIEW: (
        gettext_lazy("Review the location change"),
        lambda region_id: reverse(
            "admin:workspace_plant", args=(region_id,), fragment="location-title"
        ),
    ),
    WaitingStep.PLAN_LINK_REVIEW: (
        gettext_lazy("Review the plant and units"),
        lambda region_id: _plan_page(region_id, "?advanced=1#catalog-title"),
    ),
    WaitingStep.PLAN_BASIS_UNCONFIRMED: (
        gettext_lazy("Confirm what the plan measures"),
        lambda region_id: _plan_page(region_id, "#basis-title"),
    ),
    WaitingStep.OUTAGE_REFERENCE_MISSING: (
        gettext_lazy("Check the outage reference"),
        lambda region_id: reverse("admin:workspace_plant", args=(region_id,)),
    ),
    WaitingStep.PLANT_CODE_UNRESOLVED: (
        gettext_lazy("Check the plant code"),
        lambda region_id: production_review_url(region_id),
    ),
}


ACTIONABLE_OUTAGE_ACTIONS: Mapping[
    OutageReferenceUnresolvedReason | None, tuple[StrPromise, Callable[[int], str]]
] = {
    OutageReferenceUnresolvedReason.PAIRED_REFERENCE_UNAVAILABLE: (
        gettext_lazy("Check the outage reference connection"),
        lambda region_id: reverse("admin:workspace_plant", args=(region_id,)),
    ),
    OutageReferenceUnresolvedReason.SATELLITE_ACCESS_UNAVAILABLE: (
        gettext_lazy("Check satellite weather access"),
        lambda _region_id: reverse("admin:workspace_settings", fragment="weather-history"),
    ),
}


def _waiting_step_action(
    step: WaitingStep,
    region_id: int,
    unresolved: Mapping[int, OutageReferenceUnresolvedReason],
    since: datetime | None,
) -> IssueAction:
    label, make_url = (
        ACTIONABLE_OUTAGE_ACTIONS.get(
            unresolved.get(region_id), STEP_ACTIONS[WaitingStep.OUTAGE_REFERENCE_MISSING]
        )
        if step == WaitingStep.OUTAGE_REFERENCE_MISSING
        else STEP_ACTIONS[step]
    )
    return IssueAction(str(label), make_url(region_id), since)


def waiting_step_actions(now: datetime) -> dict[int, tuple[IssueAction, ...]]:
    unresolved = current_unresolved_references()
    sent = approvals_waiting()
    return {
        region_id: tuple(
            _waiting_step_action(step, region_id, unresolved, sent.get(region_id, {}).get(step))
            for step in steps
        )
        for region_id, steps in waiting_steps(now, unresolved=unresolved, approvals=sent).items()
    }


def listed_because(
    issue: str,
    region: WithAnnotations[Region, WorkspaceAnnotations],
    now: datetime,
    details: tuple[str, ...],
) -> tuple[tuple[str, ...], datetime | None]:
    if issue == "tomorrow_missing":
        update = missing_tomorrow_reference(now).astimezone(ZoneInfo(region.timezone))
        day = update.date() + timedelta(days=1)
        return (
            _("No new forecast for %(day)s. Morning update: %(update)s")
            % {"day": date_format(day, "j M"), "update": date_format(update, "j M Y, H:i T")},
        ), None
    if details:
        return details, None
    if issue == "regions_without_recent_forecasts":
        if region.workspace_last_collected_at is None:
            return (_("No provider forecast yet."),), None
        return (_("Last provider forecast"),), region.workspace_last_collected_at
    if issue == "provider_cooldowns":
        return (str(LISTED_BECAUSE[issue]),), region.workspace_request_blocked_until
    return (str(LISTED_BECAUSE[issue]),), None


def summarize_plant(
    region: WithAnnotations[Region, WorkspaceAnnotations],
    issue: str = "",
    *,
    now: datetime | None = None,
    details: tuple[str, ...] = (),
    actions: tuple[IssueAction, ...] = (),
) -> PlantSummary:
    now = now if now is not None else timezone.now()
    issue_reasons, issue_time = (
        listed_because(issue, region, now, details) if issue and not actions else ((), None)
    )
    connection = gettext_noop("Healthy")
    if region.workspace_binding_id is None:
        connection = gettext_noop("Not configured") if region.workspace_has_provider_history else ""
    elif (
        not region.workspace_account_enabled
        or region.workspace_authorized_at is None
        or region.workspace_binding_health == "error"
        or region.workspace_authentication_failed_revision == region.workspace_credential_revision
    ):
        connection = gettext_noop("Needs attention")
    elif (
        region.workspace_request_blocked_until is not None
        and region.workspace_request_blocked_until > now
    ):
        connection = gettext_noop("Provider delay")
    elif (
        region.workspace_validated_at is None
        or region.workspace_validated_revision != region.workspace_credential_revision
    ):
        connection = gettext_noop("Needs validation")
    return PlantSummary(
        id=region.pk,
        name=region.name,
        company=region.tenant.name,
        plant_name=region.workspace_plant_name or region.name,
        status=region.status,
        status_label=RegionStatus(region.status).label,
        revision=region.revision,
        created_at=region.created_at,
        latitude=region.latitude,
        longitude=region.longitude,
        timezone=region.timezone,
        connection=connection,
        latest_issue_at=region.workspace_latest_issue_at,
        review_url=reverse(
            "admin:workspace_plant",
            args=(region.pk,),
            fragment="production-data-title" if issue == "meter_identity_contradictions" else None,
        ),
        issue_reasons=issue_reasons,
        issue_time=issue_time,
        issue_actions=actions,
    )


def plant_list_context(
    query: str, status: str, page: str, issue: str = "", *, location_change: str = ""
) -> dict[str, Any]:
    with read_snapshot():
        now = timezone.now()
        regions = workspace_regions()
        if location_change == LocationChangeStatus.PENDING:
            regions = regions.filter(
                regionlocationchangerequest__status=LocationChangeStatus.PENDING
            ).distinct()
        else:
            location_change = ""
        selected = own_check(issue, PLANT_SCOPES)
        details: dict[int, tuple[str, ...]] = {}
        actions: dict[int, tuple[IssueAction, ...]] = {}
        if selected is not None:
            window = Window(now, DISPATCH_LAG)
            if issue == CHECK_KEY:
                actions = waiting_step_actions(now)
                identifiers = list(actions)
            elif read_reasons := REASONS.get(issue):
                details = read_reasons(window)
                identifiers = list(details)
            else:
                identifiers = list(listed(selected, window).values_list("pk", flat=True))
            regions = regions.filter(pk__in=identifiers)
        if query:
            regions = regions.filter(
                Q(name__icontains=query)
                | Q(tenant__name__icontains=query)
                | Q(plant__name__icontains=query)
            ).distinct()
        if status in RegionStatus.values:
            regions = regions.filter(status=status)
        else:
            status = ""
        page_obj = Paginator(regions, 20).get_page(page)
        issue = selected.key if selected else ""
        return {
            "plants": [
                summarize_plant(
                    region,
                    issue,
                    now=now,
                    details=details.get(region.pk, ()),
                    actions=actions.get(region.pk, ()),
                )
                for region in page_obj
            ],
            "page_obj": page_obj,
            "q": query,
            "status": status,
            "status_choices": RegionStatus.choices,
            "health_filter": presented(issue, page_obj.paginator.count) if selected else None,
            "location_change": location_change,
        }


@dataclass(frozen=True, slots=True)
class ScheduleOverviewRow:
    name: str
    company: str
    location: str
    url: str
    steps: ScheduleSteps


def _schedule_overview_rows(now: datetime) -> list[ScheduleOverviewRow]:
    candidates = (
        plan_linked_plants()
        .filter(region__tenant__is_internal=False)
        .select_related("region__tenant")
        .order_by("name", "pk")
    )
    rows = []
    for plant in candidates:
        steps = schedule_steps(plant, now)
        if steps.review or steps.basis or steps.missed:
            rows.append(
                ScheduleOverviewRow(
                    plant.name,
                    plant.region.tenant.name,
                    plant.region.name,
                    reverse("admin:workspace_official_schedules", args=(plant.region_id,)),
                    steps,
                )
            )
    return rows


@dataclass(frozen=True, slots=True)
class MarketProductionAttention:
    plant_name: str
    review_url: str
    reason: str


@dataclass(frozen=True, slots=True)
class MarketProductionOverview:
    counts: tuple[tuple[str, int], ...]
    paused_until: datetime | None
    last_call: str
    last_status: str
    request: str
    request_url: str
    attention: tuple[MarketProductionAttention, ...]

    @property
    def visible(self) -> bool:
        return bool(
            self.counts or self.paused_until or self.last_call or self.request or self.attention
        )


def production_review_url(region_id: int) -> str:
    return reverse("admin:workspace_plant", args=(region_id,), fragment="production-data-title")


def _market_request(account: MarketAccount | None, now: datetime) -> tuple[str, str]:
    if account is None or not account.kind or account.work_id is None:
        return "", ""
    if (
        account.lease_token is not None
        and account.lease_expires_at is not None
        and account.lease_expires_at > now
    ):
        state = _("Market request running")
    elif account.reserved_until is not None and account.reserved_until > now:
        state = _("Market request waiting for a worker")
    else:
        return "", ""
    if account.kind != METER:
        return state, ""
    region_id = (
        EpiasCollectionJob.objects.filter(active_plant("plant__"), pk=account.work_id)
        .values_list("plant__region_id", flat=True)
        .first()
    )
    return state, production_review_url(region_id) if region_id is not None else ""


def _production_attention(
    lookups: PlantCodeProposalQuerySet[PlantCodeProposal],
) -> tuple[MarketProductionAttention, ...]:
    reasons: dict[str, str] = {
        LookupOutcome.NOT_FOUND: _("EIC not found"),
        LookupOutcome.AMBIGUOUS: _("EIC matches several plants"),
        LookupOutcome.MATCHED: _("EIC needs review"),
        LookupOutcome.PENDING: _("EIC needs review"),
    }
    needs_attention = (
        lookups.needs_review()
        .order_by("plant__name", "plant_id")
        .values_list("plant__name", "plant__region_id", "outcome", "manual_error")[:10]
    )
    return tuple(
        MarketProductionAttention(
            name,
            production_review_url(region_id),
            _("EIC verification failed") if manual_error else reasons[outcome],
        )
        for name, region_id, outcome, manual_error in needs_attention
    )


def _market_totals(now: datetime, *, internal: bool) -> dict[str, int]:
    jobs = EpiasCollectionJob.objects.filter(
        active_plant("plant__"), plant__region__tenant__is_internal=internal
    )
    production = jobs.aggregate(
        running=Count("pk", filter=Q(status=EpiasJobStatus.RUNNING, lease_expires_at__gt=now)),
        waiting=Count(
            "pk",
            filter=Q(status=EpiasJobStatus.PENDING)
            | Q(status=EpiasJobStatus.RUNNING, lease_expires_at__lte=now),
        ),
    )
    lookups = PlantCodeProposal.objects.open().filter(
        active_plant("plant__"), plant__region__tenant__is_internal=internal
    )
    live = Q(outcome=LookupOutcome.PENDING, manual_only=False) | Q(verification__isnull=False)
    running = (
        0
        if internal
        else DirectoryRefresh.objects.filter(
            status=DirectoryRefreshStatus.RUNNING, lease_expires_at__gt=now
        ).count()
    )
    return {
        "production_waiting": production["waiting"],
        "production_running": production["running"],
        "eic_waiting": lookups.filter(live).count(),
        "eic_running": running,
    }


def _market_production_overview(now: datetime) -> MarketProductionOverview:
    account = MarketAccount.objects.filter(pk=1).first()
    totals = _market_totals(now, internal=False)
    lookups = PlantCodeProposal.objects.open().filter(
        active_plant("plant__"), plant__region__tenant__is_internal=False
    )
    counts = (
        (_("Production jobs waiting"), totals["production_waiting"]),
        (_("Production jobs running"), totals["production_running"]),
        (_("EIC checks waiting"), totals["eic_waiting"]),
        (_("EIC checks running"), totals["eic_running"]),
    )
    pause = account.provider_pause_until if account is not None else None
    request, request_url = _market_request(account, now)
    return MarketProductionOverview(
        tuple((label, count) for label, count in counts if count),
        pause if pause is not None and pause > now else None,
        str(account.get_last_call_display()) if account is not None else "",
        account.last_call_status if account is not None else "",
        request,
        request_url,
        _production_attention(lookups),
    )


def distinct_observed_plant_count(regions: QuerySet[Region]) -> int:
    held = EpiasConnection.objects.filter(
        Q(enabled=True) | Q(reconnect_required=True), plant__region_id=OuterRef("pk")
    )
    proposed = PlantCodeProposal.objects.open().filter(plant__region_id=OuterRef("pk"))
    records = regions.order_by().values_list(
        "latitude",
        "longitude",
        Subquery(held.values("eic")[:1]),
        Subquery(proposed.values("eic")[:1]),
    )
    codes = set()
    coded = set()
    uncoded = set()
    for lat, lon, current, proposal in records.iterator():
        place = canonical_coordinate_decimal(lat), canonical_coordinate_decimal(lon)
        if code := (current or proposal or "").strip().upper():
            codes.add(code)
            coded.add(place)
        else:
            uncoded.add(place)
    return len(codes) + len(uncoded - coded)


def overview_context() -> dict[str, Any]:
    now = timezone.now()
    regions = workspace_regions().filter(tenant__is_internal=False)
    internal = Region.objects.active().filter(tenant__is_internal=True)
    totals = internal.aggregate(
        plants=Count("pk"),
        **{state: Count("pk", filter=Q(status=state)) for state in RegionStatus.values},
    )
    totals["workspaces"] = Tenant.objects.filter(is_internal=True).count()
    totals.update(_market_totals(now, internal=True))
    health = delivery_health(now)
    counts = dict.fromkeys(RegionStatus.values, 0)
    counts.update(
        {
            row["status"]: row["count"]
            for row in regions.values("status").annotate(count=Count("pk")).order_by()
        }
    )
    counts["distinct_observed_plants"] = distinct_observed_plant_count(Region.objects.active())
    counts["needs_attention"] = sum(
        summarize_plant(region).connection == "Needs attention" for region in regions
    )
    counts["location_changes"] = RegionLocationChangeRequest.objects.filter(
        active_region("region__"),
        status=LocationChangeStatus.PENDING,
        region__tenant__is_internal=False,
    ).count()
    return {
        "counts": counts,
        "internal_counts": totals,
        "internal_totals": [
            (label, totals[key])
            for label, key in (
                (_("Internal plants"), "plants"),
                (_("Internal approved"), "approved"),
                (_("Internal in review"), "pending"),
                (_("Suspended"), "suspended"),
                (_("Internal production jobs waiting"), "production_waiting"),
                (_("Internal production jobs running"), "production_running"),
                (_("EIC checks waiting"), "eic_waiting"),
                (_("EIC checks running"), "eic_running"),
            )
            if totals[key]
        ],
        "schedule_rows": _schedule_overview_rows(now),
        "market_production": _market_production_overview(now),
        "review_plants": [
            summarize_plant(region)
            for region in regions.filter(status=RegionStatus.PENDING).order_by("created_at", "pk")[
                :6
            ]
        ],
        "health": health,
        "health_summary": summarize_health(health),
        "location_change_plants": [
            {
                "id": change.pk,
                "name": change.region.name,
                "company": change.region.tenant.name,
                "created_at": change.created_at,
                "review_url": reverse("admin:workspace_plant", args=(change.region_id,)),
            }
            for change in RegionLocationChangeRequest.objects.filter(
                active_region("region__"), status=LocationChangeStatus.PENDING
            )
            .select_related("region__tenant")
            .order_by("created_at", "pk")[:6]
        ],
        "recent_activity": recent_activity_context(limit=8),
    }


@dataclass(frozen=True, slots=True)
class ActivityRow:
    label: str
    created_at: datetime
    who: str = ""
    place: str = ""
    detail: str = ""


RETIRED_CONFIGURATION_FIELD_LABELS = {
    "inverter_capacity_mw": gettext_lazy("Inverter capacity (MW AC)"),
    "mounting_type": gettext_lazy("Mounting"),
}


def _plant_event_detail(action: str, details: Mapping[str, Any]) -> str:
    if action == PlantEventAction.CONFIGURATION_CREATED:
        names: dict[str, Any] = {
            **RETIRED_CONFIGURATION_FIELD_LABELS,
            **{
                field.name: field.verbose_name for field in PlantConfiguration._meta.concrete_fields
            },
        }
        return ", ".join(str(names.get(name, name)) for name in details.get("changed_fields") or ())
    if action == PlantEventAction.EPIAS_DISCONNECTED and (cause := details.get("cause")):
        return str(DisconnectCause(cause).label)
    if action in (
        PlantEventAction.SUBMISSION_SAVED,
        PlantEventAction.PLANT_CODE_PROPOSED,
    ) and details.get("eic_confirmed_as_registered"):
        return _("Code confirmed as registered")
    if action == PlantEventAction.REGIME_EVIDENCE_RECORDED and (kind := details.get("kind")):
        label = str(RegimeEvidenceKind(kind).label)
        reference = details.get("reference") or ""
        return f"{label}: {reference}" if reference else label
    return ""


def _plant_activity(region_id: int, limit: int) -> list[tuple[datetime, str, int, ActivityRow]]:
    """A person's plant events and the automatic ones that are not calibration routine."""
    rows = (
        PlantEvent.objects.filter(active_plant("plant__"), plant__region_id=region_id)
        .exclude(actor__isnull=True, action__in=AUTOMATIC_CALIBRATION_ACTIONS)
        .order_by("-created_at", "-pk")
        .values_list("pk", "action", "created_at", "actor__username", "details")[:limit]
    )
    return [
        (
            created_at,
            "plant",
            pk,
            ActivityRow(
                str(PlantEventAction(action).label),
                created_at,
                who or _("Automatic"),
                detail=_plant_event_detail(action, details),
            ),
        )
        for pk, action, created_at, who, details in rows
    ]


def recent_activity_context(region_id: int | None = None, *, limit: int = 5) -> list[ActivityRow]:
    """Audit events of live plants and, on the overview, of provider accounts; for one plant, its
    plant events merged in, newest first."""
    events = AuditEvent.objects.filter(
        Q(active_region("region__"), region__isnull=False) | Q(provider_account__isnull=False)
    )
    if region_id is None:
        rows = events.order_by("-created_at", "-pk").values(
            "action",
            "created_at",
            "region__name",
            "actor__username",
            "provider_account__external_account_id",
        )[:limit]
        return [
            ActivityRow(
                str(AuditAction(row["action"]).label),
                row["created_at"],
                row["actor__username"] or "",
                row["region__name"] or row["provider_account__external_account_id"] or "",
            )
            for row in rows
        ]
    audit = [
        (
            created_at,
            "audit",
            pk,
            ActivityRow(str(AuditAction(action).label), created_at, who or _("Automatic")),
        )
        for pk, action, created_at, who in events.filter(region_id=region_id)
        .order_by("-created_at", "-pk")
        .values_list("pk", "action", "created_at", "actor__username")[:limit]
    ]
    merged = sorted(
        [*audit, *_plant_activity(region_id, limit)], key=lambda row: row[:3], reverse=True
    )
    return [entry[3] for entry in merged[:limit]]


# The column each operations list is ordered and windowed by.
WORK_ORDER: Mapping[Scope, str] = {
    "collections": "created_at",
    "deliveries": "scheduled_for",
    "metering": "scheduled_for",
    "calibrations": "created_at",
    "production_imports": "created_at",
}
WORK_REGION: Mapping[Scope, str] = {
    "collections": "binding__region_id",
    "deliveries": "schedule__region_id",
    "metering": "plant__region_id",
    "calibrations": "plant__region_id",
    "production_imports": "plant__region_id",
}
WORK_WINDOW = timedelta(hours=24)
WORK_PAGE_SIZE = 20
# Rows in these statuses stay listed whatever their age. A metering job awaiting publication is
# never claimed again: a later night's job asks EPIAS for the same period anew.
OPEN_WORK: Mapping[Scope, tuple[str, ...]] = {
    "collections": OPEN_COLLECTIONS,
    "deliveries": OPEN_DELIVERIES,
    "metering": (EpiasJobStatus.PENDING, EpiasJobStatus.RUNNING),
    "calibrations": OPEN_CALIBRATIONS,
    "production_imports": OPEN_IMPORT_STATUSES,
}


def _work_tables(
    region_id: int | None, selected: Check | None, window: Window
) -> dict[Scope, QuerySet[Any]]:
    def rows(scope: Scope) -> QuerySet[Any]:
        if selected is not None and selected.scope == scope:
            return listed(selected, window)
        return TABLES[scope]()

    tables: dict[Scope, QuerySet[Any]] = {
        "collections": rows("collections")
        .annotate(
            display_plant_name=first_plant_name("binding__region_id", "binding__region__name")
        )
        .select_related("binding__region__tenant"),
        "deliveries": rows("deliveries")
        .annotate(
            display_plant_name=first_plant_name("schedule__region_id", "schedule__region__name")
        )
        .select_related("schedule__region__tenant")
        .prefetch_related("recipient_rows"),
        "metering": rows("metering").select_related("plant__region__tenant"),
        "calibrations": rows("calibrations").select_related("plant__region__tenant"),
        "production_imports": rows("production_imports").select_related("plant__region__tenant"),
    }
    return {
        scope: (
            table if region_id is None else table.filter(**{WORK_REGION[scope]: region_id})
        ).order_by(f"-{WORK_ORDER[scope]}", "-pk")
        for scope, table in tables.items()
    }


def _collection_row(row: Any) -> dict[str, Any]:
    return {
        "id": row.pk,
        "plant_name": row.display_plant_name,
        "company": row.binding.region.tenant.name,
        "status": row.status,
        "kind": _("Forecast")
        if row.endpoint == CollectionEndpoint.FORECASTS
        else _("Past estimates"),
        "target_date": row.target_date,
        "status_label": CollectionJobStatus(row.status).label,
        "scheduled_for": row.scheduled_for,
        "last_error": row.last_error,
        "error_label": error_label(CollectionJobError, row.last_error),
        "attempts": row.attempts,
        "review_url": reverse("admin:workspace_plant", args=(row.binding.region_id,)),
    }


def _delivery_row(row: Any) -> dict[str, Any]:
    return {
        "id": row.pk,
        "plant_name": row.display_plant_name,
        "company": row.schedule.region.tenant.name,
        "recipient_count": delivery_recipient_count(row),
        "status": row.status,
        "status_label": NotificationDeliveryStatus(row.status).label,
        "scheduled_for": row.scheduled_for,
        "sent_at": row.sent_at,
        "last_error": row.last_error,
        "gate": row.gate,
        "gate_label": row.get_gate_display(),
        "target_date": row.target_date,
        "cutoff_at": row.cutoff_at,
        "predecessor_id": row.predecessor_id,
        "update_decision_reason": row.update_decision_reason,
        "error_label": error_label(NotificationDeliveryError, row.last_error)
        or row.get_update_decision_reason_display(),
        "attempts": row.attempts,
        "review_url": reverse("admin:workspace_plant", args=(row.schedule.region_id,)),
        "forecast_status": (
            _("Forecast unavailable")
            if row.forecast_kind == PreparedMessageKind.UNAVAILABLE
            else _("Partial forecast")
            if row.forecast_complete is False
            else ""
        ),
    }


def _metering_row(row: Any) -> dict[str, Any]:
    return {
        "id": row.pk,
        "plant_name": row.plant.name,
        "company": row.plant.region.tenant.name,
        "source_label": (
            _("Reported production")
            if row.source_kind == "realtime_generation"
            else _("Settlement production")
        ),
        "target_date": row.target_date,
        "period_end_day": row.period_end_day,
        "scheduled_for": row.scheduled_for,
        "available_at": row.available_at,
        "status": row.status,
        "status_label": (
            _("Waiting for provider publication")
            if row.status == EpiasJobStatus.AWAITING_PUBLICATION
            else EpiasJobStatus(row.status).label
        ),
        "error_label": (
            ""
            if row.status == EpiasJobStatus.AWAITING_PUBLICATION
            and row.last_error == EpiasJobError.UNPUBLISHED_DATA
            else error_label(EpiasJobError, row.last_error)
        ),
        "review_url": reverse("admin:workspace_plant", args=(row.plant.region_id,))
        + "#epias-title",
    }


def _calibration_row(run: Any) -> dict[str, Any]:
    return {
        "id": run.pk,
        "plant_name": run.plant.name,
        "company": run.plant.region.tenant.name,
        "window_start": run.window_start,
        "window_end": run.window_end,
        "created_at": run.created_at,
        "status": run.status,
        "status_label": CalibrationStatus(run.status).label,
        "attempts": run.attempts,
        "error_label": error_label(CalibrationError, run.last_error),
        "review_url": reverse("admin:workspace_plant", args=(run.plant.region_id,)),
    }


PRODUCTION_IMPORT_STATUS_LABELS: Mapping[str, StrPromise] = {
    ProductionImportJobStatus.UPLOADED: gettext_lazy("Uploaded"),
    ProductionImportJobStatus.ANALYSING: gettext_lazy("Analysing"),
    ProductionImportJobStatus.REVIEW: gettext_lazy("Awaiting confirmation"),
    ProductionImportJobStatus.QUEUED: gettext_lazy("Queued"),
    ProductionImportJobStatus.WRITING: gettext_lazy("Writing"),
    ProductionImportJobStatus.SUCCEEDED: gettext_lazy("Succeeded"),
    ProductionImportJobStatus.STOPPED: gettext_lazy("Stopped"),
    ProductionImportJobStatus.REFUSED: gettext_lazy("Refused"),
    ProductionImportJobStatus.CANCELLED: gettext_lazy("Cancelled"),
    ProductionImportJobStatus.EXPIRED: gettext_lazy("Expired"),
}
PRODUCTION_IMPORT_STOP_REASON_LABELS: Mapping[str, StrPromise] = {
    ProductionImportStopReason.ATTEMPTS_EXHAUSTED: gettext_lazy("Attempts exhausted"),
    ProductionImportStopReason.BASIS_CHANGED: gettext_lazy("Measurement basis changed"),
    ProductionImportStopReason.CODE_RUN_CHANGED: gettext_lazy("Code run changed"),
    ProductionImportStopReason.CONFIGURATION_CHANGED: gettext_lazy("Configuration changed"),
    ProductionImportStopReason.CAPACITY_CHANGED: gettext_lazy("Capacity changed"),
    ProductionImportStopReason.REVISIONS_CHANGED: gettext_lazy("Production records changed"),
    ProductionImportStopReason.FILE_REFUSED: gettext_lazy("File refused"),
    ProductionImportStopReason.NO_VALID_ROWS: gettext_lazy("No valid rows"),
    ProductionImportStopReason.CANCELLED: gettext_lazy("Cancelled"),
    ProductionImportStopReason.TRASHED: gettext_lazy("Plant moved to trash"),
    ProductionImportStopReason.EXPIRED: gettext_lazy("Expired"),
}


def _production_import_row(job: Any) -> dict[str, Any]:
    return {
        "id": job.pk,
        "plant_name": job.plant.name,
        "company": job.plant.region.tenant.name,
        "status": job.status,
        "status_label": PRODUCTION_IMPORT_STATUS_LABELS[job.status],
        "created_at": job.created_at,
        "attempts": job.attempts,
        "error_label": (
            PRODUCTION_IMPORT_STOP_REASON_LABELS[job.stop_reason] if job.stop_reason else ""
        ),
        "review_url": production_review_url(job.plant.region_id),
    }


WORK_ROWS: Mapping[Scope, Callable[[Any], dict[str, Any]]] = {
    "collections": _collection_row,
    "deliveries": _delivery_row,
    "metering": _metering_row,
    "calibrations": _calibration_row,
    "production_imports": _production_import_row,
}


def recent_work_context(
    region_id: int | None = None,
    limit: int = 20,
    *,
    issue: str = "",
    now: datetime | None = None,
    scopes: Collection[Scope] | None = None,
) -> dict[str, Any]:
    window = Window(now or timezone.now(), DISPATCH_LAG)
    tables = _work_tables(region_id, own_check(issue, OPERATION_SCOPES), window)
    selected_scopes = tuple(tables) if scopes is None else scopes
    return {
        scope: [WORK_ROWS[scope](row) for row in tables[scope][:limit]] for scope in selected_scopes
    }


def _page_url(query: QueryDict, key: str, number: int) -> str:
    linked = query.copy()
    linked[key] = str(number)
    return f"?{linked.urlencode()}"


def _window_url(query: QueryDict, window: str) -> str:
    """The same query in another window; each list starts again at its first page."""
    linked = query.copy()
    for key in [key for key in linked if key == "window" or key.endswith("_page")]:
        del linked[key]
    if window == "all":
        linked["window"] = window
    return f"?{linked.urlencode()}" if linked else ""


def work_pages(
    selected: Check | None, section: str, now: datetime, query: QueryDict
) -> dict[str, Any]:
    """Each operations list the section shows, as one page; on the unfiltered page the rows of
    the last 24 hours and every open row, unless the query asks for all work."""
    recent = not section and query.get("window") != "all"
    context: dict[str, Any] = {}
    for scope, table in _work_tables(None, selected, Window(now, DISPATCH_LAG)).items():
        if section and section != scope:
            continue
        if recent:
            table = table.filter(
                Q(**{f"{WORK_ORDER[scope]}__gte": now - WORK_WINDOW})
                | Q(status__in=OPEN_WORK[scope])
            )
        key = f"{scope}_page"
        page = Paginator(table, WORK_PAGE_SIZE).get_page(query.get(key))
        context[scope] = [WORK_ROWS[scope](row) for row in page]
        context[key] = page
        context[f"{scope}_links"] = {
            "previous": _page_url(query, key, page.number - 1) if page.has_previous() else "",
            "next": _page_url(query, key, page.number + 1) if page.has_next() else "",
        }
    context["work_window"] = "" if section else "recent" if recent else "all"
    context["window_links"] = {"recent": _window_url(query, ""), "all": _window_url(query, "all")}
    return context


def provider_request_rows(requests: tuple[BindingRequests, ...]) -> list[dict[str, Any]]:
    names = dict(
        SiteBinding.objects.filter(pk__in=[item.binding_id for item in requests])
        .annotate(display_plant_name=first_plant_name("region_id", "region__name"))
        .values_list("pk", "display_plant_name")
    )
    return [
        {"plant_name": names[item.binding_id], "today": item.today, "busiest_day": item.busiest_day}
        for item in requests
    ]


def _official_operations(selected: Check | None, now: datetime, query: QueryDict) -> dict[str, Any]:
    incidents = (
        listed(selected, Window(now, DISPATCH_LAG))
        if selected
        else TABLES["official_schedules"]().filter(status="open")
    )
    outstanding = OfficialRequest.objects.filter(
        scope_key=OuterRef("scope_key"), status__in=("pending", "running")
    )
    incidents = (
        incidents.select_related("last_attempt__request")
        .annotate(rechecking=Exists(outstanding))
        .order_by("-last_seen_at", "-pk")
    )
    resources = (
        OfficialResource.objects.select_related("stopped_by", "reopened_by")
        .annotate(
            active_plant_count=Count(
                "subscriptions__mapping__plant_id",
                filter=Q(subscriptions__active=True),
                distinct=True,
            ),
            latest_day=Max("officialedition__target_date"),
            incident_count=Count(
                "officialincident", filter=Q(officialincident__status="open"), distinct=True
            ),
        )
        .order_by("uevcb_eic", "pk")
    )
    result: dict[str, Any] = {"show_official_schedules": True, "recheck_before": now - RECHECK_WAIT}
    for key, table in (("official_incidents", incidents), ("official_units", resources)):
        page = Paginator(table, WORK_PAGE_SIZE).get_page(query.get(key))
        result[key] = page
        result[key + "_links"] = {
            "previous": _page_url(query, key, page.number - 1) if page.has_previous() else "",
            "next": _page_url(query, key, page.number + 1) if page.has_next() else "",
        }
    return result


def _claimed_turns() -> list[tuple[str, int, int]]:
    totals: dict[str, list[int]] = {}
    for row in ServiceCursor.objects.filter(workspace_id=0).exclude(scope__startswith="reconcile:"):
        counts = totals.setdefault(row.scope.rpartition(":")[0], [0, 0])
        counts[0] += row.ordinary_claims
        counts[1] += row.internal_claims
    labels = {
        "method": _("Forecast check"),
        "past_day": _("Past estimates"),
        "production_import": _("Production imports"),
        "mail:reminders": _("Forecast email"),
        "mail:notices": _("Workspace notifications"),
    }
    return [
        (
            f"{_('Market data')} {lane[-1]}"
            if lane.startswith("market:t")
            else labels.get(lane, lane),
            counts[0],
            counts[1],
        )
        for lane, counts in sorted(totals.items())
    ]


def _forecast_updates_panel(now: datetime) -> dict[str, Any]:
    summary = forecast_update_summary(now)
    lane_labels = {
        "forward": _("Forward"),
        "background": _("Background"),
        "sweep": _("Pending sweep"),
    }
    status_labels = {
        "pending": _("Pending"),
        "running": _("Running"),
        "retry": _("Retry"),
        "refused": _("Refused"),
        "failed": _("Failed"),
    }
    oldest = summary.get("oldest_due")
    if isinstance(oldest, dict):
        oldest = {
            **oldest,
            "lane_label": lane_labels.get(oldest["lane"], oldest["lane"]),
            "review_url": reverse("admin:workspace_plant", args=(oldest["region_id"],)),
        }
    recent = [
        {
            **item,
            "status_label": status_labels.get(item["status"], item["status"]),
            "review_url": reverse("admin:workspace_plant", args=(item["region_id"],)),
        }
        for item in summary["recent_issues"]
    ]
    return {
        **summary,
        "due_total": summary["due_count"] + summary["dirty_plants_count"],
        "oldest_due": oldest,
        "recent_issues": recent,
    }


def operations_context(issue: str = "", query: QueryDict | None = None) -> dict[str, Any]:
    now = timezone.now()
    health = delivery_health(now, broker=read_broker())
    summary = summarize_health(health)
    selected = own_check(issue, OPERATION_SCOPES)
    dispatch = (
        next((item for item in summary.checks if item.key == "dispatch"), None)
        if issue == "dispatch"
        else None
    )
    section = selected.scope if selected else "dispatch" if dispatch else ""
    return {
        "health": health,
        "health_summary": summary,
        "turns": _claimed_turns(),
        "internal_checks": [
            presented(key, count) for key, count in health.internal_counts.items() if count
        ],
        "health_filter": presented(issue, health.counts[issue]) if selected else dispatch,
        "grid_summary": grid_review_summary(),
        "forecast_updates": _forecast_updates_panel(now),
        "show_collections": not section or section == "collections",
        "show_deliveries": not section or section == "deliveries",
        "show_metering": not section or section == "metering",
        "show_calibrations": not section or section == "calibrations",
        "show_production_imports": not section or section == "production_imports",
        "show_dispatch": not section or section == "dispatch",
        "dispatch_phases": [
            {
                "label": state.phase.label,
                "attempted_at": state.attempted_at,
                "succeeded_at": state.succeeded_at,
                "last_error": state.last_error,
                "duration_ms": state.duration_ms,
                "published": state.published,
                "unhealthy": not state.healthy,
                "state_label": _("Current") if state.healthy else _("Needs attention"),
            }
            for state in health.phases
        ],
        "broker": health.broker,
        "provider_requests": provider_request_rows(health.requests[:20]),
        **(
            _official_operations(selected, now, query or QueryDict())
            if not section or section == "official_schedules"
            else {}
        ),
        **work_pages(selected, section, now, query if query is not None else QueryDict()),
    }


MEAN_EARTH_RADIUS_KM = 6371.0088


def distance_km(start: tuple[float, float], end: tuple[float, float]) -> float:
    """Great-circle distance between two (latitude, longitude) points in degrees, on a sphere of
    the mean Earth radius: a review aid, not a survey measure."""
    lat1, lon1 = map(math.radians, start)
    lat2, lon2 = map(math.radians, end)
    half = (
        math.sin((lat2 - lat1) / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    )
    # Rounding can lift `half` a unit in the last place above 1 for antipodal points.
    return 2 * MEAN_EARTH_RADIUS_KM * math.asin(math.sqrt(min(1.0, half)))


def review_history(region_id: int) -> dict[str, Any]:
    """The latest review decision with its reason, and whether the customer resubmitted the
    plant after it."""
    events = list(
        AuditEvent.objects.filter(
            region_id=region_id, action__in=(*REVIEW_DECISIONS, AuditAction.REGION_RESUBMITTED)
        )
        .annotate(reason=KT("details__reason"))
        .order_by("-created_at", "-pk")
        .values("action", "reason", "created_at")[:2]
    )
    resubmitted = bool(events) and events[0]["action"] == AuditAction.REGION_RESUBMITTED
    decision = events[1 if resubmitted else 0] if len(events) > resubmitted else None
    return {
        "decision": decision and {**decision, "label": AuditAction(decision["action"]).label},
        "resubmitted_at": events[0]["created_at"] if resubmitted else None,
    }


def review_context(region_id: int, *, include_current_binding: bool = True) -> dict[str, Any]:
    region = workspace_regions(include_current_binding=include_current_binding).get(pk=region_id)
    summary = summarize_plant(region)
    work = recent_work_context(region.pk, limit=5, scopes=("collections", "deliveries"))
    return {
        "plant_summary": summary,
        "has_provider_history": region.workspace_has_provider_history,
        "recent_collections": work["collections"],
        "recent_deliveries": work["deliveries"],
        "recent_activity": recent_activity_context(region.pk),
        "region_records": region_records(
            region.pk, has_provider_history=region.workspace_has_provider_history
        ),
        "review_history": review_history(region.pk),
        "review_form": ReviewDecisionForm(
            initial={"expected_revision": region.revision, "expected_status": region.status}
        ),
        "location_changes": [
            {
                "id": change.pk,
                "latitude": change.latitude,
                "longitude": change.longitude,
                "timezone": change.timezone,
                "reason": change.reason,
                "created_at": change.created_at,
                "base_revision": change.base_revision,
                "requested_by": change.requested_by.username,
                "distance_km": distance_km(
                    (region.latitude, region.longitude), (change.latitude, change.longitude)
                ),
            }
            for change in RegionLocationChangeRequest.objects.filter(
                region=region, status=LocationChangeStatus.PENDING
            )
            .select_related("requested_by")
            .order_by("created_at", "pk")
        ],
    }


def settings_context(data: Any = None) -> dict[str, Any]:
    limit = recipient_limit()
    return {
        "recipient_limit": limit,
        "settings_form": WorkspaceSettingsForm(
            data, initial={"max_recipients": limit, "expected_max_recipients": limit}
        ),
    }
