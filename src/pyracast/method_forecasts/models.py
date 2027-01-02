from django.conf import settings
from django.db import models
from django.db.models import F, Q
from django.utils import timezone

from pyracast.db import TIME_ITEMS, choices_check, json_shape, json_shape_check, lease_check
from pyracast.plants.models import MethodIssueStatus
from pyracast.plants.morning_work import SlotPhase as SlotPhase
from pyracast.plants.morning_work import SlotStatus as SlotStatus


class MethodSlotJob(models.Model):
    plant = models.ForeignKey("plants.Plant", on_delete=models.PROTECT)
    slot_at = models.DateTimeField()
    status = models.CharField(max_length=10, choices=SlotStatus, default=SlotStatus.PENDING)
    attempts = models.PositiveSmallIntegerField(default=0)
    phase = models.CharField(max_length=8, choices=SlotPhase, default=SlotPhase.WINDOW)
    requests_blocked_until = models.DateTimeField(null=True)
    key_refused = models.BooleanField(default=False)
    check_retry = models.JSONField(null=True)
    started_check_at = models.DateTimeField(null=True)
    lease_token = models.UUIDField(null=True)
    lease_expires_at = models.DateTimeField(null=True)
    available_at = models.DateTimeField()
    last_error = models.CharField(max_length=100, blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now)
    finished_at = models.DateTimeField(null=True)

    class Meta:
        indexes = (models.Index(fields=("status", "available_at"), name="methodslotjob_due_idx"),)
        constraints = (
            models.UniqueConstraint(
                fields=("plant", "slot_at"), name="methodslotjob_plant_slot_uniq"
            ),
            choices_check("status", SlotStatus),
            choices_check("phase", SlotPhase),
            lease_check((SlotStatus.RUNNING,)),
            models.CheckConstraint(
                condition=json_shape("check_retry", "object")
                & Q(
                    check_retry__has_keys=[
                        "check_at",
                        "started_at",
                        "snapshot_at",
                        "weather_ids",
                        "runs",
                        "outcomes",
                    ]
                )
                & json_shape("check_retry__check_at", "string")
                & json_shape("check_retry__started_at", "string")
                & json_shape("check_retry__snapshot_at", "string")
                & json_shape("check_retry__weather_ids", "array", '$[*] ? (@.type() != "number")')
                & json_shape("check_retry__runs", "array", '$[*] ? (@.type() != "object")')
                & json_shape("check_retry__outcomes", "object"),
                name="methodslotjob_check_retry_chk",
            ),
        )


class MethodCheck(models.Model):
    job = models.ForeignKey(MethodSlotJob, on_delete=models.PROTECT)
    check_at = models.DateTimeField()
    started_at = models.DateTimeField()
    finished_at = models.DateTimeField()
    runs = models.JSONField()
    issued = models.JSONField()
    late_days = models.JSONField()
    meter_day_complete = models.BooleanField()

    class Meta:
        constraints = (
            models.UniqueConstraint(fields=("job", "check_at"), name="methodcheck_job_check_uniq"),
            models.CheckConstraint(
                condition=Q(check_at__lte=F("started_at"), started_at__lte=F("finished_at")),
                name="methodcheck_times_chk",
            ),
            json_shape_check("runs", "array", '$[*] ? (@.type() != "object")'),
            json_shape_check("issued", "array", '$[*] ? (@.type() != "object")'),
            json_shape_check("late_days", "array", '$[*] ? (@.type() != "string")'),
        )


class RequestOrigin(models.TextChoices):
    MANUAL = "manual", "Manual"
    AUTOMATIC = "automatic", "Automatic"


class RequestStatus(models.TextChoices):
    OPEN = "open", "Open"
    FINISHED = "finished", "Finished"


class UnitStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    RUNNING = "running", "Running"
    RETRY = "retry", "Retry"
    DONE = "done", "Done"


class UnitOutcome(models.TextChoices):
    COMPUTED = "computed", "Computed"
    REPLACED = "replaced", "Replaced"
    ALREADY_THERE = "already_there", "Already there"
    NOT_COMPUTED = "not_computed", "Not computed"


class RetrospectiveRequest(models.Model):
    withdrawal = models.ForeignKey(
        "hosted_weather.HostedRunWithdrawal",
        null=True,
        on_delete=models.PROTECT,
        related_name="retrospective_requests",
    )
    capacity = models.ForeignKey("plants.PlantCapacity", on_delete=models.PROTECT)
    plant = models.ForeignKey("plants.Plant", on_delete=models.PROTECT)
    facts = models.ForeignKey("plants.PlantMethodFacts", on_delete=models.PROTECT)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True)
    origin = models.CharField(
        max_length=9,
        choices=RequestOrigin,
        default=RequestOrigin.MANUAL,
        db_default=RequestOrigin.MANUAL,
    )
    first_day = models.DateField()
    last_day = models.DateField()
    times = models.JSONField()
    created_at = models.DateTimeField()
    status = models.CharField(max_length=8, choices=RequestStatus, default=RequestStatus.OPEN)
    finished_at = models.DateTimeField(null=True)

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("plant",),
                condition=Q(status=RequestStatus.OPEN),
                name="retrospectiverequest_open_plant_uniq",
            ),
            models.CheckConstraint(
                condition=Q(first_day__lte=F("last_day")), name="retrospectiverequest_days_chk"
            ),
            choices_check("status", RequestStatus),
            choices_check("origin", RequestOrigin),
            models.CheckConstraint(
                condition=Q(withdrawal__isnull=True) | Q(origin=RequestOrigin.MANUAL),
                name="retrospectiverequest_withdrawal_origin_chk",
            ),
            models.CheckConstraint(
                condition=~Q(origin=RequestOrigin.MANUAL, actor__isnull=True)
                & ~Q(origin=RequestOrigin.AUTOMATIC, actor__isnull=False),
                name="retrospectiverequest_origin_actor_chk",
            ),
            json_shape_check("times", "array", TIME_ITEMS),
            models.CheckConstraint(
                condition=Q(status=RequestStatus.OPEN, finished_at__isnull=True)
                | Q(status=RequestStatus.FINISHED, finished_at__isnull=False),
                name="retrospectiverequest_finished_chk",
            ),
        )


class RetrospectiveRefusalReason(models.TextChoices):
    DELIVERY_PROTECTED = "delivery_protected", "Used by a forecast email"
    SUPERSEDED_INPUTS = "superseded_inputs", "Plant records changed"
    INVALID_EVIDENCE = "invalid_evidence", "Stored outage records invalid"
    DELETED = "deleted", "Model forecast deleted"
    LIVE_DELETED = "live_deleted", "Live forecast deleted"


# Written by a platform administrator who deleted the day's forecasts, never by a calculation.
DELETIONS = (RetrospectiveRefusalReason.DELETED, RetrospectiveRefusalReason.LIVE_DELETED)

REFUSALS = tuple(
    choice for choice in MethodIssueStatus.choices if choice[0] != MethodIssueStatus.ISSUED
) + tuple(RetrospectiveRefusalReason.choices)


class RetrospectiveUnit(models.Model):
    request = models.ForeignKey(
        RetrospectiveRequest, on_delete=models.PROTECT, related_name="units"
    )
    target_date = models.DateField()
    slot_at = models.DateTimeField()
    status = models.CharField(max_length=7, choices=UnitStatus, default=UnitStatus.PENDING)
    replaces_issue_id = models.BigIntegerField(null=True)
    replacement_key = models.CharField(max_length=64, blank=True, default="", db_default="")
    outcome = models.CharField(max_length=13, choices=UnitOutcome, blank=True, default="")
    reason = models.CharField(max_length=30, choices=REFUSALS, blank=True, default="")
    attempts = models.PositiveSmallIntegerField(default=0)
    lease_token = models.UUIDField(null=True)
    lease_expires_at = models.DateTimeField(null=True)
    available_at = models.DateTimeField()
    finished_at = models.DateTimeField(null=True)
    dispatched_at = models.DateTimeField(null=True)

    class Meta:
        indexes = (
            models.Index(fields=("status", "available_at"), name="retrospectiveunit_due_idx"),
            models.Index(
                fields=("replacement_key",),
                condition=Q(outcome=UnitOutcome.NOT_COMPUTED) & ~Q(replacement_key=""),
                name="retrospectiveunit_refused_idx",
            ),
            models.Index(
                fields=("dispatched_at",),
                condition=Q(dispatched_at__isnull=False),
                name="retrospectiveunit_dispatch_idx",
            ),
        )
        constraints = (
            models.UniqueConstraint(
                fields=("request", "slot_at"), name="retrospectiveunit_request_slot_uniq"
            ),
            choices_check("status", UnitStatus),
            choices_check("outcome", UnitOutcome, blank=True),
            models.CheckConstraint(
                condition=Q(replaces_issue_id__isnull=True, replacement_key="")
                | Q(
                    replaces_issue_id__isnull=False,
                    replaces_issue_id__gt=0,
                    replacement_key__regex="^[0-9a-f]{64}$",
                ),
                name="retrospectiveunit_replacement_chk",
            ),
            models.CheckConstraint(
                condition=~Q(outcome=UnitOutcome.REPLACED, replaces_issue_id__isnull=True)
                & ~Q(outcome=UnitOutcome.COMPUTED, replaces_issue_id__isnull=False),
                name="retrospectiveunit_outcome_kind_chk",
            ),
            lease_check((UnitStatus.RUNNING,)),
            models.CheckConstraint(
                condition=Q(dispatched_at__isnull=True) | ~Q(status=UnitStatus.DONE),
                name="%(class)s_dispatch_chk",
            ),
            models.CheckConstraint(
                condition=(Q(status=UnitStatus.DONE, finished_at__isnull=False) & ~Q(outcome=""))
                | (~Q(status=UnitStatus.DONE) & Q(finished_at__isnull=True, outcome="")),
                name="retrospectiveunit_finished_chk",
            ),
            models.CheckConstraint(
                condition=Q(reason__in=["", *(value for value, _ in REFUSALS)]),
                name="retrospectiveunit_reason_chk",
            ),
            models.CheckConstraint(
                condition=(Q(outcome=UnitOutcome.NOT_COMPUTED) & ~Q(reason=""))
                | (~Q(outcome=UnitOutcome.NOT_COMPUTED) & Q(reason="")),
                name="retrospectiveunit_refusal_chk",
            ),
        )


class KeptPast(models.Model):
    # The unique constraint begins with the plant and serves as its index.
    plant = models.ForeignKey("plants.Plant", on_delete=models.CASCADE, db_index=False)
    target_date = models.DateField()
    members = models.BinaryField()
    prepared_at = models.DateTimeField(null=True)
    last_read = models.DateField(null=True)
    build = models.BinaryField(default=bytes)
    inputs = models.BinaryField(default=bytes)
    selection = models.BinaryField(default=bytes)
    body = models.BinaryField(default=bytes)
    due_at = models.DateTimeField(null=True)
    dispatched_at = models.DateTimeField(null=True)
    lease_expires_at = models.DateTimeField(null=True)
    finished_at = models.DateTimeField(null=True)

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("plant", "target_date", "members"), name="keptpast_day_members_uniq"
            ),
        )


class SettledTermsMonth(models.Model):
    """How the morning forecasts of a settled month would have missed with the live readings in
    the terms of the settled ones, beside the readings as they stood. Filled day by day."""

    # The unique constraint begins with the plant and serves as its index.
    plant = models.ForeignKey("plants.Plant", on_delete=models.CASCADE, db_index=False)
    month = models.DateField()
    # The last day compared, and on how many the two forecasts learnt from different readings.
    through = models.DateField(null=True)
    different_days = models.PositiveSmallIntegerField(default=0)
    energy_mwh = models.FloatField(default=0)
    # Below zero where the settled terms missed less.
    added_miss_mwh = models.FloatField(default=0)
    finished_at = models.DateTimeField(null=True)

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("plant", "month"), name="settledtermsmonth_plant_month_uniq"
            ),
            models.CheckConstraint(
                condition=Q(month__day=1), name="settledtermsmonth_first_day_chk"
            ),
        )
