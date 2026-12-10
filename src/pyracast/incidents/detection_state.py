from datetime import date
from typing import TYPE_CHECKING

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

    class Meta:
        constraints = (
            choices_check("data_status", DetectionDataStatus),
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
