from django.conf import settings
from django.db import models
from django.db.models import F, Q
from django.utils.translation import gettext_lazy

from pyracast.db import choices_check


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
