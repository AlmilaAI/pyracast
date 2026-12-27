from __future__ import annotations

import math
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any, TypedDict, cast
from zoneinfo import ZoneInfo

from django.core.paginator import Paginator
from django.db.models import Count, Exists, Max, OuterRef, Q, QuerySet, Subquery, TextChoices
from django.http import QueryDict
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format, number_format
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext

from pyracast.accounts.models import Tenant
from pyracast.db import read_snapshot
from pyracast.forecast_method.contract import Member
from pyracast.json_transforms import KT
from pyracast.metering.code_state import reviewed_market_code
from pyracast.metering.market_controls import RECHECK_WAIT
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasJobError,
    EpiasJobStatus,
    LookupOutcome,
    OfficialRequest,
    OfficialResource,
    PlantCodeProposal,
)
from pyracast.metering.official_schedule_status import ScheduleSteps
from pyracast.metering.plant_code_models import PlantCodeProposalQuerySet
from pyracast.metering.status import meter_silence
from pyracast.method_forecasts.forecast_update_reconcile import forecast_update_summary
from pyracast.method_forecasts.models import MethodSlotJob
from pyracast.method_forecasts.production_record import old_upload_days
from pyracast.method_forecasts.readiness import (
    ForecastReason,
    ForecastWaitCode,
    HistoryProgress,
    ProductionDataRemedy,
    ProgressBasis,
    not_forecast_yet_reasons_by_region,
    plants_forecast_reasons,
    with_readiness,
)
from pyracast.method_forecasts.scheduler import (
    late_mornings,
    missing_tomorrow_reference,
    unreadable_weather,
)
from pyracast.method_forecasts.slots import issuable
from pyracast.notifications.event_messages import Step, awaited_step
from pyracast.notifications.models import (
    NotificationDeliveryError,
    NotificationDeliveryStatus,
    PreparedMessageKind,
    ReminderSchedule,
)
from pyracast.notifications.operations import recipient_limit
from pyracast.notifications.recipients import OPEN_DELIVERIES, delivery_recipient_count
from pyracast.orchestration.delivery_health import (
    DISPATCH_LAG,
    TABLES,
    Check,
    HealthReport,
    PhaseState,
    Scope,
    Window,
    check,
    delivery_health,
    listed,
    listed_customers_first,
    read_broker,
)
from pyracast.orchestration.waiting_steps import (
    CHECK_KEY,
    WaitingStep,
    approvals_waiting,
    waiting_steps,
)
from pyracast.outreach.waiting import waiting
from pyracast.plants.capacity import local_day, plant_capacity, with_latest_capacity
from pyracast.plants.events import DisconnectCause
from pyracast.plants.issued_forecasts import latest_current_issue_at
from pyracast.plants.known_plants.review import compare_public_record
from pyracast.plants.layout import LAYOUT_REFUSALS
from pyracast.plants.models import (
    OPEN_IMPORT_STATUSES,
    MethodIssueStatus,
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
from pyracast.plants.morning_work import SlotStatus, morning_phase
from pyracast.plants.parameters import declaration
from pyracast.plants.present_version import at_the_morning
from pyracast.plants.regime import plant_regime, with_latest_regime
from pyracast.platform_admin.first_page import (
    first_forecasts,
    mail_today,
    past_production,
    problems,
)
from pyracast.platform_admin.forecast_renewal import all_plants_panel, days_left
from pyracast.platform_admin.forms import ReviewDecisionForm, WorkspaceSettingsForm
from pyracast.platform_admin.health import (
    PRESENTATION,
    presented,
    presented_with_silent,
    summarize_health,
)
from pyracast.platform_admin.plan_steps import (
    PLAN_STEPS,
    IssueAction,
    by_customer,
    plan_page,
    plan_step_actions,
    plan_step_rows,
    read_plan_steps,
)
from pyracast.platform_admin.plant_names import first_plant_name
from pyracast.platform_admin.records import all_records, region_records
from pyracast.platform_admin.silent_record import other_workspace_tenants_by_eic
from pyracast.platform_admin.waiting_rows import WaitingRow
from pyracast.regions.customer_order import (
    CustomerRank,
    mailed_regions,
    region_rank,
)
from pyracast.regions.models import (
    AuditAction,
    AuditEvent,
    LocationChangeStatus,
    Region,
    RegionLocationChangeRequest,
    RegionStatus,
    active_region,
)
from pyracast.regions.review import REVIEW_DECISIONS

if TYPE_CHECKING:
    from django_stubs_ext import StrOrPromise, StrPromise, WithAnnotations


@dataclass(frozen=True)
class PlantSummary:
    id: int
    name: str
    company: str
    plant_name: str
    status: str
    status_label: StrOrPromise
    created_at: datetime
    latest_issue_at: datetime | None
    review_url: str
    seen_by: StrOrPromise
    issue_reasons: tuple[str, ...] = ()
    issue_actions: tuple[IssueAction, ...] = ()
    record_verdict: str = ""
    record_verdict_label: StrOrPromise = ""
    record_other_workspace: bool = False


PLANT_SCOPES: frozenset[Scope] = frozenset({"plants", "sites"})
OPERATION_SCOPES: frozenset[Scope] = frozenset(
    {
        "deliveries",
        "metering",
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
    "market_response_changed": gettext_lazy(
        "The latest market answer did not match what the collection reads."
    ),
    "overdue_method_jobs": gettext_lazy("The morning update is waiting past its time."),
    "interrupted_method_jobs": gettext_lazy("The morning update was interrupted."),
}


# The query value of each rank on the plant list, and its words there.
SEEN_BY: Mapping[CustomerRank, tuple[str, StrPromise]] = {
    CustomerRank.MAILED: ("mailed", gettext_lazy("Daily email goes out")),
    CustomerRank.VISIBLE: ("visible", gettext_lazy("Customer can open it")),
    CustomerRank.SILENT: ("silent", gettext_lazy("Only Pyracast")),
}


def _moment(at: datetime) -> str:
    return date_format(timezone.localtime(at), "j M Y, H:i")


def error_label(vocabulary: type[TextChoices], code: str) -> StrOrPromise:
    return vocabulary(code).label if code else ""


def own_check(issue: str, scopes: frozenset[Scope]) -> Check | None:
    """The console check a page filters by; a page ignores the other pages' keys."""
    if issue not in PRESENTATION or (selected := check(issue)).scope not in scopes:
        return None
    return selected


class WorkspaceAnnotations(TypedDict):
    workspace_plant_name: str | None
    workspace_latest_issue_at: datetime | None
    customer_rank: int


def workspace_regions() -> QuerySet[WithAnnotations[Region, WorkspaceAnnotations]]:
    return (
        Region.objects.active()
        .select_related("tenant")
        .annotate(
            workspace_plant_name=Subquery(
                Plant.objects.filter(region_id=OuterRef("pk")).order_by("pk").values("name")[:1]
            ),
            workspace_latest_issue_at=latest_current_issue_at(OuterRef("pk")),
            customer_rank=region_rank(),
        )
        .order_by("customer_rank", "tenant__name", "workspace_plant_name", "pk")
    )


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
    if reason.progress is not None:
        return (_history_text(reason.progress),)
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
                ProductionDataRemedy.MARKET_CODE_CHECKING_AGREED: _(
                    "No production data yet (checking agreed market code)."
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
                ProductionDataRemedy.PRODUCTION_FILE_RECEIVED: _(
                    "No production data yet (production file received)."
                ),
            }[reason.remedy],
        )
    if reason.mean_level is not None:
        return (
            _(
                "Production is higher than the plant's details allow: level %(level)s. Check the "
                "panel power (DC), panel direction, meter point and the unit of the production "
                "values."
            )
            % {"level": number_format(reason.mean_level, 2)},
        )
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


def asked_step_notes(region_ids: Collection[int], now: datetime) -> dict[int, str]:
    """What a firm still has to do although we asked by email."""
    asked = ReminderSchedule.objects.filter(
        region__in=region_ids, enabled=True, step_asked_on__isnull=False
    ).select_related("region")
    return {
        schedule.region_id: _asked_step_note(
            step, schedule.step_asked_on, schedule.step_asked_again_on
        )
        for schedule in asked
        if schedule.step_asked_on is not None and (step := awaited_step(schedule, now))
    }


def _asked_step_note(step: Step, *mailed_on: date | None) -> str:
    days = ", ".join(date_format(day, "j M Y") for day in mailed_on if day)
    return _("Waits for the company: %(step)s. Step emails: %(days)s.") % {
        "step": step.link_label,
        "days": days,
    }


def not_forecast_yet_reasons(window: Window) -> dict[int, tuple[str, ...]]:
    waiting = not_forecast_yet_reasons_by_region(window.now)
    asked = asked_step_notes(waiting, window.now)
    return {
        region_id: (
            *(text for reason in reasons for text in console_reason_texts(reason)),
            *([asked[region_id]] if region_id in asked else ()),
        )
        for region_id, reasons in waiting.items()
    }


def stopped_forecast_reasons(window: Window) -> dict[int, tuple[str, ...]]:
    reasons = not_forecast_yet_reasons(window)
    stopped = listed(check("forecasts_stopped"), window).values_list("pk", flat=True)
    return {region_id: reasons.get(region_id, ()) for region_id in stopped}


def _missing_tomorrow(now: datetime, zone: str) -> date:
    return local_day(missing_tomorrow_reference(now), zone) + timedelta(days=1)


def missing_tomorrow_reasons(window: Window) -> dict[int, tuple[str, ...]]:
    regions = list(listed(check("tomorrow_missing"), window).values_list("pk", flat=True))
    by_day: dict[date, list[Plant]] = {}
    for plant in with_readiness(Plant.objects.filter(region__in=regions), window.now):
        day = _missing_tomorrow(window.now, plant.region.timezone)
        by_day.setdefault(day, []).append(plant)
    return {
        plant.region_id: tuple(
            text for reason in reasons[plant.pk] for text in console_reason_texts(reason)
        )
        for day, plants in by_day.items()
        for reasons in (plants_forecast_reasons(plants, now=window.now, target_date=day),)
        for plant in plants
    }


def above_power_reasons(window: Window) -> dict[int, tuple[str, ...]]:
    regions = listed(check("production_above_power"), window).values_list("pk", flat=True)
    return {region_id: console_reason_texts(window.above_power[region_id]) for region_id in regions}


FAILED_MORNING_REASONS: Mapping[str, StrPromise] = {
    MethodIssueStatus.FACTS_INCOMPLETE: gettext_lazy("the plant's details are incomplete."),
    MethodIssueStatus.NO_CONFIGURATION: gettext_lazy("the plant has no technical details."),
    MethodIssueStatus.TOO_FEW_MEMBERS: gettext_lazy("too few weather runs arrived."),
    MethodIssueStatus.ATTEMPTS_EXHAUSTED: gettext_lazy("all attempts were used up."),
    MethodIssueStatus.METHOD_ERROR: gettext_lazy("the forecast could not be calculated."),
}


def failed_morning_reasons(window: Window) -> dict[int, tuple[str, ...]]:
    regions = list(listed(check("failed_method_jobs"), window).values_list("pk", flat=True))
    jobs = (
        MethodSlotJob.objects.filter(
            morning_phase(),
            at_the_morning("slot_at"),
            issuable(),
            plant__region__in=regions,
            status=SlotStatus.FAILED,
            slot_at__gte=window.recent,
        )
        .exclude(last_error__in=LAYOUT_REFUSALS)
        .order_by("-slot_at")
        .values_list("plant__region_id", "slot_at", "last_error")
    )
    reasons: dict[int, tuple[str, ...]] = {region_id: () for region_id in regions}
    for region_id, slot_at, error in jobs:
        text = _("Morning update of %(slot)s: %(reason)s") % {
            "slot": _moment(slot_at),
            "reason": FAILED_MORNING_REASONS.get(error, error),
        }
        reasons[region_id] = (*reasons[region_id], text)
    return reasons


def silent_meter_reasons(window: Window) -> dict[int, tuple[str, ...]]:
    listed_regions = listed(check("meter_days_missing"), window).values_list("pk", flat=True)
    silence = meter_silence(window.now)
    if silence.giving:
        elsewhere = ngettext(
            "Data still comes for %(count)s other plant. Check that EPİAŞ still publishes this "
            "one and that its market code is right.",
            "Data still comes for %(count)s other plants. Check that EPİAŞ still publishes this "
            "one and that its market code is right.",
            silence.giving,
        ) % {"count": silence.giving}
    elif len(silence.last_days) > 1:
        elsewhere = _(
            "No other plant has data for these days either. Look first at EPİAŞ and at market "
            "collection."
        )
    else:
        elsewhere = str(PRESENTATION["meter_days_missing"].help)
    return {
        region_id: (
            _("Last day with data: %(day)s.") % {"day": date_format(last_day, "j M Y")}
            if (last_day := silence.last_days.get(region_id))
            else _("EPİAŞ has not given a day of data yet."),
            elsewhere,
        )
        for region_id in listed_regions
    }


REASONS: Mapping[str, Callable[[Window], dict[int, tuple[str, ...]]]] = {
    "morning_weather_late": late_weather_reasons,
    "weather_unreadable": unreadable_reasons,
    "plants_not_forecast_yet": not_forecast_yet_reasons,
    "tomorrow_missing": missing_tomorrow_reasons,
    "forecasts_stopped": stopped_forecast_reasons,
    "production_above_power": above_power_reasons,
    "failed_method_jobs": failed_morning_reasons,
    "meter_days_missing": silent_meter_reasons,
}
PRODUCTION_DATA_ISSUES = frozenset({"meter_identity_contradictions", "meter_days_missing"})


def production_review_url(region_id: int) -> str:
    return reverse("admin:workspace_plant", args=(region_id,), fragment="production-data-title")


STEP_ACTIONS: Mapping[WaitingStep, tuple[StrPromise, Callable[[int], str]]] = {
    WaitingStep.PLANT_REVIEW: (
        gettext_lazy("Review the plant"),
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
        lambda region_id: plan_page(region_id, "?advanced=1#catalog-title"),
    ),
    WaitingStep.PLAN_BASIS_UNCONFIRMED: (
        gettext_lazy("Confirm what the plan measures"),
        lambda region_id: plan_page(region_id, "#basis-title"),
    ),
    WaitingStep.PLANT_CODE_UNRESOLVED: (
        gettext_lazy("Check the plant code"),
        production_review_url,
    ),
    WaitingStep.READINGS_MISSING: (
        gettext_lazy("Find the missing production readings"),
        production_review_url,
    ),
}


def _waiting_step_action(step: WaitingStep, region_id: int, since: datetime | None) -> IssueAction:
    label, make_url = STEP_ACTIONS[step]
    return IssueAction(str(label), make_url(region_id), since)


def waiting_step_actions(now: datetime) -> dict[int, tuple[IssueAction, ...]]:
    sent = approvals_waiting()
    return {
        region_id: tuple(
            _waiting_step_action(step, region_id, sent.get(region_id, {}).get(step))
            for step in steps
        )
        for region_id, steps in waiting_steps(now, approvals=sent).items()
    }


def listed_because(
    issue: str,
    region: WithAnnotations[Region, WorkspaceAnnotations],
    now: datetime,
    details: tuple[str, ...],
) -> tuple[str, ...]:
    if issue == "tomorrow_missing":
        return (
            _("No new forecast for %(day)s. Morning update: %(update)s")
            % {
                "day": date_format(_missing_tomorrow(now, region.timezone), "j M"),
                "update": _moment(missing_tomorrow_reference(now)),
            },
            *details,
        )
    return details or (str(LISTED_BECAUSE.get(issue, PRESENTATION[issue].help)),)


def _pending_record_verdicts(
    regions: Sequence[Region],
) -> dict[int, tuple[str, StrOrPromise, bool]]:
    pending = {region.pk: region for region in regions if region.status == RegionStatus.PENDING}
    if not pending:
        return {}
    plants_by_region: dict[int, Plant] = {}
    loaded = with_latest_regime(
        with_latest_capacity(
            Plant.objects.filter(region_id__in=pending)
            .select_related("submission", "current_configuration", "epiasconnection")
            .order_by("pk")
        )
    )
    for plant in loaded:
        plants_by_region.setdefault(plant.region_id, plant)
    plant_ids = [plant.pk for plant in plants_by_region.values()]
    proposals_by_plant: dict[int, PlantCodeProposal] = {
        proposal.plant_id: proposal
        for proposal in PlantCodeProposal.objects.open()
        .filter(plant_id__in=plant_ids)
        .order_by("pk")
    }
    eic_by_region: dict[int, str] = {}
    for region_id, plant in plants_by_region.items():
        connection = getattr(plant, "epiasconnection", None)
        if connection is not None and (connection.enabled or connection.reconnect_required):
            eic_by_region[region_id] = connection.eic
        elif (proposal := proposals_by_plant.get(plant.pk)) is not None:
            eic_by_region[region_id] = proposal.eic
    tenants_by_eic = other_workspace_tenants_by_eic(eic_by_region.values())
    result: dict[int, tuple[str, StrOrPromise, bool]] = {}
    for region_id, region in pending.items():
        pending_plant = plants_by_region.get(region_id)
        eic = eic_by_region.get(region_id, "")
        other_ws = bool(eic and (tenants_by_eic.get(eic, set()) - {region.tenant_id}))
        if pending_plant is None or not eic:
            result[region_id] = ("no_record", _("No record"), other_ws)
            continue
        pending_plant.region = region
        market_code = reviewed_market_code(pending_plant)
        cap = plant_capacity(pending_plant)
        reg = plant_regime(pending_plant)
        comparison = compare_public_record(
            region,
            pending_plant,
            declaration(pending_plant),
            cap[1] if cap is not None else (),
            reg[1] if reg is not None else (),
            eic=market_code.code if market_code is not None else eic,
            verified_eic=market_code is not None,
            registered_name=market_code.registered_name if market_code is not None else "",
        )
        if comparison is None:
            result[region_id] = ("no_record", _("No record"), other_ws)
        elif comparison.verdict == "agrees":
            result[region_id] = ("agrees", _("Agrees with record"), other_ws)
        elif comparison.verdict == "incomplete":
            result[region_id] = ("incomplete", _("Record incomplete"), other_ws)
        else:
            count = len(comparison.differences)
            result[region_id] = (
                "differs",
                ngettext("Differs (%(count)s)", "Differs (%(count)s)", count) % {"count": count},
                other_ws,
            )
    return result


def summarize_plant(
    region: WithAnnotations[Region, WorkspaceAnnotations],
    issue: str = "",
    *,
    now: datetime | None = None,
    details: tuple[str, ...] = (),
    actions: tuple[IssueAction, ...] = (),
    record_verdict: tuple[str, StrOrPromise, bool] = ("", "", False),
) -> PlantSummary:
    now = now if now is not None else timezone.now()
    issue_reasons = listed_because(issue, region, now, details) if issue and not actions else ()
    verdict, verdict_label, other_ws = record_verdict
    return PlantSummary(
        id=region.pk,
        name=region.name,
        company=region.tenant.name,
        plant_name=region.workspace_plant_name or region.name,
        status=region.status,
        status_label=RegionStatus(region.status).label,
        created_at=region.created_at,
        latest_issue_at=region.workspace_latest_issue_at,
        review_url=reverse(
            "admin:workspace_plant",
            args=(region.pk,),
            fragment="production-data-title" if issue in PRODUCTION_DATA_ISSUES else None,
        ),
        seen_by=SEEN_BY[CustomerRank(region.customer_rank)][1],
        issue_reasons=issue_reasons,
        issue_actions=actions,
        record_verdict=verdict,
        record_verdict_label=verdict_label,
        record_other_workspace=other_ws,
    )


@dataclass(frozen=True, slots=True)
class ListedPlants:
    """The plants behind one `issue` of the plant list, by region, and why each is there."""

    key: str
    label: StrOrPromise
    region_ids: Collection[int]
    details: Mapping[int, tuple[str, ...]] = field(default_factory=dict)
    actions: Mapping[int, tuple[IssueAction, ...]] = field(default_factory=dict)


def _listed_plants(issue: str, now: datetime) -> ListedPlants | None:
    if issue == PLAN_STEPS:
        actions = plan_step_actions(now)
        return ListedPlants(issue, _("Plant schedule (KGÜP)"), actions.keys(), actions=actions)
    selected = own_check(issue, PLANT_SCOPES)
    if selected is None:
        return None
    label = PRESENTATION[issue].label
    window = Window(now, DISPATCH_LAG)
    if issue == CHECK_KEY:
        actions = waiting_step_actions(now)
        return ListedPlants(issue, label, actions.keys(), actions=actions)
    if read_reasons := REASONS.get(issue):
        details = read_reasons(window)
        return ListedPlants(issue, label, details.keys(), details=details)
    return ListedPlants(issue, label, list(listed(selected, window).values_list("pk", flat=True)))


def plant_list_context(
    query: str,
    status: str,
    page: str,
    issue: str = "",
    *,
    location_change: str = "",
    seen_by: str = "",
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
        behind = _listed_plants(issue, now)
        if behind is not None:
            regions = regions.filter(pk__in=behind.region_ids)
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
        ranks = {value: rank for rank, (value, _label) in SEEN_BY.items()}
        if seen_by in ranks:
            regions = regions.filter(customer_rank=ranks[seen_by])
        else:
            seen_by = ""
        page_obj = Paginator(regions, 20).get_page(page)
        page_regions = list(page_obj)
        verdicts = _pending_record_verdicts(page_regions)
        plants = [
            summarize_plant(
                region,
                behind.key if behind else "",
                now=now,
                details=behind.details.get(region.pk, ()) if behind else (),
                actions=behind.actions.get(region.pk, ()) if behind else (),
                record_verdict=verdicts.get(region.pk, ("", "", False)),
            )
            for region in page_regions
        ]
        return {
            "plants": plants,
            "page_obj": page_obj,
            "q": query,
            "status": status,
            "status_choices": RegionStatus.choices,
            "seen_by": seen_by,
            "seen_by_choices": tuple(SEEN_BY.values()),
            "health_filter": behind,
            "location_change": location_change,
        }


@dataclass(frozen=True, slots=True)
class MarketProductionAttention:
    plant_name: str
    review_url: str
    reason: str


@dataclass(frozen=True, slots=True)
class EndedProductionFile:
    plant_name: str
    review_url: str
    last_day: date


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


def _internal_totals(now: datetime) -> dict[str, Any]:
    """What waits in internal workspaces; nothing is asked of the database while there is none."""
    totals = {"workspaces": Tenant.objects.filter(is_internal=True).count()}
    if not totals["workspaces"]:
        return totals
    changes = RegionLocationChangeRequest.objects.filter(status=LocationChangeStatus.PENDING)
    totals |= (
        Region.objects.active()
        .filter(tenant__is_internal=True)
        .aggregate(
            plants=Count("pk"),
            location_changes=Count("pk", filter=Exists(changes.filter(region=OuterRef("pk")))),
            **{state: Count("pk", filter=Q(status=state)) for state in RegionStatus.values},
        )
    )
    jobs = EpiasCollectionJob.objects.filter(
        active_plant("plant__"), plant__region__tenant__is_internal=True
    ).aggregate(
        production_running=Count(
            "pk", filter=Q(status=EpiasJobStatus.RUNNING, lease_expires_at__gt=now)
        ),
        production_waiting=Count(
            "pk",
            filter=Q(status=EpiasJobStatus.PENDING)
            | Q(status=EpiasJobStatus.RUNNING, lease_expires_at__lte=now),
        ),
    )
    lookups = PlantCodeProposal.objects.open().filter(
        active_plant("plant__"), plant__region__tenant__is_internal=True
    )
    live = Q(outcome=LookupOutcome.PENDING, manual_only=False) | Q(verification__isnull=False)
    return totals | jobs | {"eic_waiting": lookups.filter(live).count()}


def _ended_production_files(now: datetime) -> tuple[EndedProductionFile, ...]:
    mailed = Plant.objects.active().filter(
        region__in=mailed_regions().filter(
            status=RegionStatus.APPROVED, tenant__is_internal=False, delivery_ends_at=None
        )
    )
    return tuple(
        EndedProductionFile(plant.name, production_review_url(plant.region_id), last_day)
        for plant, last_day in old_upload_days(mailed.order_by("name", "pk"), now).items()
    )


@dataclass(frozen=True, slots=True)
class PlantStep:
    region_id: int
    name: str
    company: str
    actions: tuple[IssueAction, ...]


# The review of a plant and of its new location have their own lists on the page.
_LISTED_APART = frozenset({WaitingStep.PLANT_REVIEW, WaitingStep.LOCATION_CHANGE_REVIEW})
_PLAN_STEPS = frozenset({WaitingStep.PLAN_LINK_REVIEW, WaitingStep.PLAN_BASIS_UNCONFIRMED})


def _plant_steps(
    plan_steps: Mapping[int, ScheduleSteps],
    waiting_at: Mapping[int, tuple[WaitingStep, ...]],
) -> tuple[list[PlantStep], dict[int, str], int]:
    """The open steps at customers' plants; the names of our own plants with one, by region; and
    how many plants have missed plan days."""
    rows = plan_step_rows(plan_steps)
    plants = {plant.region_id: plant for plant, _actions in rows}
    actions = {plant.region_id: list(found) for plant, found in rows}
    others = {
        region_id: rest
        for region_id, steps in waiting_at.items()
        if (rest := [step for step in steps if step not in _LISTED_APART | _PLAN_STEPS])
    }
    if missing := others.keys() - plants.keys():
        found = by_customer(Plant.objects.active().filter(region_id__in=missing))
        plants |= {plant.region_id: plant for plant in found}
    for region_id, rest in others.items():
        actions.setdefault(region_id, []).extend(
            _waiting_step_action(step, region_id, None) for step in rest
        )
    yours, ours = [], {}
    # `by_customer` annotates the rank.
    for plant in sorted(
        cast("Iterable[Any]", plants.values()),
        key=lambda row: (row.rank, row.region.tenant.name, row.name, row.pk),
    ):
        if plant.rank == CustomerRank.SILENT:
            ours[plant.region_id] = plant.name
        else:
            company = plant.region.tenant.name
            step = PlantStep(plant.region_id, plant.name, company, tuple(actions[plant.region_id]))
            yours.append(step)
    missed = sum(bool(plan_steps[plant.pk].missed) for plant, _actions in rows)
    return yours, ours, missed


def overview_context() -> dict[str, Any]:
    now = timezone.now()
    regions = workspace_regions().filter(tenant__is_internal=False)
    location_changes = RegionLocationChangeRequest.objects.filter(
        status=LocationChangeStatus.PENDING
    )
    totals = _internal_totals(now)
    plan_steps = read_plan_steps(now)
    steps = waiting_steps(now, plan_steps=plan_steps)
    health = delivery_health(now, broker=read_broker(), plan_steps=plan_steps, steps=steps)
    waits = waiting(now)
    plant_steps, our_steps, missed = _plant_steps(plan_steps, steps)
    loading = first_forecasts(now)
    past = past_production(now)
    production_lookups = PlantCodeProposal.objects.open().filter(
        active_plant("plant__"), plant__region__tenant__is_internal=False
    )
    pending_review = list(
        regions.filter(status=RegionStatus.PENDING).order_by("created_at", "pk")[:6]
    )
    review_verdicts = _pending_record_verdicts(pending_review)
    past_days_left = days_left()
    endings = [item for item in (loading.ending, past) if item]
    attention = _production_attention(production_lookups)
    ended_files = _ended_production_files(now)
    location_change_rows = [
        {
            "id": change.pk,
            "name": change.region.name,
            "company": change.region.tenant.name,
            "created_at": change.created_at,
            "review_url": reverse("admin:workspace_plant", args=(change.region_id,)),
        }
        for change in location_changes.filter(
            active_region("region__"), region__tenant__is_internal=False
        )
        .select_related("region__tenant")
        .order_by("created_at", "pk")[:6]
    ]
    return {
        "mail": mail_today(now),
        "waiting": [WaitingRow(line) for line in waits.lines],
        "without_an_offer": waits.unanswered,
        "plant_steps": plant_steps,
        "retried_together": missed if missed > 1 else 0,
        "attention": attention,
        "ended_files": ended_files,
        "nothing_for_you": not any(
            (
                waits.lines,
                waits.unanswered,
                plant_steps,
                attention,
                ended_files,
                pending_review,
                location_change_rows,
                past_days_left,
                missed > 1,
            )
        ),
        "endings": endings,
        "nothing_to_do": not any(item.warning for item in endings),
        "past_days_left": past_days_left,
        "stopped_plants": waits.stopped,
        "internal_counts": totals,
        "internal_totals": [
            (label, totals[key])
            for label, key in (
                (_("Internal plants"), "plants"),
                (_("Internal approved"), "approved"),
                (_("Internal in review"), "pending"),
                (_("Location changes"), "location_changes"),
                (_("Suspended"), "suspended"),
                (_("Internal production jobs waiting"), "production_waiting"),
                (_("Internal production jobs running"), "production_running"),
                (_("EIC checks waiting"), "eic_waiting"),
            )
            if totals.get(key)
        ],
        "review_plants": [
            summarize_plant(
                region,
                record_verdict=review_verdicts.get(region.pk, ("", "", False)),
            )
            for region in pending_review
        ],
        "health": health,
        "health_summary": problems(
            summarize_health(health),
            Window(now, DISPATCH_LAG, plan_steps, steps),
            loading=loading.regions,
            our_steps=our_steps,
        ),
        "location_change_plants": location_change_rows,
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
    rows = (
        PlantEvent.objects.filter(active_plant("plant__"), plant__region_id=region_id)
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


def _audit_label(action: str) -> str:
    """After a way back the trail may hold an action that only a later version names."""
    return str(AuditAction(action).label) if action in AuditAction else action


def recent_activity_context(region_id: int | None = None, *, limit: int = 5) -> list[ActivityRow]:
    """Audit events of live plants; for one plant, its plant events merged in, newest first."""
    events = AuditEvent.objects.filter(active_region("region__"))
    if region_id is None:
        rows = events.order_by("-created_at", "-pk").values(
            "action", "created_at", "region__name", "actor__username"
        )[:limit]
        return [
            ActivityRow(
                _audit_label(row["action"]),
                row["created_at"],
                row["actor__username"] or "",
                row["region__name"],
            )
            for row in rows
        ]
    audit = [
        (
            created_at,
            "audit",
            pk,
            ActivityRow(_audit_label(action), created_at, who or _("Automatic")),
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
    "deliveries": "scheduled_for",
    "metering": "scheduled_for",
    "production_imports": "created_at",
}
WORK_REGION: Mapping[Scope, str] = {
    "deliveries": "schedule__region_id",
    "metering": "plant__region_id",
    "production_imports": "plant__region_id",
}
WORK_WINDOW = timedelta(hours=24)
WORK_PAGE_SIZE = 20
# Rows in these statuses stay listed whatever their age. A metering job awaiting publication is
# never claimed again: a later night's job asks EPIAS for the same period anew.
OPEN_WORK: Mapping[Scope, tuple[str, ...]] = {
    "deliveries": OPEN_DELIVERIES,
    "metering": (EpiasJobStatus.PENDING, EpiasJobStatus.RUNNING),
    "production_imports": OPEN_IMPORT_STATUSES,
}


def _work_tables(
    region_id: int | None, selected: Check | None, window: Window
) -> dict[Scope, QuerySet[Any]]:
    def rows(scope: Scope) -> QuerySet[Any]:
        newest = (f"-{WORK_ORDER[scope]}", "-pk")
        if selected is not None and selected.scope == scope:
            return listed_customers_first(selected, window, *newest)
        return TABLES[scope]().order_by(*newest)

    tables: dict[Scope, QuerySet[Any]] = {
        "deliveries": rows("deliveries")
        .annotate(
            display_plant_name=first_plant_name("schedule__region_id", "schedule__region__name")
        )
        .select_related("schedule__region__tenant")
        .prefetch_related("recipient_rows"),
        "metering": rows("metering").select_related("plant__region__tenant"),
        "production_imports": rows("production_imports").select_related("plant__region__tenant"),
    }
    return {
        scope: table if region_id is None else table.filter(**{WORK_REGION[scope]: region_id})
        for scope, table in tables.items()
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
    "deliveries": _delivery_row,
    "metering": _metering_row,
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


def _official_operations(selected: Check | None, now: datetime, query: QueryDict) -> dict[str, Any]:
    newest = ("-last_seen_at", "-pk")
    incidents = (
        listed_customers_first(selected, Window(now, DISPATCH_LAG), *newest)
        if selected
        else TABLES["official_schedules"]().filter(status="open").order_by(*newest)
    )
    outstanding = OfficialRequest.objects.filter(
        scope_key=OuterRef("scope_key"), status__in=("pending", "running")
    )
    incidents = incidents.select_related("last_attempt__request").annotate(
        rechecking=Exists(outstanding)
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


def _phase_state(state: PhaseState, health: HealthReport) -> str:
    if not state.healthy:
        return _("Needs attention")
    # A phase may still record success while the broker takes no work from it.
    return "" if health.broker_unreachable else _("Running")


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
        "records": all_records(),
        "renewal": None if section else all_plants_panel(now),
        "health": health,
        "health_summary": summary,
        "internal_checks": [
            presented(key, count) for key, count in health.internal_counts.items() if count
        ],
        "health_filter": (
            presented_with_silent(issue, health.counts[issue], health.silent_counts.get(issue, 0))
            if selected
            else dispatch
        ),
        "forecast_updates": _forecast_updates_panel(now),
        "show_deliveries": not section or section == "deliveries",
        "show_metering": not section or section == "metering",
        "show_production_imports": not section or section == "production_imports",
        "show_dispatch": not section or section == "dispatch",
        "dispatch_phases": [
            {
                "label": state.phase.label,
                "attempted_at": state.attempted_at,
                "succeeded_at": state.succeeded_at,
                "last_error": state.last_error,
                "unhealthy": not state.healthy,
                "state_label": _phase_state(state, health),
            }
            for state in health.phases
        ],
        "broker": health.broker,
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


def review_context(region_id: int) -> dict[str, Any]:
    region = workspace_regions().get(pk=region_id)
    summary = summarize_plant(region)
    work = recent_work_context(region.pk, limit=5, scopes=["deliveries"])
    return {
        "plant_summary": summary,
        "recent_deliveries": work["deliveries"],
        "recent_activity": recent_activity_context(region.pk),
        "region_records": region_records(region.pk),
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
