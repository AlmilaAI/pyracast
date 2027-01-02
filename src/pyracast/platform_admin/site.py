from collections.abc import Callable
from functools import partial, update_wrapper
from typing import Any, cast
from zoneinfo import ZoneInfo

from django.contrib import admin
from django.contrib.auth import REDIRECT_FIELD_NAME
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.template.response import SimpleTemplateResponse, TemplateResponse
from django.urls import URLPattern, URLResolver, path, reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe
from django.views.generic import RedirectView

from pyracast.accounts.audit import SecurityEvent, record_refusal
from pyracast.accounts.authorization import has_platform_admin_session
from pyracast.accounts.console_proof import has_console_proof
from pyracast.accounts.security import (
    CONSOLE_PROOF,
    holds_passkey,
    latest_passkey_proof,
)
from pyracast.errors import ErrorCode
from pyracast.platform_admin import (
    access,
    deletion,
    firm_mail,
    grid_review,
    last_mail_day,
    layout_views,
    market_collection,
    market_rules,
    outreach,
    outreach_comparison,
    outreach_invoices,
    outreach_leads,
    outreach_offers,
    outreach_several,
    pages,
    passkeys,
    past_days_start,
    plant_review,
    proof_requests,
    returned_mail,
    sales_packs,
    tenant_views,
    trial_setup_views,
    weather_withdrawal,
)
from pyracast.platform_admin.failures import contained
from pyracast.platform_admin.first_page import overview_context
from pyracast.platform_admin.forecast_deletion import (
    delete_estimates_page,
    delete_live_forecasts_page,
)
from pyracast.platform_admin.forecast_renewal import renew_all, renew_plant
from pyracast.platform_admin.forms import ConfirmationForm
from pyracast.platform_admin.navigation import (
    ACCOUNT,
    CONSOLE_RETURN,
    SAFE_METHODS,
    console_destination,
    console_path,
    sign_in,
)
from pyracast.platform_admin.official_schedules import (
    check_official_incident,
    control_official_unit,
    official_schedules,
    retry_all_missed,
)
from pyracast.platform_admin.plants import new_plant, plant_details_page
from pyracast.platform_admin.records import register_records
from pyracast.platform_admin.retrospective import (
    retrospective,
    retrospective_preview,
    retrospective_progress,
)
from pyracast.regions.zones import ISTANBUL_ZONE

CONSOLE_ZONE = ZoneInfo(ISTANBUL_ZONE)
_REPLACED_SITE_ROUTES = {
    "autocomplete",
    "index",
    "logout",
    "password_change",
    "password_change_done",
}
PLANT = "plants/<int:region_id>/"
WORKSPACE = "workspaces/<int:tenant_id>/"


def in_local_time[V: Callable[..., Any]](view: V) -> V:
    def localized(request: HttpRequest, *args: Any, **kwargs: Any) -> Any:
        with timezone.override(CONSOLE_ZONE):
            response = view(request, *args, **kwargs)
            # Django renders a template response only after the view, outside the override.
            return response.render() if isinstance(response, SimpleTemplateResponse) else response

    return cast(V, update_wrapper(localized, view))


class PlatformAdminSite(admin.AdminSite):
    enable_nav_sidebar = False

    def has_permission(self, request: HttpRequest) -> bool:
        return has_platform_admin_session(request)

    @method_decorator(never_cache)
    def login(
        self, request: HttpRequest, extra_context: dict[str, Any] | None = None
    ) -> HttpResponse:
        target = console_path(request, request.GET.get(REDIRECT_FIELD_NAME))
        if self.has_permission(request):
            return redirect(target or "admin:index")
        if request.user.is_authenticated:
            record_refusal(
                SecurityEvent.AUTHORIZATION_DENIED,
                request=request,
                user_id=request.user.pk,
                view="admin/login/",
                reason=ErrorCode.PLATFORM_ADMIN_REQUIRED.value,
                tenant_id=None,
            )
            return redirect("/app/")
        return redirect(sign_in(target or "/admin/"))

    def admin_view[V: Callable[..., Any]](
        self, view: V, cacheable: bool = False, *, needs_confirmation: bool = True
    ) -> V:
        # Django and every ModelAdmin build their console routes through here too, so a request
        # reaches a view only with a recent enough proof by the authenticator.
        view = contained(view)
        if needs_confirmation:
            view = self._confirmed(view)
        return super().admin_view(in_local_time(view), cacheable)

    def _confirmed[V: Callable[..., Any]](self, view: V) -> V:
        def confirmed(request: HttpRequest, *args: Any, **kwargs: Any) -> Any:
            if has_console_proof(request):
                return view(request, *args, **kwargs)
            return self.demand_confirmation(request)

        return cast(V, update_wrapper(confirmed, view))

    def demand_confirmation(
        self, request: HttpRequest, *, cancel: str | None = None
    ) -> TemplateResponse:
        reading = request.method in SAFE_METHODS
        destination = console_destination(
            request, request.get_full_path() if reading else request.headers.get("Referer")
        )
        response = self.confirmation(
            request,
            ConfirmationForm(user=request.user),
            destination,
            status=403,
            refused=not reading,
            cancel=cancel,
        )
        if not reading:
            response.headers["X-Console-Confirmation"] = reverse(
                "admin:workspace_confirm", query={"next": destination, "refused": "1"}
            )
        return response

    def each_context(self, request: HttpRequest) -> dict[str, Any]:
        context = super().each_context(request)
        passkey = holds_passkey(request.user)
        proof = (
            latest_passkey_proof(request, within=CONSOLE_PROOF)
            if context["has_permission"] and passkey
            else None
        )
        return {
            **context,
            "passkey": passkey,
            "bridge_notice": context["has_permission"] and not passkey,
            "passkey_confirm_url": reverse("passkey_reauthenticate"),
            "passkey_fresh_for": 0 if proof is None else proof.milliseconds_left,
            "passkey_confirmation_window": CONSOLE_PROOF.seconds() * 1000,
        }

    def get_urls(self) -> list[URLPattern | URLResolver]:
        console: tuple[tuple[str, Callable[..., Any], str], ...] = (
            ("plants/", partial(pages.plants, site=self), "workspace_plants"),
            ("market-rules/", partial(market_rules.index, site=self), "workspace_market_rules"),
            (
                "market-collection/",
                partial(market_collection.index, site=self),
                "workspace_market_collection",
            ),
            (
                "market-collection/<int:collection_id>/stop/",
                partial(market_collection.change, site=self, active=False),
                "workspace_market_collection_stop",
            ),
            (
                "market-collection/<int:collection_id>/reopen/",
                partial(market_collection.change, site=self, active=True),
                "workspace_market_collection_reopen",
            ),
            (
                "market-collection/incidents/<int:incident_id>/recheck/",
                partial(market_collection.recheck, site=self),
                "workspace_market_collection_incident_recheck",
            ),
            ("weather-grid/", partial(grid_review.index, site=self), "workspace_weather_grid"),
            (
                "weather-grid/<int:change_id>/",
                partial(grid_review.detail, site=self),
                "workspace_weather_grid_change",
            ),
            ("operations/", partial(pages.operations, site=self), "workspace_operations"),
            ("operations/past-forecasts/", renew_all, "workspace_renew_all"),
            (
                "operations/units/<int:resource_id>/stop/",
                partial(control_official_unit, stop=True),
                "workspace_stop_official_unit",
            ),
            (
                "operations/units/<int:resource_id>/reopen/",
                partial(control_official_unit, stop=False),
                "workspace_reopen_official_unit",
            ),
            (
                "operations/incidents/<int:incident_id>/check/",
                check_official_incident,
                "workspace_check_official_incident",
            ),
            (
                "plans/retry/",
                retry_all_missed,
                "workspace_retry_missed_plans",
            ),
            ("settings/", partial(pages.settings, site=self), "workspace_settings"),
            (
                "settings/deletions/",
                partial(deletion.records, site=self),
                "workspace_deletion_records",
            ),
            (
                "settings/past-days/",
                partial(past_days_start.index, site=self),
                "workspace_past_days",
            ),
            (
                "settings/weather/",
                partial(weather_withdrawal.observations, site=self),
                "workspace_weather_runs",
            ),
            (
                "settings/weather/runs/<int:run_id>/withdraw/",
                partial(weather_withdrawal.withdraw, site=self),
                "workspace_weather_withdraw",
            ),
            ("language/", access.language, "workspace_language"),
            ("passkeys/", partial(passkeys.index, site=self), "workspace_passkeys"),
            (PLANT, partial(plant_review.plant, site=self), "workspace_plant"),
            (f"{PLANT}decision/", plant_review.decision, "workspace_decision"),
            (
                f"{PLANT}last-email/",
                partial(last_mail_day.last_mail_day, site=self),
                "workspace_plant_last_mail",
            ),
            (
                f"{PLANT}deletion/",
                partial(deletion.plant_deletion, site=self),
                "workspace_plant_deletion",
            ),
            (
                f"{PLANT}deletion/final/",
                partial(deletion.plant_final, site=self),
                "workspace_plant_deletion_final",
            ),
            (f"{PLANT}restore/", deletion.plant_restore, "workspace_plant_restore"),
            (f"{PLANT}details/", partial(plant_details_page, site=self), "workspace_plant_details"),
            (
                f"{PLANT}capacity/<int:entry>/layout/",
                partial(layout_views.plant_layout_page, site=self),
                "workspace_plant_layout",
            ),
            (
                f"{PLANT}official-schedules/",
                partial(official_schedules, site=self),
                "workspace_official_schedules",
            ),
            (
                f"{PLANT}retrospective/",
                partial(retrospective, site=self),
                "workspace_retrospective",
            ),
            (f"{PLANT}retrospective/renewal/", renew_plant, "workspace_renew_plant"),
            (
                f"{PLANT}retrospective/progress/",
                retrospective_progress,
                "workspace_retrospective_progress",
            ),
            (
                f"{PLANT}retrospective/preview/",
                retrospective_preview,
                "workspace_retrospective_preview",
            ),
            (
                f"{PLANT}retrospective/delete-estimates/",
                partial(delete_estimates_page, site=self),
                "workspace_delete_estimates",
            ),
            (
                f"{PLANT}retrospective/delete-live-forecasts/",
                partial(delete_live_forecasts_page, site=self),
                "workspace_delete_live_forecasts",
            ),
            ("workspaces/", partial(tenant_views.workspaces, site=self), "workspace_tenants"),
            (
                "workspaces/new/",
                partial(tenant_views.new_workspace, site=self),
                "workspace_tenant_new",
            ),
            (WORKSPACE, partial(tenant_views.workspace, site=self), "workspace_tenant"),
            (
                f"{WORKSPACE}deletion/",
                partial(deletion.workspace_deletion, site=self),
                "workspace_tenant_deletion",
            ),
            (
                f"{WORKSPACE}deletion/final/",
                partial(deletion.workspace_final, site=self),
                "workspace_tenant_deletion_final",
            ),
            (f"{WORKSPACE}restore/", deletion.workspace_restore, "workspace_tenant_restore"),
            (
                f"{WORKSPACE}designation/",
                partial(tenant_views.workspace_designation, site=self),
                "workspace_tenant_designation",
            ),
            (
                f"{WORKSPACE}name/",
                partial(tenant_views.workspace_name, site=self),
                "workspace_tenant_name",
            ),
            (
                f"{WORKSPACE}trial-roles/",
                trial_setup_views.workspace_trial_roles_view,
                "workspace_tenant_trial_roles",
            ),
            (
                f"{WORKSPACE}call-record/",
                trial_setup_views.workspace_call_record_view,
                "workspace_tenant_call_record",
            ),
            (
                f"{WORKSPACE}plants/<int:plant_id>/trial-adoption/",
                trial_setup_views.plant_trial_adoption_view,
                "workspace_plant_trial_adoption",
            ),
            (
                f"{WORKSPACE}administrator/",
                partial(tenant_views.workspace_administrator, site=self),
                "workspace_tenant_administrator",
            ),
            (
                f"{WORKSPACE}forecast-emails/",
                partial(firm_mail.forecast_emails, site=self),
                "workspace_tenant_mail",
            ),
            (
                f"{WORKSPACE}forecast-emails/trial/",
                last_mail_day.trial_for_several,
                "workspace_tenant_trial",
            ),
            (
                f"{WORKSPACE}invitations/new/",
                partial(tenant_views.new_invitation, site=self),
                "workspace_invitation_new",
            ),
            (
                f"{WORKSPACE}invitations/<int:invitation_id>/reissue/",
                tenant_views.invitation_reissue,
                "workspace_invitation_reissue",
            ),
            (
                f"{WORKSPACE}invitations/<int:invitation_id>/revocation/",
                tenant_views.invitation_revocation,
                "workspace_invitation_revocation",
            ),
            (
                f"{WORKSPACE}members/<int:user_id>/",
                partial(tenant_views.workspace_member, site=self),
                "workspace_member",
            ),
            (
                f"{WORKSPACE}members/<int:user_id>/removal/",
                partial(tenant_views.member_removal, site=self),
                "workspace_member_removal",
            ),
            *outreach.routes(
                self,
                outreach_comparison.pages(self),
                outreach_leads.pages(self),
                outreach_offers.pages(self),
                outreach_invoices.pages(self),
                outreach_several.pages(self),
                sales_packs.pages(self),
                proof_requests.pages(self),
                returned_mail.pages(self),
            ),
            (f"{WORKSPACE}plants/new/", partial(new_plant, site=self), "workspace_plant_new"),
            ("password_change/", RedirectView.as_view(url=ACCOUNT), "password_change"),
        )
        return [
            path("", self.admin_view(self.landing), name="index"),
            path("logout/", access.logout, name="logout"),
            path(
                "confirm/",
                self.admin_view(partial(access.confirm, site=self), needs_confirmation=False),
                name="workspace_confirm",
            ),
            path(
                f"{WORKSPACE}open/",
                self.admin_view(
                    partial(tenant_views.workspace_support_open, site=self),
                    needs_confirmation=False,
                ),
                name="workspace_support_open",
            ),
            path(
                "passkeys/new/",
                self.admin_view(partial(passkeys.new, site=self), needs_confirmation=False),
                name="workspace_passkey_new",
            ),
            path(
                "passkeys/new/verify/",
                self.admin_view(partial(passkeys.verify, site=self), needs_confirmation=False),
                name="workspace_passkey_verify",
            ),
            path(
                "passkeys/<int:authenticator_id>/removal/",
                self.admin_view(partial(passkeys.removal, site=self), needs_confirmation=False),
                name="workspace_passkey_removal",
            ),
            *[path(route, self.admin_view(view), name=name) for route, view, name in console],
            *[
                url
                for url in super().get_urls()
                if not isinstance(url, URLPattern) or url.name not in _REPLACED_SITE_ROUTES
            ],
        ]

    def workspace_response(
        self,
        request: HttpRequest,
        section: str,
        title: str,
        context: dict[str, Any],
        *,
        status: int = 200,
        template: str | None = None,
    ) -> TemplateResponse:
        return TemplateResponse(
            request,
            f"admin/workspace/{template or section}.html",
            {
                **self.each_context(request),
                "workspace_section": section,
                "title": title,
                **context,
            },
            status=status,
        )

    def landing(self, request: HttpRequest) -> HttpResponse:
        if target := console_path(request, request.session.pop(CONSOLE_RETURN, None)):
            return redirect(target)
        return self.index(request)

    @method_decorator(require_safe)
    def index(
        self, request: HttpRequest, extra_context: dict[str, Any] | None = None
    ) -> TemplateResponse:
        return self.workspace_response(
            request, "overview", _("Overview"), {**overview_context(), **(extra_context or {})}
        )

    def confirmation(
        self,
        request: HttpRequest,
        form: ConfirmationForm | None,
        destination: str,
        *,
        status: int,
        refused: bool = False,
        cancel: str | None = None,
    ) -> TemplateResponse:
        opens = has_console_proof(request)
        return self.workspace_response(
            request,
            "confirm",
            _("Confirm with your passkey")
            if holds_passkey(request.user)
            else _("Confirm with your authenticator"),
            {
                "form": form if form is not None else ConfirmationForm(user=request.user),
                "next": destination,
                "cancel": cancel or (destination if opens else ACCOUNT),
                "refused": refused,
            },
            status=status,
        )


site = PlatformAdminSite(name="admin")
site.site_header = site.site_title = site.index_title = gettext_lazy("Pyracast console")
register_records(site)
