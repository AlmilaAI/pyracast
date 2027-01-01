from collections.abc import Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any, ClassVar, cast

from allauth.account.models import EmailAddress
from allauth.usersessions.models import UserSession
from django import forms
from django.contrib import messages
from django.contrib.admin.models import ADDITION, CHANGE
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, DateTimeField, Exists, Max, OuterRef, Q, QuerySet, Subquery
from django.db.models.functions import Greatest
from django.http import HttpRequest, QueryDict
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from pyracast.accounts.authorization import (
    Platform,
    lock_live_workspace,
    require_platform_admin,
)
from pyracast.accounts.invitations import invite_workspace_member
from pyracast.accounts.models import (
    InvitationDeliveryStatus,
    Language,
    Membership,
    Tenant,
    WorkspaceInvitation,
    WorkspaceRole,
    active_workspace,
)
from pyracast.accounts.operations import (
    invitations_closed_by_reassignment,
    log_workspace,
    reassign_workspace_admin,
)
from pyracast.errors import CONTACT_EMAIL, ConflictError, ErrorCode
from pyracast.plants.capacity import in_force, local_day, plant_capacity, with_latest_capacity
from pyracast.plants.models import Plant
from pyracast.platform_admin.firm_mail import mail_summary
from pyracast.platform_admin.member_labels import member_label
from pyracast.platform_admin.member_page import effective_last_use
from pyracast.platform_admin.plant_list import summarize_plant, workspace_regions
from pyracast.regions.models import active_region

if TYPE_CHECKING:
    from django_stubs_ext import StrPromise

    MemberChoice = forms.ModelChoiceField[User]
    TenantForm = forms.ModelForm[Tenant]
else:
    MemberChoice = forms.ModelChoiceField
    TenantForm = forms.ModelForm

DELIVERY_LABELS: dict[str, StrPromise] = {
    InvitationDeliveryStatus.PENDING: gettext_lazy("Sending"),
    InvitationDeliveryStatus.SENT: gettext_lazy("Sent"),
    InvitationDeliveryStatus.FAILED: gettext_lazy("Not sent"),
    InvitationDeliveryStatus.UNCERTAIN: gettext_lazy("Not known whether sent"),
}


def pending_invitations(tenant_id: int | OuterRef) -> QuerySet[WorkspaceInvitation]:
    return WorkspaceInvitation.objects.filter(tenant_id=tenant_id).pending(timezone.now())


class WorkspaceMemberChoice(MemberChoice):
    def label_from_instance(self, obj: User) -> str:
        return member_label(obj)


class WorkspaceAdministratorForm(forms.Form):
    administrator = WorkspaceMemberChoice(
        queryset=User.objects.none(),
        label=gettext_lazy("Workspace administrator"),
        help_text=gettext_lazy("Only active members can be chosen."),
    )
    expected_admin_id = forms.IntegerField(required=False, widget=forms.HiddenInput)

    def __init__(
        self, tenant: Tenant, data: QueryDict | None = None, *, selected: str | None = None
    ) -> None:
        current = (
            Membership.objects.filter(tenant=tenant, role=WorkspaceRole.ADMIN)
            .values_list("user_id", flat=True)
            .first()
        )
        super().__init__(
            data, initial={"administrator": selected or current, "expected_admin_id": current}
        )
        self.tenant = tenant
        field = cast(WorkspaceMemberChoice, self.fields["administrator"])
        field.queryset = User.objects.filter(membership__tenant=tenant, is_active=True).order_by(
            "email", "username", "pk"
        )

    def apply(self, actor: User) -> bool:
        user: User = self.cleaned_data["administrator"]
        return reassign_workspace_admin(
            actor,
            self.tenant.pk,
            user.pk,
            expected_admin_id=self.cleaned_data["expected_admin_id"],
        )


class WorkspaceNameForm(TenantForm):
    class Meta:
        model = Tenant
        fields = ("name",)
        labels: ClassVar = {"name": gettext_lazy("Workspace name")}


def _refuse_own_address(actor: User, email: str, field: str) -> None:
    if email and (
        email.casefold() == actor.email.casefold()
        or EmailAddress.objects.filter(user=actor, email__iexact=email, verified=True).exists()
    ):
        raise ValidationError({field: _("Enter the email of the person you are inviting.")})


class WorkspaceForm(WorkspaceNameForm):
    administrator_email = forms.EmailField(
        max_length=254,
        required=False,
        label=gettext_lazy("Workspace administrator email (optional)"),
        help_text=gettext_lazy(
            "Pyracast invites this address to become the workspace administrator. Without an "
            "address, the workspace has none until you invite one."
        ),
    )
    language = forms.ChoiceField(
        choices=Language.choices, label=gettext_lazy("Invitation language")
    )

    def apply(self, actor: User) -> tuple[Tenant, WorkspaceInvitation | None]:
        require_platform_admin(actor)
        email = self.cleaned_data["administrator_email"]
        _refuse_own_address(actor, email, "administrator_email")
        with transaction.atomic():
            self.instance.save()
            log_workspace(actor, self.instance, ADDITION, "Created.")
            invitation = (
                invite_workspace_member(
                    Platform(actor),
                    self.instance.pk,
                    email,
                    role=WorkspaceRole.ADMIN,
                    language=self.cleaned_data["language"],
                )
                if email
                else None
            )
        return self.instance, invitation


class WorkspaceDesignationForm(forms.Form):
    is_internal = forms.TypedChoiceField(
        choices=(("0", gettext_lazy("Ordinary")), ("1", gettext_lazy("Internal"))),
        coerce=lambda value: value == "1",
        widget=forms.RadioSelect,
        label=gettext_lazy("Workspace type"),
    )
    expected_revision = forms.IntegerField(min_value=1, widget=forms.HiddenInput)


class WorkspaceRenameForm(WorkspaceNameForm):
    expected_name = forms.CharField(widget=forms.HiddenInput, strip=False)

    def apply(self, actor: User) -> bool:
        require_platform_admin(actor)
        expected, name = self.cleaned_data["expected_name"], self.cleaned_data["name"]
        with transaction.atomic():
            tenant = lock_live_workspace(self.instance.pk)
            if tenant.name == name:
                return False
            if tenant.name != expected:
                raise ConflictError(
                    ErrorCode.CONFLICT,
                    _(
                        "This workspace changed after you opened this page. "
                        "Reload it to see the current name."
                    ),
                )
            tenant.name = name
            tenant.save(update_fields=("name",))
            log_workspace(actor, tenant, CHANGE, f"Renamed from {expected} to {name}.")
        return True


class InvitationForm(forms.Form):
    email = forms.EmailField(max_length=254, label=gettext_lazy("Email address"))
    role = forms.ChoiceField(
        required=False,
        widget=forms.RadioSelect,
        choices=(
            (
                WorkspaceRole.VIEWER,
                gettext_lazy("Member: sees the plants and sends change requests"),
            ),
            (
                WorkspaceRole.ADMIN,
                gettext_lazy("Workspace administrator: manages plants, members and settings"),
            ),
        ),
        label=gettext_lazy("Role"),
    )
    language = forms.ChoiceField(
        choices=Language.choices, label=gettext_lazy("Invitation language")
    )

    def apply(self, actor: User, tenant: Tenant) -> WorkspaceInvitation:
        email: str = self.cleaned_data["email"]
        _refuse_own_address(actor, email, "email")
        return invite_workspace_member(
            Platform(actor),
            tenant.pk,
            email,
            role=self.cleaned_data["role"] or WorkspaceRole.VIEWER,
            language=self.cleaned_data["language"],
        )


def report_invitation(request: HttpRequest, invitation: WorkspaceInvitation) -> None:
    messages.success(
        request,
        _("The invitation to %(email)s is being sent; its state appears in the list.")
        % {"email": invitation.email},
    )


def reassignment_impact(tenant: Tenant) -> dict[str, Any]:
    """What `reassign_workspace_admin` changes, read from the queries it writes through."""
    administrator = (
        Membership.objects.filter(tenant=tenant, role=WorkspaceRole.ADMIN)
        .select_related("user")
        .first()
    )
    return {
        "administrator": administrator and administrator.user,
        "invitations": list(
            invitations_closed_by_reassignment(tenant.pk, timezone.now())
            .order_by("email")
            .values_list("email", flat=True)
        ),
    }


def _page_last_used(tenant_ids: Sequence[int]) -> dict[int, datetime | None]:
    if not tenant_ids:
        return {}
    ours = (
        Q(user__is_staff=True) | Q(user__is_superuser=True) | Q(user__email__iexact=CONTACT_EMAIL)
    )
    return dict(
        Membership.objects.filter(tenant_id__in=tenant_ids)
        .exclude(ours)
        .values("tenant_id")
        .annotate(
            last_used_at=Greatest(
                Max("user__last_login"),
                Max("user__useractivity__last_used_at"),
                Max("user__usersession__last_seen_at"),
                output_field=DateTimeField(),
            )
        )
        .values_list("tenant_id", "last_used_at")
    )


def tenant_list_context(
    query: str, page: str, *, needs_administrator: bool = False, kind: str = "all"
) -> dict[str, Any]:
    """A query matches a workspace name or a member's address, so a ticket naming either finds
    the workspace."""
    administrator = Membership.objects.filter(tenant_id=OuterRef("pk"), role=WorkspaceRole.ADMIN)
    base = Tenant.objects.order_by("name", "pk")
    if kind == "deleted":
        base = base.filter(~active_workspace())
    else:
        base = base.filter(active_workspace())
    if kind in {"ordinary", "internal"}:
        base = base.filter(is_internal=kind == "internal")
    if query:
        members = Membership.objects.filter(tenant_id=OuterRef("pk"), user__email__icontains=query)
        base = base.filter(Q(name__icontains=query) | Exists(members))
    if needs_administrator:
        base = base.filter(~Exists(administrator.filter(user__is_active=True)))
    page_obj = Paginator(base, 20).get_page(page)
    page_ids = [tenant.pk for tenant in page_obj.object_list]
    if page_ids:
        rows = list(
            Tenant.objects.filter(pk__in=page_ids)
            .annotate(
                member_count=Count(
                    "membership", filter=Q(membership__user__is_active=True), distinct=True
                ),
                plant_count=Count("region__plant", filter=active_region("region__"), distinct=True),
                administrator_email=Subquery(administrator.values("user__email")[:1]),
                administrator_username=Subquery(administrator.values("user__username")[:1]),
                administrator_active=Exists(administrator.filter(user__is_active=True)),
                administrator_invited=Exists(
                    pending_invitations(OuterRef("pk")).filter(role=WorkspaceRole.ADMIN)
                ),
            )
            .order_by("name", "pk")
        )
        last_used = _page_last_used(page_ids)
        for tenant in rows:
            cast(Any, tenant).last_used_at = last_used.get(tenant.pk)
        page_obj.object_list = rows
    return {
        "kind": kind,
        "totals": Tenant.objects.filter(active_workspace()).aggregate(
            ordinary=Count("pk", filter=Q(is_internal=False)),
            internal=Count("pk", filter=Q(is_internal=True)),
        ),
        "page_obj": page_obj,
        "q": query,
        "needs_administrator": needs_administrator,
    }


def workspace_context(tenant: Tenant) -> dict[str, Any]:
    latest_session = (
        UserSession.objects.filter(user_id=OuterRef("user_id"))
        .order_by("-last_seen_at")
        .values("last_seen_at")[:1]
    )
    members = list(
        Membership.objects.filter(tenant=tenant)
        .select_related("user", "user__useractivity")
        .annotate(latest_session_at=Subquery(latest_session))
        .order_by("role", "user__email", "user__username", "pk")
    )
    administrator = next(
        (member.user for member in members if member.role == WorkspaceRole.ADMIN), None
    )
    invitations = list(pending_invitations(tenant.pk).order_by("-created_at", "-pk"))
    capacities: dict[int, float] = {}
    now = timezone.now()
    plants = with_latest_capacity(
        Plant.objects.filter(active_region("region__"), region__tenant=tenant)
    ).select_related("region")
    for plant in plants:
        _revision, rows = plant_capacity(plant)
        if (current := in_force(rows, local_day(now, plant.region.timezone))) is not None:
            capacities[plant.region_id] = current.dc_capacity_mw
    summaries = [
        summarize_plant(region)
        for region in workspace_regions().filter(tenant=tenant).order_by("name", "pk")
    ]
    return {
        "tenant": tenant,
        "forecast_mail": mail_summary(tenant),
        "administrator": member_label(administrator) if administrator else "",
        "administrator_invitation": next(
            (
                invitation.email
                for invitation in invitations
                if invitation.role == WorkspaceRole.ADMIN
            ),
            "",
        ),
        "members": [
            {
                "user": member.user,
                "label": member_label(member.user),
                "role": member.role,
                "last_used_at": effective_last_use(member.user, member.latest_session_at),
            }
            for member in members
        ],
        "invitations": [
            {"invitation": invitation, "delivery": DELIVERY_LABELS[invitation.delivery_status]}
            for invitation in invitations
        ],
        "plants": [
            {"summary": summary, "capacity_mw": capacities.get(summary.id)} for summary in summaries
        ],
    }
