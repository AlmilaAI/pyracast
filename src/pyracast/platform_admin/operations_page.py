from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from django.core.paginator import Paginator
from django.db.models import Count, Exists, Max, OuterRef, Q, QuerySet, TextChoices
from django.http import QueryDict
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from pyracast.metering.market_controls import RECHECK_WAIT
from pyracast.metering.models import (
    EpiasJobError,
    EpiasJobStatus,
    OfficialRequest,
    OfficialResource,
)
from pyracast.method_forecasts.forecast_update_reconcile import forecast_update_summary
from pyracast.notifications.models import (
    NotificationDeliveryError,
    NotificationDeliveryStatus,
    PreparedMessageKind,
)
from pyracast.notifications.recipients import OPEN_DELIVERIES, delivery_recipient_count
from pyracast.orchestration.delivery_health import (
    DISPATCH_LAG,
    TABLES,
    Check,
    HealthReport,
    PhaseState,
    Scope,
    Window,
    delivery_health,
    listed_customers_first,
    read_broker,
)
from pyracast.plants.models import (
    OPEN_IMPORT_STATUSES,
    ProductionImportJobStatus,
    ProductionImportStopReason,
)
from pyracast.platform_admin.forecast_renewal import all_plants_panel
from pyracast.platform_admin.health import (
    internal_checks,
    operations_diagnostics,
    operations_history,
    own_check,
    presented_with_silent,
    summarize_health,
)
from pyracast.platform_admin.plant_list import production_review_url
from pyracast.platform_admin.plant_names import first_plant_name
from pyracast.platform_admin.records import all_records

if TYPE_CHECKING:
    from django_stubs_ext import StrOrPromise, StrPromise

OPERATION_SCOPES: frozenset[Scope] = frozenset(
    {
        "deliveries",
        "metering",
        "production_imports",
        "official_schedules",
    }
)


def error_label(vocabulary: type[TextChoices], code: str) -> StrOrPromise:
    return vocabulary(code).label if code else ""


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
            latest_day=Max("officialedition__target_date", filter=~Q(officialedition__payload=[])),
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
        "diagnostic_checks": operations_diagnostics(health),
        "history_checks": operations_history(health),
        "internal_checks": internal_checks(health),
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
