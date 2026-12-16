from decimal import Decimal

from django.conf import settings
from django.contrib.postgres.constraints import ExclusionConstraint
from django.contrib.postgres.fields import RangeBoundary, RangeOperators
from django.db import models
from django.db.models import F, Q
from django.db.models.functions import Extract, Mod
from django.db.models.lookups import Exact

from pyracast.db import choices_check
from pyracast.eic import EIC_PATTERN
from pyracast.plants.models import DateRange as DateRange
from pyracast.plants.models import MeasurementBasis


class OfficialScheduleSource(models.TextChoices):
    MANUAL = "manual", "Manually verified"
    EPIAS_PMS = "epias_pms", "EPİAŞ plant catalog"


class OfficialScheduleMapping(models.Model):
    plant = models.ForeignKey("plants.Plant", on_delete=models.PROTECT)
    starts_on = models.DateField()
    ends_before = models.DateField(null=True)
    measurement_basis = models.CharField(max_length=16, choices=MeasurementBasis, null=True)
    configured_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    revoked_at = models.DateTimeField(null=True)
    revoked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name="+"
    )
    source = models.CharField(
        max_length=12, choices=OfficialScheduleSource, default=OfficialScheduleSource.MANUAL
    )
    connection_revision = models.ForeignKey(
        "metering.EpiasConnectionRevision", null=True, on_delete=models.PROTECT, related_name="+"
    )
    verified_revision = models.ForeignKey(
        "metering.EpiasConnectionRevision", null=True, on_delete=models.PROTECT, related_name="+"
    )
    # The plant code the link was set for; a plan of a link without one is never compared.
    plant_eic = models.CharField(max_length=16, null=True)
    pms_plant_id = models.PositiveBigIntegerField(null=True)
    catalogue_contradicted_on = models.DateField(null=True)

    class Meta:
        constraints = (
            models.CheckConstraint(
                condition=Q(ends_before__isnull=True) | Q(ends_before__gt=F("starts_on")),
                name="%(class)s_ends_before_chk",
            ),
            choices_check("measurement_basis", MeasurementBasis),
            choices_check("source", OfficialScheduleSource),
            models.CheckConstraint(
                condition=Q(
                    Q(plant_eic__isnull=True)
                    | Q(plant_eic="")
                    | Q(plant_eic__regex=rf"^{EIC_PATTERN}$"),
                    source=OfficialScheduleSource.MANUAL,
                    connection_revision__isnull=True,
                    verified_revision__isnull=True,
                    pms_plant_id__isnull=True,
                )
                | Q(
                    source=OfficialScheduleSource.EPIAS_PMS,
                    connection_revision__isnull=False,
                    verified_revision__isnull=False,
                    configured_by__isnull=True,
                    measurement_basis__isnull=True,
                    plant_eic__isnull=False,
                    plant_eic__regex=rf"^{EIC_PATTERN}$",
                    pms_plant_id__isnull=False,
                    pms_plant_id__gte=1,
                    catalogue_contradicted_on__isnull=True,
                ),
                name="%(class)s_provenance_chk",
            ),
            models.CheckConstraint(
                condition=Q(revoked_by__isnull=True) | Q(revoked_at__isnull=False),
                name="%(class)s_revoked_by_chk",
            ),
            ExclusionConstraint(
                name="%(class)s_plant_period_excl",
                condition=Q(revoked_at__isnull=True),
                expressions=(
                    ("plant", RangeOperators.EQUAL),
                    ("source", RangeOperators.EQUAL),
                    (
                        DateRange("starts_on", "ends_before", RangeBoundary()),
                        RangeOperators.OVERLAPS,
                    ),
                ),
            ),
        )


class OfficialScheduleBasis(models.Model):
    mapping = models.ForeignKey(
        OfficialScheduleMapping, on_delete=models.PROTECT, related_name="basis_confirmations"
    )
    starts_on = models.DateField()
    measurement_basis = models.CharField(max_length=16, choices=MeasurementBasis)
    confirmed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    confirmed_at = models.DateTimeField()

    class Meta:
        constraints = (choices_check("measurement_basis", MeasurementBasis),)
        indexes = (
            models.Index(
                fields=("mapping", "-starts_on", "-confirmed_at"),
                name="officialschedulebasis_date_idx",
            ),
        )


class OfficialScheduleUnit(models.Model):
    mapping = models.ForeignKey(
        OfficialScheduleMapping, on_delete=models.PROTECT, related_name="units"
    )
    organization_id = models.PositiveBigIntegerField()
    uevcb_id = models.PositiveBigIntegerField()
    uevcb_eic = models.CharField(max_length=16)
    name = models.CharField(max_length=300, blank=True, default="")

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("mapping", "uevcb_id"), name="%(class)s_mapping_id_uniq"
            ),
            models.UniqueConstraint(
                fields=("mapping", "uevcb_eic"), name="%(class)s_mapping_eic_uniq"
            ),
            models.CheckConstraint(
                condition=Q(
                    organization_id__gte=1, uevcb_id__gte=1, uevcb_eic__regex=rf"^{EIC_PATTERN}$"
                ),
                name="%(class)s_identity_chk",
            ),
        )


class OfficialScheduleSnapshot(models.Model):
    mapping = models.ForeignKey(OfficialScheduleMapping, on_delete=models.PROTECT)
    target_date = models.DateField()
    retrieved_at = models.DateTimeField()
    content_sha256 = models.CharField(max_length=64)
    unit_series = models.JSONField(default=list)

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("mapping", "target_date", "retrieved_at"), name="%(class)s_retrieval_uniq"
            ),
            models.CheckConstraint(
                condition=Q(content_sha256__regex=r"^[0-9a-f]{64}$"),
                name="%(class)s_content_sha256_chk",
            ),
        )


class OfficialScheduleHour(models.Model):
    snapshot = models.ForeignKey(OfficialScheduleSnapshot, on_delete=models.PROTECT)
    interval_start = models.DateTimeField()
    planned_mwh = models.DecimalField(max_digits=15, decimal_places=6)

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("snapshot", "interval_start"), name="%(class)s_snapshot_start_uniq"
            ),
            models.CheckConstraint(
                condition=Exact(Mod(Extract("interval_start", "epoch"), 3600), 0),
                name="%(class)s_interval_start_chk",
            ),
            models.CheckConstraint(
                condition=Q(planned_mwh__gte=0, planned_mwh__lt=Decimal("1e9")),
                name="%(class)s_planned_mwh_chk",
            ),
        )


class OfficialSubscription(models.Model):
    mapping = models.ForeignKey(
        OfficialScheduleMapping, on_delete=models.PROTECT, related_name="subscriptions"
    )
    resource = models.ForeignKey(
        "metering.OfficialResource", on_delete=models.PROTECT, related_name="subscriptions"
    )
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    deactivated_at = models.DateTimeField(null=True)

    class Meta:
        indexes = (
            models.Index(fields=("resource", "active"), name="officialsubscription_res_idx"),
        )
        constraints = (
            models.UniqueConstraint(
                fields=("mapping", "resource"), name="officialsubscription_pair_uniq"
            ),
            models.CheckConstraint(
                condition=Q(active=True, deactivated_at__isnull=True)
                | Q(active=False, deactivated_at__isnull=False),
                name="officialsubscription_active_chk",
            ),
        )


class OfficialInput(models.Model):
    snapshot = models.ForeignKey(
        OfficialScheduleSnapshot, on_delete=models.PROTECT, related_name="inputs"
    )
    edition = models.ForeignKey("metering.OfficialEdition", on_delete=models.PROTECT)
    uevcb_eic = models.CharField(max_length=16)
    organization_id = models.PositiveBigIntegerField()
    uevcb_id = models.PositiveBigIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("snapshot", "uevcb_eic"), name="officialinput_unit_uniq"
            ),
            models.UniqueConstraint(
                fields=("snapshot", "edition"), name="officialinput_edition_uniq"
            ),
            models.CheckConstraint(
                condition=Q(
                    uevcb_eic__regex=rf"^{EIC_PATTERN}$", organization_id__gte=1, uevcb_id__gte=1
                ),
                name="officialinput_identity_chk",
            ),
        )
