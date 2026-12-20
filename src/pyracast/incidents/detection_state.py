from datetime import date, datetime
from typing import TYPE_CHECKING, TypedDict

from django.db import models
from django.db.models.functions import Cast, Coalesce

from pyracast.db import choices_check
from pyracast.json_transforms import KeyTextTransform
from pyracast.metering.meter_periods import current_meter_period_start
from pyracast.metering.models import EpiasConnectionRevision

if TYPE_CHECKING:
    from pyracast.plants.models import Plant, PlantConfiguration


def current_outage_meter_revisions(
    configuration: PlantConfiguration | None,
) -> models.QuerySet[EpiasConnectionRevision]:
    if configuration is None or configuration.measurement_basis != "net_export":
        return EpiasConnectionRevision.objects.none()
    return EpiasConnectionRevision.objects.filter(
        connection__plant_id=configuration.plant_id,
        connection__enabled=True,
        revision=current_meter_period_start(),
    )


class DetectionDataStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    AVAILABLE = "available", "Evidence available"
    REFERENCE_UNVERIFIED = "reference_unverified", "Outage reference unverified"
    MISSING_REFERENCE = "missing_reference", "Selected outage reference unavailable"
    MISSING_PRODUCTION = "missing_production", "Measured production unavailable"
    RECORDED_OUTAGE = "recorded_outage", "Recorded outage"
    MISSING_WEATHER = "missing_weather", "Snow and frost conditions unavailable"
    INSUFFICIENT_SUPPORT = "insufficient_support", "Insufficient comparable intervals"
    UNSUPPORTED_CONFIGURATION = "unsupported_configuration", "Technical details unavailable"


class OutageReferenceUnresolvedReason(models.TextChoices):
    FIT_NOT_ESTABLISHED = "fit_not_established", "Baseline could not freeze"
    PAIRED_INCONSISTENT_WEEKS = (
        "paired_inconsistent_weeks",
        "Candidate references disagreed across weeks",
    )
    SINGLE_SOURCE_ACCURACY_REFUSED = (
        "single_source_accuracy_refused",
        "Holdout error or bias exceeded limit",
    )
    SINGLE_SOURCE_SEASONAL_REFUSED = (
        "single_source_seasonal_refused",
        "Opposite-season holdout coverage required",
    )
    SATELLITE_AREA_UNSUPPORTED = "satellite_area_unsupported", "Outside satellite coverage area"
    PAIRED_REFERENCE_UNAVAILABLE = (
        "paired_reference_unavailable",
        "Bound reference connection unavailable",
    )
    SATELLITE_ACCESS_UNAVAILABLE = (
        "satellite_access_unavailable",
        "Satellite weather access unavailable",
    )


ACTIONABLE_UNRESOLVED_REASONS = frozenset(
    {
        OutageReferenceUnresolvedReason.PAIRED_REFERENCE_UNAVAILABLE,
        OutageReferenceUnresolvedReason.SATELLITE_ACCESS_UNAVAILABLE,
    }
)
RULE_UNRESOLVED_REASONS = frozenset(
    {
        OutageReferenceUnresolvedReason.FIT_NOT_ESTABLISHED,
        OutageReferenceUnresolvedReason.PAIRED_INCONSISTENT_WEEKS,
        OutageReferenceUnresolvedReason.SINGLE_SOURCE_ACCURACY_REFUSED,
        OutageReferenceUnresolvedReason.SINGLE_SOURCE_SEASONAL_REFUSED,
    }
)
ADVISORY_ONLY_UNRESOLVED_REASONS = RULE_UNRESOLVED_REASONS | frozenset(
    {OutageReferenceUnresolvedReason.SATELLITE_AREA_UNSUPPORTED}
)


class OutageDetectionScan(models.Model):
    plant = models.OneToOneField("plants.Plant", on_delete=models.CASCADE)
    configuration = models.ForeignKey("plants.PlantConfiguration", on_delete=models.CASCADE)
    next_scan_at = models.DateTimeField(db_index=True)
    claimed_until = models.DateTimeField(null=True)
    processed_through = models.DateField(null=True)
    evaluated_at = models.DateTimeField(null=True)
    last_usable_at = models.DateTimeField(null=True)
    data_status = models.CharField(
        max_length=30, choices=DetectionDataStatus, default=DetectionDataStatus.PENDING
    )
    checkpoint = models.JSONField(default=dict)
    # The first day the current checkpoint read; null reads as unbounded below.
    scanned_from = models.DateField(null=True)
    # Set by an outage write that changed what the scan read; only a restart clears it.
    restart_owed_from = models.DateField(null=True)
    restart_owed_configuration = models.ForeignKey(
        "plants.PlantConfiguration", null=True, on_delete=models.CASCADE, related_name="+"
    )
    restart_owed_meter = models.ForeignKey(
        EpiasConnectionRevision, null=True, on_delete=models.CASCADE, related_name="+"
    )
    reference_unresolved_reason = models.CharField(
        max_length=40, choices=OutageReferenceUnresolvedReason, blank=True, default=""
    )
    reference_unresolved_configuration = models.ForeignKey(
        "plants.PlantConfiguration", null=True, on_delete=models.CASCADE, related_name="+"
    )
    reference_unresolved_meter = models.ForeignKey(
        EpiasConnectionRevision, null=True, on_delete=models.CASCADE, related_name="+"
    )
    reference_unresolved_models = models.JSONField(default=dict)
    reference_unresolved_at = models.DateTimeField(null=True)
    reference_work = models.JSONField(default=dict)
    satellite_attempt_day = models.DateField(null=True)
    satellite_attempts = models.PositiveSmallIntegerField(default=0)

    class Meta:
        constraints = (
            choices_check("data_status", DetectionDataStatus),
            choices_check(
                "reference_unresolved_reason", OutageReferenceUnresolvedReason, blank=True
            ),
            models.CheckConstraint(
                condition=models.Q(
                    restart_owed_from__isnull=True,
                    restart_owed_configuration__isnull=True,
                    restart_owed_meter__isnull=True,
                )
                | models.Q(
                    restart_owed_from__isnull=False, restart_owed_configuration__isnull=False
                ),
                name="%(class)s_restart_owed_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    reference_unresolved_reason="",
                    reference_unresolved_configuration__isnull=True,
                    reference_unresolved_meter__isnull=True,
                    reference_unresolved_at__isnull=True,
                    reference_unresolved_models={},
                )
                | (
                    ~models.Q(reference_unresolved_reason="")
                    & models.Q(
                        reference_unresolved_configuration__isnull=False,
                        reference_unresolved_at__isnull=False,
                    )
                    & ~models.Q(reference_unresolved_models={})
                ),
                name="%(class)s_reference_unresolved_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(satellite_attempt_day__isnull=True, satellite_attempts=0)
                | models.Q(satellite_attempt_day__isnull=False, satellite_attempts__gte=1),
                name="%(class)s_satellite_attempts_chk",
            ),
        )


def has_scanned(scan: OutageDetectionScan | None, configuration_id: int, day: date) -> bool:
    return (
        scan is not None
        and scan.configuration_id == configuration_id
        and scan.processed_through is not None
        and day <= scan.processed_through
    )


def current_scan(plant: Plant) -> models.QuerySet[OutageDetectionScan]:
    active_meter = current_outage_meter_revisions(plant.current_configuration).values("pk")[:1]
    return (
        OutageDetectionScan.objects.filter(
            plant=plant, configuration_id=plant.current_configuration_id
        )
        .alias(
            scan_meter=Coalesce(
                KeyTextTransform("meter_identity", "checkpoint"),
                models.Value(""),
                output_field=models.CharField(),
            )
        )
        .filter(
            configuration_id=models.F("plant__current_configuration_id"),
            scan_meter=Coalesce(
                Cast(models.Subquery(active_meter), models.CharField()), models.Value("")
            ),
        )
    )


class DetectionStatus(TypedDict):
    data_status: str
    evaluated_at: datetime | None
    last_usable_at: datetime | None
    processed_through: date | None


def detection_status(plant: Plant) -> DetectionStatus:
    """The current scan's status and figures, and pending while the plant's scan owes a
    restart in any scope: until it runs, the cards it replaces are hidden and reviews wait."""
    row = (
        OutageDetectionScan.objects.filter(plant=plant)
        .annotate(current=models.Exists(current_scan(plant).filter(pk=models.OuterRef("pk"))))
        .values(
            "current",
            "restart_owed_from",
            "data_status",
            "evaluated_at",
            "last_usable_at",
            "processed_through",
        )
        .first()
    )
    if row is not None and row["current"]:
        return DetectionStatus(
            data_status=row["data_status"],
            evaluated_at=row["evaluated_at"],
            last_usable_at=row["last_usable_at"],
            processed_through=row["processed_through"],
        )
    if row is not None and row["restart_owed_from"] is not None:
        status = DetectionDataStatus.PENDING
    elif plant.current_configuration_id is None:
        status = DetectionDataStatus.UNSUPPORTED_CONFIGURATION
    else:
        status = DetectionDataStatus.REFERENCE_UNVERIFIED
    return DetectionStatus(
        data_status=status, evaluated_at=None, last_usable_at=None, processed_through=None
    )


class OutageReferenceSource(models.TextChoices):
    SOLCAST = "solcast_estimated_actuals", "Solcast estimated actuals"
    SATELLITE = "dwd_mtg_open_meteo", "DWD satellite radiation"


class OutageReferenceDecision(models.Model):
    configuration = models.ForeignKey("plants.PlantConfiguration", on_delete=models.PROTECT)
    meter_identity = models.ForeignKey(
        "metering.EpiasConnectionRevision", null=True, on_delete=models.PROTECT
    )
    source = models.CharField(max_length=30, choices=OutageReferenceSource)
    decided_at = models.DateTimeField(auto_now_add=True)
    evidence = models.JSONField()

    class Meta:
        constraints = (choices_check("source", OutageReferenceSource),)
