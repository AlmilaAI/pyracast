from django.conf import settings
from django.db import models
from django.db.models import F, Q
from django.utils.translation import gettext_lazy

from pyracast.db import choices_check, json_shape_check
from pyracast.regions.models import Region


class DispatcherPhase(models.TextChoices):
    METHOD = "method", gettext_lazy("Shadow forecasts")
    RECONCILE = "reconcile", gettext_lazy("Plant preparation")
    BACKGROUND = "background", gettext_lazy("Background work")
    OUTAGE_DETECTION = "outage_detection", gettext_lazy("Outage detection")
    NOTIFICATIONS = "notifications", gettext_lazy("Notifications")
    RETENTION = "retention", gettext_lazy("Retention")
    METERING = "metering", gettext_lazy("Metering")


class DispatcherStatus(models.Model):
    phase = models.CharField(max_length=20, primary_key=True, choices=DispatcherPhase)
    attempted_at = models.DateTimeField()
    succeeded_at = models.DateTimeField(null=True)
    last_error = models.CharField(max_length=100, blank=True, default="")
    duration_ms = models.PositiveIntegerField(null=True)
    published = models.PositiveIntegerField(null=True)

    class Meta:
        constraints = (choices_check("phase", DispatcherPhase),)

    def __str__(self) -> str:
        return self.phase


class RestoreHold(models.Model):
    """Written by a database restore before any process starts; while it stands, the dispatcher
    runs no phase and publishes only mail a person asked for. A platform administrator lifts it."""

    archive = models.TextField()
    recovery = models.UUIDField(unique=True)
    held_since = models.DateTimeField()
    restored_at = models.DateTimeField()
    # Every OutboundMail row up to this id came with the archive; ids only grow after a restore.
    archive_last_mail_id = models.PositiveBigIntegerField()
    lifted_at = models.DateTimeField(null=True)
    lifted_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True)
    suppress_through = models.DateTimeField(null=True)

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("lifted_at",),
                condition=Q(lifted_at__isnull=True),
                nulls_distinct=False,
                name="%(class)s_one_standing_uniq",
            ),
            models.CheckConstraint(
                condition=Q(
                    lifted_at__isnull=True, lifted_by__isnull=True, suppress_through__isnull=True
                )
                | Q(
                    lifted_at__isnull=False, lifted_by__isnull=False, suppress_through__isnull=False
                ),
                name="%(class)s_lift_chk",
            ),
            models.CheckConstraint(
                condition=Q(held_since__lte=F("restored_at"))
                & (Q(suppress_through__isnull=True) | Q(suppress_through__lte=F("restored_at"))),
                name="%(class)s_times_chk",
            ),
            models.CheckConstraint(
                condition=~Q(archive__regex=r"^\s*$"), name="%(class)s_archive_chk"
            ),
        )


class HealthFault(models.Model):
    """One fault of the delivery health report from its first sighting to its end. A state is open
    until a report no longer sees it; an event, which names its `delivery`, is over when written."""

    key = models.CharField(max_length=60)
    region = models.ForeignKey(Region, on_delete=models.CASCADE, null=True)
    # Which of several independent causes at one plant, such as the step that waits.
    detail = models.CharField(max_length=40, blank=True, default="")
    delivery = models.ForeignKey(
        "notifications.NotificationDelivery", on_delete=models.CASCADE, null=True
    )
    began_at = models.DateTimeField()
    ended_at = models.DateTimeField(null=True)
    # The number of the operator's mail that tells the beginning, or the end, and when the log
    # took its line. All faults of one mail share it.
    began_notice = models.PositiveBigIntegerField(null=True)
    told_at = models.DateTimeField(null=True)
    ended_notice = models.PositiveBigIntegerField(null=True)
    end_told_at = models.DateTimeField(null=True)

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("key", "region", "detail"),
                condition=Q(ended_at__isnull=True),
                nulls_distinct=False,
                name="%(class)s_one_open_uniq",
            ),
            models.UniqueConstraint(
                fields=("key", "delivery"),
                condition=Q(delivery__isnull=False),
                name="%(class)s_event_uniq",
            ),
            models.CheckConstraint(
                condition=Q(ended_at__isnull=True, delivery__isnull=True)
                | Q(ended_at__gte=F("began_at")),
                name="%(class)s_end_chk",
            ),
            models.CheckConstraint(
                condition=Q(told_at__isnull=True) | Q(began_notice__isnull=False),
                name="%(class)s_told_chk",
            ),
            models.CheckConstraint(
                condition=(
                    Q(ended_notice__isnull=True)
                    | Q(began_notice__isnull=False, ended_at__isnull=False)
                )
                & (Q(end_told_at__isnull=True) | Q(ended_notice__isnull=False)),
                name="%(class)s_end_told_chk",
            ),
        )


class StatementTotals(models.Model):
    """The time each database statement had taken in all at `taken_at`, kept to see an hour's
    share, and the statement that took too much of the last hour measured."""

    taken_at = models.DateTimeField()
    seconds = models.JSONField()
    heavy_share = models.FloatField(null=True)

    class Meta:
        constraints = (
            models.CheckConstraint(condition=Q(pk=1), name="%(class)s_singleton_chk"),
            json_shape_check("seconds", "object", '$.* ? (@.type() != "number")'),
        )
