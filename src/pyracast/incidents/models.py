from django.conf import settings
from django.contrib.postgres.constraints import ExclusionConstraint
from django.contrib.postgres.fields import ArrayField, RangeBoundary, RangeOperators
from django.db import models
from django.db.models import F, Q

from pyracast.db import choices_check
from pyracast.plants.models import TsTzRange


class IncidentKind(models.TextChoices):
    FAULT = "fault", "Fault"
    INVERTER = "inverter", "Inverter"
    PANELS = "panels", "Panels"
    MAINTENANCE = "maintenance", "Maintenance"
    GRID = "grid", "Grid"
    PRICE = "price", "Price"
    OTHER = "other", "Other"
    MULTIPLE = "multiple", "Multiple"


class OutageEffect(models.TextChoices):
    PLANT_STOPPED = "plant_stopped", "Plant stopped"
    STATIONS_OUT = "stations_out", "Inverter stations out"
    REDUCED_CAPACITY = "reduced_capacity", "Less panel capacity in service"
    GRID_LIMIT = "grid_limit", "Grid limit"
    UNKNOWN = "unknown", "Effect unknown"


EQUIPMENT_EFFECTS = (OutageEffect.STATIONS_OUT, OutageEffect.REDUCED_CAPACITY)
PARTIAL_EFFECTS = (*EQUIPMENT_EFFECTS, OutageEffect.GRID_LIMIT)
GRID_LIMIT_KINDS = (IncidentKind.GRID, IncidentKind.FAULT, IncidentKind.MAINTENANCE)
WHOLE_PLANT_EFFECTS = (OutageEffect.PLANT_STOPPED, OutageEffect.UNKNOWN)
# Open records of these effects change the forecast until somebody ends them.
OPEN_LOSS_EFFECTS = (*PARTIAL_EFFECTS, OutageEffect.PLANT_STOPPED)


def effect_shape() -> Q:
    no_stations, no_panels = Q(stations_out=[]), Q(available_dc_mw__isnull=True)
    return Q(
        no_stations,
        no_panels,
        effect=OutageEffect.GRID_LIMIT,
        kind__in=GRID_LIMIT_KINDS,
        grid_limit_mw__isnull=False,
        grid_limit_mw__gte=0,
        grid_limit_mw__lt=float("inf"),
    ) | Q(grid_limit_mw__isnull=True) & (
        (Q(effect=OutageEffect.STATIONS_OUT) & ~no_stations & no_panels)
        | Q(
            no_stations,
            effect=OutageEffect.REDUCED_CAPACITY,
            available_dc_mw__isnull=False,
            available_dc_mw__gt=0,
            available_dc_mw__lt=float("inf"),
        )
        | Q(no_stations, no_panels, effect__in=WHOLE_PLANT_EFFECTS)
    )


class IncidentStatus(models.TextChoices):
    PLANNED = "planned", "Planned"
    ACTIVE = "active", "Active"
    RESOLVED = "resolved", "Resolved"
    CANCELLED = "cancelled", "Cancelled"


# Stops for the price that the system saw afterwards and had not told. Only the learning reads them.
ONLY_SEEN = Q(automatic=True, planned=False)
CREATE_KEY_FIELDS = ("plant", "created_by", "idempotency_key")


class PlantIncident(models.Model):
    plant = models.ForeignKey("plants.Plant", on_delete=models.PROTECT)
    declared_configuration = models.ForeignKey(
        "plants.PlantConfiguration", on_delete=models.PROTECT
    )
    kind = models.CharField(max_length=20, choices=IncidentKind)
    title = models.CharField(max_length=200)
    notes = models.CharField(max_length=2000, blank=True)
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField(null=True)
    # Stated before its end: an intention the meter confirms hour by hour, not an observation.
    planned = models.BooleanField(default=False, db_default=False)
    ended_from_production = models.BooleanField(default=False, db_default=False)
    effect = models.CharField(max_length=20, choices=OutageEffect)
    # Station numbers within the station count of the capacity row, ascending and distinct.
    stations_out = ArrayField(models.PositiveSmallIntegerField(), default=list)
    # MWp of panels still in service over the whole record, whatever the capacity rows say later.
    available_dc_mw = models.FloatField(null=True)
    grid_limit_mw = models.FloatField(null=True)
    cancelled_at = models.DateTimeField(null=True)
    revision = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    # Null here, on a revision and on an answer means that the system acted.
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name="+"
    )
    # Entered by the system and not changed by a person since.
    automatic = models.BooleanField(default=False, db_default=False)
    # The learning reads the hours of a stop that the system entered and would not enter today.
    read_by_learning = models.BooleanField(default=False, db_default=False)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name="+"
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
                    ("planned", RangeOperators.EQUAL),
                    (TsTzRange("starts_at", "ends_at", RangeBoundary()), RangeOperators.OVERLAPS),
                ),
                condition=Q(cancelled_at__isnull=True, effect__in=WHOLE_PLANT_EFFECTS),
            ),
            models.CheckConstraint(
                condition=Q(ends_at__isnull=True) | Q(ends_at__gt=F("starts_at")),
                name="%(class)s_ends_at_chk",
            ),
            models.CheckConstraint(
                condition=Q(planned=False)
                | Q(ends_at__isnull=False, effect=OutageEffect.PLANT_STOPPED),
                name="%(class)s_planned_chk",
            ),
            choices_check("kind", IncidentKind),
            choices_check("effect", OutageEffect),
            models.CheckConstraint(condition=effect_shape(), name="%(class)s_effect_shape_chk"),
            models.CheckConstraint(
                condition=Q(ended_from_production=False)
                | Q(ends_at__isnull=False, effect=OutageEffect.PLANT_STOPPED),
                name="%(class)s_ended_from_production_chk",
            ),
            models.CheckConstraint(
                condition=Q(automatic=False)
                | Q(
                    created_by__isnull=True,
                    ends_at__isnull=False,
                    kind=IncidentKind.PRICE,
                    effect=OutageEffect.PLANT_STOPPED,
                ),
                name="%(class)s_automatic_chk",
            ),
            models.CheckConstraint(
                condition=Q(read_by_learning=False) | Q(automatic=True),
                name="%(class)s_read_by_learning_chk",
            ),
        )


class PriceStopSetting(models.Model):
    """What a firm chose about the stops at low prices that the system enters for a plant; it
    enters them without a row. Each row holds from the day after its entry until the next one."""

    plant = models.ForeignKey("plants.Plant", on_delete=models.PROTECT, db_index=False)
    automatic = models.BooleanField()
    # TL/MWh. The highest price at which the firm says that the plant stands.
    own_limit = models.DecimalField(max_digits=8, decimal_places=2, null=True)
    changed_at = models.DateTimeField()
    changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )

    class Meta:
        indexes = (models.Index(fields=("plant", "-id"), name="pricestopsetting_latest_idx"),)
        constraints = (
            models.CheckConstraint(
                condition=Q(own_limit__isnull=True) | Q(automatic=True, own_limit__gt=0),
                name="%(class)s_own_limit_chk",
            ),
        )


class IncidentRevision(models.Model):
    incident = models.ForeignKey(PlantIncident, on_delete=models.PROTECT, related_name="revisions")
    revision = models.PositiveIntegerField()
    snapshot = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT)

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("incident", "revision"), name="%(class)s_incident_revision_uniq"
            ),
        )


class IncidentAcknowledgement(models.Model):
    """Explicit desk receipt confirmation recorded against one outage revision."""

    revision = models.OneToOneField(
        IncidentRevision,
        on_delete=models.PROTECT,
        related_name="acknowledgement",
    )
    acknowledged_at = models.DateTimeField()
    acknowledged_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="+",
    )
    estimated_impact_mwh = models.FloatField(null=True)

    class Meta:
        constraints = (
            models.CheckConstraint(
                name="%(class)s_impact_chk",
                condition=Q(estimated_impact_mwh__isnull=True)
                | Q(
                    estimated_impact_mwh__gte=0,
                    estimated_impact_mwh__lt=float("inf"),
                ),
            ),
        )


class OpenLossAnswer(models.Model):
    revision = models.ForeignKey(
        IncidentRevision, on_delete=models.PROTECT, related_name="open_loss_answers"
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name="+"
    )
    answered_at = models.DateTimeField()
    answered_on = models.DateField()

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("revision", "answered_on"),
                name="%(class)s_revision_answered_on_uniq",
            ),
        )


class ContradictionResolution(models.TextChoices):
    DISMISSED = "dismissed", "Dismissed"
    STATE_CHANGED = "state_changed", "Loss state changed"
    RETRACTED = "retracted", "Meter evidence retracted"


class PartialLossContradiction(models.Model):
    """Meter readings on a completed day contradicting an open partial outage's remaining power."""

    plant = models.ForeignKey(
        "plants.Plant", on_delete=models.PROTECT, related_name="partial_loss_contradictions"
    )
    incident = models.ForeignKey(
        PlantIncident, on_delete=models.PROTECT, related_name="contradictions"
    )
    revision = models.ForeignKey(
        IncidentRevision, on_delete=models.PROTECT, related_name="contradictions"
    )
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    peak_mw = models.FloatField()
    remaining_cap_mw = models.FloatField()
    # Combined stations out on the contradicting day for station losses; null for panel-only losses.
    recorded_stations_out_count = models.PositiveSmallIntegerField(null=True)
    detected_at = models.DateTimeField()
    resolved_at = models.DateTimeField(null=True)
    resolution = models.CharField(
        max_length=20, choices=ContradictionResolution, blank=True, default=""
    )
    resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name="+"
    )

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("incident",),
                condition=Q(resolved_at__isnull=True),
                name="%(class)s_one_open_uniq",
            ),
            choices_check("resolution", ContradictionResolution, blank=True),
            models.CheckConstraint(
                condition=Q(starts_at__lt=F("ends_at")),
                name="%(class)s_interval_chk",
            ),
            models.CheckConstraint(
                condition=Q(
                    peak_mw__gt=0,
                    peak_mw__lt=float("inf"),
                    remaining_cap_mw__gt=0,
                    remaining_cap_mw__lt=float("inf"),
                ),
                name="%(class)s_power_chk",
            ),
            models.CheckConstraint(
                condition=Q(recorded_stations_out_count__isnull=True)
                | Q(recorded_stations_out_count__gte=1),
                name="%(class)s_stations_count_chk",
            ),
            models.CheckConstraint(
                condition=Q(resolved_at__isnull=True, resolution="", resolved_by__isnull=True)
                | Q(
                    resolved_at__isnull=False,
                    resolution=ContradictionResolution.DISMISSED,
                    resolved_by__isnull=False,
                )
                | Q(
                    resolved_at__isnull=False,
                    resolution__in=(
                        ContradictionResolution.STATE_CHANGED,
                        ContradictionResolution.RETRACTED,
                    ),
                ),
                name="%(class)s_resolution_state_chk",
            ),
        )


class OutageCandidateKind(models.TextChoices):
    PERSISTENT_DERATING = "persistent_derating", "Persistent derating"
    FULL_STOP = "full_stop", "Full stop"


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
    # A held question can be retired while its evidence remains valid.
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


class StopVerdict(models.TextChoices):
    ASKED = "asked", "Asked"
    RECORDED = "recorded", "A record or plan covers it"
    # No longer given; decisions stored with these two stay proven stops.
    ANSWERED = "answered", "A person refused it before"
    OPEN_QUESTION = "open_question", "Another card asks already"
    PRICE = "price", "The market price was zero"
    SHARED_METER = "shared_meter", "A battery or another source feeds the meter"
    OLDER = "older", "Outside the question period"
    LIGHT_MISSING = "light_missing", "Not proven: too few satellites"
    LIGHT_DISPUTED = "light_disputed", "Not proven: the satellites disagree"
    CLOCK_DOUBTED = "clock_doubted", "Not proven: the readings are shifted"


UNPROVEN_VERDICTS = (
    StopVerdict.LIGHT_MISSING,
    StopVerdict.LIGHT_DISPUTED,
    StopVerdict.CLOCK_DOUBTED,
)


class StopDecision(models.Model):
    """What became of one stretch in which the plant stood still in daylight."""

    plant = models.ForeignKey("plants.Plant", on_delete=models.PROTECT)
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    # The plant stood when the light went, and no later reading shows production.
    still_standing = models.BooleanField()
    verdict = models.CharField(max_length=16, choices=StopVerdict)
    evidence = models.JSONField()
    engine_version = models.CharField(max_length=20)
    candidate = models.OneToOneField(
        OutageCandidate, null=True, on_delete=models.PROTECT, related_name="stop_decision"
    )
    decided_at = models.DateTimeField()
    # When later readings no longer showed the stop.
    withdrawn_at = models.DateTimeField(null=True)

    def __str__(self) -> str:
        return f"Stop {self.pk} of plant {self.plant_id}: {self.verdict}"

    class Meta:
        indexes = (models.Index(fields=("plant", "ends_at"), name="stopdecision_plant_idx"),)
        constraints = (
            choices_check("verdict", StopVerdict),
            models.CheckConstraint(
                condition=Q(starts_at__lt=F("ends_at")), name="%(class)s_interval_chk"
            ),
            models.CheckConstraint(
                condition=Q(verdict=StopVerdict.ASKED, candidate__isnull=False)
                | (~Q(verdict=StopVerdict.ASKED) & Q(candidate__isnull=True)),
                name="%(class)s_candidate_chk",
            ),
        )
