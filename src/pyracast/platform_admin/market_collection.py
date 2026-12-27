from typing import TYPE_CHECKING, Any, cast

from django.contrib import messages
from django.contrib.auth.models import User
from django.db.models import (
    Case,
    Count,
    Exists,
    Max,
    Min,
    OuterRef,
    Prefetch,
    Q,
    QuerySet,
    Subquery,
    Value,
    When,
)
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST, require_safe

from pyracast.accounts.support import has_live_support_visit
from pyracast.epias import TIMEZONE
from pyracast.errors import DomainError
from pyracast.metering.collection_controls import recheck_incident, set_collection_active
from pyracast.metering.collection_models import (
    OPEN,
    Coverage,
    EpiasSourceKind,
    MeterCollection,
    MeterIncident,
    MeterPeriod,
    MeterRequirement,
    MeterSubscription,
)
from pyracast.metering.market_calendar import completed_months
from pyracast.metering.market_controls import CONTROL_REASON_MAX_LENGTH, RECHECK_WAIT
from pyracast.metering.models import MarketAccount
from pyracast.metering.requirements import open_meter_incidents

if TYPE_CHECKING:
    from pyracast.platform_admin.site import PlatformAdminSite


def _operator(request: HttpRequest) -> int:
    return cast(User, request.user).pk


def _overdue_months() -> QuerySet[MeterPeriod]:
    last_month_start, _end = completed_months(timezone.localdate(timezone=TIMEZONE), 1)[0]
    earlier = MeterPeriod.objects.filter(
        collection=OuterRef("collection"),
        period_start__lt=OuterRef("period_start"),
        coverage_state=Coverage.COMPLETE,
    )
    return (
        MeterPeriod.objects.filter(
            Exists(earlier),
            collection__source_kind=EpiasSourceKind.SETTLEMENT_INJECTION,
            collection__metersubscription__active=True,
            coverage_state__in=(Coverage.UNKNOWN, Coverage.EMPTY, Coverage.PARTIAL),
            period_end__lt=last_month_start,
        )
        .distinct()
        .order_by("period_start")
    )


def _subscribed(path: str) -> Prefetch[str, QuerySet[MeterSubscription], str]:
    """The active plants of a feed, whose names head it."""
    return Prefetch(
        f"{path}metersubscription_set",
        queryset=MeterSubscription.objects.filter(active=True)
        .select_related("plant")
        .order_by("plant__name", "pk"),
        to_attr="subscribed",
    )


def _context(operator_id: int) -> dict[str, Any]:
    periods = MeterPeriod.objects.filter(collection_id=OuterRef("pk")).values("collection")
    pending = MeterRequirement.objects.filter(
        period__collection_id=OuterRef("pk"), status__in=OPEN
    ).values("period__collection")
    feeds = MeterCollection.objects.annotate(
        consumers=Count("metersubscription", filter=Q(metersubscription__active=True)),
        latest=Subquery(
            periods.filter(latest_complete_at__isnull=False)
            .annotate(day=Max("period_end"))
            .values("day")
        ),
        gaps=Subquery(
            periods.filter(
                repair_exhausted_at__isnull=False, coverage_state__in=("empty", "partial")
            )
            .annotate(n=Count("pk"))
            .values("n")
        ),
        next_check=Subquery(pending.annotate(at=Min("available_at")).values("at")),
        incidents=Subquery(
            open_meter_incidents()
            .filter(collection_id=OuterRef("pk"))
            .values("collection")
            .annotate(n=Count("pk"))
            .values("n")
        ),
    ).order_by("eic", "source_kind", "pk")
    busy = MeterRequirement.objects.filter(
        Q(status__in=OPEN)
        | Q(reason="incident_recheck", scheduled_for__gt=timezone.now() - RECHECK_WAIT),
        period_id=OuterRef("period_id"),
    )
    incidents = (
        open_meter_incidents()
        .select_related("collection", "period")
        .prefetch_related(_subscribed("collection__"))
        .annotate(
            busy=Exists(busy),
            message=Case(
                When(fault_kind="response_changed", then=Value(_("The response format changed."))),
                When(fault_kind="invalid_pagination", then=Value(_("The pages did not match."))),
                When(
                    fault_kind="identity_mismatch",
                    then=Value(_("The response identified a different meter.")),
                ),
                When(fault_kind="response_too_large", then=Value(_("The response was too large."))),
                When(
                    fault_kind="unsafe_response",
                    then=Value(_("The response could not be read safely.")),
                ),
                When(
                    fault_kind="repair_exhausted",
                    then=Value(_("Collection failed on three nights.")),
                ),
                When(
                    fault_kind="directory_omitted",
                    then=Value(_("The meter is missing from the directory.")),
                ),
                When(
                    fault_kind="directory_ambiguous",
                    then=Value(_("Several directory entries match this meter.")),
                ),
                When(
                    fault_kind="directory_contradiction",
                    then=Value(_("The directory no longer matches the meter.")),
                ),
                When(
                    fault_kind="withdrawal_conflict",
                    then=Value(_("A previously complete period now has missing readings.")),
                ),
            ),
        )
        .order_by("opened_at", "pk")
    )
    return {
        "feeds": feeds.prefetch_related(
            Prefetch("meterperiod_set", queryset=_overdue_months(), to_attr="overdue_months"),
            _subscribed(""),
        ),
        "incidents": incidents,
        "reason_limit": CONTROL_REASON_MAX_LENGTH,
        "can_change": not has_live_support_visit(operator_id),
        "credentials_rejected": MarketAccount.objects.filter(
            pk=1, last_call="sign_in", last_call_status__in=("401", "403")
        ).exists(),
    }


def _page(request: HttpRequest, site: PlatformAdminSite, status: int = 200) -> HttpResponse:
    return site.workspace_response(
        request,
        "operations",
        _("Market collection"),
        _context(_operator(request)),
        template="market_collection",
        status=status,
    )


@require_safe
def index(request: HttpRequest, *, site: PlatformAdminSite) -> HttpResponse:
    return _page(request, site)


@require_POST
def change(
    request: HttpRequest, collection_id: int, *, site: PlatformAdminSite, active: bool
) -> HttpResponse:
    version = request.POST.get("expected_version", "")
    try:
        set_collection_active(
            _operator(request),
            collection_id,
            active=active,
            expected_version=int(version) if version.isdecimal() and len(version) <= 10 else -1,
            reason=request.POST.get("reason", ""),
        )
    except MeterCollection.DoesNotExist as error:
        raise Http404 from error
    except DomainError as error:
        messages.error(request, error.messages[0])
        return _page(request, site, error.status)
    messages.success(
        request,
        _("Market collection reopened. Scheduled checks will resume automatically.")
        if active
        else _(
            "Market collection stopped. Stored history and open incidents remain. "
            "Other feeds and schedules continue."
        ),
    )
    return redirect("admin:workspace_market_collection")


@require_POST
def recheck(request: HttpRequest, incident_id: int, *, site: PlatformAdminSite) -> HttpResponse:
    try:
        queued = recheck_incident(_operator(request), incident_id)
    except MeterIncident.DoesNotExist as error:
        raise Http404 from error
    except DomainError as error:
        messages.error(request, error.messages[0])
        return _page(request, site, error.status)
    messages.info(
        request,
        _("One bounded recheck has been scheduled for this incident.")
        if queued
        else _("A check is pending or was requested within the last hour."),
    )
    return redirect("admin:workspace_market_collection")
