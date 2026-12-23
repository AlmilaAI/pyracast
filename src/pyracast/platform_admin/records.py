from __future__ import annotations

import json
from datetime import datetime
from typing import TYPE_CHECKING, Any, ClassVar, TypedDict

from django.contrib import admin
from django.db.models import Model, Q, QuerySet
from django.db.models.constants import LOOKUP_SEP
from django.http import HttpRequest
from django.urls import URLPattern, reverse
from django.utils import formats, timezone
from django.utils.html import format_html, format_html_join
from django.utils.safestring import SafeString
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, pgettext, pgettext_lazy

from pyracast.accounts.models import (
    OutboundMail,
    SupportClosing,
    SupportVisit,
    Tenant,
    WorkspaceAdminChange,
    WorkspaceMemberRemoval,
)
from pyracast.connections.models import SiteBinding
from pyracast.forecasts.models import (
    CollectionJob,
    DispatcherStatus,
    RequestAttempt,
)
from pyracast.incidents.models import StopDecision
from pyracast.notifications.models import NotificationDelivery, NotificationSettings
from pyracast.notifications.recipients import delivery_recipient_count
from pyracast.plants.events import CONSOLE_PLANT_EVENT_DETAILS
from pyracast.plants.models import (
    CalibrationActivation,
    CalibrationRun,
    MethodIssue,
    MethodIssueRefusal,
    MethodIssueVersion,
    Plant,
    PlantConfiguration,
    PlantEvent,
    active_plant,
)
from pyracast.platform_admin.plant_names import first_plant_name
from pyracast.regions.models import AuditEvent, Region, RegionLocationChangeRequest, active_region

if TYPE_CHECKING:
    from django_stubs_ext import StrOrPromise, WithAnnotations

    AdminBase = admin.ModelAdmin[Any]
else:
    AdminBase = admin.ModelAdmin

# Records of a plant location in the trash stay out of the record browser, as they stay out of
# every console page; a nullable link (an account-level attempt or event) keeps its row.
LIVE_ROWS: dict[type[Model], Q] = {
    Region: active_region(),
    RegionLocationChangeRequest: active_region("region__"),
    AuditEvent: active_region("region__"),
    SiteBinding: active_region("region__"),
    CollectionJob: active_region("binding__region__"),
    RequestAttempt: active_region("binding__region__"),
    NotificationDelivery: active_region("schedule__region__"),
    Plant: active_plant(),
    PlantConfiguration: active_plant("plant__"),
    CalibrationRun: active_plant("plant__"),
    CalibrationActivation: active_plant("plant__"),
    MethodIssue: active_plant("plant__"),
    MethodIssueVersion: active_plant("plant__"),
    MethodIssueRefusal: active_plant("plant__"),
    PlantEvent: active_plant("plant__"),
    StopDecision: active_plant("plant__"),
}


class ReadOnlyAdmin(AdminBase):
    list_filter: ClassVar[tuple[str | type[admin.SimpleListFilter], ...]] = ()

    def get_urls(self) -> list[URLPattern]:
        prefix = f"{self.opts.app_label}_{self.opts.model_name}_"
        kept = {prefix + view for view in ("changelist", "history", "change")}
        return [url for url in super().get_urls() if url.name in kept]

    def get_queryset(self, request: HttpRequest) -> QuerySet[Any]:
        return super().get_queryset(request).filter(LIVE_ROWS.get(self.model, Q()))

    def changelist_view(
        self, request: HttpRequest, extra_context: dict[str, Any] | None = None
    ) -> Any:
        title = RECORD_LABELS[self.model]
        return super().changelist_view(request, {"title": title, **(extra_context or {})})

    def lookup_allowed(self, lookup: str, value: str, request: HttpRequest) -> bool:
        field, _, _ = lookup.rpartition(LOOKUP_SEP)
        for declared in self.list_filter:
            if isinstance(declared, str):
                if declared in (lookup, field):
                    return True
            elif lookup == declared.parameter_name:
                return True
        return field == self.date_hierarchy

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_change_permission(self, request: HttpRequest, obj: Any = None) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: Any = None) -> bool:
        return False


def region_filter(path: str) -> type[admin.SimpleListFilter]:
    """A filter by plant location for the plant page's record links; it shows only the
    location the link names, and a value naming no live location filters nothing."""

    class RegionFilter(admin.SimpleListFilter):
        title = gettext_lazy("plant")
        parameter_name = "region"

        def _region(self) -> tuple[int, str] | None:
            value = self.value()
            if not value or not value.isdigit():
                return None
            return Region.objects.active().filter(pk=int(value)).values_list("pk", "name").first()

        def lookups(self, request: HttpRequest, model_admin: Any) -> list[tuple[str, str]]:
            region = self._region()
            return [(str(region[0]), region[1])] if region else []

        def queryset(self, request: HttpRequest, queryset: QuerySet[Any]) -> QuerySet[Any]:
            return queryset.filter(**{path: self.value()})

    return RegionFilter


RECORD_LABELS: dict[type[Model], StrOrPromise] = {
    AuditEvent: gettext_lazy("Audit trail"),
    PlantEvent: gettext_lazy("Plant events"),
    CollectionJob: gettext_lazy("Collection jobs"),
    RequestAttempt: gettext_lazy("Request attempts"),
    NotificationDelivery: gettext_lazy("Forecast email history"),
    MethodIssue: gettext_lazy("Forecast issues"),
    MethodIssueVersion: gettext_lazy("Forecast update versions"),
    MethodIssueRefusal: gettext_lazy("Forecast update refusals"),
    SiteBinding: gettext_lazy("Provider bindings"),
    NotificationSettings: gettext_lazy("Forecast email settings"),
    OutboundMail: gettext_lazy("Account and alarm emails"),
    DispatcherStatus: gettext_lazy("Background work"),
    StopDecision: gettext_lazy("Outage decisions"),
    CalibrationRun: gettext_lazy("Calibration runs"),
    CalibrationActivation: gettext_lazy("Calibrations in use"),
    Plant: gettext_lazy("Plants"),
    PlantConfiguration: gettext_lazy("Technical details"),
    Region: gettext_lazy("Locations"),
    RegionLocationChangeRequest: gettext_lazy("Location change requests"),
    Tenant: gettext_lazy("Workspaces"),
    WorkspaceAdminChange: gettext_lazy("Workspace administrator changes"),
    WorkspaceMemberRemoval: gettext_lazy("Members removed"),
    SupportVisit: gettext_lazy("Support visits"),
}
REGION_RECORDS: dict[type[Model], bool] = {
    AuditEvent: True,
    PlantEvent: True,
    CollectionJob: False,
    RequestAttempt: False,
    NotificationDelivery: True,
    MethodIssue: True,
    MethodIssueVersion: True,
    MethodIssueRefusal: True,
    SiteBinding: False,
}


def _changelist_url(model: type[Model]) -> str:
    return reverse(f"admin:{model._meta.app_label}_{model._meta.model_name}_changelist")


def region_records(region_id: int, *, has_provider_history: bool) -> list[tuple[StrOrPromise, str]]:
    return [
        (RECORD_LABELS[model], f"{_changelist_url(model)}?region={region_id}")
        for model, always in REGION_RECORDS.items()
        if always or has_provider_history
    ]


def all_records() -> list[tuple[StrOrPromise, str]]:
    return [(label, _changelist_url(model)) for model, label in RECORD_LABELS.items()]


class NotificationSettingsAdmin(ReadOnlyAdmin):
    fields = ("max_recipients",)
    list_display = ("max_recipients",)


class DispatcherStatusAdmin(ReadOnlyAdmin):
    list_display = ("phase", "attempted_at", "succeeded_at", "last_error")


class DeliveryAnnotations(TypedDict):
    display_plant_name: str


class NotificationDeliveryAdmin(ReadOnlyAdmin):
    list_display = (
        "id",
        "plant_name",
        "status",
        "recipients",
        "scheduled_for",
        "attempts",
        "gate",
        "target_date",
        "decision_reason",
        "sent_at",
    )
    list_filter = ("status", "gate", "update_decision_reason", region_filter("schedule__region"))
    list_select_related = ("schedule__region", "predecessor")
    search_fields = ("display_plant_name", "schedule__region__name")
    readonly_fields = ("plant_name", "recipients")
    ordering = ("-scheduled_for", "-pk")
    show_full_result_count = False
    fields = (
        "schedule",
        "plant_name",
        "gate",
        "target_date",
        "predecessor",
        "cutoff_at",
        "source_changed_at",
        "update_decision_reason",
        "method_issue",
        "method_issue_version",
        "tomorrow_overlay_revision_ids",
        "tomorrow_update_status",
        "recipients",
        "scheduled_for",
        "status",
        "available_at",
        "attempts",
        "region_revision",
        "snapshot",
        "preparation_deadline",
        "transmit_started_at",
        "sent_at",
        "last_error",
    )

    def get_queryset(self, request: HttpRequest) -> QuerySet[NotificationDelivery]:
        deliveries: QuerySet[NotificationDelivery] = super().get_queryset(request)
        return (
            deliveries.annotate(
                display_plant_name=first_plant_name("schedule__region_id", "schedule__region__name")
            )
            .defer("prepared_message")
            .prefetch_related("recipient_rows")
        )

    @admin.display(description=gettext_lazy("Plant"))
    def plant_name(self, obj: WithAnnotations[NotificationDelivery, DeliveryAnnotations]) -> str:
        return obj.display_plant_name

    @admin.display(description=gettext_lazy("Decision"))
    def decision_reason(self, obj: NotificationDelivery) -> str:
        return " · ".join(
            str(label)
            for label in (obj.get_last_error_display(), obj.get_update_decision_reason_display())
            if label
        )

    @admin.display(description=gettext_lazy("Recipients"))
    def recipients(self, obj: NotificationDelivery) -> int | str:
        count = delivery_recipient_count(obj)
        return _("Recipients not known") if count is None else count


class OutboundMailAdmin(ReadOnlyAdmin):
    list_display = ("id", "kind", "status", "attempts", "last_error", "created_at", "finished_at")
    list_filter = ("status", "kind")
    fields = (
        "kind",
        "status",
        "attempts",
        "last_error",
        "created_at",
        "available_at",
        "expires_at",
        "transmit_started_at",
        "finished_at",
    )


class RegionAdmin(ReadOnlyAdmin):
    list_display = ("id", "name", "tenant", "status", "revision", "review_link")
    list_filter = ("status",)
    search_fields = ("name", "tenant__name")
    change_form_template = "admin/regions/region/change_form.html"

    @admin.display(description=gettext_lazy("Onboarding"))
    def review_link(self, obj: Region) -> SafeString:
        return format_html(
            '<a href="{}">{}</a>',
            reverse("admin:workspace_plant", args=(obj.pk,)),
            _("Review and set up"),
        )


class AuditEventAdmin(ReadOnlyAdmin):
    list_display = ("created_at", "action", "region", "provider_account", "actor", "revision")
    list_filter = ("action", region_filter("region"))
    list_select_related = ("region", "provider_account", "actor")
    search_fields = ("region__name", "provider_account__external_account_id")
    date_hierarchy = "created_at"
    ordering = ("-created_at", "-pk")
    show_full_result_count = False


class PlantEventAdmin(ReadOnlyAdmin):
    list_display = ("created_at", "action", "plant", "actor")
    fields = ("plant", "action", "actor", "created_at", "console_details")
    readonly_fields = ("console_details",)
    list_filter = ("action", region_filter("plant__region"))
    list_select_related = ("plant", "actor")
    search_fields = ("plant__name",)
    date_hierarchy = "created_at"
    ordering = ("-created_at", "-pk")
    show_full_result_count = False

    @admin.display(description=gettext_lazy("Details"))
    def console_details(self, obj: PlantEvent) -> str:
        keys = CONSOLE_PLANT_EVENT_DETAILS.get(obj.action, frozenset())
        return json.dumps(
            {key: value for key, value in obj.details.items() if key in keys}, ensure_ascii=False
        )


class CalibrationRunAdmin(ReadOnlyAdmin):
    list_display = ("plant", "status", "assessment", "factor", "created_at")
    list_select_related = ("plant",)
    readonly_fields = ("reasons",)
    fields = (
        "plant",
        "status",
        "assessment",
        "factor",
        "window_start",
        "window_end",
        "requested_by",
        "created_at",
        "completed_at",
        "attempts",
        "last_error",
        "reasons",
    )

    def get_queryset(self, request: HttpRequest) -> QuerySet[CalibrationRun]:
        return (
            super()
            .get_queryset(request)
            .defer(
                "dataset_manifest",
                "production_snapshot_ids",
                "reference_snapshot_ids",
                "incident_revision_ids",
            )
        )

    @admin.display(description=gettext_lazy("Reasons"))
    def reasons(self, obj: CalibrationRun) -> str:
        return ", ".join(obj.result.get("reasons", ()))


class MethodIssueAdmin(ReadOnlyAdmin):
    list_display = ("plant", "origin", "target_date", "slot_at", "issued_at", "status", "mode")
    list_select_related = ("plant",)
    list_filter = ("origin", "status", "mode", region_filter("plant__region_id"))
    readonly_fields = ("weather_runs",)
    fields = (
        "plant",
        "origin",
        "status",
        "mode",
        "version",
        "target_date",
        "reference_at",
        "slot_at",
        "issued_at",
        "cutoff_at",
        "weather_runs",
    )

    def get_queryset(self, request: HttpRequest) -> QuerySet[MethodIssue]:
        return (
            super()
            .get_queryset(request)
            .defer("payloads", "outage_scenarios", "steps", "stages", "diagnostics")
        )

    @admin.display(description=gettext_lazy("Weather runs"))
    def weather_runs(self, obj: MethodIssue) -> str:
        runs = obj.inputs.get("target_runs")
        if not isinstance(runs, dict) or not runs:
            return ""
        return ", ".join(
            f"{member}: {entry.get('initialised_at', '')}"
            for member, entry in sorted(runs.items())
            if isinstance(entry, dict)
        )


class MethodIssueVersionAdmin(ReadOnlyAdmin):
    list_display = ("plant", "issue", "version_number", "reason", "committed_at")
    list_select_related = ("plant", "issue")
    list_filter = ("reason", region_filter("plant__region_id"))
    fields = (
        "plant",
        "issue",
        "version_number",
        "reason",
        "call_fingerprint",
        "day_fingerprint",
        "calculated_at",
        "committed_at",
    )

    def get_queryset(self, request: HttpRequest) -> QuerySet[MethodIssueVersion]:
        return (
            super()
            .get_queryset(request)
            .defer("payloads", "steps", "stages", "inputs", "diagnostics")
        )


class MethodIssueRefusalAdmin(ReadOnlyAdmin):
    list_display = ("plant", "issue", "reason", "recorded_at")
    list_select_related = ("plant", "issue")
    list_filter = ("reason", region_filter("plant__region_id"))
    fields = (
        "plant",
        "issue",
        "reason",
        "detail",
        "call_fingerprint",
        "day_fingerprint",
        "recorded_at",
    )


class StopDecisionAdmin(ReadOnlyAdmin):
    list_display = (
        "plant",
        "starts_at",
        "ends_at",
        "verdict",
        "answer",
        "engine_version",
        "withdrawn_at",
    )
    list_filter = (
        "verdict",
        "candidate__review_status",
        "engine_version",
        region_filter("plant__region_id"),
    )
    list_select_related = ("plant", "candidate")
    ordering = ("-ends_at", "-pk")
    date_hierarchy = "ends_at"
    fields = (
        "plant",
        "starts_at",
        "ends_at",
        "still_standing",
        "verdict",
        "answer",
        "engine_version",
        "decided_at",
        "withdrawn_at",
    )
    readonly_fields = ("answer",)

    @admin.display(description=gettext_lazy("Answer"))
    def answer(self, decision: StopDecision) -> str:
        return decision.candidate.get_review_status_display() if decision.candidate else "-"


class PlantAdmin(ReadOnlyAdmin):
    list_display = ("name", "region", "automatic_calibration_enabled")
    list_select_related = ("region",)
    search_fields = ("name", "region__name", "region__tenant__name")
    ordering = ("name", "pk")
    show_full_result_count = False


class SiteBindingAdmin(ReadOnlyAdmin):
    list_display = ("id", "region", "provider_account", "site_id", "region_revision", "health")
    list_filter = ("health", region_filter("region"))
    list_select_related = ("region", "provider_account")
    search_fields = ("site_id", "region__name")
    ordering = ("-pk",)
    show_full_result_count = False


class CollectionJobAdmin(ReadOnlyAdmin):
    list_display = ("id", "binding", "endpoint", "status", "scheduled_for", "attempts")
    list_filter = ("status", "endpoint", region_filter("binding__region"))
    list_select_related = ("binding",)
    date_hierarchy = "scheduled_for"
    ordering = ("-scheduled_for", "-pk")
    show_full_result_count = False


class RequestAttemptAdmin(ReadOnlyAdmin):
    list_display = ("id", "provider_account", "binding", "purpose", "outcome", "created_at")
    list_filter = ("purpose", "outcome", region_filter("binding__region"))
    list_select_related = ("provider_account", "binding")
    ordering = ("-created_at", "-pk")
    show_full_result_count = False


class WorkspaceAdminChangeAdmin(ReadOnlyAdmin):
    list_display = ("created_at", "tenant", "actor", "administrator", "previous_administrator")
    list_select_related = ("tenant", "actor", "administrator", "previous_administrator")
    search_fields = ("tenant__name",)
    ordering = ("-created_at", "-pk")


class WorkspaceMemberRemovalAdmin(ReadOnlyAdmin):
    list_display = ("created_at", "tenant", "actor", "user")
    list_select_related = ("tenant", "actor", "user")
    search_fields = ("tenant__name",)
    ordering = ("-created_at", "-pk")


class RegionLocationChangeRequestAdmin(ReadOnlyAdmin):
    list_display = ("id", "region", "status", "base_revision", "created_at", "reviewed_at")
    list_filter = ("status",)


def _console_time(moment: datetime) -> str:
    return formats.date_format(timezone.localtime(moment), "j M Y, H:i")


def _site_names(visit: SupportVisit, site_ids: list[int | None]) -> dict[int, str]:
    return dict(
        Plant.objects.filter(
            region__tenant_id=visit.tenant_id,
            region_id__in=[site_id for site_id in site_ids if site_id is not None],
        )
        .order_by("region_id", "-pk")
        .values_list("region_id", "name")
    )


def _site(names: dict[int, str], site_id: int | None) -> str:
    return "" if site_id is None else f" · {names.get(site_id, site_id)}"


_VISIT_ACTIVITY_LABELS: dict[tuple[str, str], StrOrPromise] = {
    ("GET", "tenants"): gettext_lazy("Workspaces"),
    ("GET", "sites"): gettext_lazy("Plants"),
    ("GET", "change-requests"): gettext_lazy("Change requests"),
    ("GET", "invitations"): gettext_lazy("Invitations"),
    ("GET", "members"): gettext_lazy("Members"),
    ("GET", "market-participant"): gettext_lazy("Company market registration"),
    ("PUT", "market-participant"): gettext_lazy("Company market registration saved"),
    ("POST", "market-participant/balance-groups"): gettext_lazy("Balance group updated"),
    ("GET", "registered-plants"): gettext_lazy("Plant name search"),
    ("GET", "trash/regions"): gettext_lazy("Deleted plants"),
    ("GET", "regions/location-change-requests"): gettext_lazy("Location change requests"),
    ("GET", "regions/plants"): gettext_lazy("Plant technical details"),
    ("GET", "regions/reminders"): gettext_lazy("Forecast email settings"),
    ("GET", "regions/plants/code"): gettext_lazy("Plant EIC code"),
    ("GET", "regions/plants/days"): gettext_lazy("Available days"),
    ("GET", "regions/plants/forecast"): gettext_lazy("Forecast"),
    ("GET", "regions/plants/outage-candidates"): gettext_lazy("Possible outages"),
    ("GET", "regions/plants/outages"): gettext_lazy("Outages"),
    ("GET", "regions/plants/performance"): gettext_lazy("Plant performance"),
    ("GET", "regions/plants/performance/export"): gettext_lazy("Plant performance spreadsheet"),
    ("GET", "regions/plants/production/imports"): gettext_lazy("Production imports"),
    ("GET", "regions/plants/production/imports/refused.xlsx"): gettext_lazy(
        "Refused production rows"
    ),
    ("POST", "regions/plants/production/imports"): gettext_lazy("Production file uploaded"),
    ("POST", "regions/plants/production/imports/answers"): gettext_lazy(
        "Production file details updated"
    ),
    ("POST", "regions/plants/production/imports/confirm"): gettext_lazy(
        "Production import confirmed"
    ),
    ("POST", "regions/plants/production/imports/cancel"): gettext_lazy(
        "Production import cancelled"
    ),
    ("GET", "regions/plants/production"): gettext_lazy("Production history"),
    ("GET", "regions/plants/production-source"): gettext_lazy("Production data connection"),
    ("POST", "change-requests/approve"): gettext_lazy("Request approved"),
    ("POST", "change-requests/reject"): gettext_lazy("Request rejected"),
    ("POST", "invitations"): gettext_lazy("Invitation created"),
    ("POST", "invitations/resend"): gettext_lazy("Invitation reissued"),
    ("DELETE", "invitations"): gettext_lazy("Invitation revoked"),
    ("DELETE", "members"): gettext_lazy("Member removed"),
    ("POST", "sites"): gettext_lazy("Plant submitted for review"),
    ("DELETE", "regions"): gettext_lazy("Plant moved to trash"),
    ("POST", "regions/restore"): gettext_lazy("Plant restored"),
    ("POST", "regions/resubmit"): gettext_lazy("Plant resubmitted for review"),
    ("POST", "regions/location-change-requests"): gettext_lazy("Location change requested"),
    ("POST", "regions/location-change-requests/withdraw"): gettext_lazy(
        "Location change request withdrawn"
    ),
    ("POST", "regions/plants"): gettext_lazy("Plant technical details added"),
    ("PUT", "regions/plants"): gettext_lazy("Technical details saved"),
    ("PUT", "regions/plants/forecast-interval"): gettext_lazy("Forecast interval saved"),
    ("POST", "regions/plants/capacity"): gettext_lazy("Capacity details saved"),
    ("POST", "regions/plants/code"): gettext_lazy("Plant EIC code updated"),
    ("PUT", "regions/reminders"): gettext_lazy("Forecast email settings saved"),
    ("POST", "regions/plants/outage-candidates/confirm"): gettext_lazy("Possible outage confirmed"),
    ("POST", "regions/plants/outage-candidates/link"): gettext_lazy(
        "Possible outage linked to an existing outage"
    ),
    ("POST", "regions/plants/outage-candidates/reject"): gettext_lazy("Possible outage rejected"),
    ("POST", "regions/plants/outage-candidates/take-back"): gettext_lazy(
        "Answer about a stop taken back"
    ),
    ("POST", "regions/plants/outages"): gettext_lazy("Outage added"),
    ("PUT", "regions/plants/outages"): gettext_lazy("Outage updated"),
    ("POST", "regions/plants/outages/cancel"): gettext_lazy("Outage cancelled"),
    ("POST", "regions/plants/outages/resolve"): gettext_lazy("Outage ended"),
    ("POST", "regions/plants/outages/still-open"): gettext_lazy("Open loss confirmed as ongoing"),
    ("POST", "regions/plants/production-plan"): gettext_lazy("Production plan import processed"),
    ("POST", "regions/plants/production/changes"): gettext_lazy("Production records saved"),
    ("POST", "regions/plants/regime"): gettext_lazy("Licence and sales saved"),
}


def _visit_activity_label(method: str, resource: str) -> str:
    label = _VISIT_ACTIVITY_LABELS.get((method, resource))
    if label is not None:
        return str(label)
    fallback = _("Viewed %(resource)s") if method == "GET" else _("Changed %(resource)s")
    return fallback % {"resource": resource}


class SupportWorkspaceFilter(admin.SimpleListFilter):
    title = gettext_lazy("Workspace")
    parameter_name = "tenant_id"

    def lookups(self, request: HttpRequest, model_admin: Any) -> list[tuple[str, str]]:
        rows = (
            SupportVisit.objects.order_by("tenant_id", "-started_at", "-pk")
            .distinct("tenant_id")
            .values_list("tenant_id", "workspace")
        )
        return [(str(tenant_id), name) for tenant_id, name in rows]

    def queryset(self, request: HttpRequest, queryset: QuerySet[Any]) -> QuerySet[Any]:
        value = self.value()
        if value is None:
            return queryset
        if not value.isascii() or not value.isdecimal() or len(value) > 19:
            return queryset.none()
        tenant_id = int(value)
        if tenant_id > 2**63 - 1:
            return queryset.none()
        return queryset.filter(tenant_id=tenant_id)


class SupportVisitAdmin(ReadOnlyAdmin):
    list_display = ("start", "administrator", "workspace_name", "reason_text", "end")
    list_filter = (SupportWorkspaceFilter,)
    list_select_related = ("user",)
    ordering = ("-started_at", "-pk")
    fields = (*list_display, "viewed_data", "changes_made")
    readonly_fields = fields

    @admin.display(description=gettext_lazy("Start"), ordering="started_at")
    def start(self, visit: SupportVisit) -> str:
        return _console_time(visit.started_at)

    @admin.display(description=gettext_lazy("Administrator"), ordering="user__username")
    def administrator(self, visit: SupportVisit) -> object:
        return visit.user

    @admin.display(description=gettext_lazy("Workspace"))
    def workspace_name(self, visit: SupportVisit) -> str:
        return visit.workspace

    @admin.display(description=pgettext_lazy("support entry", "Reason"))
    def reason_text(self, visit: SupportVisit) -> str:
        return visit.reason

    @admin.display(description=gettext_lazy("End"))
    def end(self, visit: SupportVisit) -> str:
        if visit.closed_at is None and timezone.now() < visit.ends_at:
            return pgettext("support ending", "Open")
        moment = _console_time(visit.closed_at or visit.ends_at)
        closing = SupportClosing(visit.closing or SupportClosing.EXPIRED)
        return f"{moment} · {closing.label}"

    @admin.display(description=gettext_lazy("Data viewed"))
    def viewed_data(self, visit: SupportVisit) -> SafeString:
        reads = list(visit.reads.order_by("read_at", "pk"))
        names = _site_names(visit, [read.site_id for read in reads])
        return format_html_join(
            "",
            "<p>{}{} · {}</p>",
            (
                (
                    _visit_activity_label("GET", read.resource),
                    _site(names, read.site_id),
                    _console_time(read.read_at),
                )
                for read in reads
            ),
        )

    @admin.display(description=gettext_lazy("Changes"))
    def changes_made(self, visit: SupportVisit) -> SafeString:
        changes = list(visit.changes.order_by("at", "pk"))
        names = _site_names(visit, [change.site_id for change in changes])
        rows = [
            (
                editing.at,
                _("Editing on") if editing.editing else _("Editing off"),
            )
            for editing in visit.editings.all()
        ]
        rows += [
            (
                change.at,
                _visit_activity_label(change.method, change.resource)
                + _site(names, change.site_id),
            )
            for change in changes
        ]
        listed = format_html_join(
            "",
            "<p>{} · {}</p>",
            ((text, _console_time(at)) for at, text in sorted(rows, key=lambda row: row[0])),
        )
        if changes:
            return listed
        return format_html("{}<p>{}</p>", listed, _("No changes"))


ADMINS: dict[type[Model], type[ReadOnlyAdmin]] = {
    NotificationSettings: NotificationSettingsAdmin,
    DispatcherStatus: DispatcherStatusAdmin,
    NotificationDelivery: NotificationDeliveryAdmin,
    OutboundMail: OutboundMailAdmin,
    Region: RegionAdmin,
    RegionLocationChangeRequest: RegionLocationChangeRequestAdmin,
    AuditEvent: AuditEventAdmin,
    PlantEvent: PlantEventAdmin,
    Plant: PlantAdmin,
    SiteBinding: SiteBindingAdmin,
    CollectionJob: CollectionJobAdmin,
    RequestAttempt: RequestAttemptAdmin,
    WorkspaceAdminChange: WorkspaceAdminChangeAdmin,
    WorkspaceMemberRemoval: WorkspaceMemberRemovalAdmin,
    SupportVisit: SupportVisitAdmin,
    CalibrationRun: CalibrationRunAdmin,
    MethodIssue: MethodIssueAdmin,
    MethodIssueVersion: MethodIssueVersionAdmin,
    MethodIssueRefusal: MethodIssueRefusalAdmin,
    StopDecision: StopDecisionAdmin,
    **dict.fromkeys(
        (
            Tenant,
            PlantConfiguration,
            CalibrationActivation,
        ),
        ReadOnlyAdmin,
    ),
}


def register_records(site: admin.AdminSite) -> None:
    for model, model_admin in ADMINS.items():
        site.register(model, model_admin)
