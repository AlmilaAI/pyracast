from django.conf import settings
from django.contrib.postgres.constraints import ExclusionConstraint
from django.contrib.postgres.fields import RangeBoundary, RangeOperators
from django.db import models
from django.db.models import F, Q

from pyracast.db import choices_check
from pyracast.incidents.detection_state import OutageDetectionScan as OutageDetectionScan
from pyracast.incidents.detection_state import OutageReferenceDecision as OutageReferenceDecision
from pyracast.plants.models import TsTzRange


class IncidentKind(models.TextChoices):
    INVERTER = "inverter", "Inverter"
    PANELS = "panels", "Panels"
    GRID = "grid", "Grid"
    OTHER = "other", "Other"
    MULTIPLE = "multiple", "Multiple"


class IncidentStatus(models.TextChoices):
    ACTIVE = "active", "Active"
    RESOLVED = "resolved", "Resolved"
    CANCELLED = "cancelled", "Cancelled"


CREATE_KEY_FIELDS = ("plant", "created_by", "idempotency_key")


class PlantIncident(models.Model):
    declared_dc_mw = models.FloatField()
    plant = models.ForeignKey("plants.Plant", on_delete=models.PROTECT)
    declared_configuration = models.ForeignKey(
        "plants.PlantConfiguration", on_delete=models.PROTECT
    )
    kind = models.CharField(max_length=20, choices=IncidentKind)
    title = models.CharField(max_length=200)
    notes = models.CharField(max_length=2000, blank=True)
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField(null=True)
    available_dc_mw = models.FloatField(null=True)
    available_inverter_mw = models.FloatField(null=True)
    available_export_mw = models.FloatField(null=True)
    cancelled_at = models.DateTimeField(null=True)
    revision = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    idempotency_key = models.UUIDField(null=True)

    class Meta:
        constraints = (
            models.UniqueConstraint(fields=("id", "plant"), name="%(class)s_id_plant_uniq"),
            models.UniqueConstraint(
                fields=CREATE_KEY_FIELDS, name="%(class)s_idempotency_key_uniq"
            ),
            ExclusionConstraint(
                name="%(class)s_plant_interval_excl",
                expressions=(
                    ("plant", RangeOperators.EQUAL),
                    (TsTzRange("starts_at", "ends_at", RangeBoundary()), RangeOperators.OVERLAPS),
                ),
                condition=Q(cancelled_at__isnull=True),
            ),
            models.CheckConstraint(
                condition=Q(ends_at__isnull=True) | Q(ends_at__gt=F("starts_at")),
                name="%(class)s_ends_at_chk",
            ),
            choices_check("kind", IncidentKind),
            models.CheckConstraint(
                condition=Q(declared_dc_mw__gt=0, declared_dc_mw__lt=float("inf")),
                name="%(class)s_declared_dc_mw_chk",
            ),
            models.CheckConstraint(
                condition=Q(available_dc_mw__isnull=True)
                | Q(available_dc_mw__gte=0, available_dc_mw__lt=float("inf")),
                name="%(class)s_available_dc_mw_chk",
            ),
            models.CheckConstraint(
                condition=Q(available_inverter_mw__isnull=True)
                | Q(available_inverter_mw__gte=0, available_inverter_mw__lt=float("inf")),
                name="%(class)s_available_inverter_mw_chk",
            ),
            models.CheckConstraint(
                condition=Q(available_export_mw__isnull=True)
                | Q(available_export_mw__gte=0, available_export_mw__lt=float("inf")),
                name="%(class)s_available_export_mw_chk",
            ),
        )


class IncidentRevision(models.Model):
    incident = models.ForeignKey(PlantIncident, on_delete=models.PROTECT, related_name="revisions")
    revision = models.PositiveIntegerField()
    snapshot = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("incident", "revision"), name="%(class)s_incident_revision_uniq"
            ),
        )


class OutageCandidateKind(models.TextChoices):
    SHORT_STOP = "short_stop", "Short stop"
    PERSISTENT_DERATING = "persistent_derating", "Persistent derating"


class OutageCandidateStatus(models.TextChoices):
    ONGOING = "ongoing", "Ongoing"
    RECOVERED = "recovered", "Recovered"
    STALE = "stale", "Stale"


class OutageReviewStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    CONFIRMED = "confirmed", "Confirmed"
    LINKED = "linked", "Linked"
    REJECTED = "rejected", "Rejected"


class OutagePriority(models.TextChoices):
    YELLOW = "yellow", "Yellow"
    RED = "red", "Red"


class OutageCandidate(models.Model):
    plant = models.ForeignKey("plants.Plant", on_delete=models.PROTECT)
    kind = models.CharField(max_length=24, choices=OutageCandidateKind)
    status = models.CharField(max_length=12, choices=OutageCandidateStatus)
    priority = models.CharField(max_length=6, choices=OutagePriority)
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField(null=True)
    observed_through = models.DateTimeField()
    actual_mwh = models.FloatField()
    expected_mwh = models.FloatField()
    severity = models.FloatField()
    evidence = models.JSONField()
    evidence_start = models.DateTimeField()
    evidence_end = models.DateTimeField()
    evaluated_at = models.DateTimeField()
    algorithm_version = models.CharField(max_length=80)
    # Event identity advances even after a decision freezes the evidence for review.
    tracked_from = models.DateTimeField()
    tracked_through = models.DateTimeField()
    tracked_support = models.JSONField(default=list)
    revision = models.PositiveIntegerField(default=1)
    review_status = models.CharField(
        max_length=12, choices=OutageReviewStatus, default=OutageReviewStatus.PENDING
    )
    decision_reason = models.CharField(max_length=2000, blank=True)
    reviewed_at = models.DateTimeField(null=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name="+"
    )
    incident = models.ForeignKey(PlantIncident, null=True, on_delete=models.PROTECT)
    # Retired once the detector no longer stands behind it; kept for the shadow's as-of history.
    retired_at = models.DateTimeField(null=True)

    class Meta:
        indexes = (
            models.Index(
                fields=("plant", "kind", "tracked_from"), name="outagecandidate_identity_idx"
            ),
        )
        constraints = (
            choices_check("kind", OutageCandidateKind),
            choices_check("status", OutageCandidateStatus),
            choices_check("priority", OutagePriority),
            choices_check("review_status", OutageReviewStatus),
            models.CheckConstraint(
                name="%(class)s_evidence_interval_chk",
                condition=Q(
                    tracked_from__lte=F("starts_at"),
                    starts_at__lt=F("observed_through"),
                    observed_through__lte=F("tracked_through"),
                    evidence_start__lt=F("evidence_end"),
                    evidence_end__lte=F("evaluated_at"),
                ),
            ),
            models.CheckConstraint(
                name="%(class)s_ends_at_chk",
                condition=Q(
                    status=OutageCandidateStatus.RECOVERED,
                    ends_at__isnull=False,
                    ends_at__gte=F("observed_through"),
                )
                | Q(
                    status__in=(OutageCandidateStatus.ONGOING, OutageCandidateStatus.STALE),
                    ends_at__isnull=True,
                ),
            ),
            models.CheckConstraint(
                name="%(class)s_energy_chk",
                condition=Q(
                    actual_mwh__gte=0,
                    actual_mwh__lt=float("inf"),
                    expected_mwh__gt=0,
                    expected_mwh__lt=float("inf"),
                    severity__gte=0,
                    severity__lte=1,
                ),
            ),
            models.CheckConstraint(
                name="%(class)s_decision_chk",
                condition=Q(
                    review_status=OutageReviewStatus.PENDING,
                    incident__isnull=True,
                    reviewed_at__isnull=True,
                    reviewed_by__isnull=True,
                    decision_reason="",
                )
                | (
                    Q(reviewed_at__isnull=False, reviewed_by__isnull=False)
                    & (
                        Q(review_status=OutageReviewStatus.REJECTED, incident__isnull=True)
                        | Q(
                            review_status__in=(
                                OutageReviewStatus.CONFIRMED,
                                OutageReviewStatus.LINKED,
                            ),
                            incident__isnull=False,
                            decision_reason="",
                        )
                    )
                ),
            ),
            models.CheckConstraint(
                name="%(class)s_retired_chk",
                condition=Q(retired_at__isnull=True) | Q(review_status=OutageReviewStatus.PENDING),
            ),
        )


class OutageCandidateEvidence(models.Model):
    candidate = models.ForeignKey(OutageCandidate, on_delete=models.PROTECT)
    revision = models.PositiveIntegerField()
    recorded_at = models.DateTimeField(auto_now_add=True)
    support = models.JSONField()

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("candidate", "revision"), name="%(class)s_candidate_revision_uniq"
            ),
        )
