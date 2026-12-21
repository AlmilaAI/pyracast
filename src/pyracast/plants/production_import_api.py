import csv
import gzip
from collections.abc import Iterator
from io import BytesIO, StringIO
from itertools import batched
from typing import Any

from django.db.models import BooleanField, Case, QuerySet, Value, When
from django.http import Http404, StreamingHttpResponse
from django.utils.translation import gettext
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema, extend_schema_field
from rest_framework import serializers
from rest_framework.negotiation import DefaultContentNegotiation
from rest_framework.parsers import MultiPartParser
from rest_framework.request import Request
from rest_framework.response import Response

from pyracast.accounts.authorization import authorize
from pyracast.accounts.models import WorkspaceRole
from pyracast.api.serializers import InputSerializer
from pyracast.plants.api import ScopedView
from pyracast.plants.display_units import plant_display_units
from pyracast.plants.models import (
    OPEN_IMPORT_STATUSES,
    MeasurementBasis,
    Plant,
    ProductionImport,
    ProductionImportJob,
    ProductionImportJobStatus,
    ProductionImportUnit,
)
from pyracast.plants.production_import_jobs import review_action, summaries, upload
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
    timestamp_edge = serializers.ChoiceField(choices=("start", "end"), required=False)
    unit = serializers.ChoiceField(choices=ProductionImportUnit.choices, required=False)
    measurement_basis = serializers.ChoiceField(choices=MeasurementBasis.choices, required=False)


class ProductionImportOutput(serializers.Serializer[dict[str, Any]]):
    id = serializers.IntegerField(allow_null=True)
    file_name = serializers.CharField()
    status = serializers.ChoiceField(choices=ProductionImportJobStatus.choices)
    stop_reason = serializers.CharField()
    file_unit = serializers.CharField()
    interval_minutes = serializers.IntegerField(allow_null=True)
    measurement_basis = serializers.ChoiceField(choices=MeasurementBasis.choices)
    timezone = serializers.CharField()
    review_version = serializers.IntegerField()
    review = serializers.DictField()
    progress = serializers.DictField()
    has_refused_csv = serializers.BooleanField()
    duplicate_of_existing = serializers.BooleanField()
    finished_at = serializers.DateTimeField(allow_null=True)
    display_units = DisplayUnitsOutput()


class ProductionImportsOutput(serializers.Serializer[dict[str, Any]]):
    active = ProductionImportOutput(allow_null=True)
    latest = ProductionImportOutput(allow_null=True)


_INTERNAL_REVIEW_FIELDS = frozenset(
    {"capacity_min_mw", "capacity_max_mw", "night_zeroed", "daylight_rest_zeroed"}
)
_CUSTOMER_REVIEW_WARNINGS = frozenset({"sun_offset_warning", "timestamp_edge_sun_mismatch"})


def _customer_review(review: dict[str, Any]) -> dict[str, Any]:
    filtered = {k: v for k, v in review.items() if k not in _INTERNAL_REVIEW_FIELDS}
    if "warnings" in filtered:
        filtered["warnings"] = [
            warning for warning in filtered["warnings"] if warning in _CUSTOMER_REVIEW_WARNINGS
        ]
    return filtered


def _data(
    plant: Plant, job: ProductionImportJob | ProductionImport, *, duplicate: bool = False
) -> dict[str, Any]:
    legacy = isinstance(job, ProductionImport)
    result: dict[str, Any] = {
        "file_name": job.file_name,
        "interval_minutes": job.interval_minutes,
        "measurement_basis": job.measurement_basis,
        "display_units": plant_display_units(plant).as_dict(),
        "duplicate_of_existing": duplicate or legacy,
    }
    if isinstance(job, ProductionImport):
        result.update(
            id=None,
            file_unit=job.unit,
            status="succeeded",
            stop_reason="",
            review_version=0,
            review={},
            progress={},
            has_refused_csv=False,
            finished_at=job.created_at,
            timezone=plant.region.timezone,
        )
    else:
        result.update(
            id=job.pk,
            file_unit=job.file_unit,
            status=job.status,
            stop_reason=job.stop_reason,
            review_version=job.review_version,
            review=_customer_review(job.review),
            progress={k: v for k, v in job.progress.items() if k != "fingerprints"},
            finished_at=job.finished_at,
            timezone=job.configuration.timezone,
            has_refused_csv=getattr(job, "has_refused_csv", False),
        )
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
                has_refused_csv=Case(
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
        plant = job.plant
        if isinstance(job, ProductionImportJob):
            job = self.jobs(plant).get(pk=job.pk)
        return Response(
            _data(
                plant,
                job,
                duplicate=not created and job.status == "succeeded"
                if isinstance(job, ProductionImportJob)
                else True,
            ),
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
    @extend_schema(request=ReviewVersionInput, responses=ProductionImportOutput)
    def post(self, request: Request, **_kwargs: Any) -> Response:
        return self.update(request, "confirm", ReviewVersionInput(data=request.data))


class ImportCancelView(ImportView):
    @extend_schema(request=None, responses=ProductionImportOutput)
    def post(self, request: Request, **_kwargs: Any) -> Response:
        return self.update(request, "cancel", None)


class CsvNegotiation(DefaultContentNegotiation):
    def get_accept_list(self, request: Request) -> list[str]:
        return [
            "application/json" if media.partition(";")[0].strip() == "text/csv" else media
            for media in super().get_accept_list(request)
        ]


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
        "uncovered_capacity_date": gettext("Date before plant capacity"),
        "below_zero": gettext("Below zero"),
        "exceeds_capacity": gettext("Above plant capacity"),
        "partial_interval_overlap": gettext("Partially overlaps saved hour"),
    }


def _download(data: bytes, header: list[str], reasons: dict[str, str]) -> Iterator[str]:
    output = StringIO(newline="")
    output.write("\ufeff")
    writer = csv.writer(output)
    writer.writerow(header)
    with gzip.open(BytesIO(data), "rt", encoding="utf-8", newline="") as rows:
        for batch in batched(csv.reader(rows), 256, strict=False):
            writer.writerows([*row, reasons[row[-1]]] for row in batch)
            yield output.getvalue()
            output.seek(0)
            output.truncate()


class RefusedRowsView(ImportView):
    content_negotiation_class = CsvNegotiation

    @extend_schema(responses={(200, "text/csv"): OpenApiTypes.BINARY})
    def get(self, request: Request, **_kwargs: Any) -> StreamingHttpResponse:
        plant = self.authorized_plant()
        job = ProductionImportJob.objects.only("refused_csv_gz").get(
            pk=self.kwargs["job_id"], plant=plant
        )
        if not job.refused_csv_gz:
            raise Http404
        header = [
            gettext("Sheet"),
            gettext("Row"),
            gettext("Time"),
            gettext("Raw value"),
            gettext("Reason code"),
            gettext("Reason"),
        ]
        return StreamingHttpResponse(
            _download(bytes(job.refused_csv_gz), header, refusal_reasons()),
            content_type="text/csv; charset=utf-8",
            headers={
                "Cache-Control": "private, no-store",
                "Content-Disposition": 'attachment; filename="refused.csv"',
            },
        )
