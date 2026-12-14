from typing import ClassVar

from django.contrib.postgres.fields import ArrayField
from django.db import models
from django.db.models.functions import Cast, Mod
from django.db.models.lookups import Exact, IContains

from pyracast.db import choices_check, lease_check
from pyracast.openmeteo.access import Mode
from pyracast.openmeteo.series import Model

from .contracts import VALUE_ARRAYS
from .plan import KINDS, LEAD_DAYS

RUN_UNIQUE = "hostedrun_point_model_kind_hour_mode_version_uniq"


def _cycle(seconds: int) -> models.Q:
    decimal = models.DecimalField(max_digits=24, decimal_places=6)
    epoch = models.Func(
        "first_hour", template="EXTRACT(EPOCH FROM %(expressions)s)", output_field=decimal
    )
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
                condition=(models.Q(kind="single_run") & _cycle(21_600))
                | (~models.Q(kind="single_run") & _cycle(86_400)),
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


SUBSCRIPTION_MONTHLY_CALLS = 5_000_000
# Reserve one fifth for morning forecasts, outage scans and same-day reads.
OPERATIONS_RESERVE = SUBSCRIPTION_MONTHLY_CALLS // 5
HISTORY_MAX_MONTHLY_CALLS = min(1_000_000, SUBSCRIPTION_MONTHLY_CALLS - OPERATIONS_RESERVE)


def monthly_history_limit(configured: int) -> int:
    return min(configured, HISTORY_MAX_MONTHLY_CALLS)


DEFAULT_HISTORY_LOAD_CALLS = 2_500
DEFAULT_HISTORY_MONTHLY_CALLS = monthly_history_limit(10_000)
HISTORY_NO_DATA_THRESHOLD = 20
WEATHER_HISTORY_LATEST_FIRST = ("-created_at", "-pk")


class WeatherHistoryStatus(models.TextChoices):
    QUEUED = "queued"
    LOADING = "loading"
    LIMIT = "limit"
    STOPPED = "stopped"
    FINISHED = "finished"
    CANCELLED = "cancelled"


OPEN_WEATHER_HISTORY_STATUSES = (
    WeatherHistoryStatus.QUEUED,
    WeatherHistoryStatus.LOADING,
    WeatherHistoryStatus.LIMIT,
    WeatherHistoryStatus.STOPPED,
)


class WeatherHistoryStop(models.TextChoices):
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    REQUEST_REFUSED = "request_refused"
    UNREADABLE_RESPONSE = "unreadable_response"
    PROVIDER_RUN_EMPTY = "provider_run_empty"
    PROCESSING_FAILED = "processing_failed"


class WeatherHistoryLoad(models.Model):
    plant = models.ForeignKey(
        "plants.Plant", related_name="weather_history_loads", on_delete=models.PROTECT
    )
    region_revision = models.PositiveIntegerField()
    latitude = models.DecimalField(max_digits=5, decimal_places=2)
    longitude = models.DecimalField(max_digits=5, decimal_places=2)
    mode = models.CharField(max_length=4, choices=[(mode.value, mode.value) for mode in Mode])
    first_day = models.DateField()
    until = models.DateTimeField()
    production_days = ArrayField(models.DateField(), default=list)
    planned = models.PositiveIntegerField()
    calls = models.PositiveIntegerField(default=0)
    set_aside = models.JSONField(default=dict)
    status = models.CharField(
        max_length=9, choices=WeatherHistoryStatus, default=WeatherHistoryStatus.QUEUED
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
    fenced_token = models.UUIDField(null=True)
    fenced_until = models.DateTimeField(null=True)
    attempts = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField()
    finished_at = models.DateTimeField(null=True)

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("plant",),
                condition=models.Q(status__in=OPEN_WEATHER_HISTORY_STATUSES),
                name="%(class)s_open_plant_uniq",
            ),
            choices_check("status", WeatherHistoryStatus),
            choices_check("stop_reason", WeatherHistoryStop, blank=True),
            lease_check((WeatherHistoryStatus.LOADING,)),
            models.CheckConstraint(
                condition=models.Q(
                    no_data_count__range=(0, HISTORY_NO_DATA_THRESHOLD - 1),
                    next_trial_at__isnull=True,
                )
                | models.Q(no_data_count=HISTORY_NO_DATA_THRESHOLD, next_trial_at__isnull=False),
                name="%(class)s_trial_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(fenced_token__isnull=True, fenced_until__isnull=True)
                | models.Q(
                    status=WeatherHistoryStatus.CANCELLED,
                    fenced_token__isnull=False,
                    fenced_until__isnull=False,
                ),
                name="%(class)s_fenced_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(mode__in=[mode.value for mode in Mode]),
                name="%(class)s_mode_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(latitude__range=(-90, 90), longitude__range=(-180, 180)),
                name="%(class)s_point_chk",
            ),
        )


class HostedRunRecheck(models.Model):
    contract_sha256 = models.CharField(max_length=64)
    latitude = models.DecimalField(max_digits=5, decimal_places=2)
    longitude = models.DecimalField(max_digits=5, decimal_places=2)
    mode = models.CharField(max_length=4, choices=[(mode.value, mode.value) for mode in Mode])
    model = models.CharField(max_length=30, choices=[(model.value, model.value) for model in Model])
    kind = models.CharField(max_length=10, choices=[("single_run", "single_run")])
    first_hour = models.DateTimeField()
    recorded_at = models.DateTimeField()

    class Meta:
        constraints = (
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
                condition=models.Q(kind="single_run"),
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


class WeatherHistoryAllowance(models.Model):
    month = models.DateField(unique=True)
    calls = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = (
            models.CheckConstraint(condition=models.Q(month__day=1), name="%(class)s_month_chk"),
        )


class WeatherHistoryHold(models.Model):
    key = models.PositiveSmallIntegerField(primary_key=True, default=1)
    until = models.DateTimeField(null=True)
    access_refused = models.BooleanField(default=False)

    class Meta:
        constraints = (models.CheckConstraint(condition=models.Q(key=1), name="%(class)s_key_chk"),)


class WeatherHistorySettings(models.Model):
    key = models.PositiveSmallIntegerField(primary_key=True, default=1)
    calls_per_load = models.PositiveIntegerField(default=DEFAULT_HISTORY_LOAD_CALLS)
    calls_per_month = models.PositiveIntegerField(default=DEFAULT_HISTORY_MONTHLY_CALLS)

    class Meta:
        constraints = (
            models.CheckConstraint(condition=models.Q(key=1), name="%(class)s_key_chk"),
            models.CheckConstraint(
                condition=models.Q(
                    calls_per_load__gte=1, calls_per_load__lte=models.F("calls_per_month")
                ),
                name="%(class)s_load_calls_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(calls_per_month__range=(1, HISTORY_MAX_MONTHLY_CALLS)),
                name="%(class)s_month_calls_chk",
            ),
        )
