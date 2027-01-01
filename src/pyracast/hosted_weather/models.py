from datetime import date
from decimal import Decimal
from typing import ClassVar

from django.conf import settings
from django.contrib.postgres.constraints import ExclusionConstraint
from django.contrib.postgres.fields import (
    ArrayField,
    DateRangeField,
    DateTimeRangeField,
    RangeBoundary,
    RangeOperators,
)
from django.db import models
from django.db.models.functions import Cast, Mod
from django.db.models.lookups import Exact, IContains
from django.utils.timezone import now
from django.utils.translation import gettext_lazy as _

from pyracast.db import choices_check, json_shape, lease_check
from pyracast.openmeteo.access import Mode, Road
from pyracast.openmeteo.client import RefusalReasonClass
from pyracast.openmeteo.series import Model

from .contracts import VALUE_ARRAYS
from .plan import KINDS, LEAD_DAYS

RUN_UNIQUE = "hostedrun_point_model_kind_hour_mode_version_uniq"


def _utc_aligned(field: str, seconds: int) -> models.Q:
    decimal = models.DecimalField(max_digits=24, decimal_places=6)
    epoch = models.Func(field, template="EXTRACT(EPOCH FROM %(expressions)s)", output_field=decimal)
    return models.Q(Exact(Mod(epoch, seconds, output_field=decimal), 0))


def _hour_array(field: str) -> models.CheckConstraint:
    return models.CheckConstraint(
        condition=models.Q(
            Exact(
                models.Func(field, function="cardinality", output_field=models.IntegerField()),
                models.F("hour_count"),
            ),
            Exact(
                models.Func(field, function="array_ndims", output_field=models.IntegerField()), 1
            ),
            Exact(
                models.Func(
                    field,
                    models.Value(1),
                    function="array_lower",
                    output_field=models.IntegerField(),
                ),
                1,
            ),
        ),
        name=f"%(class)s_{field}_chk",
    )


class HostedRun(models.Model):
    id = models.BigAutoField(primary_key=True, db_comment="Stored hosted weather row identifier.")
    model = models.CharField(
        max_length=30,
        choices=[(model.value, model.value) for model in Model],
        db_comment="Open-Meteo model identifier.",
    )
    kind = models.CharField(
        max_length=10,
        choices=[(kind, kind) for kind in KINDS],
        db_comment="Named run or fixed lead in hours.",
    )
    run_time = models.DateTimeField(
        null=True, db_comment="Named run initialization in UTC, null for fixed leads."
    )
    first_hour = models.DateTimeField(db_comment="Start of the first stored hour in UTC.")
    hour_count = models.PositiveSmallIntegerField(
        db_comment="Number of consecutive hourly values per array."
    )
    latitude = models.DecimalField(
        max_digits=5, decimal_places=2, db_comment="Requested latitude in decimal degrees."
    )
    longitude = models.DecimalField(
        max_digits=5, decimal_places=2, db_comment="Requested longitude in decimal degrees."
    )
    mode = models.CharField(
        max_length=4,
        choices=[(mode.value, mode.value) for mode in Mode],
        db_comment="Paid or free Open-Meteo access.",
    )
    cell_latitude = models.FloatField(db_comment="Provider grid-cell latitude in decimal degrees.")
    cell_longitude = models.FloatField(
        db_comment="Provider grid-cell longitude in decimal degrees."
    )
    elevation_m = models.FloatField(db_comment="Provider elevation in metres.")
    ghi = ArrayField(
        models.FloatField(null=True), db_comment="Hourly mean global horizontal irradiance in W/m²."
    )
    dni = ArrayField(
        models.FloatField(null=True), db_comment="Hourly mean direct normal irradiance in W/m²."
    )
    dhi = ArrayField(
        models.FloatField(null=True),
        db_comment="Hourly mean diffuse horizontal irradiance in W/m².",
    )
    temperature_2m = ArrayField(
        models.FloatField(null=True), db_comment="Hour-end air temperature at 2 m in °C."
    )
    wind_speed_10m = ArrayField(
        models.FloatField(null=True), db_comment="Hour-end wind speed at 10 m in m/s."
    )
    request = models.JSONField(db_comment="Credential-free request details and call weight.")
    fetched_at = models.DateTimeField(db_comment="UTC time recorded for the provider request.")
    sha256 = models.CharField(
        max_length=64, db_comment="Hex SHA-256 of the canonical weather values and series key."
    )
    version = models.PositiveSmallIntegerField(
        default=1, db_comment="Acquisition version in order of storage, starting at one."
    )

    class Meta:
        indexes: ClassVar[list[models.Index]] = [
            models.Index(
                fields=("latitude", "longitude", "mode", "first_hour"),
                name="hostedrun_point_mode_hour_idx",
            )
        ]
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.UniqueConstraint(
                fields=("latitude", "longitude", "model", "kind", "first_hour", "mode", "version"),
                name=RUN_UNIQUE,
            ),
            models.CheckConstraint(
                condition=models.Q(version__gte=1)
                & (models.Q(kind="single_run") | models.Q(version=1)),
                name="%(class)s_version_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(model__in=[model.value for model in Model]),
                name="%(class)s_model_chk",
            ),
            models.CheckConstraint(condition=models.Q(kind__in=KINDS), name="%(class)s_kind_chk"),
            models.CheckConstraint(
                condition=models.Q(mode__in=[mode.value for mode in Mode]),
                name="%(class)s_mode_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(latitude__range=(-90, 90)), name="%(class)s_latitude_chk"
            ),
            models.CheckConstraint(
                condition=models.Q(longitude__range=(-180, 180)), name="%(class)s_longitude_chk"
            ),
            models.CheckConstraint(
                condition=models.Q(
                    kind="single_run",
                    run_time__isnull=False,
                    first_hour=models.F("run_time"),
                    hour_count=72,
                )
                | models.Q(kind__in=tuple(LEAD_DAYS), run_time__isnull=True, hour_count=24),
                name="%(class)s_shape_chk",
            ),
            models.CheckConstraint(
                condition=(models.Q(kind="single_run") & _utc_aligned("first_hour", 21_600))
                | (~models.Q(kind="single_run") & _utc_aligned("first_hour", 86_400)),
                name="%(class)s_cycle_chk",
            ),
            *(_hour_array(field) for field in VALUE_ARRAYS),
            models.CheckConstraint(
                condition=~models.Q(IContains(Cast("request", models.TextField()), "apikey")),
                name="%(class)s_request_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(sha256__regex=r"^[0-9a-f]{64}$"), name="%(class)s_sha256_chk"
            ),
        ]


def _digest_check(field: str) -> models.CheckConstraint:
    return models.CheckConstraint(
        condition=models.Q(**{f"{field}__regex": r"^[0-9a-f]{64}$"}),
        name=f"%(class)s_{field}_chk",
    )


class HostedRunEvidence(models.Model):
    run = models.OneToOneField(
        HostedRun, primary_key=True, on_delete=models.DO_NOTHING, related_name="evidence"
    )
    contract_version = models.PositiveSmallIntegerField()
    contract_sha256 = models.CharField(max_length=64, db_index=True)
    contract = models.JSONField()
    domain_evidence = models.JSONField()
    provenance_sha256 = models.CharField(max_length=64)
    received_at = models.DateTimeField(null=True)
    legacy = models.BooleanField(default=False)
    ghi_mask = models.CharField(max_length=18)
    dni_mask = models.CharField(max_length=18)
    dhi_mask = models.CharField(max_length=18)
    temperature_2m_mask = models.CharField(max_length=18)
    wind_speed_10m_mask = models.CharField(max_length=18)

    class Meta:
        constraints: ClassVar[list[models.BaseConstraint]] = [
            _digest_check("contract_sha256"),
            _digest_check("provenance_sha256"),
            models.CheckConstraint(
                condition=models.Q(contract_version__gte=1), name="%(class)s_version_chk"
            ),
            models.CheckConstraint(
                condition=models.Q(legacy=True, received_at__isnull=True)
                | models.Q(legacy=False, received_at__isnull=False),
                name="%(class)s_receipt_chk",
            ),
            *(
                models.CheckConstraint(
                    condition=~models.Q(IContains(Cast(field, models.TextField()), "apikey")),
                    name=f"%(class)s_{field}_chk",
                )
                for field in ("contract", "domain_evidence")
            ),
            *(
                models.CheckConstraint(
                    condition=models.Q(**{f"{field}_mask__regex": r"^([0-9a-f]{6}|[0-9a-f]{18})$"}),
                    name=f"%(class)s_{field}_mask_chk",
                )
                for field in VALUE_ARRAYS
            ),
        ]


class HostedRunAvailability(models.Model):
    run = models.OneToOneField(
        HostedRun, primary_key=True, on_delete=models.DO_NOTHING, related_name="availability"
    )
    available_at = models.DateTimeField(db_index=True)


class WeatherGridDispositionReason(models.TextChoices):
    PROVIDER_GRID_UPDATE = "provider_grid_update", _("Provider grid or elevation update reviewed")
    HISTORY_CHECKED = "history_checked", _("Series history checked; continuing")
    CAUSE_UNKNOWN = "cause_unknown", _("Cause unknown; reviewed")


class WeatherGridChange(models.Model):
    before = models.ForeignKey(
        HostedRunEvidence, on_delete=models.PROTECT, related_name="grid_changes_before"
    )
    after = models.ForeignKey(
        HostedRunEvidence, on_delete=models.PROTECT, related_name="grid_changes_after"
    )
    detected_at = models.DateTimeField()

    class Meta:
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.UniqueConstraint(fields=("before", "after"), name="weathergridchange_pair_uniq"),
            models.CheckConstraint(
                condition=~models.Q(before=models.F("after")), name="weathergridchange_distinct_chk"
            ),
        ]
        indexes: ClassVar[list[models.Index]] = [
            models.Index(fields=("-detected_at", "-id"), name="weathergridchange_det_idx")
        ]


class WeatherGridDisposition(models.Model):
    change = models.OneToOneField(
        WeatherGridChange, primary_key=True, on_delete=models.PROTECT, related_name="disposition"
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="weather_grid_dispositions"
    )
    reason = models.CharField(max_length=32, choices=WeatherGridDispositionReason.choices)
    reviewed_at = models.DateTimeField()

    class Meta:
        constraints: ClassVar[list[models.BaseConstraint]] = [
            choices_check("reason", WeatherGridDispositionReason)
        ]
        indexes: ClassVar[list[models.Index]] = [
            models.Index(fields=("reviewed_at",), name="weathergriddisposition_at_idx")
        ]


SUBSCRIPTION_MONTHLY_CALLS = 5_000_000
# Reserve one fifth for morning forecasts, stop checks and same-day reads.
OPERATIONS_RESERVE = SUBSCRIPTION_MONTHLY_CALLS // 5
HISTORY_MAX_MONTHLY_CALLS = min(1_000_000, SUBSCRIPTION_MONTHLY_CALLS - OPERATIONS_RESERVE)


def monthly_history_limit(configured: int) -> int:
    return min(configured, HISTORY_MAX_MONTHLY_CALLS)


DEFAULT_HISTORY_POINT_ENTRY_CALLS = 2_500
DEFAULT_HISTORY_MONTHLY_CALLS = monthly_history_limit(10_000)
HISTORY_NO_DATA_THRESHOLD = 20
DEFAULT_HISTORY_POINT_REPAIR_CALLS = 500


class SatelliteLightDay(models.Model):
    """One UTC day of the light that satellites saw at a weather point, shared by its plants."""

    latitude = models.DecimalField(max_digits=5, decimal_places=2)
    longitude = models.DecimalField(max_digits=5, decimal_places=2)
    utc_date = models.DateField()
    # Satellite product to the mean W/m2 of its 24 hours, null where it gave no possible value.
    ghi_wm2 = models.JSONField()
    cell_latitude = models.FloatField()
    cell_longitude = models.FloatField()
    request = models.JSONField()
    fetched_at = models.DateTimeField()

    class Meta:
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.UniqueConstraint(
                fields=("latitude", "longitude", "utc_date"), name="%(class)s_point_day_uniq"
            ),
            models.CheckConstraint(
                condition=models.Q(latitude__range=(-90, 90), longitude__range=(-180, 180)),
                name="%(class)s_point_chk",
            ),
        ]
        indexes: ClassVar[list[models.Index]] = [
            models.Index(fields=("utc_date",), name="satellitelightday_date_idx")
        ]


class WeatherFeedStatus(models.TextChoices):
    ACTIVE = "active"
    COLLECTING = "collecting"
    STOPPED = "stopped"


class ChargeBucket(models.TextChoices):
    ENTRY = "entry"
    FORWARD = "forward"
    REPAIR = "repair"


class WeatherHistoryStop(models.TextChoices):
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    REQUEST_REFUSED = "request_refused"
    UNREADABLE_RESPONSE = "unreadable_response"
    PROVIDER_RUN_EMPTY = "provider_run_empty"
    PROCESSING_FAILED = "processing_failed"


class WeatherPoint(models.Model):
    latitude = models.DecimalField(max_digits=5, decimal_places=2)
    longitude = models.DecimalField(max_digits=5, decimal_places=2)
    mode = models.CharField(max_length=4, choices=[(mode.value, mode.value) for mode in Mode])

    class Meta:
        abstract = True
        constraints: ClassVar[tuple[models.BaseConstraint, ...]] = (
            models.CheckConstraint(
                condition=models.Q(mode__in=[mode.value for mode in Mode]),
                name="%(class)s_mode_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(latitude__range=(-90, 90), longitude__range=(-180, 180)),
                name="%(class)s_point_chk",
            ),
        )


POINT_FIELDS = ("latitude", "longitude", "mode")


class WeatherExtensionStatus(models.TextChoices):
    ACTIVE = "active"
    STOPPED = "stopped"


class WeatherPointSpend(WeatherPoint):
    extension_revision = models.PositiveBigIntegerField(default=0)
    extension_status = models.CharField(
        max_length=10, choices=WeatherExtensionStatus, default=WeatherExtensionStatus.ACTIVE
    )
    extension_stop_reason = models.CharField(
        max_length=24, choices=WeatherHistoryStop, blank=True, default=""
    )
    extension_stop_generation = models.PositiveBigIntegerField(default=0)
    extension_stopped_at = models.DateTimeField(null=True)
    extension_failures = models.PositiveSmallIntegerField(default=0)
    extension_no_data_count = models.PositiveSmallIntegerField(default=0)
    extension_next_trial_at = models.DateTimeField(null=True)
    extension_next_attempt_at = models.DateTimeField(null=True)
    extension_next_work_at = models.DateTimeField(null=True)
    extension_last_served_at = models.DateTimeField(null=True)
    extension_limit_reached = models.BooleanField(default=False)
    extension_monthly_blocked_month = models.DateField(null=True)
    extension_repair_limit_month = models.DateField(null=True)
    extension_complete_at = models.DateTimeField(null=True)
    # The same where that was written by a release that asks for all that the days since 1 January
    # 2026 read; an earlier one leaves this as it was.
    extension_whole_at = models.DateTimeField(null=True)
    entry_calls = models.PositiveIntegerField(default=0)

    class Meta(WeatherPoint.Meta):
        indexes = (
            models.Index(
                fields=("mode", "extension_status", "extension_next_work_at"),
                name="weatherpointspend_ext_idx",
            ),
        )
        constraints = (
            choices_check("extension_status", WeatherExtensionStatus),
            choices_check("extension_stop_reason", WeatherHistoryStop, blank=True),
            models.CheckConstraint(
                condition=models.Q(
                    extension_status="active",
                    extension_stop_reason="",
                    extension_stopped_at__isnull=True,
                )
                | (
                    models.Q(
                        extension_status="stopped",
                        extension_stop_generation__gte=1,
                        extension_stopped_at__isnull=False,
                        extension_next_work_at__isnull=True,
                    )
                    & ~models.Q(extension_stop_reason="")
                ),
                name="%(class)s_ext_stop_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    extension_no_data_count__lt=HISTORY_NO_DATA_THRESHOLD,
                    extension_next_trial_at__isnull=True,
                )
                | models.Q(
                    extension_no_data_count=HISTORY_NO_DATA_THRESHOLD,
                    extension_next_trial_at__isnull=False,
                ),
                name="%(class)s_ext_trial_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(extension_monthly_blocked_month__day=1),
                name="%(class)s_ext_mon_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(extension_repair_limit_month__day=1),
                name="%(class)s_ext_rep_mon_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(extension_complete_at__isnull=True)
                | models.Q(extension_revision__gte=1),
                name="%(class)s_ext_done_chk",
            ),
            *WeatherPoint.Meta.constraints,
            models.UniqueConstraint(fields=POINT_FIELDS, name="%(class)s_key_uniq"),
        )


class WeatherPointRepairAllowance(WeatherPoint):
    month = models.DateField()
    calls = models.PositiveIntegerField(default=0)

    class Meta(WeatherPoint.Meta):
        constraints = (
            *WeatherPoint.Meta.constraints,
            models.UniqueConstraint(fields=(*POINT_FIELDS, "month"), name="%(class)s_key_uniq"),
            models.CheckConstraint(condition=models.Q(month__day=1), name="%(class)s_month_chk"),
        )


class WeatherFeed(WeatherPoint):
    contract_sha256 = models.CharField(max_length=64)
    timezone = models.CharField(max_length=64)
    opened_at = models.DateTimeField()
    entry_first_day = models.DateField()
    entry_until_day = models.DateField()
    recent_entry_complete_at = models.DateTimeField(null=True)
    entry_complete_at = models.DateTimeField(null=True)
    entry_remaining_items = models.PositiveIntegerField(null=True)
    pending_attempt_is_extension = models.BooleanField(default=False)
    forward_cursor = models.DateTimeField()
    next_work_at = models.DateTimeField(null=True)
    next_work_tier = models.PositiveSmallIntegerField(null=True)
    entry_limit_reached = models.BooleanField(default=False)
    repair_limit_month = models.DateField(null=True)
    stop_generation = models.PositiveBigIntegerField(default=0)
    stopped_at = models.DateTimeField(null=True)
    last_served_at = models.DateTimeField(null=True)
    pending_attempt_bucket = models.CharField(
        max_length=7, choices=ChargeBucket, blank=True, default=""
    )
    pending_attempt_token = models.UUIDField(null=True)
    pending_attempt_trial = models.BooleanField(default=False)
    pending_attempt_recheck = models.BooleanField(default=False)
    pending_attempt_prev_trial_at = models.DateTimeField(null=True)
    status = models.CharField(
        max_length=10, choices=WeatherFeedStatus, default=WeatherFeedStatus.ACTIVE
    )
    stop_reason = models.CharField(
        max_length=24, choices=WeatherHistoryStop, blank=True, default=""
    )
    failures = models.PositiveSmallIntegerField(default=0)
    no_data_count = models.PositiveSmallIntegerField(default=0)
    next_trial_at = models.DateTimeField(null=True)
    next_attempt_at = models.DateTimeField(null=True)
    dispatched_at = models.DateTimeField(null=True)
    lease_token = models.UUIDField(null=True)
    lease_expires_at = models.DateTimeField(null=True)
    attempts = models.PositiveIntegerField(default=0)

    class Meta(WeatherPoint.Meta):
        indexes = (
            models.Index(
                fields=("mode", "contract_sha256", "status", "next_work_at"),
                name="weatherfeed_sched_idx",
            ),
        )
        constraints = (
            *WeatherPoint.Meta.constraints,
            models.UniqueConstraint(
                fields=(*POINT_FIELDS, "contract_sha256"), name="%(class)s_point_contract_uniq"
            ),
            _digest_check("contract_sha256"),
            models.CheckConstraint(
                condition=models.Q(entry_complete_at__isnull=True)
                | models.Q(entry_remaining_items=0),
                name="%(class)s_entry_rem_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(pending_attempt_is_extension=False)
                | models.Q(pending_attempt_bucket__in=(ChargeBucket.ENTRY, ChargeBucket.REPAIR)),
                name="%(class)s_ext_bucket_chk",
            ),
            choices_check("pending_attempt_bucket", ChargeBucket, blank=True),
            models.CheckConstraint(
                condition=models.Q(
                    pending_attempt_token__isnull=True,
                    pending_attempt_bucket="",
                    pending_attempt_is_extension=False,
                    pending_attempt_trial=False,
                    pending_attempt_recheck=False,
                    pending_attempt_prev_trial_at__isnull=True,
                )
                | (
                    models.Q(pending_attempt_token__isnull=False)
                    & ~models.Q(pending_attempt_bucket="")
                ),
                name="%(class)s_pending_attempt_chk",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        status="stopped",
                        stopped_at__isnull=False,
                        stop_generation__gte=1,
                        next_work_at__isnull=True,
                    )
                    & ~models.Q(stop_reason="")
                )
                | (~models.Q(status="stopped") & models.Q(stop_reason="", stopped_at__isnull=True)),
                name="%(class)s_stop_state_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(entry_until_day__gt=models.F("entry_first_day")),
                name="%(class)s_entry_span_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(entry_complete_at__isnull=True)
                | models.Q(recent_entry_complete_at__isnull=False),
                name="%(class)s_recent_entry_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(next_work_at__isnull=True, next_work_tier__isnull=True)
                | models.Q(
                    next_work_at__isnull=False,
                    next_work_tier__isnull=False,
                    next_work_tier__in=(0, 1),
                ),
                name="%(class)s_next_work_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(repair_limit_month__isnull=True)
                | models.Q(repair_limit_month__day=1),
                name="%(class)s_repair_month_chk",
            ),
            choices_check("status", WeatherFeedStatus),
            choices_check("stop_reason", WeatherHistoryStop, blank=True),
            lease_check((WeatherFeedStatus.COLLECTING,)),
            models.CheckConstraint(
                condition=models.Q(
                    no_data_count__range=(0, HISTORY_NO_DATA_THRESHOLD - 1),
                    next_trial_at__isnull=True,
                )
                | models.Q(no_data_count=HISTORY_NO_DATA_THRESHOLD, next_trial_at__isnull=False),
                name="%(class)s_trial_chk",
            ),
        )


class WithdrawalReplacementState(models.TextChoices):
    REPAIR_QUEUED = "repair_queued"
    COVERED = "covered_by_other_version"
    FIXED = "explicit_gap_fixed_lead"
    ARCHIVE = "explicit_gap_archive_boundary"
    NO_FEED = "explicit_gap_no_feed"


class HostedRunWithdrawal(models.Model):
    run = models.OneToOneField(
        HostedRun, primary_key=True, on_delete=models.PROTECT, related_name="withdrawal"
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="hosted_run_withdrawals"
    )
    withdrawn_at = models.DateTimeField(db_index=True)
    reason = models.CharField(max_length=500)
    replacement_state = models.CharField(max_length=32, choices=WithdrawalReplacementState)

    class Meta:
        constraints = (
            choices_check("replacement_state", WithdrawalReplacementState),
            models.CheckConstraint(
                condition=~models.Q(reason__regex=r"^\s*$"), name="hostedrunwithdrawal_reason_chk"
            ),
        )


class RecheckCause(models.TextChoices):
    WITHDRAWN_REPAIR = "withdrawn_repair"
    MATURE_CONFIRMED_ABSENCE = "mature_confirmed_absence"
    MATURE_UNUSABLE_STORED = "mature_unusable_stored"
    YOUNG_DEFERRAL = "young_deferral"
    # Also a span with bad answers: `last_validated_outcome` tells which.
    LEGACY_AMBIGUOUS_RECHECK = "legacy_ambiguous_recheck"


class AttemptOutcome(models.TextChoices):
    WITHDRAWN_REPEAT = "withdrawn_repeat"
    STORED_USABLE = "stored_usable"
    STORED_UNUSABLE = "stored_unusable"
    REUSED_EQUAL = "reused_equal"
    SLOT_BLOCKED = "slot_blocked"
    WITHHELD_CONFLICT = "withheld_conflict"
    FIXED_CONFLICT_RETAINED = "fixed_conflict_retained"
    EXPLICIT_EMPTY = "explicit_empty"
    VERIFIED_ABSENCE = "verified_absence"
    UNSUPPORTED_REQUEST = "unsupported_request"
    MALFORMED_RESPONSE = "malformed_response"
    ACCESS_REFUSED = "access_refused"
    AUTHENTICATION_FAILED = "authentication_failed"
    QUOTA_EXCEEDED = "quota_exceeded"
    UNKNOWN_DENIAL = "unknown_denial"
    RATE_LIMITED = "rate_limited"
    TRANSIENT_FAILURE = "transient_failure"


class AttemptBuyer(models.TextChoices):
    HISTORY = "history"
    MORNING = "morning"


class AttemptPurpose(models.TextChoices):
    INITIAL = "initial"
    REPAIR = "repair"
    RECHECK = "recheck"
    FALLBACK = "fallback"


class AttemptStatus(models.TextChoices):
    RESERVED = "reserved"
    ARMED = "armed"
    EXPIRED_IN_FLIGHT = "expired_in_flight"
    SETTLED = "settled"
    CANCELLED_UNSENT = "cancelled_unsent"
    ABANDONED_UNSENT = "abandoned_unsent"


class ConflictKind(models.TextChoices):
    UNORDERED_NAMED_CONFLICT = "unordered_named_conflict"
    FIXED_SLOT_CONFLICT = "fixed_slot_conflict"


class QualityDecision(models.TextChoices):
    WITHDRAWN_REPEAT = "withdrawn_repeat"
    ADMITTED = "admitted"
    REUSED_EQUAL = "reused_equal"
    STRICT_COVERAGE_GAIN = "strict_coverage_gain"
    WITHHELD_CONFLICT = "withheld_conflict"
    FIXED_CONFLICT_RETAINED = "fixed_conflict_retained"
    SLOT_BLOCKED = "slot_blocked"


ACTIVE_CLAIMS = (AttemptStatus.RESERVED, AttemptStatus.ARMED)
UNSENT = (AttemptStatus.CANCELLED_UNSENT, AttemptStatus.ABANDONED_UNSENT)


class HostedRunRecheck(models.Model):
    contract_sha256 = models.CharField(max_length=64)
    latitude = models.DecimalField(max_digits=5, decimal_places=2)
    longitude = models.DecimalField(max_digits=5, decimal_places=2)
    mode = models.CharField(max_length=4, choices=[(mode.value, mode.value) for mode in Mode])
    model = models.CharField(max_length=30, choices=[(model.value, model.value) for model in Model])
    kind = models.CharField(max_length=10, choices=[(kind, kind) for kind in KINDS])
    first_hour = models.DateTimeField()
    recorded_at = models.DateTimeField(null=True)
    cause = models.CharField(max_length=28, choices=RecheckCause, blank=True, default="")
    due_at = models.DateTimeField(null=True)
    retry_after_until = models.DateTimeField(null=True)
    recovery_observed_at = models.DateTimeField(null=True)
    last_confirmed_fetched_at = models.DateTimeField(null=True)
    last_validated_generation = models.PositiveIntegerField(default=0)
    last_validated_outcome = models.CharField(
        max_length=28, choices=AttemptOutcome, blank=True, default=""
    )
    last_attempted_version = models.PositiveSmallIntegerField(null=True)
    next_generation = models.PositiveIntegerField(default=1)
    active_claim_token = models.UUIDField(null=True)
    active_claim_expires_at = models.DateTimeField(null=True)

    class Meta:
        indexes: ClassVar[list[models.Index]] = [
            models.Index(
                fields=("latitude", "longitude", "mode", "due_at"),
                name="hostedrunrecheck_point_due_idx",
            )
        ]
        constraints = (
            choices_check("cause", RecheckCause, blank=True),
            choices_check("last_validated_outcome", AttemptOutcome, blank=True),
            models.CheckConstraint(
                condition=models.Q(cause="", due_at__isnull=True)
                | (~models.Q(cause="") & models.Q(due_at__isnull=False)),
                name="%(class)s_due_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    active_claim_token__isnull=True, active_claim_expires_at__isnull=True
                )
                | models.Q(active_claim_token__isnull=False, active_claim_expires_at__isnull=False),
                name="%(class)s_claim_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(next_generation__gte=1, last_attempted_version__gte=1),
                name="%(class)s_generation_chk",
            ),
            models.CheckConstraint(
                condition=(models.Q(kind="single_run") & _utc_aligned("first_hour", 21600))
                | (~models.Q(kind="single_run") & _utc_aligned("first_hour", 86400)),
                name="%(class)s_cycle_chk",
            ),
            _digest_check("contract_sha256"),
            models.UniqueConstraint(
                fields=(
                    "latitude",
                    "longitude",
                    "mode",
                    "model",
                    "kind",
                    "first_hour",
                    "contract_sha256",
                ),
                name="%(class)s_key_uniq",
            ),
            models.CheckConstraint(
                condition=models.Q(kind__in=KINDS),
                name="%(class)s_kind_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(mode__in=[mode.value for mode in Mode]),
                name="%(class)s_mode_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(model__in=[model.value for model in Model]),
                name="%(class)s_model_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(latitude__range=(-90, 90), longitude__range=(-180, 180)),
                name="%(class)s_point_chk",
            ),
        )


class Review(models.TextChoices):
    SEEDED = "seeded_default"
    DELIBERATE = "deliberate_lower"
    PENDING = "pending_review"
    REVIEWED = "reviewed"


class Usage(models.TextChoices):
    ENTRY = "history_entry"
    REPAIR = "history_repair"
    FORWARD = "history_forward"
    MORNING = "morning"
    SATELLITE = "satellite"
    SATELLITE_BACKFILL = "satellite_backfill"
    DIAGNOSTIC = "diagnostic"


OPERATIONS = (Usage.MORNING, Usage.SATELLITE)
HISTORY = (Usage.ENTRY, Usage.REPAIR, Usage.FORWARD)
SATELLITE_USAGES = (Usage.SATELLITE, Usage.SATELLITE_BACKFILL)


class IncidentKind(models.TextChoices):
    QUOTA = "quota_exceeded"
    AUTH = "authentication_failed"
    DENIAL = "unknown_denial"
    PRICE = "pricing_underestimated"
    ENDPOINT = "endpoint_refused"
    CONTRACT = "contract_refused"
    POINT = "point_model_refused"


class Reset(models.TextChoices):
    UNKNOWN = "unverified"
    SUBSCRIPTION = "subscription_day"
    MONTH = "utc_month"
    FREE = "rolling_free"


class WeatherHistorySettings(models.Model):
    monthly_guard_review = models.CharField(max_length=20, choices=Review, default=Review.SEEDED)
    key = models.PositiveSmallIntegerField(primary_key=True, default=1)
    calls_per_point_repair_month = models.PositiveIntegerField(
        default=DEFAULT_HISTORY_POINT_REPAIR_CALLS
    )
    calls_per_point_entry = models.PositiveIntegerField(default=DEFAULT_HISTORY_POINT_ENTRY_CALLS)
    calls_per_month = models.PositiveIntegerField(default=DEFAULT_HISTORY_MONTHLY_CALLS)

    class Meta:
        constraints = (
            models.CheckConstraint(condition=models.Q(key=1), name="%(class)s_key_chk"),
            models.CheckConstraint(
                condition=models.Q(
                    calls_per_point_entry__gte=1,
                    calls_per_point_entry__lte=models.F("calls_per_month"),
                ),
                name="%(class)s_entry_calls_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    calls_per_point_repair_month__gte=1,
                    calls_per_point_repair_month__lte=models.F("calls_per_month"),
                ),
                name="%(class)s_repair_calls_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(calls_per_month__range=(1, HISTORY_MAX_MONTHLY_CALLS)),
                name="%(class)s_month_calls_chk",
            ),
        )


class WeatherPurchaseAttempt(models.Model):
    token = models.UUIDField(unique=True)
    item = models.ForeignKey(HostedRunRecheck, on_delete=models.DO_NOTHING, related_name="attempts")
    generation = models.PositiveIntegerField()
    target_version = models.PositiveSmallIntegerField()
    buyer = models.CharField(max_length=10, choices=AttemptBuyer)
    purpose = models.CharField(max_length=10, choices=AttemptPurpose)
    opportunity_at = models.DateTimeField()
    slot_at = models.DateTimeField(null=True)
    status = models.CharField(max_length=20, choices=AttemptStatus)
    reserved_at = models.DateTimeField()
    claim_expires_at = models.DateTimeField()
    armed_at = models.DateTimeField(null=True)
    expired_at = models.DateTimeField(null=True)
    received_at = models.DateTimeField(null=True)
    settled_at = models.DateTimeField(null=True)
    debit_month = models.DateField(null=True)
    charge_refunded_at = models.DateTimeField(null=True)
    outcome = models.CharField(max_length=28, choices=AttemptOutcome, blank=True, default="")
    refusal_reason_class = models.CharField(
        max_length=24,
        choices=[(reason.value, reason.value) for reason in RefusalReasonClass],
        blank=True,
        default="",
    )
    retry_after_until = models.DateTimeField(null=True)
    stored_run = models.ForeignKey(
        HostedRun, null=True, on_delete=models.DO_NOTHING, related_name="acquisition_attempts"
    )
    quality_decision = models.CharField(
        max_length=24, choices=QualityDecision, blank=True, default=""
    )

    class Meta:
        indexes: ClassVar[list[models.Index]] = [
            models.Index(
                fields=("claim_expires_at", "id"),
                condition=models.Q(status__in=ACTIVE_CLAIMS),
                name="weatherpurchaseattempt_due_idx",
            )
        ]
        constraints = (
            models.UniqueConstraint(
                fields=("item",),
                condition=models.Q(status__in=ACTIVE_CLAIMS),
                name="%(class)s_one_active_uniq",
            ),
            models.UniqueConstraint(fields=("item", "generation"), name="%(class)s_item_gen_uniq"),
            choices_check("buyer", AttemptBuyer),
            choices_check("purpose", AttemptPurpose),
            choices_check("status", AttemptStatus),
            choices_check("outcome", AttemptOutcome, blank=True),
            choices_check("quality_decision", QualityDecision, blank=True),
            models.CheckConstraint(
                condition=models.Q(
                    refusal_reason_class__in=["", *(r.value for r in RefusalReasonClass)]
                ),
                name="%(class)s_refusal_reason_class_chk",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(outcome="unsupported_request") & ~models.Q(refusal_reason_class="")
                )
                | (~models.Q(outcome="unsupported_request") & models.Q(refusal_reason_class="")),
                name="%(class)s_refusal_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(generation__gte=1, target_version__gte=1),
                name="%(class)s_generation_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(buyer="morning", slot_at__isnull=False, debit_month__isnull=True)
                | models.Q(
                    buyer="history",
                    slot_at__isnull=True,
                    debit_month__isnull=False,
                    debit_month__day=1,
                ),
                name="%(class)s_scope_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(status__in=("reserved", *UNSENT), armed_at__isnull=True)
                | models.Q(
                    status__in=("armed", "expired_in_flight", "settled"), armed_at__isnull=False
                ),
                name="%(class)s_armed_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    status__in=(*ACTIVE_CLAIMS, "expired_in_flight"),
                    settled_at__isnull=True,
                    outcome="",
                )
                | models.Q(status__in=UNSENT, settled_at__isnull=False, outcome="")
                | (models.Q(status="settled", settled_at__isnull=False) & ~models.Q(outcome="")),
                name="%(class)s_settlement_chk",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        debit_month__isnull=False,
                        status__in=UNSENT,
                        charge_refunded_at__isnull=False,
                    )
                    | (
                        ~models.Q(debit_month__isnull=False, status__in=UNSENT)
                        & models.Q(charge_refunded_at__isnull=True)
                    )
                ),
                name="%(class)s_refund_chk",
            ),
        )


class WeatherAcquisitionConflict(models.Model):
    attempt = models.OneToOneField(
        WeatherPurchaseAttempt,
        primary_key=True,
        on_delete=models.DO_NOTHING,
        related_name="conflict",
    )
    conflict_kind = models.CharField(max_length=24, choices=ConflictKind)
    hour_count = models.PositiveSmallIntegerField()
    cell_latitude = models.FloatField()
    cell_longitude = models.FloatField()
    elevation_m = models.FloatField()
    ghi = ArrayField(models.FloatField(null=True))
    dni = ArrayField(models.FloatField(null=True))
    dhi = ArrayField(models.FloatField(null=True))
    temperature_2m = ArrayField(models.FloatField(null=True))
    wind_speed_10m = ArrayField(models.FloatField(null=True))
    request = models.JSONField()
    contract_sha256 = models.CharField(max_length=64)
    domain_evidence = models.JSONField()
    sha256 = models.CharField(max_length=64)
    provenance_sha256 = models.CharField(max_length=64)
    fetched_at = models.DateTimeField()
    received_at = models.DateTimeField()

    class Meta:
        constraints: ClassVar[list[models.BaseConstraint]] = [
            choices_check("conflict_kind", ConflictKind),
            models.CheckConstraint(
                condition=models.Q(conflict_kind="fixed_slot_conflict", hour_count=24)
                | models.Q(conflict_kind="unordered_named_conflict", hour_count=72),
                name="%(class)s_shape_chk",
            ),
            *(_hour_array(field) for field in VALUE_ARRAYS),
            *(_digest_check(field) for field in ("contract_sha256", "sha256", "provenance_sha256")),
            *(
                models.CheckConstraint(
                    condition=~models.Q(IContains(Cast(field, models.TextField()), "apikey")),
                    name=f"%(class)s_{field}_chk",
                )
                for field in ("request", "domain_evidence")
            ),
        ]


def nonnegative(*names: str) -> models.CheckConstraint:
    return models.CheckConstraint(
        condition=models.Q(**{f"{name}__gte": 0 for name in names}), name="%(class)s_weights_chk"
    )


class WeatherService(models.Model):
    mode = models.CharField(
        max_length=5, unique=True, choices=[(road.value, road.value) for road in Road]
    )
    active_terms = models.ForeignKey(
        "WeatherTerms", on_delete=models.PROTECT, null=True, related_name="+"
    )
    credential_generation = models.PositiveIntegerField(default=1)
    credential_fingerprint = models.CharField(max_length=64, blank=True)
    credential_deployment_ref = models.CharField(max_length=120, blank=True)
    credential_attested_at = models.DateTimeField(null=True)
    in_use = models.BooleanField(default=True, db_default=True)
    in_use_changed_at = models.DateTimeField(null=True)
    free_satellite_charges = models.JSONField(
        default=list, db_default=models.Value([], output_field=models.JSONField())
    )
    admission_paused = models.BooleanField(default=False)
    rate_limited_until = models.DateTimeField(null=True)
    unverified_opening_weight = models.DecimalField(
        max_digits=16, decimal_places=4, null=True, default=None
    )
    incident_sequence = models.PositiveBigIntegerField(default=0)
    revision = models.PositiveBigIntegerField(default=1)

    class Meta:
        constraints = (
            nonnegative("unverified_opening_weight"),
            models.CheckConstraint(
                condition=models.Q(mode__in=list(Road), credential_generation__gte=1),
                name="%(class)s_mode_chk",
            ),
        )


class WeatherTerms(models.Model):
    service = models.ForeignKey(WeatherService, on_delete=models.PROTECT)
    version = models.PositiveIntegerField()
    monthly_allowance = models.DecimalField(
        max_digits=16, decimal_places=4, null=True, default=None
    )
    operations_reserve_fraction = models.DecimalField(
        max_digits=5, decimal_places=4, default=Decimal("0.2000")
    )
    reset_kind = models.CharField(max_length=20, choices=Reset)
    reset_day = models.PositiveSmallIntegerField(null=True)
    reset_hour_utc = models.PositiveSmallIntegerField(null=True)
    reset_timezone = models.CharField(max_length=64, default="UTC")
    max_processing_slots = models.PositiveSmallIntegerField(default=2)
    max_pending_queue = models.PositiveIntegerField(default=256)
    free_per_minute = models.PositiveIntegerField(null=True)
    free_per_hour = models.PositiveIntegerField(null=True)
    free_per_day = models.PositiveIntegerField(null=True)
    weight_rules = models.JSONField(default=dict)
    verified = models.BooleanField(default=False)
    evidence_reference = models.CharField(max_length=200, blank=True)
    effective_from = models.DateTimeField()
    recorded_at = models.DateTimeField()

    class Meta:
        constraints = (
            models.UniqueConstraint(fields=("service", "version"), name="%(class)s_version_uniq"),
            choices_check("reset_kind", Reset),
            nonnegative("monthly_allowance"),
            models.CheckConstraint(
                condition=models.Q(
                    reset_day__range=(1, 31),
                    reset_hour_utc__lte=23,
                    max_processing_slots__gte=1,
                    max_pending_queue__gte=1,
                    operations_reserve_fraction=Decimal("0.2"),
                ),
                name="%(class)s_limits_chk",
            ),
        )


class WeatherPeriod(models.Model):
    service = models.ForeignKey(WeatherService, on_delete=models.PROTECT)
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    opening_calls = models.PositiveIntegerField(default=0)
    opening_weight = models.DecimalField(max_digits=16, decimal_places=4, default=Decimal(0))
    opening_lag_buffer = models.DecimalField(max_digits=16, decimal_places=4, default=Decimal(0))
    opening_verified = models.BooleanField(default=False)
    opening_evidence_at = models.DateTimeField(null=True)
    opening_reference = models.CharField(max_length=200, blank=True)
    ops_calls = models.PositiveIntegerField(default=0)
    ops_weight = models.DecimalField(max_digits=16, decimal_places=4, default=Decimal(0))
    ops_reported_weight = models.DecimalField(max_digits=16, decimal_places=4, default=Decimal(0))
    non_ops_calls = models.PositiveIntegerField(default=0)
    non_ops_weight = models.DecimalField(max_digits=16, decimal_places=4, default=Decimal(0))
    non_ops_reported_weight = models.DecimalField(
        max_digits=16, decimal_places=4, default=Decimal(0)
    )
    ambiguous_calls = models.PositiveIntegerField(default=0)
    ambiguous_weight = models.DecimalField(max_digits=16, decimal_places=4, default=Decimal(0))

    class Meta:
        constraints = (
            models.CheckConstraint(
                condition=models.Q(ends_at__gt=models.F("starts_at")), name="%(class)s_dates_chk"
            ),
            ExclusionConstraint(
                name="weatherperiod_span_excl",
                expressions=[
                    ("service", "="),
                    (
                        models.Func(
                            "starts_at",
                            "ends_at",
                            function="tstzrange",
                            output_field=DateTimeRangeField(),
                        ),
                        "&&",
                    ),
                ],
            ),
            nonnegative(
                "opening_weight",
                "opening_lag_buffer",
                "ops_weight",
                "ops_reported_weight",
                "non_ops_weight",
                "non_ops_reported_weight",
                "ambiguous_weight",
            ),
        )


class WeatherUsage(models.Model):
    service = models.ForeignKey(WeatherService, on_delete=models.PROTECT)
    utc_date = models.DateField()
    usage_class = models.CharField(max_length=20, choices=Usage)
    calls = models.PositiveIntegerField(default=0)
    billed_weight = models.DecimalField(max_digits=16, decimal_places=4, default=Decimal(0))
    reported_weight = models.DecimalField(max_digits=16, decimal_places=4, default=Decimal(0))
    ambiguous_calls = models.PositiveIntegerField(default=0)
    ambiguous_weight = models.DecimalField(max_digits=16, decimal_places=4, default=Decimal(0))

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("service", "utc_date", "usage_class"), name="%(class)s_day_class_uniq"
            ),
            nonnegative("billed_weight", "reported_weight", "ambiguous_weight"),
            choices_check("usage_class", Usage),
        )


RECEIPT_TIMES = (
    "reserved_at",
    "expires_at",
    "armed_at",
    "processing_released_at",
    "settled_at",
    "refunded_at",
    "weight_reconciled_at",
)


class WeatherReceipt(models.Model):
    token = models.UUIDField(unique=True)
    service = models.ForeignKey(WeatherService, on_delete=models.PROTECT)
    terms = models.ForeignKey(WeatherTerms, on_delete=models.PROTECT)
    period = models.ForeignKey(WeatherPeriod, null=True, on_delete=models.PROTECT)
    credential_generation = models.PositiveIntegerField()
    attempt = models.OneToOneField(WeatherPurchaseAttempt, null=True, on_delete=models.DO_NOTHING)
    utc_date = models.DateField()
    usage_class = models.CharField(max_length=20, choices=Usage)
    purpose = models.CharField(max_length=24)
    request_points = models.JSONField(null=True)
    endpoint = models.CharField(max_length=16)
    exchange_kind = models.CharField(max_length=16)
    site_scoped = models.BooleanField(default=False)
    point_latitude = models.DecimalField(max_digits=5, decimal_places=2, null=True)
    point_longitude = models.DecimalField(max_digits=5, decimal_places=2, null=True)
    point_mode = models.CharField(max_length=4, blank=True)
    charge_bucket = models.CharField(max_length=12, choices=ChargeBucket, blank=True)
    debit_month = models.DateField(null=True)
    estimated_weight = models.DecimalField(max_digits=16, decimal_places=4, default=Decimal(0))
    reported_weight = models.DecimalField(max_digits=16, decimal_places=4, null=True, default=None)
    billed_weight = models.DecimalField(max_digits=16, decimal_places=4, default=Decimal(0))
    reported_cost_status = models.CharField(max_length=20, default="unreported")
    status = models.CharField(max_length=20, choices=AttemptStatus, default=AttemptStatus.RESERVED)
    possible_transmission = models.BooleanField(default=False)
    outcome = models.CharField(max_length=64, blank=True)
    http_status = models.PositiveSmallIntegerField(null=True)
    processing_released = models.BooleanField(default=False)
    charge_refunded = models.BooleanField(default=False)
    weight_reconciled = models.BooleanField(default=False)
    reserved_at = models.DateTimeField(null=True)
    expires_at = models.DateTimeField(null=True)
    armed_at = models.DateTimeField(null=True)
    processing_released_at = models.DateTimeField(null=True)
    settled_at = models.DateTimeField(null=True)
    refunded_at = models.DateTimeField(null=True)
    weight_reconciled_at = models.DateTimeField(null=True)

    class Meta:
        indexes: ClassVar[list[models.Index]] = [
            models.Index(
                fields=("expires_at", "id"),
                condition=models.Q(status__in=ACTIVE_CLAIMS),
                name="weatherreceipt_due_idx",
            ),
            models.Index(
                fields=("service", "armed_at"),
                condition=models.Q(billed_weight__gt=0),
                name="weatherreceipt_free_idx",
            ),
        ]
        constraints = (
            models.UniqueConstraint(
                fields=("purpose",),
                condition=models.Q(request_points__isnull=False, possible_transmission=True),
                name="weatherreceipt_sent_points_uniq",
            ),
            choices_check("usage_class", Usage),
            choices_check("status", AttemptStatus),
            choices_check("charge_bucket", ChargeBucket, blank=True),
            nonnegative("estimated_weight", "reported_weight", "billed_weight"),
            models.CheckConstraint(
                condition=models.Q(site_scoped=False)
                & ~models.Q(usage_class__in=SATELLITE_USAGES)
                & ~models.Q(endpoint="satellite")
                | (
                    models.Q(
                        site_scoped=True,
                        endpoint="satellite",
                        exchange_kind="satellite",
                        attempt__isnull=True,
                        point_latitude__isnull=True,
                        point_longitude__isnull=True,
                        point_mode="",
                        charge_bucket="",
                        debit_month__isnull=True,
                    )
                    & (
                        models.Q(usage_class=Usage.SATELLITE, purpose="outage_scan")
                        | models.Q(usage_class=Usage.SATELLITE_BACKFILL, purpose="outage_backfill")
                    )
                    & (
                        models.Q(status__in=ACTIVE_CLAIMS)
                        | models.Q(**{f"{key}__isnull": True for key in RECEIPT_TIMES})
                    )
                ),
                name="%(class)s_site_scoped_chk",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        status__in=ACTIVE_CLAIMS,
                        processing_released=False,
                        reserved_at__isnull=False,
                        expires_at__isnull=False,
                    )
                    & (
                        models.Q(
                            status="reserved", armed_at__isnull=True, possible_transmission=False
                        )
                        | models.Q(
                            status="armed", armed_at__isnull=False, possible_transmission=True
                        )
                    )
                )
                | (~models.Q(status__in=ACTIVE_CLAIMS) & models.Q(processing_released=True)),
                name="%(class)s_processing_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    status__in=UNSENT,
                    charge_refunded=True,
                    possible_transmission=False,
                    billed_weight=0,
                )
                | (
                    ~models.Q(status__in=UNSENT)
                    & models.Q(
                        charge_refunded=False, billed_weight__gte=models.F("estimated_weight")
                    )
                ),
                name="%(class)s_refund_chk",
            ),
        )


class WeatherIncident(models.Model):
    service = models.ForeignKey(WeatherService, on_delete=models.PROTECT)
    kind = models.CharField(max_length=32, choices=IncidentKind)
    scope = models.CharField(max_length=32)
    scope_key = models.CharField(max_length=160)
    credential_generation = models.PositiveIntegerField(null=True)
    endpoint = models.CharField(max_length=16, blank=True)
    exchange_kind = models.CharField(max_length=16, blank=True)
    contract_sha256 = models.CharField(max_length=64, blank=True)
    point_latitude = models.DecimalField(max_digits=5, decimal_places=2, null=True)
    point_longitude = models.DecimalField(max_digits=5, decimal_places=2, null=True)
    model = models.CharField(max_length=48, blank=True)
    observed_weight = models.DecimalField(max_digits=16, decimal_places=4, null=True, default=None)
    site_scoped_origin = models.BooleanField(default=False)
    generation = models.PositiveBigIntegerField()
    status = models.CharField(max_length=12, default="open")
    trigger_receipt = models.ForeignKey(WeatherReceipt, null=True, on_delete=models.PROTECT)
    opened_at = models.DateTimeField()
    last_observed_at = models.DateTimeField()
    resolved_at = models.DateTimeField(null=True)
    resolution_evidence_kind = models.CharField(max_length=40, blank=True)
    resolution_reference = models.CharField(max_length=200, blank=True)
    resolution_evidence_at = models.DateTimeField(null=True)
    remedy_note = models.CharField(max_length=300, blank=True)

    class Meta:
        constraints = (
            choices_check("kind", IncidentKind),
            models.UniqueConstraint(
                fields=("service", "kind", "scope_key"),
                condition=models.Q(status="open"),
                name="%(class)s_one_open_uniq",
            ),
            models.UniqueConstraint(
                fields=("service", "generation"), name="%(class)s_service_gen_uniq"
            ),
            models.CheckConstraint(
                condition=models.Q(status="open", resolved_at__isnull=True)
                | (
                    models.Q(
                        status="resolved",
                        resolved_at__isnull=False,
                        resolution_evidence_at__isnull=False,
                    )
                    & ~models.Q(resolution_reference="")
                ),
                name="%(class)s_resolution_chk",
            ),
            models.CheckConstraint(
                condition=(models.Q(site_scoped_origin=False) & ~models.Q(endpoint="satellite"))
                | (
                    models.Q(
                        trigger_receipt__isnull=True,
                        point_latitude__isnull=True,
                        point_longitude__isnull=True,
                        model="",
                        contract_sha256="",
                    )
                    & _utc_aligned("opened_at", 86400)
                    & _utc_aligned("last_observed_at", 86400)
                ),
                name="%(class)s_site_scoped_chk",
            ),
        )


class ArchiveFloorStatus(models.TextChoices):
    UNVERIFIED = "unverified"
    VERIFIED = "verified"


class ArchiveFloorEvidence(models.TextChoices):
    PROVIDER_SPECIFICATION = "provider_specification"
    ARCHIVE_AUDIT = "archive_audit"


class WeatherArchiveFloor(models.Model):
    mode = models.CharField(max_length=4)
    model = models.CharField(max_length=30)
    kind = models.CharField(max_length=10)
    status = models.CharField(
        max_length=10, choices=ArchiveFloorStatus, default=ArchiveFloorStatus.UNVERIFIED
    )
    floor_utc = models.DateField(null=True)
    evidence_kind = models.CharField(
        max_length=24, choices=ArchiveFloorEvidence, blank=True, default=""
    )
    evidence_reference = models.CharField(max_length=240, blank=True, default="")
    verified_at = models.DateTimeField(null=True)
    revision = models.PositiveBigIntegerField(default=1)

    class Meta:
        constraints = (
            models.UniqueConstraint(fields=("mode", "model", "kind"), name="%(class)s_key_uniq"),
            models.CheckConstraint(
                condition=models.Q(
                    mode__in=tuple(Mode),
                    model__in=tuple(Model),
                    kind__in=KINDS,
                ),
                name="%(class)s_product_chk",
            ),
            choices_check("status", ArchiveFloorStatus),
            choices_check("evidence_kind", ArchiveFloorEvidence, blank=True),
            models.CheckConstraint(condition=models.Q(revision__gte=1), name="%(class)s_rev_chk"),
            models.CheckConstraint(
                condition=models.Q(
                    status="unverified",
                    floor_utc__isnull=True,
                    evidence_kind="",
                    evidence_reference="",
                    verified_at__isnull=True,
                )
                | (
                    models.Q(
                        status="verified",
                        floor_utc__isnull=False,
                        verified_at__isnull=False,
                        evidence_reference__regex=r"\S",
                    )
                    & ~models.Q(evidence_kind="")
                    & (
                        models.Q(kind="single_run", floor_utc__gte=date(2026, 4, 2))
                        | models.Q(kind__in=tuple(LEAD_DAYS), floor_utc__lte=date(2026, 4, 4))
                    )
                ),
                name="%(class)s_state_chk",
            ),
        )


class WeatherDiscoveryCursor(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1)
    last_key = models.PositiveBigIntegerField(default=0)

    class Meta:
        constraints = (models.CheckConstraint(condition=models.Q(id=1), name="%(class)s_one_chk"),)


class DateRange(models.Func):
    function = "DATERANGE"
    output_field = DateRangeField()


class WeatherExtensionSpan(WeatherPoint):
    first_day = models.DateField()
    until_day = models.DateField()
    admitted_at = models.DateTimeField()

    class Meta(WeatherPoint.Meta):
        indexes = (models.Index(fields=POINT_FIELDS, name="weatherextensionspan_key_idx"),)
        constraints = (
            *WeatherPoint.Meta.constraints,
            models.CheckConstraint(
                condition=models.Q(until_day__gt=models.F("first_day")), name="%(class)s_span_chk"
            ),
            ExclusionConstraint(
                name="%(class)s_span_excl",
                expressions=[
                    *((field, RangeOperators.EQUAL) for field in POINT_FIELDS),
                    (DateRange("first_day", "until_day", RangeBoundary()), RangeOperators.OVERLAPS),
                ],
            ),
        )


class WeatherExtensionDayStatus(models.TextChoices):
    AWAITING_PUBLICATION = "awaiting_publication"
    TRANSIENT_FAILURE = "transient_failure"
    CONFIRMED_ABSENCE = "confirmed_absence"
    UNUSABLE_STORED = "unusable_stored"
    CONFLICT_BLOCKED = "conflict_blocked"
    REQUEST_REFUSED = "request_refused"
    WITHDRAWN = "withdrawn"
    PERMANENT_GAP = "permanent_gap"
    RESOLVED = "resolved"


class WeatherExtensionDay(WeatherPoint):
    model = models.CharField(max_length=30)
    kind = models.CharField(max_length=10)
    first_hour = models.DateTimeField()
    day = models.DateField()
    status = models.CharField(max_length=20, choices=WeatherExtensionDayStatus)
    last_attempt = models.ForeignKey(WeatherPurchaseAttempt, null=True, on_delete=models.PROTECT)
    resolved_run = models.ForeignKey(HostedRun, null=True, on_delete=models.PROTECT)
    resolved_contract_sha256 = models.CharField(max_length=64, blank=True, default="")
    recorded_at = models.DateTimeField()
    resolved_at = models.DateTimeField(null=True)

    class Meta(WeatherPoint.Meta):
        indexes = (
            models.Index(fields=(*POINT_FIELDS, "status"), name="weatherextensionday_pt_idx"),
        )
        constraints = (
            *WeatherPoint.Meta.constraints,
            choices_check("status", WeatherExtensionDayStatus),
            models.CheckConstraint(
                condition=models.Q(model__in=tuple(Model), kind__in=KINDS),
                name="%(class)s_product_chk",
            ),
            models.UniqueConstraint(
                fields=(*POINT_FIELDS, "model", "kind", "first_hour", "day"),
                name="%(class)s_key_uniq",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    status="resolved",
                    resolved_run__isnull=False,
                    resolved_at__isnull=False,
                    resolved_contract_sha256__regex=r"^[0-9a-f]{64}$",
                )
                | (
                    ~models.Q(status="resolved")
                    & models.Q(
                        resolved_run__isnull=True,
                        resolved_at__isnull=True,
                        resolved_contract_sha256="",
                    )
                ),
                name="%(class)s_res_chk",
            ),
        )


class MorningOpportunityStatus(models.TextChoices):
    PENDING = "pending"
    RUNNING = "running"
    SEALED = "sealed"
    SUPERSEDED = "superseded"


class MorningOpportunity(WeatherPoint):
    feed_contract_sha256 = models.CharField(max_length=64)
    timezone = models.CharField(max_length=64)
    reference_at = models.DateTimeField()
    check_at = models.DateTimeField()
    available_at = models.DateTimeField()
    created_at = models.DateTimeField(default=now)
    status = models.CharField(
        max_length=10, choices=MorningOpportunityStatus, default=MorningOpportunityStatus.PENDING
    )
    attempts = models.PositiveIntegerField(default=0)
    paid_budget_spent = models.BooleanField(default=False)
    lease_token = models.UUIDField(null=True)
    lease_expires_at = models.DateTimeField(null=True)
    started_at = models.DateTimeField(null=True)
    snapshot_at = models.DateTimeField(null=True)
    sealed_at = models.DateTimeField(null=True)
    weather_ids = models.JSONField(null=True)
    runs = models.JSONField(null=True)
    outcomes = models.JSONField(null=True)
    key_refused = models.BooleanField(default=False)
    blocked_until = models.DateTimeField(null=True)
    all_gates_settled = models.BooleanField(null=True)

    class Meta(WeatherPoint.Meta):
        indexes = (
            models.Index(fields=("status", "available_at"), name="morningopportunity_due_idx"),
            models.Index(
                fields=(*POINT_FIELDS, "feed_contract_sha256", "reference_at"),
                name="morningopportunity_ref_idx",
            ),
        )
        constraints = (
            *WeatherPoint.Meta.constraints,
            models.UniqueConstraint(
                fields=(*POINT_FIELDS, "feed_contract_sha256", "reference_at", "check_at"),
                name="%(class)s_key_uniq",
            ),
            choices_check("status", MorningOpportunityStatus),
            _digest_check("feed_contract_sha256"),
            lease_check((MorningOpportunityStatus.RUNNING,)),
            models.CheckConstraint(
                condition=models.Q(
                    reference_at__lte=models.F("check_at"),
                    available_at=models.F("check_at"),
                    check_at__lte=models.F("started_at"),
                    started_at__lte=models.F("snapshot_at"),
                    snapshot_at__lte=models.F("sealed_at"),
                ),
                name="%(class)s_times_chk",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        status="sealed",
                        started_at__isnull=False,
                        snapshot_at__isnull=False,
                        sealed_at__isnull=False,
                        weather_ids__isnull=False,
                        runs__isnull=False,
                        outcomes__isnull=False,
                        all_gates_settled__isnull=False,
                    )
                    & (
                        models.Q(paid_budget_spent=True, attempts__gte=1)
                        | models.Q(paid_budget_spent=False, attempts=0)
                    )
                )
                | (
                    models.Q(
                        snapshot_at__isnull=True,
                        sealed_at__isnull=True,
                        weather_ids__isnull=True,
                        runs__isnull=True,
                        outcomes__isnull=True,
                        all_gates_settled__isnull=True,
                        blocked_until__isnull=True,
                        key_refused=False,
                    )
                    & (
                        models.Q(
                            status="running",
                            started_at__isnull=False,
                            paid_budget_spent=True,
                            attempts__gte=1,
                        )
                        | models.Q(
                            status__in=["pending", "superseded"],
                            started_at__isnull=True,
                            paid_budget_spent=False,
                            attempts=0,
                        )
                    )
                ),
                name="%(class)s_state_chk",
            ),
            models.CheckConstraint(
                condition=~models.Q(status="sealed")
                | (
                    json_shape("weather_ids", "array", '$[*] ? (@.type() != "number")')
                    & json_shape("runs", "array", '$[*] ? (@.type() != "object")')
                    & json_shape("outcomes", "object")
                ),
                name="%(class)s_json_chk",
            ),
        )
