from collections.abc import Iterable
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import models
from django.db.models import F, Q, Value
from django.db.models.functions import Concat
from django.db.models.lookups import GreaterThanOrEqual
from django.utils import timezone
from django.utils.translation import gettext_lazy

from pyracast.db import JsonPathCount, JsonPathExists, choices_check, json_shape_check, lease_check
from pyracast.eic import EIC_PATTERN
from pyracast.metering.collection_models import (
    EpiasSourceKind as EpiasSourceKind,
)
from pyracast.metering.collection_models import (
    MeterCollection as MeterCollection,
)
from pyracast.metering.collection_models import (
    MeterIncident as MeterIncident,
)
from pyracast.metering.collection_models import (
    MeterPeriod as MeterPeriod,
)
from pyracast.metering.collection_models import (
    MeterRequirement as MeterRequirement,
)
from pyracast.metering.collection_models import (
    MeterSubscription as MeterSubscription,
)
from pyracast.metering.collection_models import (
    MeterTransmission as MeterTransmission,
)
from pyracast.metering.directory_models import (
    DirectoryConflict as DirectoryConflict,
)
from pyracast.metering.directory_models import (
    DirectoryContent as DirectoryContent,
)
from pyracast.metering.directory_models import (
    DirectoryEdition as DirectoryEdition,
)
from pyracast.metering.directory_models import (
    DirectoryEntry as DirectoryEntry,
)
from pyracast.metering.directory_models import (
    DirectoryHead as DirectoryHead,
)
from pyracast.metering.directory_models import (
    DirectoryNameNotice as DirectoryNameNotice,
)
from pyracast.metering.directory_models import (
    DirectoryRefresh as DirectoryRefresh,
)
from pyracast.metering.directory_models import (
    DirectoryRefreshStatus as DirectoryRefreshStatus,
)
from pyracast.metering.directory_models import (
    DirectoryScope as DirectoryScope,
)
from pyracast.metering.market_calls import UNIT_NOT_LISTED, MarketCall
from pyracast.metering.market_calls import EpiasJobError as EpiasJobError
from pyracast.metering.market_calls import EpiasJobStatus as EpiasJobStatus
from pyracast.metering.market_calls import OfficialScheduleCall as OfficialScheduleCall
from pyracast.metering.market_calls import refusal_constraints as refusal_constraints
from pyracast.metering.market_price_models import BalanceDirection as BalanceDirection
from pyracast.metering.market_price_models import MarketPrice as MarketPrice
from pyracast.metering.market_price_models import MarketPriceFeed as MarketPriceFeed
from pyracast.metering.market_price_models import PriceSeries as PriceSeries
from pyracast.metering.market_price_models import SystemDirection as SystemDirection
from pyracast.metering.official_publication_models import OfficialAttempt as OfficialAttempt
from pyracast.metering.official_publication_models import OfficialEdition as OfficialEdition
from pyracast.metering.official_publication_models import OfficialIncident as OfficialIncident
from pyracast.metering.official_publication_models import OfficialReceipt as OfficialReceipt
from pyracast.metering.official_publication_models import OfficialRequest as OfficialRequest
from pyracast.metering.official_publication_models import OfficialResource as OfficialResource
from pyracast.metering.official_schedule_models import OfficialInput as OfficialInput
from pyracast.metering.official_schedule_models import (
    OfficialScheduleBasis,
    OfficialScheduleHour,
    OfficialScheduleMapping,
    OfficialScheduleSnapshot,
    OfficialScheduleSource,
    OfficialScheduleUnit,
    ScheduleKnowledge,
    ScheduleReceipt,
    ScheduleReceiptCompleteness,
    ScheduleState,
)
from pyracast.metering.official_schedule_models import OfficialSubscription as OfficialSubscription
from pyracast.metering.plant_code_models import (
    EicVerification,
    LookupOutcome,
    PlantCodeProposal,
    ProposalOrigin,
    ProposalResolution,
)
from pyracast.plants.events import DisconnectCause, record_plant_event
from pyracast.plants.models import PlantEventAction

if TYPE_CHECKING:
    from pyracast.accounts.authorization import ActedBy

__all__ = [
    "SHA256",
    "DirectoryContent",
    "DirectoryEdition",
    "DirectoryEntry",
    "DirectoryHead",
    "DirectoryNameNotice",
    "DirectoryRefresh",
    "DirectoryRefreshStatus",
    "DirectoryScope",
    "EicVerification",
    "EpiasCollectionJob",
    "EpiasConnection",
    "EpiasConnectionRevision",
    "EpiasJobError",
    "EpiasJobStatus",
    "EpiasMeterEvidence",
    "EpiasSnapshot",
    "EpiasSourceKind",
    "LocalReplacementReason",
    "LookupOutcome",
    "MarketAccount",
    "MarketDispatchCleanup",
    "MarketDispatchKind",
    "MeterCollection",
    "MeterEdition",
    "MeterEnergyUnit",
    "MeterEvidenceKind",
    "MeterEvidenceSource",
    "MeterIncident",
    "MeterPeriod",
    "MeterPublication",
    "MeterReceipt",
    "MeterReceiptOutcome",
    "MeterRequest",
    "MeterRequirement",
    "MeterSend",
    "MeterSubscription",
    "MeterTransmission",
    "MeterWithdrawal",
    "OfficialAttempt",
    "OfficialEdition",
    "OfficialIncident",
    "OfficialInput",
    "OfficialReceipt",
    "OfficialRequest",
    "OfficialResource",
    "OfficialScheduleBasis",
    "OfficialScheduleCall",
    "OfficialScheduleDiscoveryError",
    "OfficialScheduleHour",
    "OfficialScheduleJob",
    "OfficialScheduleMapping",
    "OfficialScheduleSnapshot",
    "OfficialScheduleSource",
    "OfficialScheduleUnit",
    "OfficialSubscription",
    "PlantCodeProposal",
    "ProposalOrigin",
    "ProposalResolution",
    "ScheduleDiscoveryJob",
    "ScheduleKnowledge",
    "ScheduleReceipt",
    "ScheduleReceiptCompleteness",
    "ScheduleState",
    "SettlementEvidenceOutcome",
    "carries_hours",
    "carries_reading",
    "refusal_constraints",
]


class EpiasConnection(models.Model):
    plant = models.OneToOneField("plants.Plant", on_delete=models.PROTECT)
    provider_plant_id = models.PositiveBigIntegerField()
    settlement_plant_id = models.PositiveBigIntegerField(null=True)
    realtime_edition = models.ForeignKey(
        "metering.DirectoryEdition", null=True, on_delete=models.PROTECT, related_name="+"
    )
    settlement_edition = models.ForeignKey(
        "metering.DirectoryEdition", null=True, on_delete=models.PROTECT, related_name="+"
    )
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
        subscriptions = MeterSubscription.objects.filter(connection=self, active=True)
        jobs = EpiasCollectionJob.objects.filter(
            connection=self,
            status__in=(EpiasJobStatus.PENDING, EpiasJobStatus.RUNNING),
        )
        if settlement_only:
            subscriptions = subscriptions.filter(source_kind=EpiasSourceKind.SETTLEMENT_INJECTION)
            jobs = jobs.filter(source_kind=EpiasSourceKind.SETTLEMENT_INJECTION)
        subscriptions.update(active=False)
        jobs.update(
            status=EpiasJobStatus.SUPERSEDED,
            lease_token=None,
            lease_expires_at=None,
            active_meter_request=None,
            dispatched_at=None,
        )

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
        self.unsubscribe_schedules()
        self.record_event(PlantEventAction.EPIAS_DISCONNECTED, by, cause)
        self.supersede_open_jobs()
        return True

    def unsubscribe_schedules(self) -> None:
        OfficialSubscription.objects.filter(
            active=True, mapping__verified_revision__connection=self
        ).update(active=False, deactivated_at=timezone.now())

    def release_declaration(self, *, by: ActedBy, cause: DisconnectCause) -> None:
        self.disable(by=by, cause=cause)
        if self.reconnect_required:
            self.reconnect_required = False
            self.disconnected_by = None
            self.save(update_fields=("reconnect_required", "disconnected_by"))
            self.record_event(PlantEventAction.EPIAS_DISCONNECTED, by, cause)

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


CALL_STATUS_PATTERN = r"^([1-9][0-9]{2}|timeout|network|too_large|slow_body)?$"


class MarketAccount(models.Model):
    kind = models.CharField(max_length=32, blank=True, default="")
    work_id = models.PositiveBigIntegerField(null=True)
    reserved_until = models.DateTimeField(null=True)
    lease_token = models.UUIDField(null=True)
    lease_expires_at = models.DateTimeField(null=True)
    provider_pause_until = models.DateTimeField(null=True)
    history_paused_until = models.DateTimeField(null=True)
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


class MarketDispatchKind(models.TextChoices):
    PLAN = "collect_first_kgup"
    PUBLICATION = "collect_official_publication"
    DISCOVERY = "discover_first_kgup"


class MarketDispatchCleanup(models.Model):
    kind = models.CharField(max_length=32, choices=MarketDispatchKind)
    work_id = models.PositiveBigIntegerField()
    dispatched_at = models.DateTimeField()

    class Meta:
        constraints = (
            choices_check("kind", MarketDispatchKind),
            models.UniqueConstraint(
                fields=("kind", "work_id", "dispatched_at"),
                name="marketdispatchcleanup_key_uniq",
            ),
        )


class MeterProvider(models.TextChoices):
    EPIAS = "epias"


class MeterSendCall(models.TextChoices):
    SIGN_IN = "sign_in"
    REALTIME_GENERATION = "realtime_generation"
    SETTLEMENT_INJECTION = "settlement_injection"


class MeterEnergyUnit(models.TextChoices):
    MWH = "MWh"


class MeterReceiptOutcome(models.TextChoices):
    ADMITTED = "admitted"
    CONFLICT = "quarantined_conflict"
    DESTRUCTIVE = "quarantined_destructive"
    INVALID = "invalid_response"
    INTERRUPTED = "interrupted"
    RATE_LIMITED = "rate_limited"
    CREDENTIALS = "credentials_failed"
    TRANSPORT = "transport_failed"


SHA256 = "^[0-9a-f]{64}$"


class _MeterPeriodFields(models.Model):
    provider = models.CharField(max_length=16, choices=MeterProvider, default=MeterProvider.EPIAS)
    product = models.CharField(max_length=30, choices=EpiasSourceKind)
    market_zone = models.CharField(max_length=64)
    provider_identifier = models.BigIntegerField()
    wire_start_day = models.DateField()
    wire_end_day = models.DateField()
    period_start = models.DateTimeField()
    period_end = models.DateTimeField()
    normalization_contract = models.CharField(max_length=40)

    class Meta:
        abstract = True
        constraints = (
            choices_check("provider", MeterProvider),
            choices_check("product", EpiasSourceKind),
            models.CheckConstraint(
                condition=Q(
                    provider_identifier__gt=0,
                    period_end__gt=F("period_start"),
                    wire_end_day__gte=F("wire_start_day"),
                )
                & ~Q(market_zone="")
                & ~Q(normalization_contract="")
                & (
                    Q(product=EpiasSourceKind.SETTLEMENT_INJECTION)
                    | Q(wire_end_day=F("wire_start_day"))
                ),
                name="%(class)s_period_chk",
            ),
        )


class MeterRequest(_MeterPeriodFields):
    request_uuid = models.UUIDField(unique=True)
    endpoint = models.URLField()
    eic = models.CharField(max_length=100, blank=True, default="")
    directory_matched_at = models.DateTimeField(null=True)
    directory_edition_ref = models.CharField(max_length=160, blank=True, default="")
    requested_at = models.DateTimeField()

    class Meta:
        constraints = (
            *_MeterPeriodFields.Meta.constraints,
            models.CheckConstraint(
                condition=~Q(endpoint="")
                & (
                    Q(eic="", directory_matched_at__isnull=True, directory_edition_ref="")
                    | (~Q(eic="") & Q(directory_matched_at__isnull=False))
                ),
                name="meterrequest_identity_chk",
            ),
        )


class MeterSend(models.Model):
    request = models.ForeignKey(MeterRequest, on_delete=models.PROTECT)
    sequence = models.PositiveIntegerField()
    call_kind = models.CharField(max_length=30, choices=MeterSendCall)
    page_number = models.PositiveIntegerField(null=True)
    page_size = models.PositiveIntegerField(null=True)
    started_at = models.DateTimeField()

    class Meta:
        constraints = (
            choices_check("call_kind", MeterSendCall),
            models.UniqueConstraint(
                fields=("request", "sequence"), name="metersend_request_sequence_uniq"
            ),
            models.UniqueConstraint(
                fields=("request", "call_kind", "page_number"),
                condition=Q(page_number__isnull=False),
                name="metersend_request_page_uniq",
            ),
            models.CheckConstraint(
                condition=Q(sequence__gt=0)
                & (
                    Q(
                        call_kind=MeterSendCall.SIGN_IN,
                        page_number__isnull=True,
                        page_size__isnull=True,
                    )
                    | (
                        ~Q(call_kind=MeterSendCall.SIGN_IN)
                        & Q(page_number__isnull=False, page_number__gt=0)
                        & (Q(page_size__isnull=True) | Q(page_size__gt=0))
                    )
                ),
                name="metersend_page_chk",
            ),
        )


class MeterEdition(_MeterPeriodFields):
    edition_key = models.CharField(max_length=160)
    supplied_revision = models.CharField(max_length=150, blank=True, default="")
    content_sha256 = models.CharField(max_length=64)
    energy_unit = models.CharField(
        max_length=8, choices=MeterEnergyUnit, default=MeterEnergyUnit.MWH
    )
    readings = models.JSONField()
    raw_items = models.JSONField()
    expected_hours = models.PositiveIntegerField()
    reported_hours = models.PositiveIntegerField()
    period_complete = models.BooleanField()
    day_completeness = models.JSONField()
    first_acquired_at = models.DateTimeField()

    class Meta:
        constraints = (
            *_MeterPeriodFields.Meta.constraints,
            choices_check("energy_unit", MeterEnergyUnit),
            models.CheckConstraint(
                condition=Q(content_sha256__regex=SHA256)
                & (
                    Q(supplied_revision="", edition_key=Concat(Value("content:"), "content_sha256"))
                    | (
                        ~Q(supplied_revision="")
                        & Q(edition_key=Concat(Value("supplied:"), "supplied_revision"))
                    )
                ),
                name="meteredition_key_chk",
            ),
            models.CheckConstraint(
                condition=Q(expected_hours__gt=0, reported_hours__lte=F("expected_hours"))
                & (Q(period_complete=False) | Q(reported_hours=F("expected_hours"))),
                name="meteredition_coverage_chk",
            ),
            models.UniqueConstraint(
                fields=(
                    "provider",
                    "product",
                    "market_zone",
                    "provider_identifier",
                    "period_start",
                    "period_end",
                    "normalization_contract",
                    "edition_key",
                ),
                name="meteredition_natural_key_uniq",
            ),
        )
        indexes = (
            models.Index(
                fields=(
                    "provider",
                    "product",
                    "market_zone",
                    "provider_identifier",
                    "period_start",
                    "period_end",
                ),
                name="meteredition_period_idx",
            ),
        )


QUARANTINE = (MeterReceiptOutcome.CONFLICT, MeterReceiptOutcome.DESTRUCTIVE)


class MeterReceipt(models.Model):
    request = models.OneToOneField(MeterRequest, on_delete=models.PROTECT, related_name="receipt")
    outcome = models.CharField(max_length=32, choices=MeterReceiptOutcome)
    edition = models.ForeignKey(
        MeterEdition, on_delete=models.PROTECT, null=True, related_name="receipts"
    )
    conflicting_edition = models.ForeignKey(
        MeterEdition, on_delete=models.PROTECT, null=True, related_name="+"
    )
    acquired_at = models.DateTimeField()
    recorded_at = models.DateTimeField()
    http_status = models.PositiveSmallIntegerField(null=True)
    call_name = models.CharField(max_length=20, choices=MarketCall, blank=True, default="")
    call_status = models.CharField(max_length=12, blank=True, default="")
    retryable = models.BooleanField(default=False)
    error_code = models.CharField(max_length=64, blank=True, default="")
    retry_after_seconds = models.PositiveBigIntegerField(null=True)
    pages = models.JSONField(default=list)
    page_count = models.PositiveIntegerField(default=0)
    total_bytes = models.PositiveBigIntegerField(default=0)
    received_item_count = models.PositiveIntegerField(default=0)
    pages_sha256 = models.CharField(max_length=64, blank=True, default="")
    supplied_revision = models.CharField(max_length=150, blank=True, default="")
    candidate_content_sha256 = models.CharField(max_length=64, blank=True, default="")
    candidate_readings = models.JSONField(null=True)
    candidate_raw_items = models.JSONField(null=True)
    quarantine_reason = models.CharField(max_length=64, blank=True, default="")

    class Meta:
        constraints = (
            choices_check("outcome", MeterReceiptOutcome),
            choices_check("call_name", MarketCall, blank=True),
            models.UniqueConstraint(fields=("id", "edition"), name="meterreceipt_id_edition_uniq"),
            models.CheckConstraint(
                condition=Q(call_status__regex=CALL_STATUS_PATTERN)
                & (Q(call_status="", call_name="") | (~Q(call_status="") & ~Q(call_name=""))),
                name="meterreceipt_call_chk",
            ),
            models.CheckConstraint(
                condition=Q(outcome=MeterReceiptOutcome.ADMITTED, edition__isnull=False)
                | (~Q(outcome=MeterReceiptOutcome.ADMITTED) & Q(edition__isnull=True)),
                name="meterreceipt_edition_chk",
            ),
            models.CheckConstraint(
                condition=(
                    Q(
                        outcome__in=QUARANTINE,
                        conflicting_edition__isnull=False,
                        candidate_readings__isnull=False,
                        candidate_raw_items__isnull=False,
                        candidate_content_sha256__regex=SHA256,
                    )
                    & ~Q(quarantine_reason="")
                )
                | (
                    ~Q(outcome__in=QUARANTINE)
                    & Q(
                        conflicting_edition__isnull=True,
                        candidate_readings__isnull=True,
                        candidate_raw_items__isnull=True,
                        candidate_content_sha256="",
                        quarantine_reason="",
                    )
                ),
                name="meterreceipt_candidate_chk",
            ),
        )


class MeterPublication(models.Model):
    edition = models.OneToOneField(
        MeterEdition, on_delete=models.PROTECT, related_name="publication"
    )
    receipt = models.ForeignKey(MeterReceipt, on_delete=models.PROTECT)
    available_at = models.DateTimeField()


class MeterWithdrawal(models.Model):
    edition = models.ForeignKey(MeterEdition, on_delete=models.PROTECT, related_name="withdrawals")
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    notice_reference = models.CharField(max_length=256)
    notice_sha256 = models.CharField(max_length=64)
    reason = models.CharField(max_length=512)
    effective_at = models.DateTimeField()
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )

    @classmethod
    def by_publication(
        cls, publications: Iterable[int], cutoff: datetime, pinned_ids: list[int] | None = None
    ) -> dict[int, list[MeterWithdrawal]]:
        notices = cls.objects.filter(edition__publication__pk__in=publications)
        notices = (
            notices.filter(effective_at__lte=cutoff)
            if pinned_ids is None
            else notices.filter(pk__in=pinned_ids)
        )
        grouped: dict[int, list[MeterWithdrawal]] = {}
        for notice in notices.select_related("edition__publication").defer(
            "edition__readings", "edition__raw_items"
        ):
            grouped.setdefault(notice.edition.publication.pk, []).append(notice)
        return grouped

    def overlaps_day(self, day: date) -> bool:
        zone = ZoneInfo("Europe/Istanbul")
        return (
            self.starts_at.astimezone(zone).date()
            <= day
            <= (self.ends_at - timedelta(microseconds=1)).astimezone(zone).date()
        )

    def overlaps(self, start: datetime, end: datetime) -> bool:
        return self.starts_at < end and self.ends_at > start

    class Meta:
        constraints = (
            models.CheckConstraint(
                condition=Q(ends_at__gt=F("starts_at"), notice_sha256__regex=SHA256)
                & ~Q(reason="")
                & ~Q(notice_reference=""),
                name="meterwithdrawal_notice_chk",
            ),
            models.UniqueConstraint(
                fields=("edition", "starts_at", "ends_at", "notice_reference", "notice_sha256"),
                name="meterwithdrawal_idempotent_uniq",
            ),
        )
        indexes = (
            models.Index(fields=("edition", "effective_at"), name="meterwithdrawal_ed_eff_idx"),
        )


class EpiasCollectionJob(models.Model):
    subscription = models.ForeignKey(MeterSubscription, null=True, on_delete=models.PROTECT)
    requirement = models.ForeignKey(MeterRequirement, null=True, on_delete=models.PROTECT)
    receipt = models.ForeignKey(MeterReceipt, null=True, on_delete=models.PROTECT, related_name="+")
    active_meter_request = models.ForeignKey(
        MeterRequest, null=True, on_delete=models.PROTECT, db_index=False
    )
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
            dispatched_at=None,
        )

    class Meta:
        constraints = (
            *refusal_constraints(),
            models.UniqueConstraint(
                fields=("subscription", "connection_revision", "configuration", "requirement"),
                condition=Q(subscription__isnull=False, requirement__isnull=False),
                name="%(class)s_projection_uniq",
            ),
            models.UniqueConstraint(
                fields=("subscription", "connection_revision", "configuration", "receipt"),
                condition=Q(
                    subscription__isnull=False,
                    requirement__isnull=True,
                    receipt__isnull=False,
                ),
                name="%(class)s_receipt_uniq",
            ),
            models.UniqueConstraint(
                fields=(
                    "connection",
                    "connection_revision",
                    "configuration",
                    "source_kind",
                    "target_date",
                    "scheduled_for",
                ),
                condition=Q(subscription__isnull=True) & ~Q(status=EpiasJobStatus.SUPERSEDED),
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
            models.CheckConstraint(
                condition=Q(status=EpiasJobStatus.RUNNING) | Q(active_meter_request__isnull=True),
                name="epiascollectionjob_active_req_chk",
            ),
        )
        indexes = (
            models.Index(fields=("status", "available_at"), name="%(class)s_due_idx"),
            models.Index(
                fields=("active_meter_request",),
                condition=Q(active_meter_request__isnull=False),
                name="epiascollectionjob_req_idx",
            ),
        )


class EpiasSnapshot(models.Model):
    meter_publication = models.ForeignKey(
        MeterPublication, null=True, on_delete=models.PROTECT, db_index=False
    )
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
            models.Index(fields=("meter_publication",), name="epiassnapshot_pub_idx"),
            models.Index(
                fields=("connection", "target_date", "available_at"),
                name="%(class)s_connection_idx",
            ),
        )


# Must agree with decode_provider_reading on which stored row is a reading.
READING_ROWS = "$[*] ? (@.total_mwh != null && !(@.reported == false))"


def carries_reading() -> Q:
    return Q(JsonPathExists("readings", Value(READING_ROWS)))


def carries_hours(least: int) -> Q:
    return Q(GreaterThanOrEqual(JsonPathCount("readings", Value(READING_ROWS)), least))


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
    last_error = models.CharField(
        max_length=40,
        choices=[
            *EpiasJobError.choices,
            (UNIT_NOT_LISTED, gettext_lazy("Unit absent from catalogue")),
        ],
        blank=True,
        default="",
    )
    last_call = models.CharField(
        max_length=20, choices=OfficialScheduleCall, blank=True, default="", db_default=""
    )
    last_call_status = models.CharField(max_length=12, blank=True, default="", db_default="")
    attempts = models.PositiveSmallIntegerField(default=0)
    automatic_returns = models.PositiveSmallIntegerField(default=0)
    repair_requested_at = models.DateTimeField(null=True)
    capacity_refused_at = models.DateTimeField(null=True)
    capacity_refused_configuration = models.ForeignKey(
        "plants.PlantConfiguration", null=True, on_delete=models.PROTECT, related_name="+"
    )
    capacity_refused_capacity = models.ForeignKey(
        "plants.PlantCapacity", null=True, on_delete=models.PROTECT, related_name="+"
    )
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
            models.CheckConstraint(
                condition=Q(last_error__in=("", *EpiasJobError.values, UNIT_NOT_LISTED)),
                name="%(class)s_last_error_chk",
            ),
            *refusal_constraints(OfficialScheduleCall),
            models.CheckConstraint(
                condition=Q(
                    capacity_refused_at__isnull=True,
                    capacity_refused_configuration__isnull=True,
                    capacity_refused_capacity__isnull=True,
                )
                | Q(
                    capacity_refused_at__isnull=False,
                    capacity_refused_configuration__isnull=False,
                    capacity_refused_capacity__isnull=False,
                ),
                name="officialschedulejob_capacity_chk",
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
