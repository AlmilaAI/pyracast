from django.db import models
from django.db.models import F, Q

from pyracast.db import choices_check, lease_check
from pyracast.eic import EIC_PATTERN
from pyracast.metering.market_calendar import REPAIR_NIGHTS
from pyracast.metering.market_calls import MarketCall


class EpiasSourceKind(models.TextChoices):
    REALTIME_GENERATION = "realtime_generation", "Real-time generation"
    SETTLEMENT_INJECTION = "settlement_injection", "Settlement injection"


class CollectionState(models.TextChoices):
    ACTIVE = "active"
    STOPPED = "stopped"
    BLOCKED_DIRECTORY = "blocked_directory"


class Coverage(models.TextChoices):
    UNKNOWN = "unknown"
    COMPLETE = "complete"
    PARTIAL = "partial"
    EMPTY = "empty"
    WITHDRAWN = "withdrawn"
    CONFLICT = "unresolved_conflict"


class CheckReason(models.TextChoices):
    INITIAL = "initial"
    REOPEN = "reopen"
    NIGHTLY = "nightly"
    REPAIR = "repair"
    PUBLICATION = "publication_recheck"
    WITHDRAWAL = "withdrawal_recheck"
    INCIDENT = "incident_recheck"


class RequirementState(models.TextChoices):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETE = "completed"
    PARTIAL = "completed_partial"
    EMPTY = "completed_empty"
    FAILED = "failed"
    SUPERSEDED = "superseded"


OPEN = (RequirementState.PENDING, RequirementState.RUNNING)
ANSWERED = (RequirementState.COMPLETE, RequirementState.PARTIAL, RequirementState.EMPTY)


class TransmissionState(models.TextChoices):
    RESERVED = "reserved"
    ARMED = "armed"
    SETTLED = "settled"
    EXPIRED = "expired_in_flight"
    CANCELLED = "cancelled_unsent"
    ABANDONED = "abandoned_unsent"


class CallKind(models.TextChoices):
    PAGE = "data_page"
    SIGN_IN = "sign_in"


class Outcome(models.TextChoices):
    COMPLETE = "ok_complete"
    PARTIAL = "ok_partial"
    EMPTY = "ok_empty"
    PAGE = "page_received"
    SIGNED_IN = "signed_in"
    RATE_LIMITED = "rate_limited"
    MISSING = "credentials_missing"
    REJECTED = "credentials_rejected"
    DEADLINE = "retry_window_expired"
    TIMEOUT = "timeout"
    NETWORK = "network"
    SLOW_BODY = "slow_body"
    SERVER = "http_5xx"
    CLIENT = "http_4xx"
    PAGINATION = "invalid_pagination"
    CHANGED = "response_changed"
    MISMATCH = "identity_mismatch"
    TOO_LARGE = "response_too_large"
    UNSAFE = "unsafe_response"


class Fault(models.TextChoices):
    CHANGED = "response_changed"
    PAGINATION = "invalid_pagination"
    MISMATCH = "identity_mismatch"
    TOO_LARGE = "response_too_large"
    UNSAFE = "unsafe_response"
    EXHAUSTED = "repair_exhausted"
    OMITTED = "directory_omitted"
    AMBIGUOUS = "directory_ambiguous"
    CONTRADICTION = "directory_contradiction"
    WITHDRAWAL = "withdrawal_conflict"


RESPONSE_FAULTS = (Fault.CHANGED, Fault.PAGINATION, Fault.MISMATCH, Fault.TOO_LARGE, Fault.UNSAFE)


class MeterCollection(models.Model):
    provider = models.CharField(max_length=32, default="epias")
    source_kind = models.CharField(max_length=30, choices=EpiasSourceKind)
    timezone_name = models.CharField(max_length=64, default="Europe/Istanbul")
    eic = models.CharField(max_length=100)
    provider_plant_id = models.PositiveBigIntegerField()
    public_scope_key = models.CharField(max_length=64, blank=True)
    contract_version = models.CharField(max_length=40, default="hour-start-istanbul-v1")
    status = models.CharField(
        max_length=24, choices=CollectionState, default=CollectionState.ACTIVE
    )
    block_reason = models.CharField(max_length=32, blank=True)
    state_version = models.PositiveIntegerField(default=1)
    opened_at = models.DateTimeField()
    stopped_at = models.DateTimeField(null=True)
    stopped_reason = models.CharField(max_length=500, blank=True)
    last_served_at = models.DateTimeField(null=True)

    class Meta:
        constraints = (
            choices_check("source_kind", EpiasSourceKind),
            choices_check("status", CollectionState),
            models.UniqueConstraint(
                fields=(
                    "provider",
                    "source_kind",
                    "timezone_name",
                    "eic",
                    "provider_plant_id",
                    "public_scope_key",
                    "contract_version",
                ),
                name="%(class)s_identity_uniq",
            ),
            models.CheckConstraint(
                condition=Q(
                    eic__regex=rf"^{EIC_PATTERN}$",
                    provider_plant_id__gte=1,
                    timezone_name="Europe/Istanbul",
                    provider="epias",
                )
                & ~Q(contract_version=""),
                name="%(class)s_identity_chk",
            ),
            models.CheckConstraint(
                condition=Q(status="stopped", stopped_at__isnull=False, stopped_reason__regex=r"\S")
                | (~Q(status="stopped") & Q(stopped_at__isnull=True, stopped_reason="")),
                name="%(class)s_stopped_chk",
            ),
            models.CheckConstraint(
                condition=Q(
                    status="blocked_directory",
                    block_reason__in=[Fault.OMITTED, Fault.AMBIGUOUS, Fault.CONTRADICTION],
                )
                | (~Q(status="blocked_directory") & Q(block_reason="")),
                name="%(class)s_blocked_chk",
            ),
        )
        indexes = (
            models.Index(fields=("status", "last_served_at", "id"), name="%(class)s_active_idx"),
        )


class MeterPeriod(models.Model):
    collection = models.ForeignKey(MeterCollection, on_delete=models.PROTECT)
    period_start = models.DateField()
    period_end = models.DateField()
    coverage_state = models.CharField(max_length=24, choices=Coverage, default=Coverage.UNKNOWN)
    missing_hours = models.PositiveSmallIntegerField(default=0)
    latest_complete_at = models.DateTimeField(null=True)
    latest_checked_at = models.DateTimeField(null=True)
    repair_nights_used = models.PositiveSmallIntegerField(default=0)
    last_repair_night = models.DateField(null=True)
    repair_exhausted_at = models.DateTimeField(null=True)
    next_generation = models.PositiveIntegerField(default=1)
    latest_receipt = models.ForeignKey(
        "metering.MeterReceipt", null=True, on_delete=models.PROTECT, related_name="+"
    )

    class Meta:
        constraints = (
            choices_check("coverage_state", Coverage),
            models.UniqueConstraint(
                fields=("collection", "period_start", "period_end"),
                name="%(class)s_collection_period_uniq",
            ),
            models.CheckConstraint(
                condition=Q(period_end__gte=F("period_start")), name="%(class)s_bounds_chk"
            ),
            models.CheckConstraint(
                condition=Q(repair_nights_used__lte=REPAIR_NIGHTS), name="%(class)s_budget_chk"
            ),
        )
        indexes = (
            models.Index(
                fields=("collection", "coverage_state", "period_start"), name="%(class)s_repair_idx"
            ),
        )


class MeterRequirement(models.Model):
    period = models.ForeignKey(MeterPeriod, on_delete=models.PROTECT)
    check_key = models.CharField(max_length=64)
    reason = models.CharField(max_length=24, choices=CheckReason)
    background = models.BooleanField(default=False)
    status = models.CharField(
        max_length=24, choices=RequirementState, default=RequirementState.PENDING
    )
    scheduled_for = models.DateTimeField()
    available_at = models.DateTimeField()
    retry_until = models.DateTimeField(null=True)
    dispatched_at = models.DateTimeField(null=True)
    provider_pause_until = models.DateTimeField(null=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    publication_checks = models.PositiveSmallIntegerField(default=0)
    generation = models.PositiveIntegerField(default=0)
    lease_token = models.UUIDField(null=True)
    lease_expires_at = models.DateTimeField(null=True)
    last_error = models.CharField(max_length=40, choices=Outcome, blank=True)
    last_call = models.CharField(max_length=20, choices=MarketCall, blank=True)
    last_call_status = models.CharField(max_length=12, blank=True)
    attempt_ended_at = models.DateTimeField(null=True)
    active_meter_request = models.ForeignKey(
        "metering.MeterRequest",
        null=True,
        on_delete=models.PROTECT,
        db_index=False,
        related_name="+",
    )
    receipt = models.ForeignKey(
        "metering.MeterReceipt", null=True, on_delete=models.PROTECT, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = (
            choices_check("reason", CheckReason),
            choices_check("status", RequirementState),
            choices_check("last_error", Outcome, blank=True),
            choices_check("last_call", MarketCall, blank=True),
            lease_check((RequirementState.RUNNING,)),
            models.CheckConstraint(
                condition=Q(status=RequirementState.RUNNING) | Q(active_meter_request__isnull=True),
                name="%(class)s_active_req_chk",
            ),
            models.CheckConstraint(condition=~Q(check_key=""), name="%(class)s_key_chk"),
            models.UniqueConstraint(
                fields=("period", "check_key"), name="%(class)s_period_key_uniq"
            ),
            models.UniqueConstraint(
                fields=("period",), condition=Q(status__in=OPEN), name="%(class)s_one_open_uniq"
            ),
        )
        indexes = (
            models.Index(
                fields=("available_at", "id"),
                condition=Q(status__in=OPEN),
                name="%(class)s_due_idx",
            ),
            models.Index(
                fields=("active_meter_request",),
                condition=Q(active_meter_request__isnull=False),
                name="%(class)s_req_idx",
            ),
        )


class MeterTransmission(models.Model):
    requirement = models.ForeignKey(MeterRequirement, on_delete=models.PROTECT)
    token = models.UUIDField()
    generation = models.PositiveIntegerField()
    page_number = models.PositiveSmallIntegerField(default=1)
    call_kind = models.CharField(max_length=12, choices=CallKind, default=CallKind.PAGE)
    status = models.CharField(
        max_length=24, choices=TransmissionState, default=TransmissionState.RESERVED
    )
    reserved_at = models.DateTimeField()
    armed_at = models.DateTimeField(null=True)
    claim_expires_at = models.DateTimeField(null=True)
    settled_at = models.DateTimeField(null=True)
    expired_at = models.DateTimeField(null=True)
    http_status = models.PositiveSmallIntegerField(null=True)
    outcome_code = models.CharField(max_length=32, choices=Outcome, blank=True)
    stored_receipt = models.ForeignKey(
        "metering.MeterReceipt", null=True, on_delete=models.PROTECT, related_name="+"
    )

    class Meta:
        constraints = (
            choices_check("call_kind", CallKind),
            choices_check("status", TransmissionState),
            choices_check("outcome_code", Outcome, blank=True),
            models.UniqueConstraint(
                fields=("requirement", "generation", "call_kind", "page_number"),
                name="%(class)s_page_uniq",
            ),
            models.CheckConstraint(
                condition=Q(
                    status__in=["reserved", "abandoned_unsent", "cancelled_unsent"],
                    armed_at__isnull=True,
                    claim_expires_at__isnull=True,
                )
                | Q(
                    status__in=["armed", "expired_in_flight", "settled"],
                    armed_at__isnull=False,
                    claim_expires_at__gt=F("armed_at"),
                    claim_expires_at__isnull=False,
                ),
                name="%(class)s_arming_chk",
            ),
            models.CheckConstraint(
                condition=(Q(status="settled", settled_at__isnull=False) & ~Q(outcome_code=""))
                | (
                    ~Q(status="settled")
                    & Q(
                        settled_at__isnull=True,
                        outcome_code="",
                        http_status__isnull=True,
                        stored_receipt__isnull=True,
                    )
                ),
                name="%(class)s_result_chk",
            ),
            models.CheckConstraint(
                condition=Q(status="expired_in_flight", expired_at__isnull=False)
                | Q(status="settled")
                | (~Q(status="expired_in_flight") & Q(expired_at__isnull=True)),
                name="%(class)s_expiry_chk",
            ),
        )


class MeterIncident(models.Model):
    collection = models.ForeignKey(MeterCollection, on_delete=models.PROTECT)
    period = models.ForeignKey(MeterPeriod, on_delete=models.PROTECT, null=True)
    required_edition = models.CharField(max_length=64, blank=True)
    fault_kind = models.CharField(max_length=32, choices=Fault)
    causal_transmission = models.ForeignKey(
        MeterTransmission, on_delete=models.PROTECT, null=True, related_name="+"
    )
    resolved_by_transmission = models.ForeignKey(
        MeterTransmission, on_delete=models.PROTECT, null=True, related_name="+"
    )
    opened_at = models.DateTimeField()
    resolved_at = models.DateTimeField(null=True)

    class Meta:
        constraints = (
            choices_check("fault_kind", Fault),
            models.UniqueConstraint(
                fields=("collection", "period", "required_edition", "fault_kind"),
                condition=Q(resolved_at__isnull=True),
                nulls_distinct=False,
                name="%(class)s_open_scope_uniq",
            ),
        )
        indexes = (models.Index(fields=("resolved_at", "opened_at"), name="%(class)s_open_idx"),)


class MeterSubscription(models.Model):
    plant = models.ForeignKey("plants.Plant", on_delete=models.PROTECT)
    connection = models.ForeignKey("EpiasConnection", on_delete=models.PROTECT)
    collection = models.ForeignKey(MeterCollection, on_delete=models.PROTECT)
    meter_period_start = models.PositiveIntegerField()
    source_kind = models.CharField(max_length=30, choices=EpiasSourceKind)
    entry_market_day = models.DateField()
    entry_floor_day = models.DateField()
    entered_at = models.DateTimeField()
    settlement_enriched_at = models.DateTimeField(null=True)
    active = models.BooleanField(default=True)

    class Meta:
        constraints = (
            choices_check("source_kind", EpiasSourceKind),
            models.UniqueConstraint(
                fields=("connection", "meter_period_start", "source_kind"),
                name="%(class)s_conn_run_kind_uniq",
            ),
            models.CheckConstraint(
                condition=Q(entry_floor_day__lte=F("entry_market_day"), meter_period_start__gte=1),
                name="%(class)s_entry_chk",
            ),
        )
        indexes = (models.Index(fields=("collection", "active"), name="%(class)s_col_idx"),)
