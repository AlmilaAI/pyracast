from typing import ClassVar

from django.db import models

from .runs import Road, Source


class Gap(models.TextChoices):
    # It came to the source after the last look of the morning it was meant for.
    LATE = "late"
    MISSING = "missing"
    UNREADABLE = "unreadable"


class CentreRun(models.Model):
    """One model run of a weather centre over the box of every plant, as it was read, or its gap."""

    source = models.PositiveSmallIntegerField(
        choices=[(source.value, source.name) for source in Source]
    )
    starts_at = models.DateTimeField()
    # The UTC day whose forecast the run is read for.
    day = models.DateField()
    gap = models.CharField(max_length=10, choices=Gap, blank=True, default="")
    road = models.CharField(
        max_length=6, choices=[(road.value, road.name) for road in Road], blank=True, default=""
    )
    # When the source last changed one of the run's files, and when we first found it complete.
    published_at = models.DateTimeField(null=True)
    first_seen_at = models.DateTimeField(null=True)
    read_at = models.DateTimeField()
    seconds = models.FloatField(default=0)
    downloaded_bytes = models.PositiveBigIntegerField(default=0)
    # The meaning of each axis of the values and their unit; see `values.py` for the packing.
    layout = models.JSONField(default=dict)
    sha256 = models.CharField(max_length=64, blank=True, default="")
    content = models.BinaryField(null=True)

    class Meta:
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.UniqueConstraint(fields=("source", "starts_at"), name="%(class)s_run_uniq"),
            models.CheckConstraint(
                condition=models.Q(source__in=[source.value for source in Source]),
                name="%(class)s_source_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(gap__in=["", *Gap.values]), name="%(class)s_gap_chk"
            ),
            models.CheckConstraint(
                condition=models.Q(road__in=["", *(road.value for road in Road)]),
                name="%(class)s_road_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    gap="",
                    content__isnull=False,
                    published_at__isnull=False,
                    first_seen_at__isnull=False,
                    sha256__regex="^[0-9a-f]{64}$",
                )
                & ~models.Q(road="")
                | ~models.Q(gap="") & models.Q(content__isnull=True, sha256="", road=""),
                name="%(class)s_values_chk",
            ),
        ]
        indexes: ClassVar[list[models.Index]] = [
            models.Index(fields=("source", "day"), name="centrerun_source_day_idx")
        ]
