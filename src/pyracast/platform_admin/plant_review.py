from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any, cast

from django import forms
from django.contrib import messages
from django.contrib.auth.models import User
from django.core.exceptions import NON_FIELD_ERRORS, ObjectDoesNotExist, ValidationError
from django.db import transaction
from django.db.models import QuerySet
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_http_methods, require_POST, require_safe
from rest_framework.exceptions import ValidationError as APIValidationError

from pyracast.accounts.authorization import Platform, lock_platform_operator
from pyracast.accounts.support import has_live_support_visit
from pyracast.connections.contracts import ProviderError
from pyracast.connections.models import ProviderAccount, SiteBinding
from pyracast.connections.setup import SetupOutcome, save_provider_setup
from pyracast.db import read_snapshot
from pyracast.epias import TIMEZONE
from pyracast.errors import ConflictError, DomainError, ErrorCode, ForbiddenError
from pyracast.forecasts.models import HistoricalReferenceImport
from pyracast.forecasts.quota import QuotaExceededError, RequestDeferredError
from pyracast.forecasts.validation import validate_binding
from pyracast.metering.code_state import (
    LiveConnection,
    NoProposal,
    is_bin_reservation,
    locked_reviewed_market_code,
    other_code_holder,
)
from pyracast.metering.operations import (
    connect_epias,
    disconnect_epias,
    lock_metering_codes,
    reconnect_epias,
    resolve_settlement_contradiction,
    retry_eic_lookup,
)
from pyracast.metering.plant_codes import (
    connect_proposal,
    plant_code_state,
    propose_code,
    remove_code,
)
from pyracast.method_forecasts.operator import (
    ProposedFacts,
    ValueOrigin,
    configured_facts_mode,
    facts_provenance,
    proposed_facts,
    store_facts,
)
from pyracast.method_forecasts.readiness import ForecastWaitCode, plant_forecast_reasons
from pyracast.method_forecasts.retrospective import computable_period, has_requests
from pyracast.method_forecasts.weather_extension_preview import (
    confirm_move,
    initial_requests,
    verify_extension_preview,
)
from pyracast.method_forecasts.weather_feeds import open_feeds_for_approval
from pyracast.method_forecasts.weather_history_eligibility import method_served_at_approved_location
from pyracast.plants.approval import (
    BLOCKER_MESSAGES,
    DECLARATION_CHANGED,
    ApprovalBlocker,
    ReviewDecision,
    ReviewSnapshot,
    approval_blockers,
    approve_region,
    decide_review,
    declarations,
    fingerprint_of,
    lock_approval_region,
    mark_location_error,
    regime_evidence_missing,
)
from pyracast.plants.capacity import in_force, local_day, plant_capacity, row_state
from pyracast.plants.layout import layout_refusal
from pyracast.plants.models import (
    GridLevel,
    LicenceKind,
    MeasurementBasis,
    Plant,
    PlantRegimeEvidence,
    PlantSubmission,
    SchemeKind,
    SellerKind,
    SubscriberGroup,
    TariffTimeStructure,
    ValueSource,
    VoltageLevel,
)
from pyracast.plants.participant import participant_snapshot
from pyracast.plants.regime import (
    RegimeRow,
    correct_unlicensed_grid_level,
    plant_balance_groups,
    plant_regime,
    record_regime_evidence,
    regime_warnings,
    unlicensed_purchase_phase,
)
from pyracast.platform_admin.forms import (
    BindingActionForm,
    EpiasConnectionForm,
    EpiasContradictionResolutionForm,
    EpiasProposeForm,
    EpiasVersionForm,
    LocationCorrectionForm,
    ProviderSetupForm,
    RegimeEvidenceForm,
    ReviewDecisionForm,
    UnlicensedGridLevelForm,
    add_refusal,
    form_data,
    validation_failure_message,
)
from pyracast.platform_admin.plants import ForecastDetailsForm, format_plain_decimal_value
from pyracast.platform_admin.production_review import production_review
from pyracast.platform_admin.read_models import (
    console_reason_texts,
    production_review_url,
    review_context,
)
from pyracast.platform_admin.weather_history import (
    HISTORY_ANCHOR,
    approval_estimate,
    move_estimate,
    preparation_context,
    weather_history_notices,
)
from pyracast.providers import adapter_for
from pyracast.regions.models import (
    Region,
    RegionLocationChangeRequest,
    RegionStatus,
    active_region,
)
from pyracast.regions.operations import (
    approve_location_change,
    correct_location,
    reject_location_change,
)
from pyracast.regions.review import SETUP_CHANGED, STATUS_CHANGED, TRANSITIONS

if TYPE_CHECKING:
    from pyracast.platform_admin.site import PlatformAdminSite

type Notice = tuple[int, str]
type Action = Callable[[HttpRequest, PlantPage], Notice | None]

SETUP_REFUSED = gettext_lazy(
    "The setup could not be applied. Check the values or reload if the plant or account changed."
)
RELOAD_PLANT = "reload_plant"
DECLARATION_CHANGED_CODE = "declaration_changed"
CONNECTION_ACTIONS = (
    "epias_connect",
    "epias_resolve_contradiction",
    "epias_connect_proposal",
    "epias_reconnect",
)
QUEUED_PRODUCTION_ACTIONS = (
    *CONNECTION_ACTIONS,
    "epias_retry",
    "epias_propose",
)
PRODUCTION_ACTIONS = (
    *QUEUED_PRODUCTION_ACTIONS,
    "epias_disconnect",
    "epias_remove_code",
)


@dataclass(frozen=True)
class PlantPage:
    region: Region
    binding: SiteBinding | None
    plants: QuerySet[Plant]
    plant: Plant | None
    setup_form: ProviderSetupForm
    action_form: BindingActionForm
    epias_form: EpiasConnectionForm
    epias_version_form: EpiasVersionForm
    epias_propose_form: EpiasProposeForm
    forecast_proposal: ProposedFacts | None
    facts_form: ForecastDetailsForm | None
    regime_evidence_form: RegimeEvidenceForm
    grid_level_form: UnlicensedGridLevelForm

    @property
    def forecast_details(self) -> ProposedFacts | None:
        proposal = self.forecast_proposal
        return proposal if proposal and proposal.revision else None


def _actor(request: HttpRequest) -> User:
    return cast(User, request.user)


def _setup_initial(region: Region, binding: SiteBinding | None) -> dict[str, Any]:
    return {
        "expected_revision": region.revision,
        "expected_binding_id": binding.pk if binding else None,
        "account_mode": "existing" if binding else "new",
        "existing_account": (
            f"{binding.provider_account_id}:{binding.provider_account.credential_revision}"
            if binding
            else ""
        ),
        "site_id": binding.site_id if binding else "",
        "capacity_kw": binding.capacity_kw if binding else None,
        "dc_capacity_kw": binding.dc_capacity_kw if binding else None,
        "power_basis": binding.power_basis if binding else "ac",
        "installation_date": binding.installation_date if binding else None,
        "azimuth_degrees": binding.azimuth_degrees if binding else 0,
        "losses_percent": binding.losses_percent if binding else 0,
        "settings_verification_reference": (
            binding.settings_verification_reference if binding else ""
        ),
    }


def _action_initial(region: Region, binding: SiteBinding | None) -> dict[str, Any]:
    validated_at = binding.validated_at if binding else None
    return {
        "expected_revision": region.revision,
        "binding_id": binding.pk if binding else None,
        "credential_revision": binding.provider_account.credential_revision if binding else None,
        "expected_validated_at": validated_at.isoformat() if validated_at else "",
        "expected_status": region.status,
    }


def _origin_label(origin: ValueOrigin, region: Region, system_label: str) -> str:
    if origin == "system":
        return system_label
    recorded = date_format(local_day(origin.recorded_at, region.timezone), "j F Y")
    template = (
        _("Set by %(actor)s on %(date)s")
        if origin.initial
        else _("Corrected by %(actor)s on %(date)s")
    )
    return template % {"actor": origin.actor, "date": recorded}


def _forecast_provenance(
    plant: Plant | None, region: Region, details: ProposedFacts | None
) -> tuple[str, str]:
    if plant is None or details is None:
        return "", ""
    provenance = facts_provenance(plant, region, details)
    altitude_source = (
        ""
        if provenance.altitude is None
        else _origin_label(provenance.altitude, region, _("From weather data"))
    )
    history_source = _origin_label(provenance.history_from, region, _("Set automatically"))
    return altitude_source, history_source


def _page(request: HttpRequest, region_id: int, action: str | None) -> PlantPage:
    region = get_object_or_404(Region.objects.active().select_related("tenant"), pk=region_id)
    binding = SiteBinding.objects.filter(region=region, region_revision=region.revision).first()
    plants = Plant.objects.filter(region=region).select_related(
        "current_configuration", "submission"
    )
    primary_plant = plants.first()
    data = form_data(request) if action is not None else None
    code_version = plant_code_state(primary_plant).version if primary_plant is not None else ""
    proposal = None
    facts_form = None
    saves_facts = action == "save_forecast_details"
    configuration = primary_plant.current_configuration if primary_plant is not None else None
    if (
        primary_plant is not None
        and configuration is not None
        and method_served_at_approved_location(primary_plant, region)
    ):
        primary_plant.region = region
        now = timezone.now()
        today = local_day(now, region.timezone)
        proposal = proposed_facts(primary_plant, today, as_of=now, mode=configured_facts_mode())
        if proposal.revision:
            facts_form = ForecastDetailsForm(
                data if saves_facts else None,
                prefix="facts",
                initial={
                    "expected_revision": proposal.revision,
                    "region_revision": region.revision,
                    "altitude_m": format_plain_decimal_value(proposal.altitude_m) or None,
                    "history_from": proposal.history_from,
                },
            )
            facts_form.fields["history_from"].widget.attrs.update(
                min=configuration.production_start.isoformat(), max=today.isoformat()
            )
    if saves_facts and facts_form is None and primary_plant is not None:
        facts_form = ForecastDetailsForm(data, prefix="facts")
    use_review_form = action not in (
        *PRODUCTION_ACTIONS,
        "configure",
        "record_regime_evidence",
        "correct_unlicensed_grid_level",
    ) and not (saves_facts and facts_form is not None)
    return PlantPage(
        region=region,
        binding=binding,
        plants=plants,
        plant=primary_plant,
        setup_form=ProviderSetupForm(
            data if action == "configure" else None, initial=_setup_initial(region, binding)
        ),
        action_form=BindingActionForm(
            data if use_review_form else None,
            initial=_action_initial(region, binding),
        ),
        epias_form=(
            EpiasContradictionResolutionForm
            if action == "epias_resolve_contradiction"
            else EpiasConnectionForm
        )(
            data if action in ("epias_connect", "epias_resolve_contradiction") else None,
            prefix="epias",
            initial={"expected_version": code_version},
        ),
        epias_version_form=EpiasVersionForm(
            data
            if action in PRODUCTION_ACTIONS
            and action not in ("epias_connect", "epias_propose", "epias_resolve_contradiction")
            else None,
            prefix="epias",
            initial={"expected_version": code_version},
        ),
        epias_propose_form=EpiasProposeForm(
            data if action == "epias_propose" else None,
            prefix="epias_propose",
            initial={"expected_version": code_version},
        ),
        forecast_proposal=proposal,
        facts_form=facts_form,
        regime_evidence_form=RegimeEvidenceForm(
            data if action == "record_regime_evidence" else None,
            prefix="regime_evidence",
        ),
        grid_level_form=UnlicensedGridLevelForm(
            data if action == "correct_unlicensed_grid_level" else None,
            prefix="grid_level",
        ),
    )


def _applied(
    form: forms.Form, operation: Callable[[], Notice | None], *, named: bool = False
) -> Notice | None:
    """`named` shows the operation's own refusal; its messages are translated texts."""
    if not form.is_valid():
        return None
    try:
        return operation()
    except RequestDeferredError as error:
        form.add_error(
            None,
            _("Update the private API key before validating this connection again.")
            if error.available_at is None
            else _("The provider is limiting requests. Wait before validating again."),
        )
    except QuotaExceededError:
        form.add_error(
            None, _("The provider's request budget is unavailable. Try validation later.")
        )
    except ProviderError as error:
        form.add_error(None, validation_failure_message(error))
    except ConflictError as refusal:
        if refusal.message in (SETUP_CHANGED, STATUS_CHANGED):
            code = RELOAD_PLANT
        elif refusal.message == DECLARATION_CHANGED:
            code = DECLARATION_CHANGED_CODE
        else:
            code = refusal.code
        form.add_error(None, ValidationError(refusal.message, code=code))
    except ValidationError as refusal:
        form.add_error(None, " ".join(refusal.messages) if named else str(SETUP_REFUSED))
    except ObjectDoesNotExist, APIValidationError:
        form.add_error(None, str(SETUP_REFUSED))
    return None


@sensitive_variables()
def configure(request: HttpRequest, page: PlantPage) -> Notice | None:
    form = page.setup_form

    @sensitive_variables()
    def save() -> Notice | None:
        try:
            outcome = save_provider_setup(
                _actor(request),
                page.region.pk,
                expected_revision=form.cleaned_data["expected_revision"],
                expected_binding_id=form.cleaned_data["expected_binding_id"],
                account=form.account(),
                binding=form.binding(),
            )
        except ValidationError as refusal:
            if not hasattr(refusal, "error_dict"):
                raise
            form.add_error(None, refusal)
            return None
        if outcome == SetupOutcome.SAVED:
            return messages.SUCCESS, _(
                "Private provider setup saved. Validate the connection before approval."
            )
        return messages.INFO, _("Nothing changed.")

    return _applied(form, save, named=True)


def validate(request: HttpRequest, page: PlantPage) -> Notice | None:
    form = page.action_form

    def run() -> Notice | None:
        current = form.current_binding(page.region)
        if current is None:
            form.add_error(None, str(SETUP_REFUSED))
            return None
        # The page names the validation it saw, so a repeated submit spends no second request.
        if current.validated_at != form.cleaned_data["expected_validated_at"]:
            form.add_error(
                None,
                _(
                    "This connection was validated after this page opened. "
                    "Reload the page before validating again."
                ),
            )
            return None
        validate_binding(
            _actor(request),
            current.pk,
            adapter_for(current),
            timezone.now(),
            credential_revision=form.cleaned_data["credential_revision"],
        )
        return messages.SUCCESS, _(
            "The current provider connection is validated. The plant can now be approved."
        )

    return _applied(form, run)


def approve(request: HttpRequest, page: PlantPage) -> Notice | None:
    form = page.action_form
    for name in ("expected_status", "declaration"):
        form.fields[name].required = True

    def run() -> Notice:
        current = form.current_binding(page.region)
        seen = ReviewSnapshot(
            form.cleaned_data["expected_status"],
            form.cleaned_data["expected_revision"],
            form.cleaned_data["declaration"],
        )
        try:
            with transaction.atomic():
                locked_region = lock_approval_region(page.region.pk)
                locked_binding = SiteBinding.objects.filter(
                    region=locked_region, region_revision=locked_region.revision
                ).first()
                if locked_binding is not None:
                    ProviderAccount.objects.select_for_update().get(
                        pk=locked_binding.provider_account_id
                    )
                locked_plant = (
                    Plant.objects.select_for_update(of=("self",))
                    .filter(region=locked_region)
                    .first()
                )
                if locked_plant is not None:
                    lock_metering_codes(locked_plant)
                market_code = locked_reviewed_market_code(locked_plant)
                approval = approve_region(
                    _actor(request),
                    locked_region.pk,
                    current.pk if current else None,
                    timezone.now(),
                    seen=seen,
                    credential_revision=form.cleaned_data["credential_revision"],
                    verified_market_code=market_code,
                    on_approved=open_feeds_for_approval,
                    on_before_approve=lambda rows: verify_extension_preview(
                        form.cleaned_data["weather_preview_token"],
                        None
                        if locked_region.tenant.is_internal
                        else initial_requests(rows, timezone.now(), lock=True),
                    ),
                )
        except Region.DoesNotExist as missing:
            raise Http404 from missing
        if approval.changed:
            return messages.SUCCESS, _("Plant approved.")
        return messages.INFO, _("This plant is already approved.")

    return _applied(form, run, named=True)


def unknown(_request: HttpRequest, page: PlantPage) -> None:
    if page.action_form.is_valid():
        page.action_form.add_error(None, str(SETUP_REFUSED))


def _epias(
    page: PlantPage, form: forms.Form, operation: Callable[[Plant], Notice]
) -> Notice | None:
    if not form.is_valid():
        return None
    try:
        if page.plant is None:
            raise DomainError(ErrorCode.CONFIGURATION_UNAVAILABLE)
        return operation(page.plant)
    except DomainError as error:
        target = error.field if error.field in form.fields else None
        form.add_error(target, error)
    except ForbiddenError as error:
        if error.code != ErrorCode.PERMISSION_DENIED:
            raise
        form.add_error(
            None,
            _("This code change is made in an editing support visit."),
        )
    except ObjectDoesNotExist, ValidationError:
        form.add_error(
            None,
            _(
                "The plant's technical details are unavailable or changed. "
                "Approve the current technical details and reload before connecting."
            ),
        )
    return None


def epias_propose(request: HttpRequest, page: PlantPage) -> Notice | None:
    form = page.epias_propose_form

    def propose(target_plant: Plant) -> Notice:
        propose_code(
            Platform(_actor(request)),
            page.region.tenant_id,
            page.region.pk,
            target_plant.pk,
            form.cleaned_data["eic"],
            form.cleaned_data["expected_version"],
            confirmed_as_registered=form.cleaned_data["eic_confirmed_as_registered"],
            field="eic",
        )
        return messages.INFO, ""

    return _epias(page, form, propose)


def epias_connect_proposal(request: HttpRequest, page: PlantPage) -> Notice | None:
    form = page.epias_version_form

    def connect(target_plant: Plant) -> Notice:
        proposal_id = form.cleaned_data["proposal_id"]
        if proposal_id is None:
            raise DomainError(ErrorCode.INVALID_REQUEST)
        connect_proposal(
            Platform(_actor(request)),
            page.region.tenant_id,
            page.region.pk,
            target_plant.pk,
            proposal_id,
            form.cleaned_data["expected_version"],
        )
        return messages.SUCCESS, _("EPİAŞ connection updated.")

    return _epias(page, form, connect)


def epias_connect(request: HttpRequest, page: PlantPage) -> Notice | None:
    form = page.epias_form

    def connect(target_plant: Plant) -> Notice:
        connect_epias(
            target_plant.pk,
            access=Platform(_actor(request)),
            provider_plant_id=form.cleaned_data["provider_plant_id"],
            expected_version=form.cleaned_data["expected_version"],
            proposal_id=form.cleaned_data["proposal_id"],
            settlement_plant_id=form.cleaned_data["settlement_plant_id"],
        )
        return messages.INFO, ""

    return _epias(page, form, connect)


def epias_resolve_contradiction(request: HttpRequest, page: PlantPage) -> Notice | None:
    form = page.epias_form

    def resolve(target_plant: Plant) -> Notice:
        resolve_settlement_contradiction(
            target_plant.pk,
            access=Platform(_actor(request)),
            contradiction_id=form.cleaned_data["contradiction_id"],
            provider_plant_id=form.cleaned_data["provider_plant_id"],
            expected_version=form.cleaned_data["expected_version"],
            settlement_plant_id=form.cleaned_data["settlement_plant_id"],
        )
        return messages.INFO, ""

    return _epias(page, form, resolve)


def epias_reconnect(request: HttpRequest, page: PlantPage) -> Notice | None:
    form = page.epias_version_form

    def reconnect(target_plant: Plant) -> Notice:
        reconnect_epias(
            target_plant.pk,
            access=Platform(_actor(request)),
            expected_version=form.cleaned_data["expected_version"],
            settlement_plant_id=form.cleaned_data["settlement_plant_id"],
        )
        return messages.INFO, ""

    return _epias(page, form, reconnect)


def epias_retry(request: HttpRequest, page: PlantPage) -> Notice | None:
    form = page.epias_version_form

    def retry(target_plant: Plant) -> Notice:
        proposal_id = form.cleaned_data["proposal_id"]
        if proposal_id is None:
            raise DomainError(ErrorCode.INVALID_REQUEST)
        retry_eic_lookup(
            target_plant.pk,
            access=Platform(_actor(request)),
            proposal_id=proposal_id,
            expected_version=form.cleaned_data["expected_version"],
        )
        return messages.INFO, ""

    return _epias(page, form, retry)


def epias_disconnect(request: HttpRequest, page: PlantPage) -> Notice | None:
    form = page.epias_version_form

    def disconnect(target_plant: Plant) -> Notice:
        if disconnect_epias(
            target_plant.pk,
            access=Platform(_actor(request)),
            expected_version=form.cleaned_data["expected_version"],
        ):
            return messages.SUCCESS, _(
                "EPİAŞ connection disconnected. Saved production remains available."
            )
        return messages.INFO, _("This plant is not connected to EPİAŞ.")

    return _epias(page, form, disconnect)


def epias_remove_code(request: HttpRequest, page: PlantPage) -> Notice | None:
    form = page.epias_version_form

    def remove(target_plant: Plant) -> Notice:
        code = form.cleaned_data["code"]
        if not code:
            raise DomainError(ErrorCode.INVALID_REQUEST)
        remove_code(
            Platform(_actor(request)),
            page.region.tenant_id,
            page.region.pk,
            target_plant.pk,
            code,
            form.cleaned_data["expected_version"],
        )
        return messages.SUCCESS, _("Held EIC code removed.")

    return _epias(page, form, remove)


def save_forecast_details(request: HttpRequest, page: PlantPage) -> Notice | None:
    form = page.facts_form
    if form is None or page.plant is None:
        unknown(request, page)
        return None
    if not form.is_valid():
        return None
    try:
        store_facts(_actor(request), page.plant, **form.cleaned_data)
    except ValidationError as refusal:
        add_refusal(form, refusal)
        return None
    return messages.SUCCESS, _("Forecast details saved.")


def save_regime_evidence(request: HttpRequest, page: PlantPage) -> Notice | None:
    form = page.regime_evidence_form
    if page.plant is None:
        unknown(request, page)
        return None
    if not form.is_valid():
        return None
    record_regime_evidence(
        _actor(request),
        page.plant.pk,
        kind=form.cleaned_data["kind"],
        reference=form.cleaned_data["reference"],
        note=form.cleaned_data["note"],
    )
    return messages.SUCCESS, _("Evidence recorded.")


def save_unlicensed_grid_level(request: HttpRequest, page: PlantPage) -> Notice | None:
    form = page.grid_level_form
    if page.plant is None:
        unknown(request, page)
        return None
    if not form.is_valid():
        return None
    try:
        changed = correct_unlicensed_grid_level(
            _actor(request),
            page.plant.pk,
            expected_revision=form.cleaned_data["expected_revision"],
            entry=form.cleaned_data["entry"],
            grid_level=form.cleaned_data["grid_level"],
        )
    except ValidationError as refusal:
        add_refusal(form, refusal)
        return None
    if changed:
        return messages.SUCCESS, _("Grid level updated.")
    return messages.INFO, _("Nothing changed.")


ACTIONS: dict[str, Action] = {
    "configure": configure,
    "validate": validate,
    "approve": approve,
    "epias_propose": epias_propose,
    "epias_connect_proposal": epias_connect_proposal,
    "epias_connect": epias_connect,
    "epias_resolve_contradiction": epias_resolve_contradiction,
    "epias_disconnect": epias_disconnect,
    "epias_reconnect": epias_reconnect,
    "epias_retry": epias_retry,
    "epias_remove_code": epias_remove_code,
    "save_forecast_details": save_forecast_details,
    "record_regime_evidence": save_regime_evidence,
    "correct_unlicensed_grid_level": save_unlicensed_grid_level,
}


def _console_balance_group_period(starts_on: date, ends_before: date | None, today: date) -> str:
    start_text = date_format(starts_on, "j F Y")
    if ends_before is not None:
        last_day = ends_before - timedelta(days=1)
        if last_day == starts_on:
            return start_text
        return f"{start_text} \u2013 {date_format(last_day, 'j F Y')}"
    if starts_on > today:
        return _("Starts %(date)s") % {"date": start_text}
    return _("From %(date)s (Ongoing)") % {"date": start_text}


def _console_regime_row(
    row: RegimeRow,
    current: RegimeRow | None,
    today: Any,
    next_day: Any,
    balance_groups: Any,
    revision: int,
) -> dict[str, Any]:
    phase = unlicensed_purchase_phase(row, today)
    phase_label = ""
    if phase is not None:
        kind, boundary = phase
        date_text = date_format(boundary, "j F Y")
        if kind == "before":
            phase_label = _("Before 10-year purchase period (starts %(date)s)") % {
                "date": date_text
            }
        elif kind == "within":
            phase_label = _("Within 10-year purchase period (until %(date)s)") % {"date": date_text}
        else:
            phase_label = _("After 10-year purchase period (ended %(date)s)") % {"date": date_text}
    return {
        "entry": row.entry,
        "revision": revision,
        "first_day": row.first_day,
        "state": row_state(row, current, today),
        "licence_kind": row.licence_kind,
        "licence_kind_label": str(LicenceKind(row.licence_kind).label),
        "licence_power_mwe": row.licence_power_mwe,
        "licence_power_mwm": row.licence_power_mwm,
        "connection_power_mw": row.connection_power_mw,
        "seller": row.seller,
        "seller_label": str(SellerKind(row.seller).label),
        "aggregator_name": row.aggregator_name,
        "aggregator_code": row.aggregator_code,
        "seller_other": row.seller_other,
        "imbalance_cost_share_pct": row.imbalance_cost_share_pct,
        "seller_fee_per_mwh": row.seller_fee_per_mwh,
        "seller_fee_currency": row.seller_fee_currency,
        "scheme": row.scheme,
        "scheme_label": str(SchemeKind(row.scheme).label) if row.scheme else None,
        "scheme_other": row.scheme_other,
        "scheme_version": row.scheme_version,
        "has_scheme_addition": row.has_scheme_addition,
        "scheme_addition": row.scheme_addition,
        "scheme_ends_on": row.scheme_ends_on,
        "call_letter_reference": row.call_letter_reference,
        "call_letter_date": row.call_letter_date,
        "connection_agreement_date": row.connection_agreement_date,
        "acceptance_date": row.acceptance_date,
        "purchase_start": row.purchase_start,
        "purchase_phase_label": phase_label,
        "grid_level": row.grid_level,
        "grid_level_label": str(GridLevel(row.grid_level).label) if row.grid_level else None,
        "grid_level_assumed": row.field_sources.get("grid_level") == ValueSource.ASSUMED,
        "feeds_consumer_at_connection_point": row.feeds_consumer_at_connection_point,
        "consumption_sites": [
            {
                "name": site.name,
                "contract_power_kw": site.contract_power_kw,
                "same_metering_point": site.same_metering_point,
                "subscriber_group_label": (
                    str(SubscriberGroup(site.subscriber_group).label)
                    if site.subscriber_group
                    else None
                ),
                "subscriber_group_other": site.subscriber_group_other,
                "voltage_level_label": (
                    str(VoltageLevel(site.voltage_level).label) if site.voltage_level else None
                ),
                "tariff_time_structure_label": (
                    str(TariffTimeStructure(site.tariff_time_structure).label)
                    if site.tariff_time_structure
                    else None
                ),
                "meter_code": site.meter_code,
            }
            for site in row.consumption_sites
        ],
        "warnings": [str(w.label) for w in regime_warnings(row, next_day, balance_groups)],
        "grid_form": (
            UnlicensedGridLevelForm(
                prefix="grid_level",
                auto_id=f"id_grid_level_{row.entry}_%s",
                initial={
                    "expected_revision": revision,
                    "entry": row.entry,
                    "grid_level": row.grid_level or GridLevel.DISTRIBUTION,
                },
            )
            if row.licence_kind == LicenceKind.UNLICENSED
            else None
        ),
    }


def _render(request: HttpRequest, site: PlatformAdminSite, page: PlantPage) -> TemplateResponse:
    binding = page.binding
    primary_plant = page.plant
    blockers = approval_blockers(binding, binding.provider_account) if binding else []
    # One read feeds what the page shows, the plant name its headings carry and the hash its
    # approval sends.
    shown = declarations(page.region.pk)
    if shown:
        shown[0][0].region = page.region
    review = review_context(page.region.pk, include_current_binding=binding is not None)
    review["plant_summary"] = replace(
        review["plant_summary"],
        plant_name=next((shown_plant.name for shown_plant, _record in shown), page.region.name),
    )
    approved = (
        page.region.status == RegionStatus.APPROVED
        and page.region.approved_revision == page.region.revision
    )
    configuration = primary_plant.current_configuration if primary_plant is not None else None
    stale_review = page.setup_form.has_error(NON_FIELD_ERRORS, RELOAD_PLANT) or (
        page.action_form.has_error(NON_FIELD_ERRORS, RELOAD_PLANT)
    )
    stale_facts = page.facts_form is not None and page.facts_form.has_error(
        NON_FIELD_ERRORS, ErrorCode.CONFLICT
    )
    capacity = next((plant_capacity(shown_plant) for shown_plant, _record in shown), None)
    rows = capacity[1] if capacity is not None else ()
    now = timezone.now()
    today = local_day(now, page.region.timezone)
    current = in_force(rows, today)
    primary_record = shown[0][1] if shown else None
    basis = (
        primary_record.measurement_basis
        if primary_record is not None
        else MeasurementBasis.NET_EXPORT
    )
    refusal = layout_refusal(rows, basis) if rows else None
    served = configuration is not None and bool(rows) and refusal is None
    reasons = plant_forecast_reasons(shown[0][0], now=now) if shown else ()
    layout_refusal_reason = " ".join(
        text for reason in reasons if reason.first_day for text in console_reason_texts(reason)
    )
    proposal = page.forecast_proposal
    notices = tuple(
        _("Weather data ready; recording forecast details.")
        if reason.code == ForecastWaitCode.WAITING_FOR_WEATHER_DATA
        and proposal is not None
        and proposal.pending_recording
        else text
        for reason in reasons
        if reason.first_day is None and reason.code != ForecastWaitCode.IN_REVIEW
        for text in console_reason_texts(reason)
    )
    approvable = (page.region.status, RegionStatus.APPROVED) in TRANSITIONS
    has_declaration = any(record is not None for _plant, record in shown)
    production = production_review(primary_plant, now)
    market_code = production.approval_market_code
    page.action_form.show_declaration(fingerprint_of(shown, market_code=market_code))
    if approvable and regime_evidence_missing(
        [shown_plant.pk for shown_plant, _record in shown],
        verified_market_code=market_code is not None,
    ):
        blockers.append(ApprovalBlocker.REGIME_EVIDENCE_REQUIRED)
    can_approve = (not blockers) and (binding is not None or has_declaration)
    quote = (
        approval_estimate(shown, now)
        if approvable and not stale_review and (binding or has_declaration)
        else None
    )
    if quote:
        if page.action_form.is_bound:
            page.action_form.data = dict(
                page.action_form.data.items(), weather_preview_token=quote.token
            )
        else:
            page.action_form.initial["weather_preview_token"] = quote.token
    for location in review["location_changes"]:
        change = RegionLocationChangeRequest.objects.get(pk=location["id"])
        location["weather"] = move_estimate(shown, change, now)
    loaded_regime = next((plant_regime(shown_plant) for shown_plant, _record in shown), None)
    regime_view_rows: list[dict[str, Any]] = []
    if loaded_regime is not None:
        regime_rev, r_rows = loaded_regime
        current_regime = in_force(r_rows, today)
        bgs = plant_balance_groups(shown[0][0]) if shown else ()
        for index, r_row in enumerate(r_rows):
            next_day = r_rows[index + 1].first_day if index + 1 < len(r_rows) else None
            regime_view_rows.append(
                _console_regime_row(r_row, current_regime, today, next_day, bgs, regime_rev)
            )
        regime_view_rows.reverse()
    regime_evidences = (
        list(
            PlantRegimeEvidence.objects.filter(plant=primary_plant)
            .select_related("checked_by")
            .order_by("-checked_at", "-pk")
        )
        if primary_plant is not None
        else []
    )
    participant = participant_snapshot(page.region.tenant_id)
    market_participant_groups = [
        {
            "group_name": group.group_name,
            "group_code": group.group_code,
            "period_label": _console_balance_group_period(
                group.starts_on, group.ends_before, today
            ),
            "damping_pct": group.damping_pct,
        }
        for group in participant.balance_groups
    ]
    approval_descriptions = " ".join(
        identifier
        for enabled, identifier in (
            (bool(layout_refusal_reason), "layout-forecast-hint"),
            (bool(blockers), "approve-hint"),
            (quote is not None, "weather-approval-estimate"),
        )
        if enabled
    )
    weather_preparation = (
        preparation_context(shown[0][0] if shown else None, now) | weather_history_notices(request)
        if approved
        else {}
    )
    visiting = has_live_support_visit(_actor(request).pk, now=now)
    if visiting:
        production = replace(
            production,
            recovery=tuple(
                option for option in production.recovery if option.action not in CONNECTION_ACTIONS
            ),
            can_recheck=False,
        )
    forecast_altitude_source, forecast_history_source = _forecast_provenance(
        primary_plant, page.region, page.forecast_details
    )
    return TemplateResponse(
        request,
        "admin/regions/region/setup.html",
        {
            **site.each_context(request),
            **review,
            **weather_preparation,
            "workspace_section": "plants",
            "title": _("Review and set up %(name)s") % {"name": page.region.name},
            "region": page.region,
            "plants": page.plants,
            "capacity_rows": [(row, row_state(row, current, today)) for row in reversed(rows)],
            "declarations": [
                (shown_plant, record, isinstance(record, PlantSubmission))
                for shown_plant, record in shown
            ],
            "can_edit_plant": any(
                shown_plant.current_configuration_id is None for shown_plant, _record in shown
            ),
            "layout_refusal_reason": layout_refusal_reason,
            "weather_approval": quote,
            "approval_descriptions": approval_descriptions,
            "binding": binding,
            "imports": HistoricalReferenceImport.objects.filter(binding__region=page.region)
            .select_related("imported_by")
            .order_by("-created_at", "-pk")[:20],
            "official_schedules_available": primary_plant is not None
            and approved
            and page.region.timezone == TIMEZONE.key,
            "layout_forecasts_unavailable": (
                approved and configuration is not None and bool(layout_refusal_reason)
            ),
            "readiness_notices": notices if approved else (),
            "forecast_details": page.forecast_details,
            "forecast_altitude": format_plain_decimal_value(page.forecast_details.altitude_m)
            if page.forecast_details is not None and page.forecast_details.altitude_recorded_here
            else "",
            "forecast_altitude_source": forecast_altitude_source,
            "forecast_history_source": forecast_history_source,
            "facts_form": page.facts_form,
            "show_stale_facts_values": stale_facts and served,
            "retrospective_available": primary_plant is not None
            and (computable_period(primary_plant, now) is not None or has_requests(primary_plant)),
            "active_provider_delay": bool(
                binding
                and binding.provider_account.request_blocked_until
                and binding.provider_account.request_blocked_until > now
            ),
            "setup_form": page.setup_form,
            "action_form": page.action_form,
            "stale_review": stale_review,
            "review_reload": stale_review
            or page.action_form.has_error(NON_FIELD_ERRORS, DECLARATION_CHANGED_CODE)
            or stale_facts,
            "epias_form": page.epias_form,
            "epias_version_form": page.epias_version_form,
            "epias_propose_form": page.epias_propose_form,
            "epias_connection": production.connection,
            "restoring_code": is_bin_reservation(production.connection),
            "can_check_holder": bool(production.eic) and not visiting,
            "production": production,
            "plant": primary_plant,
            "has_declaration": has_declaration,
            "can_approve": can_approve,
            "approvable": approvable,
            "approval_blockers": [BLOCKER_MESSAGES[blocker] for blocker in blockers],
            "regime_rows": regime_view_rows,
            "regime_evidences": regime_evidences,
            "regime_evidence_form": page.regime_evidence_form,
            "grid_level_form": page.grid_level_form,
            "market_participant": participant,
            "market_participant_groups": market_participant_groups,
        },
        status=400
        if request.method == "POST"
        and not page.epias_version_form.has_error(NON_FIELD_ERRORS, ErrorCode.MARKET_EVIDENCE_STALE)
        else 200,
    )


def _outside_visit(request: HttpRequest) -> bool:
    # Opening a visit locks the same account, including from a different session.
    actor = lock_platform_operator(_actor(request).pk)
    return actor is not None and not has_live_support_visit(actor.pk)


@require_safe
@transaction.atomic
def code_holder(
    request: HttpRequest, region_id: int, *, site: PlatformAdminSite
) -> TemplateResponse:
    title = _("Code holder")
    if not _outside_visit(request):
        return site.workspace_response(
            request,
            "plants",
            title,
            {"refusal": _("End the active support visit before inspecting code holders.")},
            status=403,
            template="code_holder",
        )
    region = get_object_or_404(Region.objects.active(), pk=region_id)
    plant = Plant.objects.filter(region=region).first()
    if plant is None:
        raise Http404
    state = plant_code_state(plant)
    eic = ""
    if not isinstance(state.proposal, NoProposal):
        eic = state.proposal.code
    elif isinstance(state.connection, LiveConnection):
        eic = state.connection.code
    holder = other_code_holder(plant, eic) if eic else None
    return site.workspace_response(
        request,
        "plants",
        title,
        {
            "plant": plant,
            "eic": eic,
            "holder": holder,
            "restoring": holder is not None and is_bin_reservation(holder.epiasconnection),
        },
        template="code_holder",
    )


def _apply_action(request: HttpRequest, page: PlantPage, action: str) -> Notice | None:
    if action == "correct_location":
        correction = LocationCorrectionForm(request.POST)
        if not correction.is_valid() or page.region.status != "suspended":
            return (messages.ERROR, _("Check the highlighted values and try again."))
        try:
            correct_location(
                Platform(_actor(request)),
                page.region.pk,
                **correction.cleaned_data,
                expected_status="suspended",
            )
        except ValidationError as refusal:
            return (messages.ERROR, " ".join(refusal.messages))
        return (messages.SUCCESS, _("Location corrected. Plant returned to review."))
    operation = ACTIONS.get(action, unknown)
    if action not in CONNECTION_ACTIONS:
        return operation(request, page)
    with transaction.atomic():
        if not _outside_visit(request):
            form = (
                page.epias_form
                if action in ("epias_connect", "epias_resolve_contradiction")
                else page.epias_version_form
            )
            form.add_error(None, _("End the active support visit before connecting a market code."))
            return None
        return operation(request, page)


@sensitive_variables()
@sensitive_post_parameters("api_key")
@require_http_methods(["GET", "POST"])
def plant(request: HttpRequest, region_id: int, *, site: PlatformAdminSite) -> HttpResponse:
    action = request.POST.get("action") if request.method == "POST" else None
    submitted = None
    if request.method == "POST":
        page = _page(request, region_id, action or "")
        notice = _apply_action(request, page, action or "")
        if notice is not None:
            fragment = HISTORY_ANCHOR if action == "approve" else None
            if notice[1]:
                messages.add_message(request, *notice, extra_tags=fragment or "")
            if action in QUEUED_PRODUCTION_ACTIONS:
                return redirect(production_review_url(page.region.pk))
            return redirect(
                reverse("admin:workspace_plant", args=(page.region.pk,), fragment=fragment)
            )
        submitted = page
    with read_snapshot():
        page = _page(request, region_id, None)
        if submitted is not None:
            page = replace(
                page,
                setup_form=submitted.setup_form
                if submitted.setup_form.is_bound
                else page.setup_form,
                action_form=submitted.action_form
                if submitted.action_form.is_bound
                else page.action_form,
                epias_form=submitted.epias_form
                if submitted.epias_form.is_bound
                else page.epias_form,
                epias_version_form=submitted.epias_version_form
                if submitted.epias_version_form.is_bound or submitted.epias_version_form.errors
                else page.epias_version_form,
                epias_propose_form=submitted.epias_propose_form
                if submitted.epias_propose_form.is_bound
                else page.epias_propose_form,
                facts_form=submitted.facts_form
                if submitted.facts_form and submitted.facts_form.is_bound
                else page.facts_form,
                regime_evidence_form=submitted.regime_evidence_form,
                grid_level_form=submitted.grid_level_form,
            )
        return _render(request, site, page).render()


DECISION_NOTICES = {
    "mark_location_error": (
        gettext_lazy("Plant suspended for a location error."),
        gettext_lazy("This plant is already suspended."),
    ),
    "reject": (
        gettext_lazy("Plant not approved."),
        gettext_lazy("This plant is already marked not approved."),
    ),
    "suspend": (
        gettext_lazy("Plant suspended."),
        gettext_lazy("This plant is already suspended."),
    ),
    "approve_location": (
        gettext_lazy("Location change approved."),
        gettext_lazy("This location change is already approved."),
    ),
    "reject_location": (
        gettext_lazy("Location change rejected."),
        gettext_lazy("This location change is already rejected."),
    ),
}


def _decide(actor: User, region_id: int, form: ReviewDecisionForm) -> bool:
    action = form.cleaned_data["action"]
    if action == "mark_location_error":
        return mark_location_error(
            actor,
            region_id,
            reason=form.cleaned_data["decision_reason"],
            seen=form.seen(),
            location_change_id=form.cleaned_data["location_change_id"],
        )
    if action in ReviewDecision.values:
        return decide_review(
            actor, region_id, action, reason=form.cleaned_data["decision_reason"], seen=form.seen()
        )
    change = RegionLocationChangeRequest.objects.get(
        active_region("region__"), pk=form.cleaned_data["location_change_id"], region_id=region_id
    )
    if action == "approve_location":
        return approve_location_change(
            actor,
            change.pk,
            expected_revision=form.cleaned_data["expected_revision"],
            expected_status=form.cleaned_data["expected_status"],
            reason=form.cleaned_data["decision_reason"],
            on_before_approve=lambda current: (
                None
                if current.region.tenant.is_internal
                else confirm_move(form.cleaned_data["weather_preview_token"], current)
            ),
        ).changed
    return reject_location_change(
        actor,
        change.pk,
        expected_revision=form.cleaned_data["expected_revision"],
        expected_status=form.cleaned_data["expected_status"],
        reason=form.cleaned_data["decision_reason"],
    ).changed


@require_POST
def decision(request: HttpRequest, region_id: int) -> HttpResponse:
    get_object_or_404(Region.objects.active(), pk=region_id)
    form = ReviewDecisionForm(request.POST)
    if not form.is_valid():
        messages.error(
            request, _("Choose a review action and reload the current plant before continuing.")
        )
        return redirect("admin:workspace_plant", region_id=region_id)
    try:
        changed = _decide(_actor(request), region_id, form)
    except DomainError as refusal:
        messages.error(request, " ".join(refusal.messages))
    except ObjectDoesNotExist, ValidationError:
        messages.error(
            request, _("The review could not be applied. Reload and review the current plant.")
        )
    else:
        done, unchanged = DECISION_NOTICES[form.cleaned_data["action"]]
        if changed:
            messages.success(request, str(done))
        else:
            messages.info(request, str(unchanged))
    return redirect("admin:workspace_plant", region_id=region_id)
