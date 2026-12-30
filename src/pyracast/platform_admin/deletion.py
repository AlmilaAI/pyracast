"""The console pages that delete plants and workspaces, bring them back, and list what is gone."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import TYPE_CHECKING, Any, cast

from django import forms
from django.contrib import messages
from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.http import HttpRequest, HttpResponse, QueryDict
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from pyracast.accounts.authorization import Platform, requires_admin_mfa
from pyracast.accounts.models import (
    Membership,
    PortfolioFeedToken,
    Tenant,
    WorkspaceInvitation,
    active_workspace,
)
from pyracast.accounts.processes import confirmation, end_confirmations
from pyracast.accounts.security import CONFIRMATION, has_passkey_evidence
from pyracast.accounts.session_cookie import persist_early
from pyracast.deletion_record import (
    Counted,
    Deleted,
    Deletion,
    LiveScore,
    deletion_of,
    deletion_records,
)
from pyracast.errors import DomainError
from pyracast.outreach.forecast_delivery import reaches_its_firm
from pyracast.outreach.models import Offer
from pyracast.outreach.offers import ends_at, running_offer_text
from pyracast.plants.models import Plant
from pyracast.platform_admin.firm_mail import mail_summary
from pyracast.platform_admin.forms import CONSOLE_MESSAGES, form_data, form_page, submitted
from pyracast.platform_admin.member_labels import member_label
from pyracast.regions.models import (
    NAME_MAX_LENGTH,
    RETENTION,
    Region,
    RegionStatus,
    purge_due_of,
)
from pyracast.trash import (
    forecast_days,
    keeping_offer,
    plant_records,
    purge_now,
    restore_blocker,
    restore_region,
    running_offer,
    trash_region,
    with_restore_facts,
)
from pyracast.workspace_deletion import (
    delete_workspace,
    purge_workspace_now,
    restore_workspace,
    running_company_offer,
)

if TYPE_CHECKING:
    from django_stubs_ext import StrPromise

    from pyracast.platform_admin.site import PlatformAdminSite

ASKED_BY_LENGTH = 200
RECORDS_PER_PAGE = 50
KINDS: dict[Deleted, StrPromise] = {
    Deleted.PLANT: gettext_lazy("Plant"),
    Deleted.WORKSPACE: gettext_lazy("Workspace"),
    Deleted.ESTIMATES: gettext_lazy("Model forecasts"),
    Deleted.LIVE_FORECASTS: gettext_lazy("Live forecasts"),
}
COUNTS: dict[Counted, StrPromise] = {
    Counted.PLANTS: gettext_lazy("Plants"),
    Counted.MEMBERS: gettext_lazy("Members"),
    Counted.LIVE_DAYS: gettext_lazy("Days with a live forecast"),
    Counted.ESTIMATE_DAYS: gettext_lazy("Days with a model forecast"),
    Counted.PRODUCTION_VALUES: gettext_lazy("Production values"),
    Counted.FILES: gettext_lazy("Uploaded files"),
    Counted.OUTAGES: gettext_lazy("Outage records"),
    Counted.FORECAST_EMAILS: gettext_lazy("Forecast emails"),
}


class BinForm(forms.Form):
    asked_by = forms.CharField(
        max_length=ASKED_BY_LENGTH,
        required=False,
        label=gettext_lazy("Who asked for it? Only you see it. (optional)"),
    )


class FinalDeletionForm(forms.Form):
    """`seen` is the moment of the deletion the page showed: a plant that was restored and
    deleted again is another one."""

    seen = forms.CharField(max_length=40, widget=forms.HiddenInput)
    typed = forms.CharField(
        max_length=NAME_MAX_LENGTH + 24, widget=forms.TextInput(attrs={"autocomplete": "off"})
    )
    asked_by = forms.CharField(
        max_length=ASKED_BY_LENGTH,
        label=gettext_lazy("Who asked for it, and when? Only you see it."),
    )

    def __init__(self, data: QueryDict | None, *, phrase: str, seen: datetime) -> None:
        super().__init__(data, initial={"seen": seen.isoformat()})
        self.phrase = phrase
        # Without Django's colon, which would read as part of the text.
        self.fields["typed"].label_suffix = ""
        self.fields["typed"].label = _("Type this to confirm: %(text)s") % {"text": phrase}

    def clean_seen(self) -> datetime:
        try:
            seen = datetime.fromisoformat(self.cleaned_data["seen"])
        except ValueError as error:
            raise ValidationError(_("This page is out of date.")) from error
        if timezone.is_naive(seen):
            raise ValidationError(_("This page is out of date."))
        return seen

    def clean_typed(self) -> str:
        typed: str = self.cleaned_data["typed"]
        if typed != self.phrase:
            raise ValidationError(
                _("Type it exactly like this: %(text)s"), params={"text": self.phrase}
            )
        return typed


def _platform(request: HttpRequest) -> Platform:
    return Platform(cast(User, request.user))


def _to_workspace(tenant_id: int) -> HttpResponse:
    return redirect("admin:workspace_tenant", tenant_id=tenant_id)


def _refusal(error: DomainError) -> str:
    return str(CONSOLE_MESSAGES.get(error.code, error.message))


def _named(region: Region) -> tuple[str, int]:
    """The name and the number the deletion record keeps, so two plants of one name differ."""
    plant = Plant.objects.filter(region=region).order_by("pk").values_list("name", "pk").first()
    return plant or (region.name, region.pk)


def _phrase(name: str, number: int) -> str:
    return f"{name} / {number}"


def _restorable_until(deleted: Region | Tenant, offer: Offer | None) -> datetime:
    due = purge_due_of(deleted)
    return due if offer is None else max(due, ends_at(offer))


def deleted_plants(tenant: Tenant, offer: Offer | None = None) -> list[dict[str, Any]]:
    """`offer` keeps a deleted workspace with the plants deleted in the same act."""
    now = timezone.now()
    regions = with_restore_facts(Region.objects.trashed().filter(tenant=tenant)).order_by(
        "-deleted_at", "pk"
    )
    rows = []
    for region in regions:
        name, number = _named(region)
        blocker = restore_blocker(region, now)
        with_workspace = region.deleted_at == tenant.deleted_at
        own_offer = None if with_workspace else keeping_offer(region)
        rows.append(
            {
                "region_id": region.pk,
                "name": name,
                "number": number,
                "deleted_at": region.deleted_at,
                "until": _restorable_until(region, offer if with_workspace else own_offer),
                "kept": running_offer_text(own_offer) if own_offer else "",
                "leaving": region.purge_started_at is not None,
                "blocked": _refusal(DomainError(blocker)) if blocker else "",
            }
        )
    return rows


def _plant_counts(region: Region) -> list[tuple[StrPromise, int]]:
    plant = Plant.objects.filter(region=region).order_by("pk").first()
    if plant is None:
        return []
    days, records = forecast_days(plant), plant_records(plant)
    counts = {
        Counted.LIVE_DAYS: len(days.live),
        Counted.ESTIMATE_DAYS: len(days.estimates),
        Counted.PRODUCTION_VALUES: records.production_values,
        Counted.FILES: records.files,
        Counted.OUTAGES: records.outages,
        Counted.FORECAST_EMAILS: records.forecast_emails,
    }
    return [(COUNTS[key], count) for key, count in counts.items() if count]


@require_http_methods(["GET", "POST"])
def plant_deletion(
    request: HttpRequest, region_id: int, *, site: PlatformAdminSite
) -> HttpResponse:
    region = get_object_or_404(
        Region.objects.select_related("tenant").filter(active_workspace("tenant__")), pk=region_id
    )
    if region.deleted_at is not None:
        return _to_workspace(region.tenant_id)
    name, number = _named(region)
    form = BinForm(form_data(request))

    def delete() -> HttpResponse:
        trash_region(
            _platform(request),
            region.tenant_id,
            region.pk,
            asked_by=form.cleaned_data["asked_by"],
        )
        messages.success(
            request, _("%(name)s is deleted. You can restore it here.") % {"name": name}
        )
        return _to_workspace(region.tenant_id)

    offer = running_offer(region)
    approved = region.status == RegionStatus.APPROVED
    return submitted(request, form, delete) or form_page(
        site,
        request,
        "plant_deletion",
        _("Delete plant"),
        {
            "form": form,
            "region": region,
            "name": name,
            "number": number,
            "counts": _plant_counts(region),
            "cancel_url": reverse("admin:workspace_plant", args=(region.pk,)),
            "until": timezone.now() + RETENTION,
            "refusal": running_offer_text(offer) if offer else "",
            "suspends": approved,
            "turns_off": approved and region.delivery_ends_at is None and reaches_its_firm(region),
        },
        section="plants",
    )


@require_POST
def plant_restore(request: HttpRequest, region_id: int) -> HttpResponse:
    region = get_object_or_404(Region, pk=region_id)
    try:
        restore_region(_platform(request), region.tenant_id, region.pk)
    except DomainError as refusal:
        messages.error(request, _refusal(refusal))
        return _to_workspace(region.tenant_id)
    messages.success(request, _("%(name)s is back.") % {"name": _named(region)[0]})
    return redirect("admin:workspace_plant", region_id=region.pk)


@contextmanager
def final_act(request: HttpRequest) -> Iterator[None]:
    """The transaction of one act that cannot be undone. It needs a passkey confirmation of its
    own and uses it up, so the next act asks again; one that fails leaves it unused."""
    with confirmation(request):
        if not has_passkey_evidence(request, within=CONFIRMATION):
            raise ValidationError(_("Confirm with your passkey, then press the button again."))
        yield
        end_confirmations(request, cast(User, request.user))
        persist_early(request)


def _final_page(
    request: HttpRequest,
    site: PlatformAdminSite,
    form: FinalDeletionForm,
    purge: Callable[[], bool],
    context: dict[str, Any],
) -> HttpResponse:
    tenant: Tenant = context["tenant"]

    def erase() -> HttpResponse:
        with final_act(request):
            begun = purge()
        if begun:
            messages.success(
                request, _("%(name)s is being deleted for good.") % {"name": context["name"]}
            )
        else:
            messages.info(
                request,
                _("Nothing changed: %(name)s was restored or is already being deleted.")
                % {"name": context["name"]},
            )
        return _to_workspace(tenant.pk)

    return submitted(request, form, erase) or form_page(
        site,
        request,
        "deletion_final",
        _("Delete permanently now"),
        {
            "form": form,
            # Always 0: an act that cannot be undone asks for the passkey itself.
            "fresh_for": 0,
            **context,
        },
    )


@require_http_methods(["GET", "POST"])
def plant_final(request: HttpRequest, region_id: int, *, site: PlatformAdminSite) -> HttpResponse:
    region = get_object_or_404(
        Region.objects.select_related("tenant").filter(active_workspace("tenant__")), pk=region_id
    )
    if region.deleted_at is None or region.purge_started_at is not None:
        return _to_workspace(region.tenant_id)
    name, number = _named(region)
    form = FinalDeletionForm(
        form_data(request), phrase=_phrase(name, number), seen=region.deleted_at
    )
    offer = running_offer(region)
    return _final_page(
        request,
        site,
        form,
        lambda: purge_now(
            _platform(request),
            region.pk,
            asked_by=form.cleaned_data["asked_by"],
            seen=form.cleaned_data["seen"],
        ),
        {
            "tenant": region.tenant,
            "name": name,
            "number": number,
            "counts": _plant_counts(region),
            "refusal": running_offer_text(offer) if offer else "",
        },
    )


def _workspace_counts(tenant: Tenant) -> list[tuple[StrPromise, int]]:
    return [
        (COUNTS[Counted.PLANTS], Region.objects.filter(tenant=tenant).count()),
        (COUNTS[Counted.MEMBERS], Membership.objects.filter(tenant=tenant).count()),
    ]


@require_http_methods(["GET", "POST"])
def workspace_deletion(
    request: HttpRequest, tenant_id: int, *, site: PlatformAdminSite
) -> HttpResponse:
    tenant = get_object_or_404(Tenant, pk=tenant_id)
    if tenant.deleted_at is not None:
        return _to_workspace(tenant.pk)
    form = BinForm(form_data(request))

    def delete() -> HttpResponse:
        delete_workspace(_platform(request), tenant.pk, asked_by=form.cleaned_data["asked_by"])
        messages.success(
            request, _("%(name)s is deleted. You can restore it here.") % {"name": tenant.name}
        )
        return _to_workspace(tenant.pk)

    now = timezone.now()
    regions = list(Region.objects.active().filter(tenant=tenant).order_by("name", "pk"))
    offer = running_company_offer(tenant.pk, regions)
    return submitted(request, form, delete) or form_page(
        site,
        request,
        "workspace_deletion",
        _("Delete workspace"),
        {
            "form": form,
            "tenant": tenant,
            "plants": [_named(region)[0] for region in regions],
            "members": Membership.objects.filter(tenant=tenant).count(),
            "invitations": WorkspaceInvitation.objects.filter(tenant=tenant).pending(now).count(),
            "feeds": PortfolioFeedToken.objects.filter(
                membership__tenant=tenant, revoked_at__isnull=True, expires_at__gt=now
            ).count(),
            "cancel_url": reverse("admin:workspace_tenant", args=(tenant.pk,)),
            "until": now + RETENTION,
            "refusal": running_offer_text(offer) if offer else "",
            "mails": mail_summary(tenant),
        },
    )


@require_POST
def workspace_restore(request: HttpRequest, tenant_id: int) -> HttpResponse:
    tenant = get_object_or_404(Tenant, pk=tenant_id)
    try:
        restore_workspace(_platform(request), tenant.pk)
    except ValidationError as refusal:
        messages.error(request, " ".join(refusal.messages))
    else:
        messages.success(request, _("%(name)s is back.") % {"name": tenant.name})
    return _to_workspace(tenant.pk)


@require_http_methods(["GET", "POST"])
def workspace_final(
    request: HttpRequest, tenant_id: int, *, site: PlatformAdminSite
) -> HttpResponse:
    tenant = get_object_or_404(Tenant, pk=tenant_id)
    if tenant.deleted_at is None or tenant.purge_started_at is not None:
        return _to_workspace(tenant.pk)
    form = FinalDeletionForm(
        form_data(request), phrase=_phrase(tenant.name, tenant.pk), seen=tenant.deleted_at
    )
    offer = running_company_offer(tenant.pk, Region.objects.filter(tenant=tenant))
    return _final_page(
        request,
        site,
        form,
        lambda: purge_workspace_now(
            _platform(request),
            tenant.pk,
            asked_by=form.cleaned_data["asked_by"],
            seen=form.cleaned_data["seen"],
        ),
        {
            "tenant": tenant,
            "name": tenant.name,
            "number": tenant.pk,
            "counts": _workspace_counts(tenant),
            "refusal": running_offer_text(offer) if offer else "",
        },
    )


def deleted_workspace_page(
    request: HttpRequest, tenant: Tenant, *, site: PlatformAdminSite
) -> HttpResponse:
    leaving = tenant.purge_started_at is not None
    offer = running_company_offer(tenant.pk, Region.objects.filter(tenant=tenant))
    until = _restorable_until(tenant, offer)
    return site.workspace_response(
        request,
        "tenant",
        tenant.name,
        {
            "tenant": tenant,
            "until": until,
            "leaving": leaving,
            "restorable": not leaving and timezone.now() < purge_due_of(tenant),
            "kept": running_offer_text(offer) if offer else "",
            "members": Membership.objects.filter(tenant=tenant).count(),
            "plants": deleted_plants(tenant, offer),
        },
        template="tenant_deleted",
    )


def _error_share(score: LiveScore | None) -> float | None:
    """Our mean error as a share of the output, in percent."""
    if score is None or not score.days or not score.output_mwh:
        return None
    return 100 * score.absolute_error_mwh / score.output_mwh


def _record_row(entry: LogEntry, deletion: Deletion) -> dict[str, Any]:
    return {
        "at": entry.action_time,
        "kind": KINDS[deletion.kind],
        "name": deletion.name,
        "number": deletion.object_id,
        "workspace": "" if deletion.kind is Deleted.WORKSPACE else deletion.workspace,
        "counts": [(COUNTS[key], count) for key, count in deletion.counts.items() if count],
        "first_day": deletion.first_day,
        "last_day": deletion.last_day,
        "error_share": _error_share(deletion.live_score),
        "score_days": deletion.live_score.days if deletion.live_score else 0,
        "do_not_call": deletion.do_not_call,
        "asked_by": deletion.asked_by,
        "person": (
            member_label(entry.user) if requires_admin_mfa(entry.user) else _("The company itself")
        ),
    }


@require_GET
def records(request: HttpRequest, *, site: PlatformAdminSite) -> HttpResponse:
    page = Paginator(deletion_records(), RECORDS_PER_PAGE).get_page(request.GET.get("page"))
    path = reverse("admin:workspace_deletion_records")
    return site.workspace_response(
        request,
        "settings",
        _("Deletion records"),
        {
            "rows": [_record_row(entry, deletion_of(entry)) for entry in page],
            "page": page,
            "links": {
                "previous": f"{path}?page={page.previous_page_number()}"
                if page.has_previous()
                else "",
                "next": f"{path}?page={page.next_page_number()}" if page.has_next() else "",
            },
        },
        template="deletion_records",
    )
