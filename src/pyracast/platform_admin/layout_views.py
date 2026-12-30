from math import isfinite
from typing import TYPE_CHECKING, Any, cast

from django.contrib import messages
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.http import HttpRequest, HttpResponse, HttpResponseBadRequest, QueryDict
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_http_methods

from pyracast.accounts.authorization import Platform
from pyracast.method_forecasts.capacity_save import save_capacity
from pyracast.plants.capacity import (
    CapacityConflictError,
    Row,
    plant_capacity,
    with_latest_capacity,
)
from pyracast.plants.layout import layout_refusal, method_serves_rows
from pyracast.plants.models import MeasurementBasis, MountKind, Plant, StorageCoupling
from pyracast.plants.parameters import declaration
from pyracast.platform_admin.forms import add_refusal
from pyracast.platform_admin.layout_forms import (
    ArrayFormSet,
    LayoutRowForm,
    StationFormSet,
    build_declare_layout,
    initial_arrays_data,
    initial_row_data,
    initial_stations_data,
)
from pyracast.regions.models import Region, RegionStatus

if TYPE_CHECKING:
    from pyracast.platform_admin.site import PlatformAdminSite

FORBIDDEN_FIELDS = frozenset({"first_day", "dc_capacity_mw"})


def _parse_draft_float(raw: str) -> float | None:
    text = raw.strip().replace(",", ".")
    if not text:
        return None
    try:
        value = float(text)
    except ValueError:
        return None
    return value if isfinite(value) else None


def _draft_not_forecast_yet(  # noqa: C901
    data: QueryDict,
    all_rows: tuple[Row, ...],
    target: Row,
    measurement_basis: str,
) -> bool:
    basis = MeasurementBasis(measurement_basis)
    export_mode = data.get("export_limit_mode", "")
    export_limit = (
        _parse_draft_float(data.get("export_limit_mw", ""))
        if export_mode == "value"
        else (0.0 if export_mode == "zero" else None)
    )
    inverter_capacity = _parse_draft_float(data.get("inverter_capacity_mw", ""))
    if basis == MeasurementBasis.NET_EXPORT:
        if export_mode != "value" or export_limit is None or export_limit <= 0:
            return True
        if inverter_capacity is not None and inverter_capacity <= 0:
            return True
        if data.get("storage_present") == "yes" or data.get("other_generation_present") == "yes":
            return True
    else:
        if inverter_capacity is None or inverter_capacity <= 0:
            return True
        if export_limit is not None and export_limit < inverter_capacity:
            return True
        if (
            data.get("storage_present") == "yes"
            and data.get("storage_coupling") != StorageCoupling.AC
        ):
            return True
    try:
        total = int(data.get("arrays-TOTAL_FORMS", "0"))
    except ValueError:
        return True
    active_indices = [index for index in range(total) if not data.get(f"arrays-{index}-DELETE")]
    if not active_indices:
        return True
    for index in active_indices:
        mount = data.get(f"arrays-{index}-mount", "")
        if mount == MountKind.FIXED:
            tilt = _parse_draft_float(data.get(f"arrays-{index}-tilt", ""))
            azimuth = _parse_draft_float(data.get(f"arrays-{index}-azimuth", ""))
            if tilt is None or azimuth is None:
                return True
            assumed = {
                item.strip()
                for item in data.get(f"arrays-{index}-assumed_fields", "").split(",")
                if item.strip()
            }
            if (
                "azimuth" in assumed
                and index < len(target.arrays)
                and target.arrays[index].azimuth == azimuth
            ):
                return True
        elif mount == MountKind.SINGLE_AXIS:
            axis_azimuth = _parse_draft_float(data.get(f"arrays-{index}-axis_azimuth", ""))
            gcr = _parse_draft_float(data.get(f"arrays-{index}-gcr", ""))
            max_angle = _parse_draft_float(data.get(f"arrays-{index}-max_angle", ""))
            backtrack = data.get(f"arrays-{index}-backtrack", "")
            if (
                axis_azimuth is None
                or gcr is None
                or max_angle is None
                or backtrack not in ("yes", "no")
            ):
                return True
        elif mount != MountKind.DUAL_AXIS:
            return True
    other_rows = [row for row in all_rows if row.entry != target.entry]
    return bool(other_rows and layout_refusal(other_rows, measurement_basis) is not None)


def _expand_formset(post: QueryDict, prefix: str, *, station_number: bool = False) -> QueryDict:
    expanded = post.copy()
    try:
        count = int(expanded.get(f"{prefix}-TOTAL_FORMS", "0"))
    except ValueError:
        count = 0
    expanded[f"{prefix}-TOTAL_FORMS"] = str(count + 1)
    if station_number:
        expanded[f"{prefix}-{count}-number"] = str(count + 1)
    return expanded


@require_http_methods(["GET", "POST"])
def plant_layout_page(
    request: HttpRequest, region_id: int, entry: int, *, site: PlatformAdminSite
) -> HttpResponse:
    region = get_object_or_404(Region.objects.active().select_related("tenant"), pk=region_id)
    plant = get_object_or_404(
        with_latest_capacity(Plant.objects.select_related("current_configuration", "submission")),
        region=region,
    )
    revision, rows = plant_capacity(plant)
    target = next((row for row in rows if row.entry == entry), None)
    if target is None:
        return HttpResponse(status=404)

    record = declaration(plant)
    measurement_basis = (
        record.measurement_basis if record is not None else MeasurementBasis.NET_EXPORT
    )
    currently_served = (
        region.status == RegionStatus.APPROVED
        and plant.current_configuration_id is not None
        and method_serves_rows(rows, measurement_basis)
    )
    stale = False
    status = 200
    not_forecast_yet = layout_refusal(rows, measurement_basis) is not None

    if request.method == "POST":
        if FORBIDDEN_FIELDS & set(request.POST.keys()):
            return HttpResponseBadRequest("Capacity date and panel power are read-only here.")
        action = request.POST.get("form_action", "save")
        if action == "add_array":
            expanded = _expand_formset(request.POST, "arrays")
            row_form = LayoutRowForm(expanded)
            array_formset = ArrayFormSet(expanded, prefix="arrays")
            station_formset = StationFormSet(expanded, prefix="stations")
            row_form.errors.clear()
            not_forecast_yet = _draft_not_forecast_yet(expanded, rows, target, measurement_basis)
        elif action == "add_station":
            expanded = _expand_formset(request.POST, "stations", station_number=True)
            row_form = LayoutRowForm(expanded)
            array_formset = ArrayFormSet(expanded, prefix="arrays")
            station_formset = StationFormSet(expanded, prefix="stations")
            row_form.errors.clear()
            not_forecast_yet = _draft_not_forecast_yet(expanded, rows, target, measurement_basis)
        else:
            row_form = LayoutRowForm(request.POST)
            array_formset = ArrayFormSet(request.POST, prefix="arrays")
            station_formset = StationFormSet(request.POST, prefix="stations")
            array_formset.row_dc_capacity_mw = target.dc_capacity_mw
            array_formset.original_arrays = target.arrays
            station_formset.original_stations = target.stations
            not_forecast_yet = _draft_not_forecast_yet(
                request.POST, rows, target, measurement_basis
            )

            operation = build_declare_layout(target, row_form, array_formset, station_formset)
            if operation is not None:
                expected_revision = row_form.cleaned_data["expected_revision"]
                try:
                    save_capacity(
                        Platform(cast(User, request.user)),
                        region.tenant_id,
                        region.pk,
                        plant.pk,
                        expected_revision,
                        operation,
                    )
                except CapacityConflictError:
                    stale = True
                    status = 409
                    row_form.add_error(
                        None,
                        _(
                            "This plant's capacity changed after you opened this page. "
                            "Reload to see the current values."
                        ),
                    )
                except ValidationError as error:
                    status = 400
                    add_refusal(row_form, error)
                else:
                    messages.success(request, _("Layout saved."))
                    return redirect("admin:workspace_plant", region_id=region.pk)
            else:
                status = 400
    else:
        row_form = LayoutRowForm(initial=initial_row_data(revision, target))
        array_formset = ArrayFormSet(initial=initial_arrays_data(target), prefix="arrays")
        station_formset = StationFormSet(initial=initial_stations_data(target), prefix="stations")

    has_errors = bool(
        row_form.errors
        or array_formset.non_form_errors()
        or any(form.errors for form in array_formset.forms)
        or station_formset.non_form_errors()
        or any(form.errors for form in station_formset.forms)
    )
    context: dict[str, Any] = {
        **site.each_context(request),
        "workspace_section": "plants",
        "title": _("Edit layout"),
        "region": region,
        "plant": plant,
        "row": target,
        "form": row_form,
        "array_formset": array_formset,
        "station_formset": station_formset,
        "has_errors": has_errors,
        "stale": stale,
        "not_forecast_yet": not_forecast_yet,
        "stops_forecasts": currently_served and not_forecast_yet,
    }
    return TemplateResponse(
        request,
        "admin/workspace/plant_layout.html",
        context,
        status=status,
    )
