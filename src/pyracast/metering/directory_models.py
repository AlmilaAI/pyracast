from django.db import models
from django.db.models import F, Q
from django.utils import timezone

from pyracast.db import choices_check, lease_check
from pyracast.metering.market_calls import EpiasJobError, MarketCall, refusal_constraints


class DirectoryScope(models.TextChoices):
    REALTIME = "realtime", "Realtime"
    SETTLEMENT = "settlement", "Settlement"


class DirectoryRefreshStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    RUNNING = "running", "Running"
    SUCCEEDED = "succeeded", "Succeeded"
    FAILED = "failed", "Failed"


OPEN_REFRESH = (DirectoryRefreshStatus.PENDING, DirectoryRefreshStatus.RUNNING)


class DirectoryContent(models.Model):
    scope = models.CharField(max_length=10, choices=DirectoryScope)
    content_sha256 = models.CharField(max_length=64)
    entry_count = models.PositiveIntegerField()
    keyed_entry_count = models.PositiveIntegerField()
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = (
            choices_check("scope", DirectoryScope),
            models.UniqueConstraint(
                fields=("scope", "content_sha256"), name="directorycontent_scope_sha_uniq"
            ),
            models.UniqueConstraint(fields=("id", "scope"), name="directorycontent_id_scope_uniq"),
            models.CheckConstraint(
                condition=Q(content_sha256__regex="^[0-9a-f]{64}$"), name="directorycontent_sha_chk"
            ),
            models.CheckConstraint(
                condition=Q(
                    entry_count__gte=1,
                    keyed_entry_count__gte=1,
                    keyed_entry_count__lte=F("entry_count"),
                ),
                name="directorycontent_counts_chk",
            ),
        )


class DirectoryEntry(models.Model):
    scope = models.CharField(max_length=10, choices=DirectoryScope)
    content = models.ForeignKey(DirectoryContent, on_delete=models.PROTECT)
    provider_plant_id = models.PositiveBigIntegerField()
    eic = models.CharField(max_length=100, blank=True, default="")
    match_eic = models.CharField(max_length=100, blank=True, default="")
    name = models.CharField(max_length=300, blank=True, default="")
    short_name = models.CharField(max_length=300)

    class Meta:
        constraints = (
            choices_check("scope", DirectoryScope),
            models.UniqueConstraint(
                fields=("content", "provider_plant_id"), name="directoryentry_content_plant_uniq"
            ),
            models.CheckConstraint(
                condition=Q(provider_plant_id__gte=1), name="directoryentry_plant_id_chk"
            ),
            models.CheckConstraint(
                condition=Q(short_name__regex=r"\S")
                & (Q(scope=DirectoryScope.REALTIME) | Q(name__regex=r"\S")),
                name="directoryentry_names_chk",
            ),
        )
        indexes = (
            models.Index(
                fields=("content", "match_eic"),
                condition=~Q(match_eic=""),
                name="directoryentry_eic_idx",
            ),
        )


class DirectoryEdition(models.Model):
    scope = models.CharField(max_length=10, choices=DirectoryScope)
    content = models.ForeignKey(DirectoryContent, on_delete=models.PROTECT)
    previous_edition = models.ForeignKey("self", null=True, on_delete=models.PROTECT)
    acquired_at = models.DateTimeField()
    published_at = models.DateTimeField()
    content_changed = models.BooleanField()

    class Meta:
        constraints = (
            choices_check("scope", DirectoryScope),
            models.CheckConstraint(
                condition=~Q(previous_edition_id=F("id")), name="directoryedition_prev_diff_chk"
            ),
            models.CheckConstraint(
                condition=Q(acquired_at__lte=F("published_at")), name="directoryedition_times_chk"
            ),
        )
        indexes = (
            models.Index(
                fields=("scope", "-acquired_at", "-id"), name="directoryedition_scope_idx"
            ),
        )


class DirectoryHead(models.Model):
    scope = models.CharField(max_length=10, choices=DirectoryScope)
    current_edition = models.ForeignKey(DirectoryEdition, null=True, on_delete=models.PROTECT)
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = (
            choices_check("scope", DirectoryScope),
            models.UniqueConstraint(fields=("scope",), name="directoryhead_scope_uniq"),
        )


class DirectoryRefresh(models.Model):
    scope = models.CharField(max_length=10, choices=DirectoryScope)
    status = models.CharField(
        max_length=10, choices=DirectoryRefreshStatus, default=DirectoryRefreshStatus.PENDING
    )
    requested_at = models.DateTimeField()
    available_at = models.DateTimeField()
    attempts = models.PositiveSmallIntegerField(default=0)
    lease_token = models.UUIDField(null=True)
    lease_expires_at = models.DateTimeField(null=True)
    finished_at = models.DateTimeField(null=True)
    published_edition = models.ForeignKey(DirectoryEdition, null=True, on_delete=models.PROTECT)
    last_error = models.CharField(max_length=32, choices=EpiasJobError, blank=True, default="")
    last_call = models.CharField(max_length=20, choices=MarketCall, blank=True, default="")
    last_call_status = models.CharField(max_length=12, blank=True, default="")

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("scope",),
                condition=Q(status__in=OPEN_REFRESH),
                name="directoryrefresh_open_scope_uniq",
            ),
            choices_check("scope", DirectoryScope),
            choices_check("status", DirectoryRefreshStatus),
            choices_check("last_error", EpiasJobError, blank=True),
            lease_check((DirectoryRefreshStatus.RUNNING,)),
            *refusal_constraints(),
            models.CheckConstraint(
                condition=(
                    Q(
                        status=DirectoryRefreshStatus.SUCCEEDED,
                        finished_at__isnull=False,
                        published_edition__isnull=False,
                        last_error="",
                    )
                    | (
                        Q(
                            status=DirectoryRefreshStatus.FAILED,
                            finished_at__isnull=False,
                            published_edition__isnull=True,
                        )
                        & ~Q(last_error="")
                    )
                    | Q(
                        status__in=OPEN_REFRESH,
                        finished_at__isnull=True,
                        published_edition__isnull=True,
                    )
                ),
                name="directoryrefresh_terminal_chk",
            ),
        )
        indexes = (
            models.Index(
                fields=("available_at", "id"),
                condition=Q(status__in=OPEN_REFRESH),
                name="directoryrefresh_due_idx",
            ),
        )


class DirectoryNameNotice(models.Model):
    scope = models.CharField(max_length=10, choices=DirectoryScope)
    edition = models.ForeignKey(DirectoryEdition, on_delete=models.PROTECT)
    previous_edition = models.ForeignKey(
        DirectoryEdition, on_delete=models.PROTECT, related_name="+"
    )
    provider_plant_id = models.PositiveBigIntegerField()
    eic = models.CharField(max_length=100, blank=True, default="")
    previous_name = models.CharField(max_length=300)
    new_name = models.CharField(max_length=300)
    recorded_at = models.DateTimeField()

    class Meta:
        constraints = (
            choices_check("scope", DirectoryScope),
            models.UniqueConstraint(
                fields=("edition", "provider_plant_id"), name="directorynamenotice_ed_plant_uniq"
            ),
            models.CheckConstraint(
                condition=Q(provider_plant_id__gte=1), name="directorynamenotice_plant_id_chk"
            ),
            models.CheckConstraint(
                condition=~Q(previous_name=F("new_name"))
                & Q(previous_name__regex=r"\S", new_name__regex=r"\S"),
                name="directorynamenotice_diff_chk",
            ),
            models.CheckConstraint(
                condition=~Q(edition=F("previous_edition")), name="directorynamenotice_ed_diff_chk"
            ),
        )
        indexes = (
            models.Index(
                fields=("scope", "provider_plant_id", "-recorded_at"),
                name="directorynamenotice_id_idx",
            ),
        )


class DirectoryConflict(models.Model):
    # No foreign key: recording a busy region must never wait for its owner.
    is_connection = models.BooleanField()
    target_id = models.PositiveBigIntegerField()
    version = models.JSONField()
    passes = models.PositiveSmallIntegerField(default=0)

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("is_connection", "target_id", "version"),
                name="directoryconflict_identity_uniq",
            ),
            models.CheckConstraint(condition=Q(passes__lte=2), name="directoryconflict_passes_chk"),
        )
