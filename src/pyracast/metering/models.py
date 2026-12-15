from datetime import datetime
from typing import TYPE_CHECKING

from django.conf import settings
from django.db import models
from django.db.models import F, Q, Value
from django.utils.translation import gettext_lazy

from pyracast.db import JsonPathExists, choices_check, json_shape_check, lease_check
from pyracast.eic import EIC_PATTERN
from pyracast.metering.market_calls import MarketCall
from pyracast.metering.official_schedule_models import (
    OfficialScheduleBasis as OfficialScheduleBasis,
)
from pyracast.metering.official_schedule_models import (
    OfficialScheduleHour as OfficialScheduleHour,
)
from pyracast.metering.official_schedule_models import (
    OfficialScheduleMapping as OfficialScheduleMapping,
)
from pyracast.metering.official_schedule_models import (
    OfficialScheduleSnapshot as OfficialScheduleSnapshot,
)
from pyracast.metering.official_schedule_models import (
    OfficialScheduleSource as OfficialScheduleSource,
)
from pyracast.metering.official_schedule_models import (
    OfficialScheduleUnit as OfficialScheduleUnit,
)
from pyracast.metering.plant_code_models import (
    EicVerification as EicVerification,
)
from pyracast.metering.plant_code_models import (
    LookupOutcome as LookupOutcome,
)
from pyracast.metering.plant_code_models import (
    PlantCodeProposal as PlantCodeProposal,
)
from pyracast.metering.plant_code_models import (
    ProposalOrigin as ProposalOrigin,
)
from pyracast.metering.plant_code_models import (
    ProposalResolution as ProposalResolution,
)
from pyracast.plants.events import DisconnectCause, record_plant_event
from pyracast.plants.models import PlantEventAction

if TYPE_CHECKING:
    from pyracast.accounts.authorization import ActedBy


class EpiasSourceKind(models.TextChoices):
    REALTIME_GENERATION = "realtime_generation", "Real-time generation"
    SETTLEMENT_INJECTION = "settlement_injection", "Settlement injection"


class EpiasJobStatus(models.TextChoices):
    PENDING = "pending", gettext_lazy("Pending")
    RUNNING = "running", gettext_lazy("Running")
    SUCCEEDED = "succeeded", gettext_lazy("Succeeded")
    FAILED = "failed", gettext_lazy("Failed")
    SUPERSEDED = "superseded", gettext_lazy("Superseded")
    AWAITING_PUBLICATION = "awaiting_publication", gettext_lazy("Awaiting publication")


class EpiasState(models.TextChoices):
    NEVER_CONNECTED = "never_connected", "Never connected"
    CONNECTED = "connected", "Connected"
    DISCONNECTED = "disconnected", "Disconnected"


class EpiasHealth(models.TextChoices):
    UP_TO_DATE = "up_to_date", "Up to date"
    COLLECTING = "collecting", "Collecting"
    WAITING_FOR_PUBLICATION = "waiting_for_publication", "Waiting for publication"
    NEEDS_ATTENTION = "needs_attention", "Needs attention"


class EpiasConnection(models.Model):
    plant = models.OneToOneField("plants.Plant", on_delete=models.PROTECT)
    provider_plant_id = models.PositiveBigIntegerField()
    settlement_plant_id = models.PositiveBigIntegerField(null=True)
    settlement_candidates = models.JSONField(default=list)
    settlement_checked_at = models.DateTimeField(null=True)
    eic = models.CharField(max_length=100)
    name = models.CharField(max_length=300)
    enabled = models.BooleanField(default=True)
    revision = models.PositiveIntegerField(default=1)
    reconnect_required = models.BooleanField(default=False)
    disconnect_cause = models.CharField(max_length=24, choices=DisconnectCause, blank=True)
    disconnected_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+"
    )
    connected_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def record_event(
        self, action: PlantEventAction, by: ActedBy, cause: DisconnectCause | None = None
    ) -> datetime:
        details: dict[str, object] = {
            "provider_plant_id": self.provider_plant_id,
            "eic": self.eic,
            "revision": self.revision,
            "origin": by.role,
        }
        if action == PlantEventAction.EPIAS_DISCONNECTED:
            details["cause"] = cause
        return record_plant_event(
            plant_id=self.plant_id, actor=by.user, action=action, details=details
        ).created_at

    def supersede_open_jobs(self, *, settlement_only: bool = False) -> None:
        jobs = EpiasCollectionJob.objects.filter(
            connection=self,
            status__in=(EpiasJobStatus.PENDING, EpiasJobStatus.RUNNING),
        )
        if settlement_only:
            jobs = jobs.filter(source_kind=EpiasSourceKind.SETTLEMENT_INJECTION)
        jobs.update(status=EpiasJobStatus.SUPERSEDED, lease_token=None, lease_expires_at=None)

    def disable(
        self, *, by: ActedBy, cause: DisconnectCause, require_reconnect: bool = False
    ) -> bool:
        by_hand = cause == DisconnectCause.OPERATOR
        if not self.enabled and (not by_hand or self.reconnect_required):
            return False
        self.enabled = False
        self.disconnect_cause = cause
        if by_hand or require_reconnect:
            self.reconnect_required = True
            self.disconnected_by = by.user if by_hand else None
        self.save(
            update_fields=(
                "enabled",
                "updated_at",
                "reconnect_required",
                "disconnect_cause",
                "disconnected_by",
            )
        )
        self.record_event(PlantEventAction.EPIAS_DISCONNECTED, by, cause)
        self.supersede_open_jobs()
        return True

    def release_declaration(self, *, by: ActedBy, cause: DisconnectCause) -> None:
        self.disable(by=by, cause=cause)
        if self.reconnect_required:
            self.reconnect_required = False
            self.disconnected_by = None
            self.save(update_fields=("reconnect_required", "disconnected_by"))

    class Meta:
        constraints = (
            models.UniqueConstraint(fields=("id", "plant"), name="%(class)s_id_plant_uniq"),
            models.CheckConstraint(condition=Q(revision__gte=1), name="%(class)s_revision_chk"),
            choices_check("disconnect_cause", DisconnectCause, blank=True),
            models.CheckConstraint(
                condition=Q(enabled=False) | Q(disconnect_cause=""),
                name="%(class)s_enabled_disconnect_cause_chk",
            ),
            models.CheckConstraint(
                condition=Q(eic__regex=rf"^{EIC_PATTERN}$"),
                name="%(class)s_eic_chk",
            ),
            models.UniqueConstraint(
                fields=("eic",),
                condition=Q(enabled=True) | Q(reconnect_required=True),
                name="%(class)s_held_code_uniq",
            ),
        )


class EpiasConnectionRevision(models.Model):
    """The provider identity a connection collected under from ``connected_at`` on."""

    connection = models.ForeignKey(EpiasConnection, on_delete=models.PROTECT)
    revision = models.PositiveIntegerField()
    provider_plant_id = models.PositiveBigIntegerField()
    eic = models.CharField(max_length=100)
    connected_at = models.DateTimeField()
    # The revision at which this revision's unbroken run of the same meter began.
    meter_period_start = models.PositiveIntegerField()
    # The revision at which this revision's unbroken run of the same market code began.
    code_run_start = models.PositiveIntegerField()

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("id", "connection"), name="%(class)s_id_connection_uniq"
            ),
            models.UniqueConstraint(
                fields=("connection", "revision"), name="%(class)s_connection_revision_uniq"
            ),
            models.CheckConstraint(condition=Q(revision__gte=1), name="%(class)s_revision_chk"),
            models.CheckConstraint(
                condition=Q(provider_plant_id__gte=1), name="%(class)s_provider_plant_id_chk"
            ),
            models.CheckConstraint(condition=~Q(eic=""), name="%(class)s_eic_chk"),
            models.CheckConstraint(
                condition=Q(meter_period_start__gte=1, meter_period_start__lte=F("revision")),
                name="%(class)s_meter_period_start_chk",
            ),
            models.CheckConstraint(
                condition=Q(code_run_start__gte=1, code_run_start__lte=F("meter_period_start")),
                name="%(class)s_code_run_start_chk",
            ),
        )


class MeterEvidenceKind(models.TextChoices):
    OPENING = "opening"
    UPDATE = "update"


class MeterEvidenceSource(models.TextChoices):
    MIGRATION_SEED = "migration_seed"
    ACTIVATION = "activation"
    RECONNECT = "reconnect"
    SCHEDULED_SETTLEMENT = "scheduled_settlement"
    CONTRADICTION_RESOLUTION = "contradiction_resolution"


class SettlementEvidenceOutcome(models.TextChoices):
    UNKNOWN = "unknown"
    ESTABLISHED = "established"
    ABSENT = "absent"
    AMBIGUOUS = "ambiguous"
    CONTRADICTED = "contradicted"


class LocalReplacementReason(models.TextChoices):
    REALTIME_CHANGED = "realtime_changed"
    SETTLEMENT_CHANGED = "settlement_changed"
    EIC_CHANGED = "eic_changed"


class EpiasMeterEvidence(models.Model):
    connection = models.ForeignKey(EpiasConnection, on_delete=models.PROTECT)
    connection_revision = models.ForeignKey(EpiasConnectionRevision, on_delete=models.PROTECT)
    entry_kind = models.CharField(max_length=16, choices=MeterEvidenceKind)
    source = models.CharField(max_length=32, choices=MeterEvidenceSource)
    outcome = models.CharField(max_length=16, choices=SettlementEvidenceOutcome)
    settlement_plant_id = models.PositiveBigIntegerField(null=True)
    settlement_candidates = models.JSONField(default=list)
    local_replacement_reason = models.CharField(
        max_length=24, choices=LocalReplacementReason, blank=True
    )
    observed_at = models.DateTimeField()
    effective_at = models.DateTimeField()
    known_at = models.DateTimeField()
    resolves = models.ForeignKey(
        "self", null=True, on_delete=models.PROTECT, related_name="resolved_by"
    )
    operator = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name="+"
    )

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("id", "connection"), name="%(class)s_id_connection_uniq"
            ),
            models.UniqueConstraint(
                fields=("connection_revision",),
                condition=Q(entry_kind="opening"),
                name="%(class)s_opening_uniq",
            ),
            models.UniqueConstraint(
                fields=("resolves",),
                condition=Q(resolves__isnull=False),
                name="%(class)s_resolves_uniq",
            ),
            choices_check("entry_kind", MeterEvidenceKind),
            choices_check("source", MeterEvidenceSource),
            choices_check("outcome", SettlementEvidenceOutcome),
            choices_check("local_replacement_reason", LocalReplacementReason, blank=True),
            models.CheckConstraint(
                condition=Q(settlement_plant_id__isnull=True) | Q(settlement_plant_id__gte=1),
                name="%(class)s_settlement_id_chk",
            ),
            json_shape_check(
                "settlement_candidates",
                "array",
                'strict $[*] ? (@.type() != "object" || @.directory != "settlement" || '
                '@.id.type() != "number" || @.id < 1 || @.name.type() != "string")',
            ),
            models.CheckConstraint(
                condition=(
                    Q(
                        outcome="established",
                        settlement_plant_id__isnull=False,
                        settlement_candidates=[],
                    )
                    | Q(
                        outcome="unknown",
                        settlement_plant_id__isnull=True,
                        settlement_candidates=[],
                    )
                    | Q(outcome="absent", settlement_candidates=[])
                    | (Q(outcome="ambiguous") & ~Q(settlement_candidates=[]))
                    | (
                        Q(
                            outcome="contradicted",
                            entry_kind="update",
                            settlement_plant_id__isnull=False,
                        )
                        & ~Q(settlement_candidates=[])
                    )
                ),
                name="%(class)s_outcome_shape_chk",
            ),
            models.CheckConstraint(
                condition=Q(local_replacement_reason="")
                | (Q(entry_kind="opening") & ~Q(source="migration_seed")),
                name="%(class)s_replacement_opening_chk",
            ),
            models.CheckConstraint(
                condition=Q(effective_at__lte=F("known_at"), observed_at__lte=F("known_at")),
                name="%(class)s_times_chk",
            ),
            models.CheckConstraint(
                condition=Q(resolves__isnull=True)
                | Q(source="contradiction_resolution")
                | Q(entry_kind="opening", source="activation"),
                name="%(class)s_resolves_source_chk",
            ),
        )
        indexes = (
            models.Index(
                fields=("connection_revision", "known_at", "id"), name="%(class)s_rev_idx"
            ),
            models.Index(fields=("connection", "known_at", "id"), name="%(class)s_con_idx"),
            models.Index(
                fields=("connection", "effective_at", "known_at", "id"), name="%(class)s_eff_idx"
            ),
            models.Index(
                fields=("connection", "connection_revision", "id"),
                condition=Q(outcome="contradicted"),
                name="%(class)s_hld_idx",
            ),
        )


class EpiasJobError(models.TextChoices):
    RETRY_WINDOW_EXPIRED = "retry_window_expired", gettext_lazy("Retry window expired")
    ATTEMPTS_EXHAUSTED = "attempts_exhausted", gettext_lazy("Attempts exhausted")
    PROVIDER_FAILURE = "epias_provider_failure", gettext_lazy("Epias provider failure")
    CREDENTIALS_MISSING = "epias_credentials_missing", gettext_lazy("EPIAS credentials missing")
    CREDENTIALS_REJECTED = "epias_credentials_rejected", gettext_lazy("EPIAS credentials rejected")
    UNPUBLISHED_DATA = "unpublished_data", gettext_lazy("Unpublished data")
    PARTIAL_DATA = "partial_data", gettext_lazy("Partial data")
    RESPONSE_CHANGED = "epias_response_changed", gettext_lazy("Market response changed")


class OfficialScheduleCall(models.TextChoices):
    SIGN_IN = "sign_in", "Sign-in"
    PLANT_LIST = "plant_list", "Plant list"
    UNITS_BY_PLANT = "units_by_plant", "Units by plant"
    UNITS_BY_ORG = "units_by_org", "Units by organization"
    ORGANIZATION_LIST = "organization_list", "Organization list"
    UNIT_CHECK = "unit_check", "Unit check"
    PLAN = "plan", "Plan"


def refusal_constraints() -> tuple[models.CheckConstraint, ...]:
    return (
        choices_check("last_call", MarketCall, blank=True),
        models.CheckConstraint(
            condition=Q(
                last_call_status__regex=r"^([1-9][0-9]{2}|timeout|network|too_large|slow_body)?$"
            ),
            name="%(class)s_last_call_status_chk",
        ),
        models.CheckConstraint(
            condition=Q(last_call="", last_call_status="")
            | (~Q(last_call="") & ~Q(last_call_status="")),
            name="%(class)s_last_call_pair_chk",
        ),
    )


class MarketAccount(models.Model):
    kind = models.CharField(max_length=32, blank=True, default="")
    work_id = models.PositiveBigIntegerField(null=True)
    reserved_until = models.DateTimeField(null=True)
    lease_token = models.UUIDField(null=True)
    lease_expires_at = models.DateTimeField(null=True)
    provider_pause_until = models.DateTimeField(null=True)
    last_call = models.CharField(max_length=20, choices=MarketCall, blank=True, default="")
    last_call_status = models.CharField(max_length=12, blank=True, default="")

    class Meta:
        constraints = (
            models.CheckConstraint(condition=Q(pk=1), name="marketaccount_singleton_chk"),
            models.CheckConstraint(
                condition=Q(lease_token__isnull=True, lease_expires_at__isnull=True)
                | Q(lease_token__isnull=False, lease_expires_at__isnull=False),
                name="marketaccount_paired_lease_chk",
            ),
            *refusal_constraints(),
        )


class EpiasCollectionJob(models.Model):
    background = models.BooleanField(default=False)
    dispatched_at = models.DateTimeField(null=True)
    connection = models.ForeignKey(EpiasConnection, on_delete=models.PROTECT)
    plant = models.ForeignKey("plants.Plant", on_delete=models.PROTECT)
    configuration = models.ForeignKey("plants.PlantConfiguration", on_delete=models.PROTECT)
    connection_revision = models.PositiveIntegerField()
    provider_plant = models.JSONField()
    target_date = models.DateField()
    period_end_day = models.DateField(null=True)
    source_kind = models.CharField(
        max_length=30, choices=EpiasSourceKind, default=EpiasSourceKind.REALTIME_GENERATION
    )
    scheduled_for = models.DateTimeField()
    status = models.CharField(max_length=20, choices=EpiasJobStatus, default=EpiasJobStatus.PENDING)
    lease_token = models.UUIDField(null=True)
    lease_expires_at = models.DateTimeField(null=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    available_at = models.DateTimeField()
    retry_until = models.DateTimeField(null=True)
    last_error = models.CharField(max_length=40, choices=EpiasJobError, blank=True, default="")
    last_call = models.CharField(max_length=20, choices=MarketCall, blank=True, default="")
    last_call_status = models.CharField(max_length=12, blank=True, default="")
    attempt_ended_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    @classmethod
    def supersede_configuration(cls, configuration_id: int) -> None:
        cls.objects.filter(configuration_id=configuration_id, status=EpiasJobStatus.PENDING).update(
            status=EpiasJobStatus.SUPERSEDED,
        )

    class Meta:
        constraints = (
            *refusal_constraints(),
            models.UniqueConstraint(
                fields=(
                    "connection",
                    "connection_revision",
                    "configuration",
                    "source_kind",
                    "target_date",
                    "scheduled_for",
                ),
                condition=~Q(status=EpiasJobStatus.SUPERSEDED),
                name="%(class)s_slot_uniq",
            ),
            models.UniqueConstraint(
                fields=("id", "connection", "configuration"),
                name="%(class)s_id_connection_configuration_uniq",
            ),
            models.CheckConstraint(
                condition=Q(period_end_day__isnull=True) | Q(period_end_day__gte=F("target_date")),
                name="%(class)s_period_end_day_chk",
            ),
            models.CheckConstraint(
                condition=Q(connection_revision__gte=1), name="%(class)s_connection_revision_chk"
            ),
            choices_check("source_kind", EpiasSourceKind),
            choices_check("status", EpiasJobStatus),
            choices_check("last_error", EpiasJobError, blank=True),
            lease_check((EpiasJobStatus.RUNNING,)),
        )
        indexes = (models.Index(fields=("status", "available_at"), name="%(class)s_due_idx"),)


class EpiasSnapshot(models.Model):
    job = models.ForeignKey(EpiasCollectionJob, on_delete=models.PROTECT)
    attempt = models.PositiveSmallIntegerField()
    connection = models.ForeignKey(EpiasConnection, on_delete=models.PROTECT)
    configuration = models.ForeignKey("plants.PlantConfiguration", on_delete=models.PROTECT)
    target_date = models.DateField()
    source_kind = models.CharField(
        max_length=30, choices=EpiasSourceKind, default=EpiasSourceKind.REALTIME_GENERATION
    )
    provider_plant = models.JSONField(default=dict)
    endpoint = models.URLField(default="")
    normalization_policy = models.CharField(max_length=40, default="hour-start-istanbul-v1")
    collected_at = models.DateTimeField()
    available_at = models.DateTimeField()
    raw_payload = models.JSONField()
    readings = models.JSONField()
    content_sha256 = models.CharField(max_length=64)
    complete = models.BooleanField(default=False)

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("job", "attempt", "target_date"),
                name="%(class)s_job_attempt_target_date_uniq",
            ),
            models.CheckConstraint(condition=Q(attempt__gte=1), name="%(class)s_attempt_chk"),
            choices_check("source_kind", EpiasSourceKind),
        )
        indexes = (
            models.Index(
                fields=("connection", "target_date", "available_at"),
                name="%(class)s_connection_idx",
            ),
        )


def carries_reading() -> Q:
    # Must agree with decode_provider_reading on which stored row is a reading.
    return Q(
        JsonPathExists("readings", Value("$[*] ? (@.total_mwh != null && !(@.reported == false))"))
    )


class OfficialScheduleJob(models.Model):
    mapping = models.ForeignKey(
        OfficialScheduleMapping, on_delete=models.CASCADE, related_name="collection_jobs"
    )
    target_date = models.DateField()
    available_at = models.DateTimeField()
    retry_until = models.DateTimeField(null=True)
    dispatched_at = models.DateTimeField(null=True)
    provider_pause_until = models.DateTimeField(null=True, db_index=True)
    recheck_requested_at = models.DateTimeField(null=True)
    lease_token = models.UUIDField(null=True)
    lease_expires_at = models.DateTimeField(null=True)
    status = models.CharField(max_length=20, choices=EpiasJobStatus, default=EpiasJobStatus.PENDING)
    last_error = models.CharField(max_length=40, choices=EpiasJobError, blank=True, default="")
    last_call = models.CharField(
        max_length=20, choices=OfficialScheduleCall, blank=True, default="", db_default=""
    )
    last_call_status = models.CharField(max_length=12, blank=True, default="", db_default="")
    attempts = models.PositiveSmallIntegerField(default=0)
    automatic_returns = models.PositiveSmallIntegerField(default=0)
    # Queueing and claiming keep it; only a stored day clears it.
    response_changed_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = (
            models.Index(
                fields=("available_at", "id"),
                condition=Q(status__in=(EpiasJobStatus.PENDING, EpiasJobStatus.RUNNING)),
                name="%(class)s_due_idx",
            ),
        )
        constraints = (
            models.UniqueConstraint(
                fields=("mapping", "target_date"), name="%(class)s_mapping_day_uniq"
            ),
            choices_check("status", EpiasJobStatus),
            choices_check("last_error", EpiasJobError, blank=True),
            choices_check("last_call", OfficialScheduleCall, blank=True),
            models.CheckConstraint(
                condition=Q(
                    last_call_status__regex=r"^([1-9][0-9]{2}|timeout|network|too_large|slow_body)?$"
                ),
                name="%(class)s_last_call_status_chk",
            ),
            models.CheckConstraint(
                condition=Q(last_call="", last_call_status="")
                | (~Q(last_call="") & ~Q(last_call_status="")),
                name="%(class)s_last_call_pair_chk",
            ),
            lease_check((EpiasJobStatus.RUNNING,)),
        )


class OfficialScheduleDiscoveryError(models.TextChoices):
    UNMATCHED = "unmatched", gettext_lazy("No verified market unit matched")
    AMBIGUOUS = "ambiguous", gettext_lazy("Multiple market units or organizations matched")
    MAPPING_CHANGED = "mapping_changed", gettext_lazy("The verified market unit mapping changed")
    PROVIDER_FAILURE = "provider_failure", gettext_lazy("Market catalog request failed")
    CREDENTIALS_UNAVAILABLE = "credentials_unavailable", gettext_lazy("EPİAŞ access unavailable")
    REVOKED = "revoked", gettext_lazy("A platform administrator removed this plan link")


class ScheduleDiscoveryJob(models.Model):
    connection_revision = models.OneToOneField(
        EpiasConnectionRevision,
        on_delete=models.PROTECT,
        related_name="official_schedule_discovery",
    )
    available_at = models.DateTimeField()
    dispatched_at = models.DateTimeField(null=True)
    last_call = models.CharField(max_length=20, choices=MarketCall, blank=True, default="")
    last_call_status = models.CharField(max_length=12, blank=True, default="")
    provider_pause_until = models.DateTimeField(null=True, db_index=True)
    lease_token = models.UUIDField(null=True)
    lease_expires_at = models.DateTimeField(null=True)
    status = models.CharField(max_length=20, choices=EpiasJobStatus, default=EpiasJobStatus.PENDING)
    last_error = models.CharField(
        max_length=24, choices=OfficialScheduleDiscoveryError, blank=True, default=""
    )
    attempts = models.PositiveSmallIntegerField(default=0)

    class Meta:
        indexes = (
            models.Index(
                fields=("available_at", "id"),
                condition=Q(status__in=(EpiasJobStatus.PENDING, EpiasJobStatus.RUNNING)),
                name="schedulediscoveryjob_due_idx",
            ),
        )
        constraints = (
            *refusal_constraints(),
            choices_check("status", EpiasJobStatus),
            choices_check("last_error", OfficialScheduleDiscoveryError, blank=True),
            lease_check((EpiasJobStatus.RUNNING,)),
        )
