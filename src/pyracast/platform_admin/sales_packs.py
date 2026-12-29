"""Console views for generating verified Evidence Packs and CFO Trial Approval Packs."""

import json
from functools import partial
from typing import TYPE_CHECKING, cast

from django.contrib.auth.models import User
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils.http import content_disposition_header
from django.utils.translation import gettext as _
from django.views.decorators.http import require_http_methods

from pyracast.accounts.authorization import Platform
from pyracast.errors import DomainError
from pyracast.outreach.pack_payload import (
    evidence_pack_payload,
    refusal_payload,
    trial_pack_payload,
)
from pyracast.outreach.pack_render import render_evidence_html, render_trial_html
from pyracast.outreach.pack_types import (
    EvidencePack,
    EvidenceRequest,
    PackRefused,
    PackScope,
    TrialPack,
    TrialRequest,
    YieldBasis,
)
from pyracast.outreach.pack_workbook import (
    evidence_pack_filename,
    evidence_pack_workbook,
    trial_pack_filename,
    trial_pack_workbook,
)
from pyracast.outreach.sales_packs import build_evidence_pack, build_trial_pack
from pyracast.plants.models import Plant
from pyracast.platform_admin.outreach import SECTION, Pages
from pyracast.platform_admin.sales_pack_forms import EvidencePackForm, TrialPackForm
from pyracast.xlsx import XLSX_MIME

if TYPE_CHECKING:
    from pyracast.platform_admin.site import PlatformAdminSite

_NO_STORE = {"Cache-Control": "private, no-store"}


def _plant_in_workspace(tenant_id: int, plant_id: int) -> Plant:
    return get_object_or_404(
        Plant.objects.active().select_related("region__tenant"),
        pk=plant_id,
        region__tenant_id=tenant_id,
    )


def _json_response(payload: dict[str, object], *, status: int = 200) -> HttpResponse:
    return HttpResponse(
        json.dumps(payload, ensure_ascii=False, indent=2),
        content_type="application/json; charset=utf-8",
        status=status,
        headers=_NO_STORE,
    )


def _render_result(
    request: HttpRequest,
    *,
    site: PlatformAdminSite,
    plant: Plant,
    form: EvidencePackForm | TrialPackForm,
    title: str,
    result: EvidencePack | TrialPack | PackRefused,
    output_format: str,
) -> HttpResponse:
    if isinstance(result, PackRefused):
        if output_format == "json":
            return _json_response(refusal_payload(result), status=422)
        return site.workspace_response(
            request,
            SECTION,
            title,
            {
                "plant": plant,
                "form": form,
                "refusals": result.refusals,
                "back": reverse("admin:workspace_tenant", args=(plant.region.tenant_id,)),
            },
            status=422,
            template="sales_pack_form",
        )

    if output_format == "json":
        payload = (
            evidence_pack_payload(result)
            if isinstance(result, EvidencePack)
            else trial_pack_payload(result)
        )
        return _json_response(payload)

    if output_format == "xlsx":
        content = (
            evidence_pack_workbook(result)
            if isinstance(result, EvidencePack)
            else trial_pack_workbook(result)
        )
        filename = (
            evidence_pack_filename(result)
            if isinstance(result, EvidencePack)
            else trial_pack_filename(result)
        )
        return HttpResponse(
            content,
            content_type=XLSX_MIME,
            headers={
                **_NO_STORE,
                "Content-Disposition": content_disposition_header(True, filename),
            },
        )

    html = (
        render_evidence_html(result)
        if isinstance(result, EvidencePack)
        else render_trial_html(result)
    )
    return HttpResponse(html, content_type="text/html; charset=utf-8", headers=_NO_STORE)


@require_http_methods(["GET", "POST"])
def evidence_pack_view(
    request: HttpRequest, tenant_id: int, plant_id: int, *, site: PlatformAdminSite
) -> HttpResponse:
    plant = _plant_in_workspace(tenant_id, plant_id)
    title = _("Pre-call evidence pack")
    form = EvidencePackForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        pack_request = EvidenceRequest(
            month=data["month"].strip() or None,
            first_day=data["first_day"],
            last_day=data["last_day"],
            allow_provisional=bool(data["allow_provisional"]),
            final_confirmation_ref=data["final_confirmation_ref"].strip() or None,
        )
        try:
            result = build_evidence_pack(
                Platform(cast(User, request.user)),
                PackScope(tenant_id=tenant_id, plant_id=plant_id, region_id=plant.region_id),
                pack_request,
            )
        except DomainError as error:
            return site.workspace_response(
                request,
                SECTION,
                title,
                {
                    "plant": plant,
                    "form": form,
                    "error_message": str(error.message),
                    "back": reverse("admin:workspace_tenant", args=(tenant_id,)),
                },
                status=error.status,
                template="sales_pack_form",
            )
        return _render_result(
            request,
            site=site,
            plant=plant,
            form=form,
            title=title,
            result=result,
            output_format=data["output_format"],
        )

    return site.workspace_response(
        request,
        SECTION,
        title,
        {
            "plant": plant,
            "form": form,
            "back": reverse("admin:workspace_tenant", args=(tenant_id,)),
        },
        status=400 if request.method == "POST" else 200,
        template="sales_pack_form",
    )


@require_http_methods(["GET", "POST"])
def trial_pack_view(
    request: HttpRequest, tenant_id: int, plant_id: int, *, site: PlatformAdminSite
) -> HttpResponse:
    plant = _plant_in_workspace(tenant_id, plant_id)
    title = _("CFO trial approval pack")
    form = TrialPackForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        basis_raw = data["annual_yield_basis"]
        yield_basis: YieldBasis | None = (
            cast(YieldBasis, basis_raw) if basis_raw in ("ac", "dc") else None
        )
        pack_request = TrialRequest(
            annual_price_tl=data["annual_price_tl"],
            vat_included=bool(data["vat_included"]),
            month=data["month"].strip() or None,
            first_day=data["first_day"],
            last_day=data["last_day"],
            allow_annualized_period=bool(data["allow_annualized_period"]),
            capacity_ac_mw_override=data["capacity_ac_mw_override"],
            capacity_dc_mw_override=data["capacity_dc_mw_override"],
            capacity_source_note=data["capacity_source_note"].strip() or None,
            annual_yield_mwh_per_mw=data["annual_yield_mwh_per_mw"],
            annual_yield_basis=yield_basis,
            annual_yield_source=data["annual_yield_source"].strip() or None,
            final_confirmation_ref=data["final_confirmation_ref"].strip() or None,
        )
        try:
            result = build_trial_pack(
                Platform(cast(User, request.user)),
                PackScope(tenant_id=tenant_id, plant_id=plant_id, region_id=plant.region_id),
                pack_request,
            )
        except DomainError as error:
            return site.workspace_response(
                request,
                SECTION,
                title,
                {
                    "plant": plant,
                    "form": form,
                    "error_message": str(error.message),
                    "back": reverse("admin:workspace_tenant", args=(tenant_id,)),
                },
                status=error.status,
                template="sales_pack_form",
            )
        return _render_result(
            request,
            site=site,
            plant=plant,
            form=form,
            title=title,
            result=result,
            output_format=data["output_format"],
        )

    return site.workspace_response(
        request,
        SECTION,
        title,
        {
            "plant": plant,
            "form": form,
            "back": reverse("admin:workspace_tenant", args=(tenant_id,)),
        },
        status=400 if request.method == "POST" else 200,
        template="sales_pack_form",
    )


def pages(site: PlatformAdminSite) -> Pages:
    base = "workspaces/<int:tenant_id>/plants/<int:plant_id>/"
    return (
        (
            f"{base}evidence-pack/",
            partial(evidence_pack_view, site=site),
            "workspace_plant_evidence_pack",
        ),
        (
            f"{base}trial-pack/",
            partial(trial_pack_view, site=site),
            "workspace_plant_trial_pack",
        ),
    )
