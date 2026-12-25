from datetime import datetime, timedelta
from typing import Self, cast

from django.conf import settings
from django.contrib.postgres.fields import ArrayField
from django.db import models
from django.db.models import DateTimeField, Expression, ExpressionWrapper, F
from django.db.models.functions import Greatest
from django.utils.translation import gettext_lazy

from pyracast.accounts.models import Tenant
from pyracast.db import choices_check, json_shape_check

RETENTION = timedelta(days=30)
PURGE_WARNING_LEAD = timedelta(days=7)
NAME_MAX_LENGTH = 200
NAME_INVISIBLE_CHARACTER = gettext_lazy(
    "The plant name contains an invisible character. Type the name again."
)


class RegionStatus(models.TextChoices):
    PENDING = "pending", gettext_lazy("In review")
    APPROVED = "approved", gettext_lazy("Approved")
    SUSPENDED = "suspended", gettext_lazy("Suspended")
    REJECTED = "rejected", gettext_lazy("Not approved")


class LocationChangeStatus(models.TextChoices):
    PENDING = "pending", gettext_lazy("In review")
    APPROVED = "approved", gettext_lazy("Approved")
    REJECTED = "rejected", gettext_lazy("Rejected")
    WITHDRAWN = "withdrawn", gettext_lazy("Withdrawn")


class AuditAction(models.TextChoices):
    REGION_CREATED = "region_created", gettext_lazy("Plant sent for approval")
    REGION_RENAMED = "region_renamed", gettext_lazy("Plant renamed")
    LOCATION_CHANGE_REQUESTED = (
        "location_change_requested",
        gettext_lazy("Location change requested"),
    )
    LOCATION_CHANGE_APPROVED = "location_change_approved", gettext_lazy("Location change approved")
    LOCATION_CHANGE_REJECTED = "location_change_rejected", gettext_lazy("Location change rejected")
    LOCATION_CHANGE_WITHDRAWN = (
        "location_change_withdrawn",
        gettext_lazy("Location change withdrawn"),
    )
    LOCATION_CHANGE_REBASED = (
        "location_change_rebased",
        gettext_lazy("Location change request moved to the new revision"),
    )
    BINDING_CONFIGURED = "binding_configured", gettext_lazy("Provider connection configured")
    CONNECTION_VALIDATED = "connection_validated", gettext_lazy("Provider connection validated")
    CONNECTION_VALIDATION_FAILED = (
        "connection_validation_failed",
        gettext_lazy("Provider connection validation failed"),
    )
    REGION_APPROVED = "region_approved", gettext_lazy("Plant approved")
    REGION_REJECTED = "region_rejected", gettext_lazy("Plant not approved")
    REGION_SUSPENDED = "region_suspended", gettext_lazy("Plant suspended")
    REGION_RESUBMITTED = "region_resubmitted", gettext_lazy("Plant sent for approval again")
    REGION_TRASHED = "region_trashed", gettext_lazy("Plant moved to recycle bin")
    REGION_RESTORED = "region_restored", gettext_lazy("Plant restored")
    COLLECTION_SCHEDULE_UPDATED = (
        "collection_schedule_updated",
        gettext_lazy("Forecast update times changed"),
    )
    REMINDER_SCHEDULE_UPDATED = (
        "reminder_schedule_updated",
        gettext_lazy("Forecast email updated"),
    )
    DELIVERY_ENDED = "delivery_ended", gettext_lazy("Forecast delivery turned off")
    DELIVERY_RESUMED = "delivery_resumed", gettext_lazy("Forecast delivery turned on again")
    HISTORICAL_REFERENCE_IMPORTED = (
        "historical_reference_imported",
        gettext_lazy("Historical reference imported"),
    )
    REFERENCE_CAPACITY_NORMALIZED = (
        "reference_capacity_normalized",
        gettext_lazy("Reference capacity normalized"),
    )
    PROVIDER_ACCOUNT_CREATED = "provider_account_created", gettext_lazy("Provider account created")
    PROVIDER_SECRET_ROTATED = "provider_secret_rotated", gettext_lazy("Provider key rotated")
    PROVIDER_COOLDOWN_CLEARED = (
        "provider_cooldown_cleared",
        gettext_lazy("Provider request pause cleared"),
    )


def location_coordinate(field: str) -> models.Func:
    return models.Func(
        models.F(field),
        template="ROUND((%(expressions)s)::numeric, 6)",
        output_field=models.DecimalField(max_digits=10, decimal_places=6),
    )


def active_region(path: str = "") -> models.Q:
    """Rows whose region, reached through `path` (for example "binding__region__"), is not in
    the trash."""
    return models.Q(**{f"{path}deleted_at__isnull": True})


def approved_at_current_revision(path: str = "") -> models.Q:
    return models.Q(
        **{
            f"{path}status": RegionStatus.APPROVED,
            f"{path}revision": models.F(f"{path}approved_revision"),
        }
    )


class RegionQuerySet[M: Region = Region, Row = M](models.QuerySet[M, Row]):
    def active(self) -> Self:
        return self.filter(active_region())

    def trashed(self) -> Self:
        return self.filter(deleted_at__isnull=False)


class Region(models.Model):
    tenant = models.ForeignKey(Tenant, on_delete=models.PROTECT)
    name = models.CharField(max_length=NAME_MAX_LENGTH)
    latitude = models.FloatField()
    longitude = models.FloatField()
    timezone = models.CharField(max_length=100)
    revision = models.PositiveIntegerField(default=1)
    status = models.CharField(max_length=20, choices=RegionStatus, default=RegionStatus.PENDING)
    approved_revision = models.PositiveIntegerField(null=True)
    approved_at = models.DateTimeField(null=True)
    approved_binding = models.ForeignKey(
        "connections.SiteBinding", on_delete=models.PROTECT, null=True, related_name="approvals"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    # From this midnight of the plant on no forecast leaves and coming days stay closed; only the
    # operator sets it. Null: delivered.
    delivery_ends_at = models.DateTimeField(null=True)
    deleted_at = models.DateTimeField(null=True, db_index=True)
    # Set by the first purge transaction; such a region can no longer be restored.
    purge_started_at = models.DateTimeField(null=True)
    # Set when the administrators are warned before the purge, cleared by a restore. Regions
    # already in the trash when the column was added carry the migration time: never warned.
    purge_warning_sent_at = models.DateTimeField(null=True)
    # Set when a restore hold is lifted near the purge, so the warning sent again can be read
    # before it; the purge waits for the later of this and the end of the retention period.
    purge_not_before = models.DateTimeField(null=True)
    # What the first purge transaction found, for the record of the purge that ends later:
    # plant ids and "provider:account:site" of every binding.
    purge_plant_ids = ArrayField(models.BigIntegerField(), null=True)
    purge_bindings = ArrayField(models.TextField(), null=True)

    objects = RegionQuerySet.as_manager()

    class Meta:
        constraints = (
            models.UniqueConstraint(
                models.F("tenant"),
                location_coordinate("latitude"),
                location_coordinate("longitude"),
                condition=active_region(),
                name="%(class)s_tenant_location_uniq",
            ),
            models.CheckConstraint(
                condition=models.Q(latitude__gte=-90, latitude__lte=90),
                name="%(class)s_latitude_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(longitude__gte=-180, longitude__lte=180),
                name="%(class)s_longitude_chk",
            ),
            choices_check("status", RegionStatus),
            models.CheckConstraint(
                condition=~models.Q(status=RegionStatus.APPROVED)
                | models.Q(approved_revision__isnull=False, approved_at__isnull=False),
                name="%(class)s_status_approved_revision_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    purge_started_at__isnull=True,
                    purge_plant_ids__isnull=True,
                    purge_bindings__isnull=True,
                )
                | models.Q(
                    purge_started_at__isnull=False,
                    purge_plant_ids__isnull=False,
                    purge_bindings__isnull=False,
                ),
                name="%(class)s_purge_found_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(purge_not_before__isnull=True)
                | models.Q(deleted_at__isnull=False),
                name="%(class)s_purge_not_before_chk",
            ),
        )

    def __str__(self) -> str:
        return self.name


def purge_due() -> Expression:
    """When a trashed region's purge is due; null for a region in use. PostgreSQL's GREATEST
    ignores a null `purge_not_before`."""
    return Greatest(
        ExpressionWrapper(F("deleted_at") + RETENTION, output_field=DateTimeField()),
        F("purge_not_before"),
        output_field=DateTimeField(),
    )


def purge_due_of(region: Region) -> datetime:
    due = cast(datetime, region.deleted_at) + RETENTION
    return due if region.purge_not_before is None else max(due, region.purge_not_before)


class RegionLocationChangeRequest(models.Model):
    region = models.ForeignKey(Region, on_delete=models.CASCADE)
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="region_location_requests"
    )
    base_revision = models.PositiveIntegerField()
    latitude = models.FloatField()
    longitude = models.FloatField()
    timezone = models.CharField(max_length=100)
    reason = models.CharField(max_length=1000, blank=True)
    status = models.CharField(
        max_length=20, choices=LocationChangeStatus, default=LocationChangeStatus.PENDING
    )
    created_at = models.DateTimeField(auto_now_add=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        related_name="reviewed_region_location_requests",
    )
    reviewed_at = models.DateTimeField(null=True)
    decision_reason = models.CharField(max_length=500, blank=True, default="")

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("region",),
                condition=models.Q(status=LocationChangeStatus.PENDING),
                name="%(class)s_region_uniq",
            ),
            models.CheckConstraint(
                condition=models.Q(latitude__gte=-90, latitude__lte=90),
                name="%(class)s_latitude_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(longitude__gte=-180, longitude__lte=180),
                name="%(class)s_longitude_chk",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        status=LocationChangeStatus.PENDING,
                        reviewed_by__isnull=True,
                        reviewed_at__isnull=True,
                        decision_reason="",
                    )
                    | models.Q(
                        status=LocationChangeStatus.WITHDRAWN,
                        reviewed_by__isnull=True,
                        reviewed_at__isnull=False,
                        decision_reason="",
                    )
                    | models.Q(
                        status__in=(LocationChangeStatus.APPROVED, LocationChangeStatus.REJECTED),
                        reviewed_by__isnull=False,
                        reviewed_at__isnull=False,
                    )
                ),
                name="%(class)s_review_chk",
            ),
            choices_check("status", LocationChangeStatus),
        )

    def __str__(self) -> str:
        return f"Location change {self.pk} of region {self.region_id}: {self.status}"


class AuditEvent(models.Model):
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    region = models.ForeignKey(Region, on_delete=models.PROTECT, null=True)
    provider_account = models.ForeignKey(
        "connections.ProviderAccount", on_delete=models.PROTECT, null=True
    )
    action = models.CharField(max_length=40, choices=AuditAction)
    revision = models.PositiveIntegerField()
    details = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = (
            models.CheckConstraint(
                condition=(
                    models.Q(region__isnull=False, provider_account__isnull=True)
                    | models.Q(region__isnull=True, provider_account__isnull=False)
                ),
                name="%(class)s_target_chk",
            ),
            choices_check("action", AuditAction),
            json_shape_check("details", "object"),
        )

    def __str__(self) -> str:
        return f"{self.action} at revision {self.revision}"
