from typing import TYPE_CHECKING, cast

from django.contrib import messages
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from pyracast.accounts import support
from pyracast.accounts.authorization import Platform
from pyracast.accounts.console_proof import has_console_passkey_proof, has_console_proof
from pyracast.accounts.invitations import (
    has_workspace_admin,
    reissue_workspace_invitation,
    revoke_workspace_invitation,
)
from pyracast.accounts.models import (
    Membership,
    SupportVisit,
    Tenant,
    WorkspaceInvitation,
    WorkspaceMemberRemoval,
    WorkspaceRole,
    active_workspace,
)
from pyracast.accounts.operations import remove_workspace_member, set_workspace_designation
from pyracast.accounts.processes import confirmation
from pyracast.accounts.security import CONSOLE_PROOF, holds_passkey, latest_passkey_proof
from pyracast.platform_admin.deletion import deleted_plants, deleted_workspace_page
from pyracast.platform_admin.firm_mail import remind_of_silent_plants
from pyracast.platform_admin.forms import (
    ConfirmationForm,
    SupportEntryForm,
    form_data,
    form_page,
    submitted,
)
from pyracast.platform_admin.member_labels import member_label
from pyracast.platform_admin.member_page import member_context
from pyracast.platform_admin.tenants import (
    InvitationForm,
    WorkspaceAdministratorForm,
    WorkspaceDesignationForm,
    WorkspaceForm,
    WorkspaceRenameForm,
    pending_invitations,
    reassignment_impact,
    report_invitation,
    tenant_list_context,
    workspace_context,
)

if TYPE_CHECKING:
    from pyracast.platform_admin.site import PlatformAdminSite


def _actor(request: HttpRequest) -> User:
    return cast(User, request.user)


def _workspace_section(tenant_id: int, section: str) -> HttpResponse:
    return redirect(f"{reverse('admin:workspace_tenant', args=(tenant_id,))}#{section}")


@require_GET
def workspaces(request: HttpRequest, *, site: PlatformAdminSite) -> HttpResponse:
    context = tenant_list_context(
        request.GET.get("q", "").strip()[:200],
        request.GET.get("page", "1"),
        kind=request.GET.get("type", "all"),
        needs_administrator=request.GET.get("needs_administrator") == "1",
    )
    return site.workspace_response(request, "tenants", _("Workspaces"), context)


@require_http_methods(["GET", "POST"])
def new_workspace(request: HttpRequest, *, site: PlatformAdminSite) -> HttpResponse:
    form = WorkspaceForm(form_data(request), initial={"language": request.LANGUAGE_CODE})

    def create() -> HttpResponse:
        tenant, invitation = form.apply(_actor(request))
        messages.success(request, _("Workspace %(name)s created.") % {"name": tenant.name})
        if invitation is not None:
            report_invitation(request, invitation)
        return redirect("admin:workspace_tenant", tenant_id=tenant.pk)

    return submitted(request, form, create) or form_page(
        site, request, "workspace_new", _("New workspace"), {"form": form}
    )


@require_GET
def workspace(request: HttpRequest, tenant_id: int, *, site: PlatformAdminSite) -> HttpResponse:
    tenant = get_object_or_404(Tenant, pk=tenant_id)
    if tenant.deleted_at is not None:
        return deleted_workspace_page(request, tenant, site=site)
    return _workspace_page(request, site, tenant, SupportEntryForm())


def _workspace_page(
    request: HttpRequest,
    site: PlatformAdminSite,
    tenant: Tenant,
    entry: SupportEntryForm,
    *,
    status: int = 200,
    passkey_refused: bool = False,
) -> HttpResponse:
    visit = support.current_visit(request)
    passkey = holds_passkey(request.user)
    passkey_proof = latest_passkey_proof(request, within=CONSOLE_PROOF) if passkey else None
    context = workspace_context(tenant) | {
        "deleted_plants": deleted_plants(tenant),
        "confirmation_next": reverse("admin:workspace_tenant", args=(tenant.pk,)),
        "can_designate": not support.has_live_support_visit(_actor(request).pk),
        "support_return": visit is not None and visit.tenant_id == tenant.pk,
        "support_entry": entry,
        "support_passkey": passkey,
        "support_passkey_milliseconds": 0
        if passkey_proof is None
        else passkey_proof.milliseconds_left,
        "support_passkey_refused": passkey_refused,
        "support_count": SupportVisit.objects.filter(tenant_id=tenant.pk).count(),
        "support_workspace_url": f"/app/w/{tenant.pk}/",
    }
    return site.workspace_response(request, "tenant", tenant.name, context, status=status)


@require_POST
def workspace_support_open(
    request: HttpRequest, tenant_id: int, *, site: PlatformAdminSite
) -> HttpResponse:
    destination = reverse("admin:workspace_tenant", args=(tenant_id,))
    if not has_console_proof(request):
        return site.confirmation(
            request, ConfirmationForm(user=request.user), destination, status=403, refused=True
        )
    tenant = get_object_or_404(Tenant, active_workspace(), pk=tenant_id)
    entry = SupportEntryForm(request.POST)
    if not entry.is_valid():
        return _workspace_page(request, site, tenant, entry, status=400)
    with confirmation(request):
        if not holds_passkey(request.user) or has_console_passkey_proof(request):
            support.open_visit(request, tenant_id, entry.cleaned_data["reason"])
            return _visited_workspace(tenant_id)
    return _workspace_page(request, site, tenant, entry, status=400, passkey_refused=True)


def _visited_workspace(tenant_id: int) -> HttpResponse:
    return HttpResponse(status=303, headers={"Location": f"/app/w/{tenant_id}/"})


@require_http_methods(["GET", "POST"])
def workspace_name(
    request: HttpRequest, tenant_id: int, *, site: PlatformAdminSite
) -> HttpResponse:
    tenant = get_object_or_404(Tenant, active_workspace(), pk=tenant_id)
    form = WorkspaceRenameForm(
        form_data(request),
        instance=Tenant.objects.get(pk=tenant.pk),
        initial={"expected_name": tenant.name},
    )

    def rename() -> HttpResponse:
        name = {"name": form.cleaned_data["name"]}
        if form.apply(_actor(request)):
            messages.success(request, _("%(name)s is the new workspace name.") % name)
        else:
            messages.info(request, _("%(name)s is already the workspace name.") % name)
        return redirect("admin:workspace_tenant", tenant_id=tenant.pk)

    return submitted(request, form, rename) or form_page(
        site, request, "workspace_name", _("Rename workspace"), {"tenant": tenant, "form": form}
    )


@require_http_methods(["GET", "POST"])
def workspace_administrator(
    request: HttpRequest, tenant_id: int, *, site: PlatformAdminSite
) -> HttpResponse:
    tenant = get_object_or_404(Tenant, active_workspace(), pk=tenant_id)
    form = WorkspaceAdministratorForm(
        tenant, form_data(request), selected=request.GET.get("member")
    )

    def reassign() -> HttpResponse:
        label = {"member": member_label(form.cleaned_data["administrator"])}
        if form.apply(_actor(request)):
            messages.success(request, _("%(member)s is now the workspace administrator.") % label)
        else:
            messages.info(request, _("%(member)s is already the workspace administrator.") % label)
        if remind_of_silent_plants(request, tenant):
            return redirect("admin:workspace_tenant", tenant_id=tenant.pk)
        return _workspace_section(tenant.pk, "members-title")

    return submitted(request, form, reassign) or form_page(
        site,
        request,
        "workspace_administrator",
        _("Change workspace administrator"),
        {"tenant": tenant, "form": form, "impact": reassignment_impact(tenant)},
    )


@require_http_methods(["GET", "POST"])
def new_invitation(
    request: HttpRequest, tenant_id: int, *, site: PlatformAdminSite
) -> HttpResponse:
    tenant = get_object_or_404(Tenant, active_workspace(), pk=tenant_id)
    offers_administrator = not has_workspace_admin(tenant.pk)
    needs_administrator = (
        offers_administrator
        and not pending_invitations(tenant.pk).filter(role=WorkspaceRole.ADMIN).exists()
    )
    role = request.GET.get("role")
    if role not in WorkspaceRole.values:
        role = WorkspaceRole.ADMIN if needs_administrator else WorkspaceRole.VIEWER
    form = InvitationForm(
        form_data(request), initial={"role": role, "language": request.LANGUAGE_CODE}
    )

    def invite() -> HttpResponse:
        report_invitation(request, form.apply(_actor(request), tenant))
        return _workspace_section(tenant.pk, "invitations-title")

    return submitted(request, form, invite) or form_page(
        site,
        request,
        "invitation_new",
        _("Invite member"),
        {
            "tenant": tenant,
            "form": form,
            "offers_administrator": offers_administrator,
            "needs_administrator": needs_administrator,
        },
    )


@require_POST
def invitation_reissue(request: HttpRequest, tenant_id: int, invitation_id: int) -> HttpResponse:
    get_object_or_404(WorkspaceInvitation, pk=invitation_id, tenant_id=tenant_id)
    try:
        replacement = reissue_workspace_invitation(
            Platform(_actor(request)), tenant_id, invitation_id, language=request.LANGUAGE_CODE
        )
    except ValidationError as refusal:
        messages.error(request, " ".join(refusal.messages))
    else:
        report_invitation(request, replacement)
    return _workspace_section(tenant_id, "invitations-title")


@require_POST
def invitation_revocation(request: HttpRequest, tenant_id: int, invitation_id: int) -> HttpResponse:
    invitation = get_object_or_404(WorkspaceInvitation, pk=invitation_id, tenant_id=tenant_id)
    email = {"email": invitation.email}
    try:
        revoked = revoke_workspace_invitation(Platform(_actor(request)), tenant_id, invitation.pk)
    except ValidationError as refusal:
        messages.error(request, " ".join(refusal.messages))
    else:
        if revoked:
            messages.success(request, _("Invitation to %(email)s withdrawn.") % email)
        else:
            messages.info(request, _("The invitation to %(email)s is already closed.") % email)
    return _workspace_section(tenant_id, "invitations-title")


def _report_removal(
    request: HttpRequest, tenant_id: int, label: str, *, removed: bool
) -> HttpResponse:
    member = {"member": label}
    if removed:
        messages.success(request, _("%(member)s was removed from the workspace.") % member)
    else:
        messages.info(request, _("%(member)s is not a member of the workspace.") % member)
    return _workspace_section(tenant_id, "members-title")


@require_GET
def workspace_member(
    request: HttpRequest, tenant_id: int, user_id: int, *, site: PlatformAdminSite
) -> HttpResponse:
    membership = (
        Membership.objects.select_related("tenant", "user", "user__useractivity")
        .filter(active_workspace("tenant__"), tenant_id=tenant_id, user_id=user_id)
        .first()
    )
    if membership is None:
        raise Http404
    context = member_context(membership)
    return site.workspace_response(request, "tenant", context["label"], context, template="member")


@require_http_methods(["GET", "POST"])
def member_removal(
    request: HttpRequest, tenant_id: int, user_id: int, *, site: PlatformAdminSite
) -> HttpResponse:
    membership = (
        Membership.objects.select_related("tenant", "user")
        .filter(tenant_id=tenant_id, user_id=user_id)
        .first()
    )
    if membership is None:
        if request.method != "POST":
            raise Http404
        removal = (
            WorkspaceMemberRemoval.objects.select_related("user")
            .filter(tenant_id=tenant_id, user_id=user_id)
            .first()
        )
        if removal is None:
            raise Http404
        return _report_removal(request, tenant_id, member_label(removal.user), removed=False)
    label = member_label(membership.user)
    errors: list[str] = []
    if request.method == "POST":
        try:
            removed = remove_workspace_member(Platform(_actor(request)), tenant_id, user_id)
        except ValidationError as refusal:
            errors = refusal.messages
        else:
            return _report_removal(request, tenant_id, label, removed=removed)
    return site.workspace_response(
        request,
        "tenant",
        _("Remove from workspace"),
        {
            "tenant": membership.tenant,
            "member": label,
            "is_administrator": membership.role == WorkspaceRole.ADMIN,
            "errors": errors,
        },
        status=400 if errors else 200,
        template="member_removal",
    )


@require_http_methods(["GET", "POST"])
def workspace_designation(
    request: HttpRequest, tenant_id: int, *, site: PlatformAdminSite
) -> HttpResponse:
    tenant = get_object_or_404(Tenant, active_workspace(), pk=tenant_id)
    form = WorkspaceDesignationForm(
        form_data(request),
        initial={
            "is_internal": str(int(tenant.is_internal)),
            "expected_revision": tenant.designation_revision,
        },
    )

    def save() -> HttpResponse:
        result = set_workspace_designation(
            Platform(_actor(request)), tenant_id, **form.cleaned_data
        )
        if result.changed:
            notice = (
                _("%(name)s is now marked as an internal workspace.")
                if result.tenant.is_internal
                else _("%(name)s is now marked as an ordinary workspace.")
            )
            messages.success(request, notice % {"name": result.tenant.name})
        else:
            messages.info(
                request,
                _("Workspace type is already %(kind)s.")
                % {"kind": _("Internal") if result.tenant.is_internal else _("Ordinary")},
            )
        return _workspace_section(tenant_id, "settings-title")

    return submitted(request, form, save) or form_page(
        site,
        request,
        "workspace_designation",
        _("Change workspace type"),
        {"form": form, "tenant": tenant},
    )
