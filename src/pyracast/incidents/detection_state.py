from django.db import models

from pyracast.db import choices_check
from pyracast.metering.models import EpiasConnectionRevision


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
    SATELLITE_AREA_UNSUPPORTED = "satellite_area_unsupported", "Outside satellite coverage area"
    PAIRED_REFERENCE_UNAVAILABLE = (
        "paired_reference_unavailable",
        "Bound reference connection unavailable",
    )
    SATELLITE_ACCESS_UNAVAILABLE = (
        "satellite_access_unavailable",
        "Satellite weather access unavailable",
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
