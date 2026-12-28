from contextlib import suppress
from datetime import date, datetime
from typing import TYPE_CHECKING, cast

from django import forms
from django.contrib import messages
from django.contrib.auth.models import User
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import transaction
from django.db.models import Prefetch
from django.http import Http404, HttpRequest, HttpResponse, QueryDict
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext
from django.views.decorators.http import require_http_methods, require_POST

from pyracast.eic import EIC_PATTERN
from pyracast.epias import TIMEZONE, EpiasCredentialsError, EpiasError
from pyracast.metering import official_schedules as schedule_operations
from pyracast.metering.market_controls import (
    recheck_official_incident,
    reopen_official_resource,
    stop_official_resource,
)
from pyracast.metering.models import EpiasConnection, OfficialScheduleMapping
from pyracast.metering.official_schedule_discovery import current_discoveries
from pyracast.metering.official_schedule_history import PlanHistory
from pyracast.metering.official_schedule_knowledge import standing_basis_confirmations
from pyracast.metering.official_schedule_scheduler import (
    DAY,
    HISTORY_DAYS,
    queue_official_schedule_backfill,
    request_official_schedule_recheck,
    retry_missed_official_schedules,
    schedule_plants,
)
from pyracast.metering.official_schedule_status import (
    MissedScheduleDay,
    UnconfirmedPlanDays,
    basis_periods,
    confirmed_plan_days,
    has_saved_schedule_evidence,
    latest_schedule_archive,
    needs_mapping_review,
    schedule_collection,
    schedule_collection_facts,
    schedule_progress,
    schedule_recheck,
    unconfirmed_plan_days,
)
from pyracast.metering.official_schedules import (
    MAX_SCHEDULE_UNITS,
    OfficialScheduleUnitInput,
    configure_official_schedule,
    revoke_official_schedule,
)
from pyracast.plants.models import MeasurementBasis, Plant
from pyracast.platform_admin.official_schedule_catalog import ScheduleCatalogForm
from pyracast.platform_admin.plan_steps import plants_with_missed_days, read_plan_steps
from pyracast.regions.customer_order import region_ids, silent_by
from pyracast.regions.models import Region

if TYPE_CHECKING:
    from pyracast.platform_admin.site import PlatformAdminSite

MAX_INPUT_LENGTH = 60 * MAX_SCHEDULE_UNITS


class ScheduleMappingForm(forms.Form):
    starts_on = forms.DateField(
        label=gettext_lazy("First effective date"),
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )
    ends_before = forms.DateField(
        label=gettext_lazy("First date outside this mapping"),
        required=False,
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )
    organization_id = forms.IntegerField(
        label=gettext_lazy("Organization ID"), min_value=1, max_value=2**63 - 1
    )
    uevcb_id = forms.IntegerField(label=gettext_lazy("UEVÇB ID"), min_value=1, max_value=2**63 - 1)
    uevcb_eic = forms.RegexField(
        rf"^(?ai:{EIC_PATTERN})$", label=gettext_lazy("UEVÇB EIC"), max_length=16
    )
    additional_units = forms.CharField(
        label=gettext_lazy("Additional market units"),
        required=False,
        max_length=MAX_INPUT_LENGTH,
        help_text=gettext_lazy(
            "For each additional unit, enter its organization ID, UEVÇB ID and EIC "
            "on one line, separated by commas."
        ),
        widget=forms.Textarea(attrs={"rows": 3, "spellcheck": "false"}),
    )
    basis = forms.ChoiceField(
        label=gettext_lazy("Verified measurement basis"),
        choices=[("", gettext_lazy("Unspecified")), *MeasurementBasis.choices],
        required=False,
        help_text=gettext_lazy(
            "Select a basis only when you have verified how the market plan measures energy."
        ),
    )

    def clean_additional_units(self) -> tuple[OfficialScheduleUnitInput, ...]:
        units = []
        for row in self.cleaned_data["additional_units"].splitlines():
            if not row.strip():
                continue
            try:
                organization, unit, eic = (field.strip() for field in row.split(","))
                if not organization.isascii() or not unit.isascii():
                    raise ValueError
                units.append(OfficialScheduleUnitInput(int(organization), int(unit), eic.upper()))
            except ValueError as error:
                raise ValidationError(
                    _("Enter one organization ID, UEVÇB ID and UEVÇB EIC per line.")
                ) from error
        if len(units) >= MAX_SCHEDULE_UNITS:
            raise ValidationError(
                _("Enter between one and %(maximum)s market units."),
                params={"maximum": MAX_SCHEDULE_UNITS},
            )
        return tuple(units)


class ScheduleBasisForm(forms.Form):
    mapping = forms.IntegerField(min_value=1, max_value=2**63 - 1)
    starts_on = forms.DateField(
        help_text=gettext_lazy("Applies from this date until the next confirmed period.")
    )
    basis = forms.ChoiceField(choices=MeasurementBasis.choices)


class StoredBasisForm(forms.Form):
    mapping = forms.IntegerField(min_value=1, max_value=2**63 - 1, widget=forms.HiddenInput)
    basis = forms.ChoiceField(
        label=gettext_lazy("What does the plan measure?"),
        choices=MeasurementBasis.choices,
        widget=forms.RadioSelect,
        error_messages={"required": gettext_lazy("Choose what the plan measures.")},
    )


class ScheduleUnitChoice(forms.Form):
    effective_date = forms.DateField()
    organization_id = forms.IntegerField(min_value=1, max_value=2**63 - 1)
    unit = forms.RegexField(rf"^[1-9][0-9]{{0,18}},{EIC_PATTERN}$")

    def mapping_initial(self) -> dict[str, object]:
        unit_id, eic = self.cleaned_data["unit"].split(",")
        return {
            "starts_on": self.cleaned_data["effective_date"],
            "organization_id": self.cleaned_data["organization_id"],
            "uevcb_id": unit_id,
            "uevcb_eic": eic,
        }


class ScheduleBackfillForm(forms.Form):
    first = forms.DateField(
        label=gettext_lazy("From"),
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )
    last = forms.DateField(
        label=gettext_lazy("Through"),
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )

    def __init__(self, data: QueryDict | None, *, today: date) -> None:
        super().__init__(data)
        self.today = today
        for field in self.fields.values():
            field.widget.attrs["max"] = today.isoformat()

    def clean(self) -> dict[str, object]:
        values = super().clean() or {}
        first, last = values.get("first"), values.get("last")
        if (
            isinstance(first, date)
            and isinstance(last, date)
            and (not 0 <= (last - first).days < HISTORY_DAYS or last > self.today)
        ):
            raise ValidationError(
                _("Choose up to %(days)s days through today."), params={"days": HISTORY_DAYS}
            )
        return values


class ScheduleRecheckForm(forms.Form):
    day = forms.DateField(
        label=gettext_lazy("Saved day"),
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )


def _mapping_error(error: EpiasError) -> str:
    if isinstance(error, EpiasCredentialsError):
        return _("EPİAŞ access is unavailable. Check the platform provider credentials.")
    known = {
        "market_account_unavailable": _("Market data is temporarily unavailable."),
        "epias_schedule_identity_mismatch": _(
            "The organization, UEVÇB ID and EIC do not match the catalog on the effective date."
        ),
        "invalid_epias_schedule_mapping": _(
            "Check the market unit IDs and EICs. Enter each unit only once."
        ),
        "official_schedule_basis_confirmed": _(
            "This plan was confirmed in the meantime. Nothing was changed."
        ),
        "invalid_epias_schedule_period": _("Choose a valid effective date range."),
        "epias_schedule_unit_scope_overlap": _(
            "This market unit is already used by another plant in this workspace "
            "on the requested dates."
        ),
        "epias_schedule_mapping_overlap": _(
            "The dates overlap another verified mapping. Choose a new effective date "
            "or revoke the incorrect mapping."
        ),
    }
    return known.get(str(error), _("The market catalog could not be verified. Try again later."))


def _mapping_id(value: str) -> int:
    try:
        identifier = int(value)
    except ValueError as error:
        raise Http404 from error
    if not 1 <= identifier < 2**63:
        raise Http404
    return identifier


def _confirm_basis(
    request: HttpRequest,
    plant: Plant,
    form: ScheduleBasisForm | StoredBasisForm,
    *,
    starts_on: date | None,
    redirect_url: str,
) -> HttpResponse | None:
    data = form.cleaned_data
    mapping = get_object_or_404(OfficialScheduleMapping, plant=plant, pk=data["mapping"])
    try:
        with transaction.atomic():
            confirmation = schedule_operations.confirm_official_schedule_basis(
                mapping.pk,
                actor=cast(User, request.user),
                starts_on=starts_on,
                measurement_basis=MeasurementBasis(data["basis"]),
            )
            day = confirmation.starts_on
            count = confirmed_plan_days(mapping.pk, day)
    except EpiasError as error:
        if str(error) == "official_schedule_basis_confirmed":
            messages.info(request, _mapping_error(error))
            return redirect(redirect_url)
        if starts_on is None and str(error) == "invalid_epias_schedule_period":
            messages.info(
                request, _("The plant changed while its measurement basis was confirmed.")
            )
            return redirect(redirect_url)
        form.add_error(None, _mapping_error(error))
    except ObjectDoesNotExist:
        form.add_error(None, _("The plant changed while its measurement basis was confirmed."))
    else:
        messages.success(
            request,
            ngettext(
                "Measurement basis confirmed from %(day)s for %(count)s stored plan day.",
                "Measurement basis confirmed from %(day)s for %(count)s stored plan days.",
                count,
            )
            % {"day": date_format(day, "j M Y"), "count": count},
        )
        return redirect(redirect_url)
    return None


def _stored_basis_items(
    pending: tuple[UnconfirmedPlanDays, ...], bound: StoredBasisForm
) -> list[tuple[UnconfirmedPlanDays, date | None, StoredBasisForm]]:
    items = []
    for item in pending:
        form = (
            bound
            if bound.is_bound and bound.cleaned_data.get("mapping") == item.mapping_id
            else StoredBasisForm(
                initial={"mapping": item.mapping_id}, auto_id=f"id_stored_{item.mapping_id}_%s"
            )
        )
        last = item.ends_before - DAY if item.ends_before is not None else None
        items.append((item, last, form))
    return items


def _missed_lines(days: tuple[MissedScheduleDay, ...]) -> list[tuple[bool, str, int]]:
    groups: dict[bool, list[date]] = {}
    for item in days:
        groups.setdefault(item.unpublished, []).append(item.day)
    return [
        (
            unpublished,
            ", ".join(date_format(day, "j M Y") for day in group[:5]),
            max(0, len(group) - 5),
        )
        for unpublished, group in groups.items()
    ]


def _report_retried(request: HttpRequest, count: int) -> None:
    if count:
        messages.success(
            request,
            ngettext(
                "%(count)s day will be tried again.",
                "%(count)s days will be tried again.",
                count,
            )
            % {"count": count},
        )
    else:
        messages.info(request, _("No day is waiting to be tried again."))


def _retry_missed(
    request: HttpRequest, plant: Plant, now: datetime, history_url: str
) -> HttpResponse | None:
    try:
        count = retry_missed_official_schedules(cast(User, request.user), plant.pk, now=now)
    except ObjectDoesNotExist:
        messages.error(request, _("The plant changed while its missing plans were retried."))
        return None
    _report_retried(request, count)
    return redirect(history_url)


@require_POST
def retry_all_missed(request: HttpRequest) -> HttpResponse:
    now = timezone.now()
    days = 0
    for plant in plants_with_missed_days(read_plan_steps(now)):
        # A plant that left since the list was read has no plan to ask for.
        with suppress(ObjectDoesNotExist):
            days += retry_missed_official_schedules(cast(User, request.user), plant.pk, now=now)
    _report_retried(request, days)
    return redirect("admin:index")


@require_http_methods(["GET", "POST"])
def official_schedules(  # noqa: C901
    request: HttpRequest, region_id: int, *, site: PlatformAdminSite
) -> HttpResponse:
    region = get_object_or_404(Region.objects.active().select_related("tenant"), pk=region_id)
    plant = get_object_or_404(
        schedule_plants().select_related("current_configuration"),
        region=region,
    )
    now = timezone.now()
    today = now.astimezone(TIMEZONE).date()
    action = request.POST.get("action")
    advanced = action in (
        "catalog",
        "select",
        "map",
        "confirm_basis",
        "revoke",
        "recheck",
        "backfill",
    ) or (
        request.method == "GET"
        and (
            request.GET.get("advanced") == "1"
            or any(key in request.GET for key in ("day", "first", "last"))
        )
    )
    mapping_form = ScheduleMappingForm(request.POST if action == "map" else None)
    selected_unit = action == "map" and request.POST.get("catalog_selection") == "1"
    basis_form = ScheduleBasisForm(request.POST if action == "confirm_basis" else None)
    stored_basis_form = StoredBasisForm(request.POST if action == "confirm_stored_basis" else None)
    catalog_form = ScheduleCatalogForm(
        request.POST if action == "catalog" else None, auto_id="id_catalog_%s"
    )
    catalog = None
    catalog_notice = ""
    status = 200 if request.method == "GET" else 400
    backfill_values = (
        request.POST
        if action == "backfill"
        else (
            request.GET
            if request.method == "GET" and ("first" in request.GET or "last" in request.GET)
            else None
        )
    )
    backfill_form = ScheduleBackfillForm(backfill_values, today=today)
    recheck_values = (
        request.POST if action == "recheck" else request.GET if "day" in request.GET else None
    )
    recheck_form = ScheduleRecheckForm(recheck_values)
    history_url = reverse("admin:workspace_official_schedules", args=(region.pk,))
    advanced_url = f"{history_url}?advanced=1"
    if request.method == "POST":
        actor = cast(User, request.user)
        if action == "catalog" and catalog_form.is_valid():
            try:
                catalog = catalog_form.lookup(actor=actor)
            except EpiasError as error:
                catalog_form.add_error(None, _mapping_error(error))
            else:
                status = 200
        if action == "select":
            selection = ScheduleUnitChoice(request.POST)
            if selection.is_valid():
                mapping_form = ScheduleMappingForm(initial=selection.mapping_initial())
                selected_unit = True
                status = 200
            else:
                catalog_notice = _("Choose a market unit from the catalog results.")
        if action == "map" and mapping_form.is_valid():
            data = mapping_form.cleaned_data
            try:
                configure_official_schedule(
                    plant.pk,
                    actor=actor,
                    starts_on=data["starts_on"],
                    ends_before=data["ends_before"],
                    units=(
                        OfficialScheduleUnitInput(
                            data["organization_id"], data["uevcb_id"], data["uevcb_eic"].upper()
                        ),
                        *data["additional_units"],
                    ),
                    measurement_basis=MeasurementBasis(data["basis"]) if data["basis"] else None,
                    seconds=12,
                )
            except EpiasError as error:
                mapping_form.add_error(None, _mapping_error(error))
            except ObjectDoesNotExist:
                mapping_form.add_error(
                    None, _("The plant changed while its market units were verified.")
                )
            else:
                messages.success(
                    request, _("Market units verified. Collection will start automatically.")
                )
                return redirect(advanced_url)
        confirmation_response = None
        if action == "confirm_basis" and basis_form.is_valid():
            confirmation_response = _confirm_basis(
                request,
                plant,
                basis_form,
                starts_on=basis_form.cleaned_data["starts_on"],
                redirect_url=advanced_url,
            )
        elif action == "confirm_stored_basis" and stored_basis_form.is_valid():
            confirmation_response = _confirm_basis(
                request, plant, stored_basis_form, starts_on=None, redirect_url=history_url
            )
        if confirmation_response is not None:
            return confirmation_response
        if action == "revoke":
            mapping = get_object_or_404(
                OfficialScheduleMapping,
                plant=plant,
                pk=_mapping_id(request.POST.get("mapping", "")),
            )
            if revoke_official_schedule(mapping.pk, actor=actor):
                messages.success(request, _("The market unit mapping was revoked."))
            return redirect(f"{advanced_url}#mappings-title")
        if action == "backfill" and backfill_form.is_valid():
            first, last = (backfill_form.cleaned_data[key] for key in ("first", "last"))
            try:
                queue_official_schedule_backfill(actor, plant.pk, first, last, now=now)
            except ValidationError as error:
                backfill_form.add_error(None, error)
            except ObjectDoesNotExist:
                backfill_form.add_error(None, _("The plant changed while history was requested."))
            else:
                return redirect(
                    f"{advanced_url}&first={first.isoformat()}&last={last.isoformat()}#history-result"
                )
        if action == "recheck" and recheck_form.is_valid():
            day = recheck_form.cleaned_data["day"]
            try:
                queued = request_official_schedule_recheck(actor, plant.pk, day, now=now)
            except ValidationError as error:
                recheck_form.add_error(None, error)
            except ObjectDoesNotExist:
                recheck_form.add_error(None, _("The plant changed while rechecking was requested."))
            else:
                if queued:
                    messages.success(request, _("Verification queued for the saved day."))
                else:
                    messages.info(
                        request, _("Verification is already queued or was requested recently.")
                    )
                return redirect(f"{advanced_url}&day={day.isoformat()}#recheck-title")
        if action == "retry":
            retry_response = _retry_missed(request, plant, now, history_url)
            if retry_response is not None:
                return retry_response
    facts = None if advanced else schedule_collection_facts(plant, today)
    discovery = current_discoveries((plant.pk,), now=now).get(plant.pk)
    collection = schedule_collection(plant, today, discovery)
    context = {
        **site.each_context(request),
        "region": region,
        "plant": plant,
        "workspace_section": "plants",
        "history_url": history_url,
        "advanced_url": advanced_url,
        "collection": collection,
    }
    if facts is None:
        progress = None
        if collection.history_available and backfill_form.is_valid():
            progress = schedule_progress(
                plant, backfill_form.cleaned_data["first"], backfill_form.cleaned_data["last"]
            )
        mappings = list(
            OfficialScheduleMapping.objects.filter(plant=plant)
            .prefetch_related(
                "units", Prefetch("basis_confirmations", queryset=standing_basis_confirmations())
            )
            .order_by("-starts_on", "-pk")
        )
        history = PlanHistory.read(
            {mapping.pk for mapping in mappings},
            min((mapping.starts_on for mapping in mappings), default=today),
        )
        return TemplateResponse(
            request,
            "admin/workspace/official_schedule_advanced.html",
            {
                **context,
                "latest_archive": latest_schedule_archive(plant),
                "has_saved_plans": has_saved_schedule_evidence(plant),
                "backfill_form": backfill_form,
                "hide_backfill_field_links": not collection.history_available,
                "progress": progress,
                "mapping_form": mapping_form,
                "selected_unit": selected_unit,
                "manual_entry": request.GET.get("mapping") == "manual",
                "basis_form": basis_form,
                "basis_choices": MeasurementBasis.choices,
                "discovery": discovery,
                "catalog_form": catalog_form,
                "catalog": catalog,
                "catalog_notice": catalog_notice,
                "recheck_form": recheck_form,
                "recheck_job": schedule_recheck(plant, recheck_form.cleaned_data["day"])
                if recheck_form.is_valid()
                else None,
                "mappings": [
                    (
                        mapping,
                        next(
                            history.spans(mapping.pk, mapping.starts_on, mapping.ends_before),
                            (None, None),
                        )[0],
                        [
                            (first, end - DAY if end else None, period.basis)
                            for period in basis_periods(
                                mapping.basis_confirmations.all(), mapping.ends_before
                            )
                            for first, end in history.spans(
                                mapping.pk, period.first, period.ends_before
                            )
                        ],
                    )
                    for mapping in mappings
                ],
            },
            status=status,
        )
    if stored_basis_form.is_bound:
        mapping_id = stored_basis_form.cleaned_data.get("mapping")
        stored_basis_form.auto_id = f"id_stored_{mapping_id}_%s"
    pending = unconfirmed_plan_days(plant)
    basis_items = _stored_basis_items(pending, stored_basis_form)
    review_mapping = needs_mapping_review(collection, held_day_missing=facts.held_day_missing)
    source_needs_attention = review_mapping or collection.status == "disconnected"
    needs_connection = collection.status == "disconnected" and not _unseen_file_fed(plant)
    return TemplateResponse(
        request,
        "admin/workspace/official_schedules.html",
        {
            **context,
            "attention": review_mapping or needs_connection or basis_items or facts.missed,
            "review_mapping": review_mapping,
            "needs_connection": needs_connection,
            "show_history": not source_needs_attention or facts.coverage is not None,
            "basis_items": basis_items,
            "unplaced_basis_form": stored_basis_form
            if stored_basis_form.errors
            and all(form is not stored_basis_form for _item, _last, form in basis_items)
            else None,
            "missed_count": len(facts.missed),
            "missed_lines": _missed_lines(facts.missed),
            "coverage": facts.coverage,
            "show_progress": facts.coverage is not None
            and facts.coverage.waiting > 0
            and not source_needs_attention,
        },
        status=status,
    )


def _unseen_file_fed(plant: Plant) -> bool:
    """Production only ever came from files, at a plant nobody outside Pyracast sees: nobody is
    told to connect it."""
    return (
        plant.production_imports.exists()
        and not EpiasConnection.objects.filter(plant=plant).exists()
        and Plant.objects.filter(silent_by("region", region_ids), pk=plant.pk).exists()
    )


@require_POST
def control_official_unit(request: HttpRequest, resource_id: int, *, stop: bool) -> HttpResponse:
    try:
        action = stop_official_resource if stop else reopen_official_resource
        resource = action(
            resource_id,
            actor=cast(User, request.user),
            expected_revision=_mapping_id(request.POST.get("expected_revision", "")),
            reason=request.POST.get("reason", ""),
        )
    except ObjectDoesNotExist as error:
        raise Http404 from error
    except ValidationError as refusal:
        messages.error(request, " ".join(refusal.messages))
    else:
        message = (
            _(
                "Stopped collection for unit %(eic)s. "
                "Any open incidents stay recorded without alarming while stopped."
            )
            if stop
            else _("Reopened collection for unit %(eic)s.")
        )
        messages.success(request, message % {"eic": resource.uevcb_eic})
    return redirect(reverse("admin:workspace_operations", fragment="official_schedules-title"))


@require_POST
def check_official_incident(request: HttpRequest, incident_id: int) -> HttpResponse:
    try:
        queued = recheck_official_incident(incident_id, actor=cast(User, request.user))
    except ObjectDoesNotExist as error:
        raise Http404 from error
    except ValidationError as refusal:
        messages.error(request, " ".join(refusal.messages))
    else:
        if queued:
            messages.success(request, _("Scheduled a recheck for this incident."))
        else:
            messages.info(request, _("A recheck was already requested recently for this incident."))
    return redirect(reverse("admin:workspace_operations", fragment="official_schedules-title"))
