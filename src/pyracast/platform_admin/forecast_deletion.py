"""The console pages that delete a plant's forecasts of past days: calculated estimates with one
plain confirmation, live forecasts with the plant's name, a reason and a fresh passkey."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from typing import TYPE_CHECKING, Any, cast

from django import forms
from django.contrib import messages
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext
from django.views.decorators.http import require_http_methods

from pyracast.accounts.authorization import Platform
<<<<<<< HEAD
from pyracast.errors import DomainError, ErrorCode
=======
from pyracast.errors import ConflictError, DomainError, ErrorCode
>>>>>>> origin/main
from pyracast.method_forecasts.forecast_deletion import (
    EstimateDeletion,
    Kept,
    LiveDeletion,
    delete_estimates,
    delete_live_forecasts,
    estimate_deletion,
    estimate_span,
    live_deletion,
    live_span,
    plant_name,
)
from pyracast.method_forecasts.models import RetrospectiveRequest
from pyracast.method_forecasts.retrospective import Period, selection_plant
from pyracast.notifications.issue_mail_status import forget_forecasts, named_in_open_mail
from pyracast.plants.models import Plant

from .deletion import final_act
from .forecast_renewal import day_ranges
from .forms import PlantResetForm, add_refusal, form_data
from .past_days_form import PastDaysForm

if TYPE_CHECKING:
    from pyracast.platform_admin.site import PlatformAdminSite

KEPT = {
    Kept.ESTIMATE: gettext_lazy("Delete the model forecast first"),
    Kept.FILED_PLAN: gettext_lazy("Confirmed as the filed plan"),
    Kept.OPEN_MAIL: gettext_lazy("An email with this forecast is still open"),
}


class SeenForm(forms.Form):
    seen = forms.CharField(max_length=64, widget=forms.HiddenInput)


class LiveDeletionForm(PlantResetForm):
    seen_reset = None  # type: ignore[assignment]
    seen = forms.CharField(max_length=64, widget=forms.HiddenInput)
    asked_by = forms.CharField(
        max_length=200,
        label=gettext_lazy("Who asked for it, and when? Only you see it."),
    )


def _choice(title: str, name: str, region_id: int, form: PastDaysForm) -> dict[str, Any]:
    return {"title": title, "url": reverse(f"admin:{name}", args=(region_id,)), "form": form}


def _period(span: tuple[date, date]) -> Period:
    return Period(*span, times=())


def deletion_choices(region_id: int, now: datetime) -> list[dict[str, Any]]:
    """What the page of past days offers to delete."""
    if (plant := selection_plant(region_id)) is None:
        return []
    choices = []
    if span := estimate_span(plant, now):
        form = PastDaysForm(
            period=_period(span),
            initial={"first_day": span[0], "last_day": span[1]},
            auto_id="estimates_%s",
        )
        choices.append(
            _choice(_("Delete model forecasts"), "workspace_delete_estimates", region_id, form)
        )
    if span := live_span(plant, now):
        form = PastDaysForm(period=_period(span), auto_id="live_%s")
        choices.append(
            _choice(_("Delete live forecasts"), "workspace_delete_live_forecasts", region_id, form)
        )
    return choices


def _estimate_context(found: EstimateDeletion) -> dict[str, Any]:
    count, live = len(found.days), len(found.shown_live)
    ends = []
    if empty := count - live:
        ends.append(
            ngettext("%(count)s day stays empty", "%(count)s days stay empty", empty)
            % {"count": empty}
        )
    if live:
        ends.append(
            ngettext(
                "%(count)s day shows its live forecast",
                "%(count)s days show their live forecast",
                live,
            )
            % {"count": live}
        )
    head = ngettext(
        "The model forecast of %(count)s day is deleted",
        "The model forecasts of %(count)s days are deleted",
        count,
    ) % {"count": count}
    return {
        "seen": found.seen,
        "ranges": day_ranges(found.days),
        "line": f"{head}; {', '.join(ends)}.",
        "note": _("Live forecasts are not deleted."),
        "button": ngettext(
            "Delete the model forecast of %(count)s day",
            "Delete the model forecasts of %(count)s days",
            count,
        )
        % {"count": count},
    }


def _live_context(found: LiveDeletion) -> dict[str, Any]:
    kept = [
        {"label": KEPT[reason], "count": len(days), "ranges": day_ranges(days)}
        for reason, days in found.kept.items()
    ]
    context: dict[str, Any] = {"live": True, "seen": found.seen, "kept": kept}
    if count := len(found.days):
        context |= {
            "ranges": day_ranges(found.days),
            "line": ngettext(
                "The live forecasts of %(count)s day are deleted; the day stays empty.",
                "The live forecasts of %(count)s days are deleted; the days stay empty.",
                count,
            )
            % {"count": count},
            "note": _("Sent emails stay."),
            "button": ngettext(
                "Delete the live forecasts of %(count)s day",
                "Delete the live forecasts of %(count)s days",
                count,
            )
            % {"count": count},
        }
    return context


def _page_url(region_id: int) -> str:
    return reverse("admin:workspace_retrospective", args=(region_id,))


@dataclass(frozen=True, slots=True)
class _Page:
    """One act on the days in the address: what it would delete, asked again after a refusal."""

    request: HttpRequest
    site: PlatformAdminSite
    title: str
    plant: Plant
    days: PastDaysForm

    @property
    def range(self) -> tuple[date, date]:
        return self.days.cleaned_data["first_day"], self.days.cleaned_data["last_day"]

    def respond(self, context: dict[str, Any], status: int = 200) -> HttpResponse:
        plant = self.plant
        return self.site.workspace_response(
            self.request,
            "plants",
            self.title,
            {"region": plant.region, "plant_name": plant_name(plant), **context},
            status=status,
            template="forecast_deletion",
        )

    def choose_again(self, refusal: str = "") -> HttpResponse:
        if refusal:
            self.days.add_error(None, refusal)
        return self.respond({"days_form": self.days}, 400 if self.days.is_bound else 200)

    def press(
        self, form: forms.Form, delete: Callable[[dict[str, Any]], RetrospectiveRequest | None]
    ) -> HttpResponse | int:
        """The answer to a deletion, or the status with which the page is shown again."""
        if not form.is_bound:
            return 200
        if not form.is_valid():
            return 400
        try:
            deletion = delete(form.cleaned_data)
<<<<<<< HEAD
        except DomainError as refusal:
            if refusal.code == ErrorCode.NOT_FOUND:
                raise Http404 from refusal
            if refusal.code == ErrorCode.PENDING_REQUEST_LIMIT:
                form.add_error(
                    None, _("A calculation is running for this plant. Try again when it ends.")
                )
            else:
                add_refusal(form, refusal)
            return refusal.status
        except ValidationError as refusal:
=======
        except ConflictError as refusal:
            form.add_error(
                None, _("A calculation is running for this plant. Try again when it ends.")
            )
            return refusal.status
        except ValidationError as refusal:
            if isinstance(refusal, DomainError) and refusal.code == ErrorCode.NOT_FOUND:
                raise Http404 from refusal
>>>>>>> origin/main
            # The passkey was not confirmed for this deletion.
            add_refusal(form, refusal)
            return 400
        if deletion is None:
            messages.warning(self.request, _("This page was out of date. Nothing was deleted."))
            return redirect(self.request.get_full_path())
        messages.success(
            self.request, _("Deleted. To calculate these days again, use “Only certain days”.")
        )
        return redirect(f"{_page_url(self.plant.region_id)}?request={deletion.pk}")


type _Span = Callable[[Plant, datetime], tuple[date, date] | None]


def _open(
    request: HttpRequest, region_id: int, site: PlatformAdminSite, title: str, span: _Span
) -> _Page | HttpResponse:
    """Back to the plant's page where nothing is left to delete."""
    if (plant := selection_plant(region_id)) is None:
        raise Http404
    if (days := span(plant, timezone.now())) is None:
        return redirect(_page_url(region_id))
    form = PastDaysForm(request.GET or None, period=_period(days))
    page = _Page(request, site, title, plant, form)
    return page if form.is_valid() else page.choose_again()


@require_http_methods(["GET", "POST"])
def delete_estimates_page(
    request: HttpRequest, region_id: int, *, site: PlatformAdminSite
) -> HttpResponse:
    page = _open(request, region_id, site, _("Delete model forecasts"), estimate_span)
    if isinstance(page, HttpResponse):
        return page
    now = timezone.now()

    def delete(values: dict[str, Any]) -> RetrospectiveRequest | None:
        return delete_estimates(
            Platform(cast(User, request.user)),
            region_id,
            *page.range,
            seen=values["seen"],
            now=now,
            forget_mails=forget_forecasts,
        )

    form = SeenForm(form_data(request))
    if isinstance(answer := page.press(form, delete), HttpResponse):
        return answer
    found = estimate_deletion(page.plant, *page.range, now=now)
    if not found.days:
        return page.choose_again(_("There is no model forecast on these days."))
    return page.respond({"form": form, **_estimate_context(found)}, answer)


@require_http_methods(["GET", "POST"])
def delete_live_forecasts_page(
    request: HttpRequest, region_id: int, *, site: PlatformAdminSite
) -> HttpResponse:
    page = _open(request, region_id, site, _("Delete live forecasts"), live_span)
    if isinstance(page, HttpResponse):
        return page
    now = timezone.now()

    def delete(values: dict[str, Any]) -> RetrospectiveRequest | None:
        with final_act(request):
            return delete_live_forecasts(
                Platform(cast(User, request.user)),
                region_id,
                *page.range,
                seen=values["seen"],
                typed_name=values["plant_name"],
                asked_by=values["asked_by"],
                now=now,
                named_in_open_mail=named_in_open_mail,
                forget_mails=forget_forecasts,
            )

    form = LiveDeletionForm(form_data(request), name=plant_name(page.plant))
    if isinstance(answer := page.press(form, delete), HttpResponse):
        return answer
    found = live_deletion(page.plant, *page.range, now=now, named_in_open_mail=named_in_open_mail)
    if not found.days and not found.kept:
        return page.choose_again(_("There is no live forecast on these days."))
    return page.respond({"form": form, **_live_context(found)}, answer)
