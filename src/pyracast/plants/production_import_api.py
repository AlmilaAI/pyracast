from collections import OrderedDict
from hashlib import sha256
from threading import Lock
from typing import Any, cast

from django.db.models import BooleanField, Case, QuerySet, Value, When
from django.http import Http404, HttpResponse
from django.utils import translation
from django.utils.translation import gettext
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema, extend_schema_field
from rest_framework import serializers
from rest_framework.parsers import MultiPartParser
from rest_framework.request import Request
from rest_framework.response import Response

from pyracast.accounts.authorization import authorize
from pyracast.accounts.models import WorkspaceRole
from pyracast.api.serializers import InputSerializer
from pyracast.plants.api import ScopedView, WorkbookNegotiation
from pyracast.plants.comparison_workbook import XLSX_MIME
from pyracast.plants.display_units import plant_display_units
from pyracast.plants.models import (
    OPEN_IMPORT_STATUSES,
    MeasurementBasis,
    Plant,
    ProductionImportJob,
    ProductionImportJobStatus,
    ProductionImportUnit,
)
from pyracast.plants.production_import_analysis import warnings_shown
from pyracast.plants.production_import_jobs import review_action, summaries, upload
from pyracast.plants.production_import_review import (
    CustomerProgress,
    CustomerReview,
    Progress,
    Review,
)
from pyracast.plants.refused_rows_workbook import refused_rows_workbook
from pyracast.plants.serializers import DisplayUnitsOutput


@extend_schema_field(OpenApiTypes.BINARY)
class UploadField(serializers.FileField):
    pass


class ProductionFileInput(InputSerializer):
    file = UploadField()


class ReviewVersionInput(InputSerializer):
    review_version = serializers.IntegerField(min_value=1)


class ImportAnswersInput(ReviewVersionInput):
    column = serializers.CharField(max_length=512, required=False)
    light_column = serializers.CharField(max_length=512, required=False)
    timestamp_edge = serializers.ChoiceField(choices=("start", "end"), required=False)
    unit = serializers.ChoiceField(choices=ProductionImportUnit.choices, required=False)
    measurement_basis = serializers.ChoiceField(choices=MeasurementBasis.choices, required=False)


class ImportConfirmInput(ReviewVersionInput):
    sensors_only = serializers.BooleanField(default=False)


_INTERNAL_REVIEW_FIELDS = frozenset(
    {"capacity_min_mw", "capacity_max_mw", "night_zeroed", "daylight_rest_zeroed"}
)


def _customer_review(review: Review) -> CustomerReview:
    shown = {k: v for k, v in review.items() if k not in _INTERNAL_REVIEW_FIELDS}
    if "warnings" in review:
        shown["warnings"] = warnings_shown(review)
    return cast(CustomerReview, shown)


def _customer_progress(progress: Progress) -> CustomerProgress:
    return cast(CustomerProgress, {k: v for k, v in progress.items() if k != "fingerprints"})


class ProductionImportOutput(serializers.Serializer[dict[str, Any]]):
    id = serializers.IntegerField()
    file_name = serializers.CharField()
    status = serializers.ChoiceField(choices=ProductionImportJobStatus.choices)
    stop_reason = serializers.CharField()
    file_unit = serializers.CharField()
    interval_minutes = serializers.IntegerField(allow_null=True)
    measurement_basis = serializers.ChoiceField(choices=MeasurementBasis.choices)
    timezone = serializers.CharField()
    review_version = serializers.IntegerField()
    review = serializers.SerializerMethodField()
    progress = serializers.SerializerMethodField()
    has_refused_rows = serializers.BooleanField()
    finished_at = serializers.DateTimeField(allow_null=True)
    display_units = DisplayUnitsOutput()

    def get_review(self, job: dict[str, Any]) -> CustomerReview:
        return _customer_review(job["review"])

    def get_progress(self, job: dict[str, Any]) -> CustomerProgress:
        return _customer_progress(job["progress"])


class ProductionImportsOutput(serializers.Serializer[dict[str, Any]]):
    active = ProductionImportOutput(allow_null=True)
    latest = ProductionImportOutput(allow_null=True)


def _data(plant: Plant, job: ProductionImportJob) -> dict[str, Any]:
    result = {
        "id": job.pk,
        "file_name": job.file_name,
        "status": job.status,
        "stop_reason": job.stop_reason,
        "file_unit": job.file_unit,
        "interval_minutes": job.interval_minutes,
        "measurement_basis": job.measurement_basis,
        "timezone": (job.configuration or plant.region).timezone,
        "review_version": job.review_version,
        "review": job.review,
        "progress": job.progress,
        "has_refused_rows": getattr(job, "has_refused_rows", False),
        "finished_at": job.finished_at,
        "display_units": plant_display_units(plant).as_dict(),
    }
    return dict(ProductionImportOutput(result).data)


class ImportView(ScopedView[Plant]):
    def authorized_plant(self) -> Plant:
        access, tenant, _, _ = self.scope()
        authorize(access, tenant, role=WorkspaceRole.ADMIN)
        return self.plant()

    def jobs(self, plant: Plant) -> QuerySet[ProductionImportJob]:
        return (
            summaries()
            .filter(plant=plant)
            .select_related("configuration")
            .annotate(
                has_refused_rows=Case(
                    When(refused_csv_gz__isnull=False, then=Value(True)),
                    default=Value(False),
                    output_field=BooleanField(),
                )
            )
        )

    def update(self, request: Request, action: str, data: InputSerializer | None) -> Response:
        scope = self.scope()
        if data:
            data.is_valid(raise_exception=True)
        job = review_action(
            *scope, self.kwargs["job_id"], action, data.validated_data if data else {}
        )
        return Response(_data(job.plant, self.jobs(job.plant).get(pk=job.pk)))


class ProductionImportsView(ImportView):
    parser_classes = (MultiPartParser,)

    @extend_schema(responses=ProductionImportsOutput, operation_id="production_imports_list")
    def get(self, request: Request, **_kwargs: Any) -> Response:
        plant = self.authorized_plant()
        jobs = self.jobs(plant)
        active = jobs.filter(status__in=OPEN_IMPORT_STATUSES).first()
        latest = (
            jobs.exclude(status__in=OPEN_IMPORT_STATUSES).order_by("-created_at", "-pk").first()
        )
        return Response(
            {
                "active": _data(plant, active) if active else None,
                "latest": _data(plant, latest) if latest else None,
            }
        )

    @extend_schema(
        request=ProductionFileInput,
        responses={200: ProductionImportOutput, 201: ProductionImportOutput},
    )
    def post(self, request: Request, **_kwargs: Any) -> Response:
        scope = self.scope()
        data = ProductionFileInput(data=request.data)
        data.is_valid(raise_exception=True)
        job, created = upload(*scope, data.validated_data["file"])
        return Response(
            _data(job.plant, self.jobs(job.plant).get(pk=job.pk)),
            status=201 if created else 200,
        )


class ProductionImportDetailView(ImportView):
    @extend_schema(responses=ProductionImportOutput)
    def get(self, request: Request, **_kwargs: Any) -> Response:
        plant = self.authorized_plant()
        return Response(_data(plant, self.jobs(plant).get(pk=self.kwargs["job_id"])))


class ImportAnswersView(ImportView):
    @extend_schema(request=ImportAnswersInput, responses=ProductionImportOutput)
    def post(self, request: Request, **_kwargs: Any) -> Response:
        return self.update(request, "answers", ImportAnswersInput(data=request.data))


class ImportConfirmView(ImportView):
    @extend_schema(request=ImportConfirmInput, responses=ProductionImportOutput)
    def post(self, request: Request, **_kwargs: Any) -> Response:
        return self.update(request, "confirm", ImportConfirmInput(data=request.data))


class ImportCancelView(ImportView):
    @extend_schema(request=None, responses=ProductionImportOutput)
    def post(self, request: Request, **_kwargs: Any) -> Response:
        return self.update(request, "cancel", None)


def refusal_reasons() -> dict[str, str]:
    return {
        "unreadable_timestamp": gettext("Unreadable time"),
        "unreadable_value": gettext("Unreadable value"),
        "formula_cell": gettext("Formula cell"),
        "mixed_status": gettext("Mixed statuses in one hour"),
        "invalid_status_or_source": gettext("Unreadable status or source"),
        "off_grid_timestamp": gettext("Not on interval grid"),
        "timezone_mismatch": gettext("Wrong time zone"),
        "ambiguous_local_time": gettext("Ambiguous daylight-saving time"),
        "conflicting_duplicate": gettext("Conflicting duplicate time"),
        "interval_not_ended": gettext("Interval not ended yet"),
        "uncovered_capacity_date": gettext("Date before the capacity record"),
        "below_zero": gettext("Below zero"),
        "exceeds_capacity": gettext("Above the plant's capacity"),
        "spike": gettext("One value far above its neighbours"),
        "frozen": gettext("Same value repeated for hours"),
        "partial_interval_overlap": gettext("Partially overlaps saved hour"),
    }


_REFUSED_CACHE_LIMIT = 16 * 1024 * 1024
_refused_cache_lock = Lock()
_refused_cache: OrderedDict[tuple[int, int, str, str], bytes] = OrderedDict()
_refused_cache_bytes = 0


def _cached_refused_workbook(plant_id: int, job_id: int, raw: bytes) -> bytes:
    global _refused_cache_bytes
    key = (plant_id, job_id, sha256(raw).hexdigest(), translation.get_language() or "en")
    with _refused_cache_lock:
        if cached := _refused_cache.get(key):
            _refused_cache.move_to_end(key)
            return cached
    header = [
        gettext("Sheet"),
        gettext("Row"),
        gettext("Time"),
        gettext("Raw value"),
        gettext("Reason"),
    ]
    built = refused_rows_workbook(raw, header, refusal_reasons())
    if len(built) <= _REFUSED_CACHE_LIMIT // 2:
        with _refused_cache_lock:
            previous = _refused_cache.pop(key, b"")
            _refused_cache_bytes -= len(previous)
            while _refused_cache and _refused_cache_bytes + len(built) > _REFUSED_CACHE_LIMIT:
                _, evicted = _refused_cache.popitem(last=False)
                _refused_cache_bytes -= len(evicted)
            _refused_cache[key] = built
            _refused_cache_bytes += len(built)
    return built


class RefusedRowsView(ImportView):
    content_negotiation_class = WorkbookNegotiation

    @extend_schema(responses={(200, XLSX_MIME): OpenApiTypes.BINARY})
    def get(self, request: Request, **_kwargs: Any) -> HttpResponse:
        plant = self.authorized_plant()
        job = ProductionImportJob.objects.only("refused_csv_gz").get(
            pk=self.kwargs["job_id"], plant=plant
        )
        if not job.refused_csv_gz:
            raise Http404
        return HttpResponse(
            _cached_refused_workbook(plant.pk, job.pk, bytes(job.refused_csv_gz)),
            content_type=XLSX_MIME,
            headers={
                "Cache-Control": "private, no-store",
                "Content-Disposition": 'attachment; filename="refused-rows.xlsx"',
            },
        )
