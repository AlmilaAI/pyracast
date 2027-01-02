import json
import zlib
from decimal import Decimal
from typing import TYPE_CHECKING, Any, cast

from django.contrib.postgres.fields import ArrayField
from django.db import models
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.models import Q
from django.utils import timezone

from pyracast.db import choices_check, lease_check
from pyracast.encryption import secret_cipher


class State(models.TextChoices):
    READY = "ready"
    RUNNING = "running"
    BLOCKED = "blocked"


class Phase(models.TextChoices):
    GUIDE = "guide"
    CHECKING = "checking"
    CHOOSE = "choose"
    ACTIVE = "active"
    RECONNECT = "reconnect"


class SourceAccount(models.Model):
    workspace = models.ForeignKey("accounts.Tenant", on_delete=models.CASCADE, null=True)
    phase = models.CharField(
        max_length=16, choices=Phase, default=Phase.ACTIVE, db_default="active"
    )
    revision = models.PositiveIntegerField(default=1, db_default=1)
    step = models.PositiveSmallIntegerField(default=1, db_default=1)
    deadline = models.DateField(null=True)
    next_attempt = models.DateTimeField(null=True)
    accepted_at = models.DateTimeField(null=True)
    failure = models.CharField(max_length=32, blank=True, db_default="")
    lost_at = models.DateTimeField(null=True)
    discovery = models.BinaryField(default=bytes, db_default=b"")
    discard_at = models.DateTimeField(null=True, db_index=True)
    page = models.PositiveIntegerField(default=1, db_default=1)
    maker = models.CharField(max_length=40)
    host = models.CharField(max_length=128)
    username = models.CharField(max_length=128)
    secret = models.BinaryField()
    candidate = models.BinaryField(default=bytes)
    session = models.BinaryField(default=bytes)
    expires_at = models.DateTimeField(null=True)
    renewing = models.BooleanField(default=False)
    pace = models.JSONField(default=dict)
    status = models.CharField(max_length=10, choices=State, default=State.READY)
    refusal = models.CharField(max_length=32, blank=True)
    attempts = models.PositiveIntegerField(default=0)
    lease_token = models.UUIDField(null=True)
    lease_expires_at = models.DateTimeField(null=True)
    due_at = models.DateTimeField(default=timezone.now, db_index=True, null=True)
    dispatched_at = models.DateTimeField(null=True)
    last_success = models.DateTimeField(null=True)

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=["maker", "host", "username"], name="sourceaccount_login_uniq"
            ),
            lease_check([State.RUNNING]),
            choices_check("status", State),
            choices_check("phase", Phase),
            models.UniqueConstraint(
                fields=["workspace"], condition=Q(accepted_at=None), name="sourceaccount_draft_uniq"
            ),
        )


class SourceGrant(models.Model):
    hour_revision = models.BigIntegerField(null=True)
    account = models.ForeignKey(SourceAccount, on_delete=models.PROTECT)
    external_id = models.CharField(max_length=128)
    plant = models.ForeignKey("plants.Plant", on_delete=models.PROTECT)
    station_name = models.CharField(max_length=256, blank=True, db_default="")
    last_data_at = models.DateTimeField(null=True)
    missed_since = models.DateTimeField(null=True)
    last_poll_at = models.DateTimeField(null=True)
    denied_at = models.DateTimeField(null=True)
    repaired_at = models.DateTimeField(null=True)
    data_since = models.DateTimeField(null=True)
    login_notice_at = models.DateTimeField(null=True)
    permission_notice_at = models.DateTimeField(null=True)
    granted_by = models.ForeignKey("accounts.Membership", on_delete=models.SET_NULL, null=True)
    granted_user_id = models.BigIntegerField(null=True)
    revoked_user_id = models.BigIntegerField(null=True)
    missing = models.BooleanField(default=False, db_default=False)
    granted_at = models.DateTimeField(default=timezone.now)
    revoked_at = models.DateTimeField(null=True)
    refusal = models.CharField(max_length=32, blank=True)
    progress = models.JSONField(default=dict)

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=["account", "external_id"],
                condition=Q(revoked_at=None),
                name="sourcegrant_active_grant_uniq",
            ),
        )


class SourceInvite(models.Model):
    digest = models.CharField(max_length=64, unique=True)
    plant = models.ForeignKey("plants.Plant", on_delete=models.PROTECT)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True)
    revoked_at = models.DateTimeField(null=True)


class Device(models.Model):
    grant = models.ForeignKey(SourceGrant, on_delete=models.PROTECT)
    external_id = models.CharField(max_length=128)
    serial = models.CharField(max_length=128)
    kind = models.CharField(max_length=32)
    model = models.CharField(max_length=128)
    rated_kw = models.FloatField(null=True)
    group = models.CharField(max_length=128, blank=True)
    point = models.CharField(max_length=32)
    sign = models.SmallIntegerField(null=True)
    scale = models.FloatField(null=True)
    present_from = models.DateTimeField(null=True)
    retired_at = models.DateTimeField(null=True)
    first_seen = models.DateTimeField()
    last_seen = models.DateTimeField()
    replaces = models.ForeignKey("self", on_delete=models.PROTECT, null=True)
    polled_at = models.DateTimeField(null=True)
    last_data_at = models.DateTimeField(null=True)
    missed_since = models.DateTimeField(null=True)
    open_time = models.DateTimeField(null=True)
    close_time = models.DateTimeField(null=True)
    sample_at = models.DateTimeField(null=True)
    fresh = models.BooleanField(default=False)
    latest = models.JSONField(default=dict)
    repair = models.JSONField(default=dict)

    class Meta:
        constraints = (
            models.CheckConstraint(condition=Q(sign__in=[-1, 1]), name="device_sign_chk"),
            models.CheckConstraint(
                condition=Q(scale__gt=0, scale__lt=float("inf")), name="device_scale_chk"
            ),
            models.CheckConstraint(
                condition=Q(rated_kw__gte=0, rated_kw__lt=float("inf")), name="device_rating_chk"
            ),
            models.UniqueConstraint(
                fields=["grant", "serial"], condition=Q(retired_at=None), name="device_serial_uniq"
            ),
            models.UniqueConstraint(
                fields=["grant", "external_id"],
                condition=Q(retired_at=None),
                name="device_address_uniq",
            ),
        )


if TYPE_CHECKING:
    RealBase = models.FloatField[float | int | None, float | None]
else:
    RealBase = models.FloatField


class RealField(RealBase):
    def db_type(self, connection: BaseDatabaseWrapper) -> str:
        return "real"


class DeviceDay(models.Model):
    device = models.ForeignKey(Device, on_delete=models.PROTECT)
    quantity = models.CharField(max_length=48)
    unit = models.CharField(max_length=32)
    day = models.DateField()
    step = models.PositiveSmallIntegerField()
    values = ArrayField(models.FloatField(null=True))
    arrived_at = models.DateTimeField()
    revision = models.PositiveIntegerField(default=1)

    class Meta:
        constraints = (
            models.CheckConstraint(
                condition=Q(step=5, values__len=288) | Q(step=15, values__len=96),
                name="deviceday_slots_chk",
            ),
            models.UniqueConstraint(
                fields=["device", "day", "step", "quantity"], name="deviceday_slot_uniq"
            ),
        )


class LinkedHour(models.Model):
    # Nullable for the additive deployment. Only numbered editions can enter forecasts.
    grant_revision = models.BigIntegerField(null=True)
    grant = models.ForeignKey(SourceGrant, on_delete=models.PROTECT)
    basis = models.CharField(max_length=20)
    start = models.DateTimeField()
    minutes = models.PositiveSmallIntegerField(default=60)
    stated_kwh = models.DecimalField(max_digits=18, decimal_places=6, null=True)
    mwh = models.DecimalField(max_digits=18, decimal_places=9, null=True)
    reported = models.PositiveIntegerField()
    expected = models.PositiveIntegerField()
    quality = models.CharField(max_length=24)
    revision = models.PositiveIntegerField()
    arrived_at = models.DateTimeField()
    available_at = models.DateTimeField()
    withdrawn_at = models.DateTimeField(null=True)

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=["grant", "basis", "start", "minutes", "revision"],
                name="linkedhour_revision_uniq",
            ),
            models.CheckConstraint(
                condition=Q(minutes__in=[15, 60], basis__in=["export", "inverter"])
                & (Q(quality="complete", mwh__isnull=False) | Q(quality="incomplete", mwh=None))
                & Q(stated_kwh__gte=0, stated_kwh__lt=Decimal("1e12"), mwh__lt=Decimal("1e9")),
                name="linkedhour_reading_chk",
            ),
            models.CheckConstraint(
                condition=Q(mwh=None)
                | Q(expected__gt=0, reported=models.F("expected"), mwh__gte=0, withdrawn_at=None),
                name="linkedhour_complete_chk",
            ),
        )


class SourceReply(models.Model):
    grant = models.ForeignKey(SourceGrant, on_delete=models.PROTECT)
    endpoint = models.CharField(max_length=32)
    arrived_at = models.DateTimeField(db_index=True)
    payload = models.BinaryField()

    def rows(self) -> list[dict[str, Any]]:
        compressed = secret_cipher(b"link-reply").decrypt(bytes(self.payload))
        return cast(list[dict[str, Any]], json.loads(zlib.decompress(compressed)))


class InstallerLink(models.Model):
    # Short-lived capabilities have no ownership edges. Resolve all IDs against the
    # current account and administrator together before use, even for queued mail.
    account_id = models.BigIntegerField(unique=True)
    membership_id = models.BigIntegerField()
    issued_revision = models.PositiveIntegerField()
    revision = models.PositiveIntegerField()
    digest = models.CharField(max_length=64, unique=True)
    expires_at = models.DateTimeField(db_index=True)
    submitted_at = models.DateTimeField(null=True)
    site_id = models.BigIntegerField(null=True)
    inspection_since = models.DateTimeField(null=True)
    notified_at = models.DateTimeField(null=True)


class HourUse(models.Model):
    # The plant lock serializes decisions with purge. Keep IDs after grants end or members leave.
    plant_id = models.BigIntegerField()
    tenant_id = models.BigIntegerField()
    user_id = models.BigIntegerField(null=True)
    configuration_id = models.BigIntegerField()
    capacity_id = models.BigIntegerField()
    confirmed_kw = models.FloatField()
    needs_confirmation = models.BooleanField(default=False)
    decided_at = models.DateTimeField()
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField(null=True)
    basis = models.CharField(max_length=20)
    minutes = models.SmallIntegerField()
    grant_ids = ArrayField(models.BigIntegerField())
    expected = ArrayField(models.IntegerField())
    inventory_sha256 = models.CharField(max_length=64)
    capacity_confirmed = models.BooleanField()

    class Meta:
        constraints = (
            models.CheckConstraint(
                condition=Q(minutes__in=[15, 60], basis__in=["net_export", "ac_generation"])
                & (Q(ends_at=None) | Q(ends_at__gt=models.F("starts_at")))
                & Q(grant_ids__len=models.F("expected__len")),
                name="houruse_scope_chk",
            ),
        )
        indexes = (models.Index(fields=["plant_id", "-id"], name="houruse_plant_idx"),)
