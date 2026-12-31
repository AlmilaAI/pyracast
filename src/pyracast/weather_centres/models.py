from typing import ClassVar

from django.db import models

from .runs import CENTRE_SOURCES, Road, Source


class Gap(models.TextChoices):
    MISSING = "missing"
    UNREADABLE = "unreadable"


class CentreRun(models.Model):
    @property
    def row_version(self) -> str:
        return str(self.__dict__["_map_version"])

    source = models.PositiveSmallIntegerField(
        choices=[(source.value, source.name) for source in CENTRE_SOURCES]
    )
    starts_at = models.DateTimeField()
    part = models.PositiveIntegerField(default=0, db_default=0)
    # The UTC day whose forecast the run is read for.
    day = models.DateField()
    gap = models.CharField(max_length=10, choices=Gap, blank=True, default="")
    road = models.CharField(
        max_length=6, choices=[(road.value, road.name) for road in Road], blank=True, default=""
    )
    # When the source last changed one of the run's files (if it does not say, when all were read;
    # for an archived run `weathernext_arrival`, with the true time as `written_at` in the layout),
    # and when we first found it complete.
    published_at = models.DateTimeField(null=True)
    first_seen_at = models.DateTimeField(null=True)
    read_at = models.DateTimeField()
    seconds = models.FloatField(default=0)
    downloaded_bytes = models.PositiveBigIntegerField(default=0)
    # The meaning of each axis of the values and their unit; see `values.py` for the packing.
    # Migration 0007 maintains a STORED NOT NULL `layout_sha256` column from `layout` for
    # `past_inputs.py` so fingerprint queries avoid detoasting `layout`.
    layout = models.JSONField(default=dict)
    sha256 = models.CharField(max_length=64, blank=True, default="")
    content = models.BinaryField(null=True)

    class Meta:
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.UniqueConstraint(
                fields=("source", "starts_at", "day", "part"), name="%(class)s_run_uniq"
            ),
            models.CheckConstraint(
                condition=models.Q(source__in=[source.value for source in CENTRE_SOURCES]),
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


class WeatherNextBox(models.Model):
    starts_at = models.DateTimeField(primary_key=True)
    published_at = models.DateTimeField()
    first_seen_at = models.DateTimeField()
    downloaded_bytes = models.PositiveBigIntegerField()
    content = models.BinaryField()


class CountryRun(models.Model):
    """A run of ECMWF's models over the country (`country.py`), from which the past of new points
    is cut. Without content it is still to be read, not before `next_ask_at`."""

    source = models.PositiveSmallIntegerField()
    starts_at = models.DateTimeField()
    next_ask_at = models.DateTimeField(null=True)
    failures = models.PositiveSmallIntegerField(default=0, db_default=0)
    road = models.CharField(max_length=6, blank=True, default="")
    # When the centre last changed one of the run's files.
    published_at = models.DateTimeField(null=True)
    # Without content, when the last try failed; empty while the run is on its way to a worker.
    read_at = models.DateTimeField(null=True)
    downloaded_bytes = models.PositiveBigIntegerField(default=0)
    sha256 = models.CharField(max_length=64, blank=True, default="")
    content = models.BinaryField(null=True)

    class Meta:
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.UniqueConstraint(fields=("source", "starts_at"), name="%(class)s_run_uniq"),
            models.CheckConstraint(
                condition=models.Q(
                    next_ask_at__isnull=True,
                    published_at__isnull=False,
                    read_at__isnull=False,
                    sha256__regex="^[0-9a-f]{64}$",
                    content__isnull=False,
                )
                & ~models.Q(road="")
                | models.Q(next_ask_at__isnull=False, content__isnull=True),
                name="%(class)s_content_chk",
            ),
        ]


class WeatherNextRenewal(models.Model):
    starts_at = models.DateTimeField()
    day = models.DateField()
    published_at = models.DateTimeField()
    first_seen_at = models.DateTimeField()
    versions = models.JSONField()
    content = models.BinaryField()

    class Meta:
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.UniqueConstraint(
                fields=("starts_at", "day"), name="weathernextrenewal_start_day_uniq"
            ),
        ]


class CentreRunState(models.Model):
    """Per-run asking schedule, failure backoff, road waits and renewal refusals.

    Never a second truth about what is stored: held status is always judged from CentreRun rows.
    """

    source = models.PositiveSmallIntegerField(
        choices=[(source.value, source.name) for source in Source]
    )
    starts_at = models.DateTimeField()
    next_ask_at = models.DateTimeField(null=True)
    renewal_next_ask_at = models.DateTimeField(null=True)
    renewal_broken_answers = models.PositiveIntegerField(default=0, db_default=0)
    dispatched_at = models.DateTimeField(null=True)
    last_asked_at = models.DateTimeField(null=True)
    broken_answers = models.PositiveIntegerField(default=0, db_default=0)
    last_error = models.CharField(max_length=64, blank=True, default="")
    first_seen_at = models.DateTimeField(null=True)
    held_at = models.DateTimeField(null=True)
    # Road value -> ISO-8601 UTC timestamp until which 429/503 pauses that road for this run.
    road_waits = models.JSONField(default=dict)
    # "YYYY-MM-DD|lat,lon" -> renewal refusal count before a durable gap;
    # "box|lat,lon" -> point refused by the stored WeatherNextBox (offered once).
    point_refusals = models.JSONField(default=dict)

    class Meta:
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.UniqueConstraint(fields=("source", "starts_at"), name="%(class)s_run_uniq"),
            models.CheckConstraint(
                condition=models.Q(source__in=[source.value for source in Source]),
                name="%(class)s_source_chk",
            ),
        ]
