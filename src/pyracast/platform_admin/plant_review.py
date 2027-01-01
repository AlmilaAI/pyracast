from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, cast

from django import forms
from django.contrib import messages
from django.contrib.auth.models import User
from django.core.exceptions import NON_FIELD_ERRORS, ObjectDoesNotExist, ValidationError
from django.db import transaction
from django.db.models import Exists, OuterRef, QuerySet
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format, number_format
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.http import require_http_methods, require_POST

from pyracast.accounts.authorization import Platform, lock_platform_operator
from pyracast.accounts.event_mail import reachable_administrators
from pyracast.accounts.support import has_live_support_visit
from pyracast.db import read_snapshot
from pyracast.epias import TIMEZONE
from pyracast.errors import ConflictError, DomainError, ErrorCode, ForbiddenError
from pyracast.metering.code_state import (
    code_review,
    is_bin_reservation,
    reviewed_market_code_from_review,
)
from pyracast.metering.operations import (
    connect_epias,
    disconnect_epias,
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
from pyracast.method_forecasts.readiness import ForecastWaitCode, plants_notices
from pyracast.method_forecasts.weather_extension_preview import (
    confirm_move,
    initial_requests,
    verify_extension_preview,
)
from pyracast.method_forecasts.weather_feeds import open_feeds_for_approval
from pyracast.method_forecasts.weather_history_eligibility import method_served_at_approved_location
from pyracast.notifications.first_schedule import nobody_to_mail, start_forecast_email
from pyracast.outreach.forecast_delivery import (
    back_again_letter,
    first_email_at,
    last_email_letter,
    reaches_its_firm,
    turn_off_tonight,
    turn_on_again,
)
from pyracast.outreach.last_mail import open_day
from pyracast.plant_reset import last_reset, reset_plant, reset_refusal
from pyracast.plants.approval import (
    DECLARATION_CHANGED,
    PUBLIC_RECORD_CHANGED,
    CheckedDocument,
    ReviewDecision,
    ReviewedMarketCode,
    ReviewSnapshot,
    approve_region,
    decide_review,
    declarations,
    fingerprint_of,
    lock_approval_region,
    mark_location_error,
    public_record_from_records,
    regime_evidence_missing,
)
from pyracast.plants.capacity import Row, in_force, local_day, plant_capacity, row_state
from pyracast.plants.known_plants.review import (
    ComparedFact,
    EpiasCardState,
    PublicRecordComparison,
)
from pyracast.plants.layout import forecast_rows, layout_refusal
from pyracast.plants.models import (
    GridLevel,
    LicenceKind,
    MeasurementBasis,
    Plant,
    PlantConfiguration,
    PlantRegimeEvidence,
    PlantSubmission,
    RegimeEvidenceKind,
    SchemeKind,
    SellerKind,
    SupportPriceUnit,
    ValueSource,
)
from pyracast.plants.parameters import declaration
from pyracast.plants.regime import (
    FIXED_PRICE_SCHEMES,
    RegimeRow,
    correct_unlicensed_grid_level,
    enter_support_price,
    plant_regime,
    record_regime_evidence,
    regime_warnings,
    unlicensed_purchase_phase,
)
from pyracast.plants.registration_rules import MountCard, PanelDirection, SiteEquipmentChoice
from pyracast.platform_admin.forms import (
    ApprovalForm,
    CheckedDocumentForm,
    DeliveryEndForm,
    EpiasConnectionForm,
    EpiasContradictionResolutionForm,
    EpiasProposeForm,
    EpiasVersionForm,
    LocationCorrectionForm,
    PlantResetForm,
    RegimeEvidenceForm,
    ReviewDecisionForm,
    SupportPriceForm,
    UnlicensedGridLevelForm,
    add_refusal,
    form_data,
)
from pyracast.platform_admin.outreach import departure_text
from pyracast.platform_admin.plant_list import production_review_url
from pyracast.platform_admin.plant_reasons import asked_step_notes, console_reason_texts
from pyracast.platform_admin.plants import ForecastDetailsForm, format_plain_decimal_value
from pyracast.platform_admin.production_review import card_epias_state, production_review
from pyracast.platform_admin.review import review_context
from pyracast.platform_admin.silent_record import other_workspaces_with_code, silent_record_of
from pyracast.platform_admin.weather_history import (
    HISTORY_ANCHOR,
    approval_estimate,
    move_estimate,
    preparation_context,
    weather_history_notices,
)
from pyracast.regions.delivery import delivery_is_on, forecasts_off_since
from pyracast.regions.models import (
    AuditAction,
    AuditEvent,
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
from pyracast.regions.review import SETUP_CHANGED, STATUS_CHANGED, TRANSITIONS, review_round_of
from pyracast.regions.templatetags.capacity_format import capacity_number
from pyracast.trash import plant_records

if TYPE_CHECKING:
    from pyracast.platform_admin.site import PlatformAdminSite

type Notice = tuple[int, str]
type Action = Callable[[HttpRequest, PlantPage], Notice | None]

SETUP_REFUSED = gettext_lazy(
    "The setup could not be applied. Check the values or reload if the plant or account changed."
)
# Law 5346, Schedule I, without domestic parts, in US cents per kWh: what solar plants in operation
# by 30 June 2021 (Decree 2949) are paid on the YEKDEM list. Only a person's act stores it.
LAW_PRICE = Decimal("13.3")
LAW_PRICE_LAST_START = date(2021, 6, 30)
LAW_PRICE_SOURCE = gettext_lazy("Law 5346, Schedule I")
RELOAD_PLANT = "reload_plant"
DECLARATION_CHANGED_CODE = "declaration_changed"
CHECKED_DOCUMENT = "checked_document"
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
    plants: QuerySet[Plant]
    plant: Plant | None
    action_form: ApprovalForm
    checked_document_form: CheckedDocumentForm
    epias_form: EpiasConnectionForm
    epias_version_form: EpiasVersionForm
    epias_propose_form: EpiasProposeForm
    forecast_proposal: ProposedFacts | None
    facts_form: ForecastDetailsForm | None
    regime_evidence_form: RegimeEvidenceForm
    grid_level_form: UnlicensedGridLevelForm
    support_price_form: SupportPriceForm
    delivery_form: DeliveryEndForm
    reset_form: PlantResetForm | None

    @property
    def forecast_details(self) -> ProposedFacts | None:
        proposal = self.forecast_proposal
        return proposal if proposal and proposal.revision else None


def _actor(request: HttpRequest) -> User:
    return cast(User, request.user)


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
                    "altitude_m": proposal.altitude_m,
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
        "record_regime_evidence",
        "correct_unlicensed_grid_level",
        "enter_support_price",
        "turn_off_tonight",
        "reset_test_data",
    ) and not (saves_facts and facts_form is not None)
    return PlantPage(
        region=region,
        plants=plants,
        plant=primary_plant,
        action_form=ApprovalForm(
            data if use_review_form else None,
            initial={"expected_revision": region.revision, "expected_status": region.status},
        ),
        checked_document_form=CheckedDocumentForm(
            data
            if action == "approve" and data and f"{CHECKED_DOCUMENT}-reference" in data
            else None,
            prefix=CHECKED_DOCUMENT,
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
        support_price_form=SupportPriceForm(
            data if action == "enter_support_price" else None,
            prefix="support",
        ),
        delivery_form=DeliveryEndForm(
            data if action == "turn_off_tonight" else None, prefix="delivery"
        ),
        reset_form=None
        if primary_plant is None
        else PlantResetForm(
            data if action == "reset_test_data" else None,
            name=primary_plant.name,
            prefix="reset",
            initial={"seen_reset": last_reset(primary_plant)},
        ),
    )


_FACT_LABELS = {
    "code": gettext_lazy("EIC code"),
    "name": gettext_lazy("Plant name"),
    "dc_capacity_mw": gettext_lazy("Panel capacity (MWp)"),
    "permitted_power_mw": gettext_lazy("Licence power"),
    "place": gettext_lazy("Location"),
    "licence": gettext_lazy("Licence and sales"),
    "mounting": gettext_lazy("Mounting"),
    "production_start": gettext_lazy("Production start date"),
    "site_equipment": gettext_lazy("On-site equipment"),
}


def _fmt_power(value: object, unit: str) -> str:
    if isinstance(value, dict):
        lic = capacity_number(value["licence_power_mwe"])
        exp = capacity_number(value["export_limit_mw"])
        return f"{lic} MWe ({_('Export limit')}: {exp} MW)"
    if isinstance(value, list):
        return f"{capacity_number(value[0])} {unit} ({len(value)})"
    return (
        f"{capacity_number(value)} {unit}"
        if isinstance(value, int | float)
        else str(_("Not known"))
    )


def _fmt_licence(value: object) -> str:
    if not isinstance(value, dict):
        return str(_("Not declared"))
    parts = [str(LicenceKind(value["licence_kind"]).label)]
    if (s := value.get("seller")) in SellerKind.values:
        seller = str(SellerKind(s).label)
        parts.append(
            f"{seller} ({value['seller_other']})"
            if s == SellerKind.OTHER and value.get("seller_other")
            else seller
        )
    if (sc := value.get("scheme")) in SchemeKind.values:
        scheme = str(SchemeKind(sc).label)
        end = (
            date_format(date.fromisoformat(value["scheme_ends_on"]), "j M Y")
            if value.get("scheme_ends_on")
            else ""
        )
        parts.append(f"{scheme} · {end}" if end else scheme)
    text = " · ".join(parts)
    return f"{text} ({value['steps']})" if value.get("steps") else text


def _fmt_mount(value: object) -> str:
    if not isinstance(value, dict) or value.get("mount_card") is None:
        return str(_("Not on record"))
    card = str(value["mount_card"])
    if card in MountCard.values:
        label = str(MountCard(card).label)
    else:
        label = str(_("Not set") if card == "none" else _("Custom layout"))
    d = value.get("direction")
    return (
        label
        if d is None
        else f"{label} · {PanelDirection(d).label if d in PanelDirection.values else d}"
    )


def _fmt_fact_value(
    key: str, val: object, *, province: str | None = None, eic_status: str = ""
) -> str:
    if key == "code":
        if isinstance(val, dict):
            return f"{val.get('eic', '')} · {eic_status}" if eic_status else str(val.get("eic", ""))
        return str(val)
    if key == "name":
        return str(val or _("Not on record"))
    if key in ("dc_capacity_mw", "permitted_power_mw"):
        return _fmt_power(val, "MWp" if key == "dc_capacity_mw" else "MW")
    if key == "place":
        if not isinstance(val, list) or len(val) != 2:
            return province or str(_("Not on record"))
        coords = f"{val[0]:.4f}°, {val[1]:.4f}°"
        return f"{province} ({coords})" if province else coords
    if key == "licence":
        return _fmt_licence(val)
    if key == "mounting":
        return _fmt_mount(val)
    if key == "production_start":
        return date_format(date.fromisoformat(str(val)), "j F Y") if val else str(_("Not set"))
    if val == SiteEquipmentChoice.NONE.value:
        return str(_("None"))
    return str(
        SiteEquipmentChoice(str(val)).label
        if str(val) in SiteEquipmentChoice.values
        else _("Not known")
    )


def _place_detail(f: ComparedFact) -> str:
    if f.key != "place" or not f.extra or (f.status == "agrees" and f.extra["distance_km"] == 0):
        return ""
    tpl = (
        _("%(distance)s km away (within %(radius)s km)")
        if f.status == "agrees"
        else _("%(distance)s km away (plant size limit %(radius)s km)")
    )
    return tpl % {
        "distance": number_format(
            round(float(cast(float, f.extra["distance_km"])), 2), force_grouping=False
        ),
        "radius": number_format(
            round(float(cast(float, f.extra["radius_km"])), 2), force_grouping=False
        ),
    }


def _epias_card_line(state: EpiasCardState, raw_state: str) -> str:
    if state == "automatic":
        return str(_("Production data comes automatically from EPİAŞ."))
    if state == "awaiting_customer":
        return str(
            _(
                "Production data will not start automatically: "
                "the customer still needs to confirm the matched EPİAŞ plant."
            )
        )
    if state == "checking":
        return str(
            _("EPİAŞ code check is still running; Pyracast will update this once EPİAŞ answers.")
        )
    if state == "needs_check":
        return str(
            _(
                "Production data will not start automatically: "
                "check the EPİAŞ code in the details below (%(state)s)."
            )
            % {"state": raw_state}
        )
    return str(
        _(
            "No EPİAŞ connection yet; production data starts once you connect the code "
            "or the customer uploads files."
        )
    )


def _present_public_record(
    comparison: PublicRecordComparison | None,
    *,
    eic_status: str = "",
) -> dict[str, Any] | None:
    if comparison is None:
        return None
    rows = [
        {
            "key": f.key,
            "label": str(_FACT_LABELS[f.key]),
            "status": f.status,
            "wide": f.key in ("code", "place", "licence"),
            "record_text": _fmt_fact_value(f.key, f.record, province=comparison.province),
            "entry_text": _fmt_fact_value(f.key, f.entry, eic_status=eic_status),
            "detail": _place_detail(f),
        }
        for f in comparison.facts
    ]
    compact = [
        r
        for r, f in zip(rows, comparison.facts, strict=True)
        if f.entry is not None
        and not (f.key == "site_equipment" and f.entry == SiteEquipmentChoice.NONE.value)
    ]
    if comparison.inverter_capacity_mw is not None:
        compact.append(
            {
                "key": "inverter_capacity_mw",
                "label": str(_("Inverter capacity (MW AC)")),
                "wide": False,
                "entry_text": _fmt_power(comparison.inverter_capacity_mw, "MW AC"),
                "detail": "",
            }
        )
    check_keys = set(comparison.check_yourself)
    check_labels = [
        str(_("On-site equipment (storage)")) if k == "site_equipment" else str(_FACT_LABELS[k])
        for k in comparison.check_yourself
    ]
    return {
        "verdict": comparison.verdict,
        "as_of": comparison.as_of,
        "compact_facts": compact,
        "differences": [r for r in rows if r["status"] == "differs"],
        "agreed_labels": [r["label"] for r in rows if r["status"] == "agrees"],
        "check_yourself_labels": check_labels,
        "unrecorded_labels": [
            r["label"]
            for r in rows
            if r["status"] == "missing_in_record" and r["key"] not in check_keys
        ],
        "epias_line": _epias_card_line(comparison.epias_card_state, eic_status),
    }


def _locked_review_inputs(
    region_id: int,
) -> tuple[
    Region,
    Plant | None,
    ReviewedMarketCode | None,
    str,
    int,
    EpiasCardState,
    dict[str, str] | None,
]:
    locked_region = lock_approval_region(region_id)
    locked_plant = (
        Plant.objects.select_for_update(of=("self",)).filter(region=locked_region).first()
    )
    if locked_plant is None:
        return locked_region, None, None, "", 0, "not_connected", None
    reviewed = code_review(locked_plant, lock=True)
    market_code = reviewed_market_code_from_review(locked_plant, reviewed)
    eic, epias_state, pending = card_epias_state(reviewed.state, market_code)
    other_count = (
        len(other_workspaces_with_code(eic, tenant_id=locked_region.tenant_id)) if eic else 0
    )
    return locked_region, locked_plant, market_code, eic, other_count, epias_state, pending


def _applied(form: forms.Form, operation: Callable[[], Notice]) -> Notice | None:
    if not form.is_valid():
        return None
    try:
        return operation()
    except ConflictError as refusal:
        if refusal.message in (SETUP_CHANGED, STATUS_CHANGED):
            code = RELOAD_PLANT
        elif refusal.message in (DECLARATION_CHANGED, PUBLIC_RECORD_CHANGED):
            code = DECLARATION_CHANGED_CODE
        else:
            code = refusal.code
        form.add_error(None, ValidationError(refusal.message, code=code))
    except ValidationError as refusal:
        form.add_error(None, " ".join(refusal.messages))
    return None


def approve(request: HttpRequest, page: PlantPage) -> Notice | None:
    form = page.action_form
    document_form = page.checked_document_form
    if document_form.is_bound and not document_form.is_valid():
        return None
    for name in ("expected_status", "declaration"):
        form.fields[name].required = True

    def run() -> Notice:
        seen = ReviewSnapshot(
            form.cleaned_data["expected_status"],
            form.cleaned_data["expected_revision"],
            form.cleaned_data["declaration"],
            public_record=form.cleaned_data["public_record"],
        )
        try:
            with transaction.atomic():
                (
                    locked_region,
                    locked_plant,
                    market_code,
                    eic,
                    other_count,
                    epias_state,
                    pending_replacement,
                ) = _locked_review_inputs(page.region.pk)
                newly_approved = approve_region(
                    _actor(request),
                    locked_region.pk,
                    timezone.now(),
                    seen=seen,
                    verified_market_code=market_code,
                    review_eic=eic,
                    other_workspaces=other_count,
                    epias_card_state=epias_state,
                    pending_replacement=pending_replacement,
                    checked_document=CheckedDocument(**document_form.cleaned_data)
                    if document_form.is_bound
                    else None,
                    on_approved=open_feeds_for_approval,
                    on_before_approve=lambda rows: verify_extension_preview(
                        form.cleaned_data["weather_preview_token"],
                        None
                        if locked_region.tenant.is_internal
                        else initial_requests(rows, timezone.now(), lock=True),
                    ),
                )
                if newly_approved and locked_plant is not None:
                    start_forecast_email(_actor(request), locked_region, timezone.now())
        except Region.DoesNotExist as missing:
            raise Http404 from missing
        if newly_approved:
            return messages.SUCCESS, _("Plant approved.")
        return messages.INFO, _("This plant is already approved.")

    return _applied(form, run)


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
    if not form.is_valid():
        return None
    if page.plant is None or page.region.status != RegionStatus.APPROVED:
        form.add_error(None, SETUP_REFUSED)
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


def save_support_price(request: HttpRequest, page: PlantPage) -> Notice | None:
    form = page.support_price_form
    if page.plant is None:
        unknown(request, page)
        return None
    if not form.is_valid():
        return None
    values = form.cleaned_data
    try:
        changed = enter_support_price(
            Platform(_actor(request)),
            page.plant.pk,
            expected_revision=values["expected_revision"],
            first_day=values["first_day"],
            price=values["support_price"],
            unit=values["support_price_unit"],
            reference=values["reference"],
        )
    except ValidationError as refusal:
        add_refusal(form, refusal)
        return None
    if changed:
        return messages.SUCCESS, _("Support price saved.")
    return messages.INFO, _("Nothing changed.")


def end_delivery(request: HttpRequest, page: PlantPage) -> Notice | None:
    form = page.delivery_form

    def run() -> Notice:
        turn_off_tonight(Platform(_actor(request)), page.region.pk, form.cleaned_data["asked_by"])
        region = Region.objects.get(pk=page.region.pk)
        if delivery_is_on(region, timezone.now()):
            return messages.SUCCESS, _("The forecasts turn off at midnight.")
        return messages.SUCCESS, _("The forecasts are off.")

    return _applied(form, run)


def resume_delivery(request: HttpRequest, page: PlantPage) -> Notice:
    turn_on_again(Platform(_actor(request)), page.region.pk)
    return messages.SUCCESS, _("The forecasts are on again.")


def reset_test_data(request: HttpRequest, page: PlantPage) -> Notice | None:
    form, target = page.reset_form, page.plant
    if form is None or target is None:
        unknown(request, page)
        return None

    def run() -> Notice:
        target.region = page.region
        if not reset_plant(Platform(_actor(request)), target, form.cleaned_data["seen_reset"]):
            return messages.INFO, _("This plant was already emptied. Nothing more was deleted.")
        return messages.SUCCESS, _(
            "The plant is empty. A connected meter brings production back by itself; "
            "otherwise upload the file. Forecasts resume once there are enough readings. "
            "The firm chooses the email time. "
            "For past days, use “Generation estimates for past days”."
        )

    return _applied(form, run)


ACTIONS: dict[str, Action] = {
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
    "enter_support_price": save_support_price,
    "turn_off_tonight": end_delivery,
    "turn_on_again": resume_delivery,
    "reset_test_data": reset_test_data,
}


def _console_regime_row(
    row: RegimeRow,
    current: RegimeRow | None,
    today: date,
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
        "connection_power_mw": row.connection_power_mw,
        "seller": row.seller,
        "seller_label": str(SellerKind(row.seller).label),
        "seller_assumed": row.field_sources.get("seller") == ValueSource.ASSUMED,
        "seller_other": row.seller_other,
        "scheme": row.scheme,
        "scheme_label": str(SchemeKind(row.scheme).label) if row.scheme else None,
        "scheme_ends_on": row.scheme_ends_on,
        "has_support_price": row.scheme in FIXED_PRICE_SCHEMES,
        "support_price": None if row.support_price is None else _price_label(row),
        "purchase_start": row.purchase_start,
        "purchase_phase_label": phase_label,
        "grid_level": row.grid_level,
        "grid_level_label": str(GridLevel(row.grid_level).label) if row.grid_level else None,
        "grid_level_assumed": row.field_sources.get("grid_level") == ValueSource.ASSUMED,
        "feeds_consumer_at_connection_point": row.feeds_consumer_at_connection_point,
        "warnings": [str(w.label) for w in regime_warnings(row)],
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


def _price_label(row: RegimeRow) -> str:
    amount = number_format(cast(Decimal, row.support_price).normalize(), force_grouping=True)
    return f"{amount} {SupportPriceUnit(cast(str, row.support_price_unit)).label}"


def _support_price_entry(
    page: PlantPage, revision: int, rows: tuple[RegimeRow, ...], current: RegimeRow | None
) -> dict[str, Any]:
    supported = [row for row in rows if row.scheme in FIXED_PRICE_SCHEMES]
    if page.plant is None or not supported:
        return {}
    row = current if current in supported else supported[-1]
    form = page.support_price_form
    form.initial.update(
        expected_revision=revision,
        first_day=row.first_day,
        support_price=None if row.support_price is None else f"{row.support_price.normalize():f}",
        support_price_unit=row.support_price_unit,
    )
    started = cast(PlantSubmission | PlantConfiguration, declaration(page.plant)).production_start
    listed = row.scheme == SchemeKind.YEKDEM and started <= LAW_PRICE_LAST_START
    offer = SupportPriceForm(
        prefix="support",
        auto_id="id_support_offer_%s",
        initial={
            **form.initial,
            "support_price": LAW_PRICE,
            "support_price_unit": SupportPriceUnit.US_CENT_KWH,
            "reference": LAW_PRICE_SOURCE,
        },
    )
    return {
        "enters_support_price": True,
        "law_price_offer": offer if listed and row.support_price is None else None,
    }


def _delivery(page: PlantPage, now: datetime) -> dict[str, Any]:
    region = page.region
    if region.delivery_ends_at is None:
        return {
            "offered": reaches_its_firm(region),
            "letter": back_again_letter(region, now),
            "last_mail": open_day(region),
        }
    ended = AuditEvent.objects.filter(region=region, action=AuditAction.DELIVERY_ENDED)
    asked_by = ended.latest("pk").details["asked_by"]
    off_since = forecasts_off_since(region, now)
    name = region.name if page.plant is None else page.plant.name
    first_email = first_email_at(region, now)
    return {
        "ends": True,
        "off_since": off_since,
        "asked_by": asked_by,
        # A firm that was told a week before asked for nothing and needs no answer.
        "letter": last_email_letter(region, name) if asked_by and not off_since else "",
        "first_email": first_email and departure_text(first_email, now),
    }


def _reset(page: PlantPage) -> dict[str, Any] | None:
    target, region = page.plant, page.region
    offered = region.status == RegionStatus.APPROVED and region.tenant.is_internal
    pressed = page.reset_form is not None and page.reset_form.is_bound
    if target is None or not (offered or pressed):
        return None
    target.region = region
    if refusal := reset_refusal(target):
        return {"refusal": refusal}
    return {"records": plant_records(target)}


def _regime_panel(
    plant: Plant | None,
    revision: int,
    rows: tuple[RegimeRow, ...],
    current: RegimeRow | None,
    today: date,
) -> dict[str, Any]:
    return {
        "regime_rows": [
            _console_regime_row(row, current, today, revision) for row in reversed(rows)
        ],
        "regime_evidences": PlantRegimeEvidence.objects.filter(plant=plant)
        .select_related("checked_by")
        .order_by("-checked_at", "-pk"),
    }


def _from_today[R: (Row, RegimeRow)](rows: tuple[R, ...], today: date) -> list[R]:
    """The row in force and every later one: what an approval puts to use."""
    current = in_force(rows, today)
    return [row for row in rows if row is current or row.first_day > today]


def _approval_card(
    page: PlantPage,
    record: PlantSubmission | PlantConfiguration,
    *,
    capacities: list[Row],
    regimes: list[RegimeRow],
    today: date,
    evidence_missing: bool,
) -> dict[str, Any]:
    form = page.checked_document_form
    unlicensed = bool(regimes) and regimes[0].licence_kind == LicenceKind.UNLICENSED
    form.initial["kind"] = (
        RegimeEvidenceKind.CALL_LETTER_OR_CONNECTION
        if unlicensed
        else RegimeEvidenceKind.EPDK_LICENCE
    )
    membership = reachable_administrators(page.region.tenant_id).first()
    return {
        "administrator": membership.user if membership is not None else None,
        "checked_document_form": form if evidence_missing or form.errors else None,
        "nobody_to_mail": nobody_to_mail(page.region),
        "today": today,
        "approval_record": record,
        "approval_capacities": capacities,
        "approval_regimes": [
            {
                "first_day": row.first_day,
                "label": f"{LicenceKind(row.licence_kind).label} · {SellerKind(row.seller).label}",
            }
            for row in regimes
        ],
    }


def _tell_changed_details(form: ApprovalForm, declaration: str, public_record: str) -> None:
    """For a press refused before the details were compared: the page shown again carries the
    current ones, so it says when they are not those the operator pressed on."""
    pressed = form.cleaned_data
    if pressed["declaration"] != declaration:
        message = DECLARATION_CHANGED
    elif pressed["public_record"] != public_record:
        message = PUBLIC_RECORD_CHANGED
    else:
        return
    form.add_error(None, ValidationError(message, code=DECLARATION_CHANGED_CODE))


def _render(request: HttpRequest, site: PlatformAdminSite, page: PlantPage) -> TemplateResponse:
    primary_plant = page.plant
    # One read feeds what the page shows, the plant name its headings carry and the hash its
    # approval sends.
    shown = declarations(page.region.pk)
    if shown:
        shown[0][0].region = page.region
    review = review_context(page.region.pk)
    review["plant_summary"] = replace(
        review["plant_summary"],
        plant_name=next((shown_plant.name for shown_plant, _record in shown), page.region.name),
    )
    approved = page.region.is_approved
    configuration = primary_plant.current_configuration if primary_plant is not None else None
    stale_review = page.action_form.has_error(NON_FIELD_ERRORS, RELOAD_PLANT)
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
    refusal = layout_refusal(forecast_rows(rows, today), basis) if rows else None
    served = configuration is not None and bool(rows) and refusal is None
    reasons = plants_notices([shown[0][0]], now=now)[shown[0][0].pk] if shown else ()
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
    notices += tuple(asked_step_notes([page.region.pk], now).values())
    approvable = (page.region.status, RegionStatus.APPROVED) in TRANSITIONS
    has_declaration = primary_record is not None
    production = production_review(primary_plant, now)
    market_code = production.approval_market_code
    silent_record = (
        silent_record_of(primary_plant)
        if primary_plant is not None and page.region.status == RegionStatus.PENDING
        else None
    )
    review_eic = market_code.code if market_code is not None else production.eic
    other_code_workspaces = (
        other_workspaces_with_code(
            review_eic,
            tenant_id=page.region.tenant_id,
            exclude_tenant_id=silent_record.tenant_id if silent_record is not None else None,
        )
        if primary_plant is not None and page.region.status == RegionStatus.PENDING and review_eic
        else ()
    )
    total_other_workspaces = len(other_code_workspaces) + (1 if silent_record is not None else 0)
    review_round = review_round_of(page.region.pk)
    public_record = (
        public_record_from_records(
            page.region,
            shown,
            eic=production.eic,
            market_code=market_code,
            other_workspaces=total_other_workspaces,
            review_round=review_round,
            epias_card_state=production.card_state,
            pending_replacement=production.pending_replacement_data,
        )
        if approvable and has_declaration
        else None
    )
    shown_declaration = fingerprint_of(shown, market_code=market_code, review_round=review_round)
    shown_public_record = public_record.fingerprint if public_record is not None else ""
    if page.checked_document_form.errors and page.action_form.is_valid():
        _tell_changed_details(page.action_form, shown_declaration, shown_public_record)
    page.action_form.show_declaration(shown_declaration, public_record=shown_public_record)
    evidence_missing = approvable and regime_evidence_missing(
        [shown_plant.pk for shown_plant, _record in shown],
        verified_market_code=market_code is not None,
    )
    approvable_record = primary_record if approvable and not stale_review else None
    approves_here = approvable_record is not None
    quote = approval_estimate(shown, now) if approves_here else None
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
    regime = next((plant_regime(shown_plant) for shown_plant, _record in shown), None)
    regime_revision, regime_rows = regime if regime is not None else (0, ())
    current_regime = in_force(regime_rows, today)
    approval_descriptions = " ".join(
        identifier
        for enabled, identifier in (
            (bool(layout_refusal_reason), "layout-forecast-hint"),
            (bool(quote and quote.limit), "weather-approval-estimate"),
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
    next_waiting_plant = None
    if approved and weather_preparation.get("weather_history_notices"):
        next_region = (
            Region.objects.active()
            .filter(
                Exists(Plant.objects.filter(region_id=OuterRef("pk"))),
                status=RegionStatus.PENDING,
                tenant__is_internal=False,
            )
            .exclude(pk=page.region.pk)
            .select_related("tenant")
            .order_by("created_at", "pk")
            .first()
        )
        if next_region is not None:
            next_plant_name = (
                Plant.objects.filter(region=next_region)
                .order_by("pk")
                .values_list("name", flat=True)
                .first()
                or next_region.name
            )
            next_waiting_plant = {
                "name": next_plant_name,
                "company": next_region.tenant.name,
                "url": reverse("admin:workspace_plant", args=(next_region.pk,)),
            }
    secondary_errors = bool(
        page.epias_form.errors
        or page.epias_version_form.errors
        or page.epias_propose_form.errors
        or page.regime_evidence_form.errors
        or page.grid_level_form.errors
        or page.support_price_form.errors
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
            "retrospective_available": primary_plant is not None,
            "action_form": page.action_form,
            "silent_record": silent_record,
            "other_code_workspaces": other_code_workspaces,
            "public_record": _present_public_record(public_record, eic_status=production.state),
            "secondary_errors": secondary_errors,
            "next_waiting_plant": next_waiting_plant,
            "review_reload": stale_review
            or page.action_form.has_error(NON_FIELD_ERRORS, DECLARATION_CHANGED_CODE)
            or stale_facts,
            "epias_form": page.epias_form,
            "epias_version_form": page.epias_version_form,
            "epias_propose_form": page.epias_propose_form,
            "epias_connection": production.connection,
            "restoring_code": is_bin_reservation(production.connection),
            "production": production,
            "plant": primary_plant,
            "approves_here": approves_here,
            **_regime_panel(primary_plant, regime_revision, regime_rows, current_regime, today),
            **_support_price_entry(page, regime_revision, regime_rows, current_regime),
            **(
                _approval_card(
                    page,
                    approvable_record,
                    capacities=_from_today(rows, today),
                    regimes=_from_today(regime_rows, today),
                    today=today,
                    evidence_missing=evidence_missing,
                )
                if approvable_record is not None
                else {}
            ),
            "regime_evidence_form": page.regime_evidence_form,
            "grid_level_form": page.grid_level_form,
            "support_price_form": page.support_price_form,
            "delivery": _delivery(page, now)
            if approved or page.region.delivery_ends_at is not None
            else None,
            "delivery_form": page.delivery_form,
            "reset": _reset(page),
            "reset_form": page.reset_form,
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
                action_form=submitted.action_form
                if submitted.action_form.is_bound
                else page.action_form,
                checked_document_form=submitted.checked_document_form
                if submitted.checked_document_form.is_bound
                else page.checked_document_form,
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
                support_price_form=submitted.support_price_form,
                delivery_form=submitted.delivery_form,
                reset_form=submitted.reset_form,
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
        if action == ReviewDecision.REJECT:
            with transaction.atomic():
                (
                    _locked_region,
                    _locked_plant,
                    market_code,
                    eic,
                    other_count,
                    epias_state,
                    pending_replacement,
                ) = _locked_review_inputs(region_id)
                return decide_review(
                    actor,
                    region_id,
                    action,
                    reason=form.cleaned_data["decision_reason"],
                    seen=form.seen(),
                    verified_market_code=market_code,
                    review_eic=eic,
                    other_workspaces=other_count,
                    epias_card_state=epias_state,
                    pending_replacement=pending_replacement,
                )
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
