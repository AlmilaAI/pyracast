from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Literal

from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, F, Func, Q, QuerySet, TextField
from django.db.models.functions import ExtractHour
from django.utils.dateparse import parse_datetime
from django.utils.translation import gettext as _

from pyracast.accounts.anonymization import is_erased
from pyracast.accounts.authorization import Platform, WorkspaceAccess, lock_platform_operator
from pyracast.accounts.support import has_live_support_visit
from pyracast.hosted_weather import grid_archive
from pyracast.hosted_weather.contracts import VALUE_ARRAYS
from pyracast.hosted_weather.grid_changes import (
    DispositionOutcome as DispositionOutcome,
)
from pyracast.hosted_weather.grid_changes import (
    Transition,
    classify_pair,
    insert_disposition,
)
from pyracast.hosted_weather.models import (
    HostedRunEvidence,
    WeatherGridChange,
    WeatherGridDispositionReason,
)
from pyracast.hosted_weather.plan import KINDS
from pyracast.hosted_weather.points import coordinate_decimal_sql
from pyracast.openmeteo.access import Mode
from pyracast.openmeteo.series import Model
from pyracast.plants.models import Plant
from pyracast.regions.models import RegionStatus

inspect_weather_grid_archive = grid_archive.inspect_weather_grid_archive
reconcile_weather_grid_changes = grid_archive.reconcile_weather_grid_changes

type ReviewFilter = Literal["open", "reviewed", "all"]
GRID_FILTERS = {
    "model": tuple(m.value for m in Model),
    "mode": tuple(m.value for m in Mode),
    "kind": KINDS,
}


@dataclass(frozen=True)
class GridChangeSummary:
    open_occurrences: int
    open_series: int
    reviewed_occurrences: int
    reviewed_series: int


@dataclass(frozen=True)
class GridObservation:
    run_id: int
    first_hour: datetime
    version: int
    cell_latitude: float
    cell_longitude: float
    elevation_m: float
    fetched_at: datetime
    received_at: datetime | None
    available_at: datetime | None
    legacy: bool
    provenance_sha256: str
    hourly_attribution: str
    domain_count: int
    observed_runs: tuple[datetime, ...]


@dataclass(frozen=True)
class GridReviewState:
    reason: str
    reason_label: str
    actor_label: str
    reviewed_at: datetime


@dataclass(frozen=True)
class GridChangeItem:
    id: int
    detected_at: datetime
    change_kind: Transition
    latitude: Decimal
    longitude: Decimal
    mode: str
    model: str
    kind: str
    utc_cycle: int
    contract_version: int
    contract_sha256: str
    before: GridObservation
    after: GridObservation
    disposition: GridReviewState | None


@dataclass(frozen=True)
class MatchingPlant:
    region_id: int
    plant_name: str
    workspace_name: str
    region_name: str


@dataclass(frozen=True)
class ReviewPage[T]:
    items: tuple[T, ...]
    number: int
    pages: int
    count: int


@dataclass(frozen=True)
class GridChangeDetail:
    change: GridChangeItem
    plants: ReviewPage[MatchingPlant]

    @property
    def matching_plant_count(self) -> int:
        return self.plants.count


def grid_change_queryset() -> QuerySet[WeatherGridChange]:
    return WeatherGridChange.objects.all()


def open_grid_change_condition() -> Q:
    """A cell that only moved asks for no review; a changed height does."""
    moved_only = Q(before__run__elevation_m=F("after__run__elevation_m"))
    return Q(disposition__isnull=True) & ~moved_only


def grid_review_summary() -> GridChangeSummary:
    series = Func(
        "before__run__latitude",
        "before__run__longitude",
        "before__run__mode",
        "before__contract_version",
        "before__contract_sha256",
        "before__run__model",
        "before__run__kind",
        ExtractHour("before__run__first_hour", tzinfo=UTC),
        function="ROW",
        output_field=TextField(),
    )
    pending = open_grid_change_condition()
    reviewed = Q(disposition__isnull=False)
    return GridChangeSummary(
        **grid_change_queryset().aggregate(
            open_occurrences=Count("pk", filter=pending),
            open_series=Count(series, filter=pending, distinct=True),
            reviewed_occurrences=Count("pk", filter=reviewed),
            reviewed_series=Count(series, filter=reviewed, distinct=True),
        )
    )


def _observed_times(values: object) -> tuple[datetime, ...]:
    times = []
    if isinstance(values, list):
        for value in values:
            if isinstance(value, str):
                try:
                    instant = parse_datetime(value)
                except ValueError:
                    continue
                if instant and instant.tzinfo:
                    times.append(instant.astimezone(UTC))
    return tuple(times)


def _observation(evidence: HostedRunEvidence) -> GridObservation:
    run = evidence.run
    domains = evidence.domain_evidence
    attribution = domains.get("hourly_attribution")
    return GridObservation(
        run.pk,
        run.first_hour,
        run.version,
        run.cell_latitude,
        run.cell_longitude,
        run.elevation_m,
        run.fetched_at,
        evidence.received_at,
        run.availability.available_at if hasattr(run, "availability") else None,
        evidence.legacy,
        evidence.provenance_sha256,
        attribution if attribution in ("single_domain", "unattributed_multi_domain") else "",
        len(domains["configured_domains"]),
        _observed_times(domains.get("observed_runs")),
    )


def _items() -> QuerySet[WeatherGridChange]:
    return (
        grid_change_queryset()
        .select_related(
            "before__run__availability",
            "after__run__availability",
            "disposition__actor",
        )
        .defer(
            *(
                f"{side}__run__{field}"
                for side in ("before", "after")
                for field in (*VALUE_ARRAYS, "request")
            ),
            "before__contract",
            "after__contract",
        )
    )


def _item(change: WeatherGridChange) -> GridChangeItem:
    before, after = change.before, change.after
    run = before.run
    disposition = None
    if review := getattr(change, "disposition", None):
        disposition = GridReviewState(
            review.reason,
            str(WeatherGridDispositionReason(review.reason).label),
            _("Support") if is_erased(review.actor) else review.actor.username,
            review.reviewed_at,
        )
    return GridChangeItem(
        change.pk,
        change.detected_at,
        classify_pair(run, after.run),
        run.latitude,
        run.longitude,
        run.mode,
        run.model,
        run.kind,
        run.first_hour.astimezone(UTC).hour,
        before.contract_version,
        before.contract_sha256,
        _observation(before),
        _observation(after),
        disposition,
    )


def list_grid_changes(
    *,
    status: ReviewFilter = "open",
    model: str = "",
    mode: str = "",
    kind: str = "",
    page: int = 1,
    page_size: int = 25,
) -> ReviewPage[GridChangeItem]:
    rows = _items().order_by("-detected_at", "-id")
    if status == "open":
        rows = rows.filter(open_grid_change_condition())
    elif status == "reviewed":
        rows = rows.filter(disposition__isnull=False)
    if model:
        rows = rows.filter(before__run__model=model)
    if mode:
        rows = rows.filter(before__run__mode=mode)
    if kind:
        rows = rows.filter(before__run__kind=kind)
    paginator = Paginator(rows, page_size)
    result = paginator.get_page(page)
    return ReviewPage(
        tuple(map(_item, result)), result.number, paginator.num_pages, paginator.count
    )


def get_grid_change_detail(
    change_id: int, *, plants_page: int = 1, plants_page_size: int = 25
) -> GridChangeDetail | None:
    change = _items().filter(pk=change_id).first()
    if change is None:
        return None
    item = _item(change)
    plants = (
        Plant.objects.active()
        .alias(
            lat=coordinate_decimal_sql("region__latitude"),
            lon=coordinate_decimal_sql("region__longitude"),
        )
        .filter(region__status=RegionStatus.APPROVED, lat=item.latitude, lon=item.longitude)
        .order_by("region__tenant__name", "region__name", "region_id")
        .values_list("region_id", "name", "region__tenant__name", "region__name")
    )
    paginator = Paginator(plants, plants_page_size)
    result = paginator.get_page(plants_page)
    return GridChangeDetail(
        item,
        ReviewPage(
            tuple(MatchingPlant(*row) for row in result),
            result.number,
            paginator.num_pages,
            paginator.count,
        ),
    )


def disposition_reason_choices() -> list[tuple[str, str]]:
    return [(r.value, str(r.label)) for r in WeatherGridDispositionReason]


@transaction.atomic
def record_grid_change_disposition(
    access: WorkspaceAccess,
    *,
    change_id: int,
    expected_before_run_id: int,
    expected_after_run_id: int,
    reason: str,
    session_active: Callable[[], bool],
    now: datetime,
) -> DispositionOutcome:
    if not isinstance(access, Platform) or not (operator := lock_platform_operator(access.user.pk)):
        return DispositionOutcome.FORBIDDEN
    if has_live_support_visit(operator.pk, now=now):
        return DispositionOutcome.SUPPORT_VISIT_ACTIVE
    if not session_active():
        return DispositionOutcome.SESSION_ENDED
    if (
        reason not in WeatherGridDispositionReason.values
        or min(expected_before_run_id, expected_after_run_id) < 1
    ):
        return DispositionOutcome.INVALID_INPUT
    return insert_disposition(
        change_id=change_id,
        actor_id=operator.pk,
        reason=reason,
        reviewed_at=now,
        expected_before_run_id=expected_before_run_id,
        expected_after_run_id=expected_after_run_id,
    )
