import uuid
from datetime import time

from django.conf import settings
from django.contrib.postgres.fields import ArrayField
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils.text import capfirst
from django.utils.translation import gettext_lazy

from pyracast.accounts.models import Language, Membership, Tenant
from pyracast.db import choices_check, json_shape, lease_check
from pyracast.plants.models import MethodIssue, MethodIssueVersion
from pyracast.regions.models import Region

# The recipients a mail server must accept for one message (RFC 5321, section 4.5.3.1.8).
MAX_RECIPIENT_LIMIT = 100
UNREACHABLE_REASON_MAX_LENGTH = 300


def default_send_time() -> time:
    return DEFAULT_SEND_TIME


class NotificationSettings(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    max_recipients = models.PositiveSmallIntegerField(
        default=5,
        validators=[MinValueValidator(1), MaxValueValidator(MAX_RECIPIENT_LIMIT)],
        verbose_name=gettext_lazy("Recipients per plant"),
        help_text=gettext_lazy(
            "Lowering the limit pauses the forecast email of plants whose saved recipient list "
            "is over it. The lists are kept. Once a list is shortened or the limit is raised, "
            "the next forecast emails are sent at their scheduled times."
        ),
    )

    class Meta:
        verbose_name = gettext_lazy("forecast email settings")
        verbose_name_plural = gettext_lazy("forecast email settings")
        constraints = (
            models.CheckConstraint(condition=models.Q(pk=1), name="%(class)s_id_chk"),
            models.CheckConstraint(
                condition=models.Q(max_recipients__gte=1, max_recipients__lte=MAX_RECIPIENT_LIMIT),
                name="%(class)s_max_recipients_chk",
            ),
        )

    def __str__(self) -> str:
        return capfirst(str(self._meta.verbose_name))


class RecipientRole(models.TextChoices):
    TO = "to", "To"
    CC = "cc", "Cc"
    BCC = "bcc", "Bcc"


DEFAULT_SEND_TIME = time(9)
# Before 09:00 the morning's forecast is not ready yet.
SEND_TIMES = tuple(time(*divmod(minute, 60)) for minute in range(9 * 60, 20 * 60 + 1, 30))


class ForecastUpdates(models.TextChoices):
    NONE = "none", gettext_lazy("Do not send again")
    PLAN = "plan", gettext_lazy("Send again until 15:30")
    DAY = "day", gettext_lazy("Send again throughout the day")


class ReminderSchedule(models.Model):
    configured_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True
    )
    region = models.ForeignKey(Region, on_delete=models.CASCADE)
    enabled = models.BooleanField(default=False)
    include_workspace_members = models.BooleanField(default=False)
    hide_recipients = models.BooleanField(default=True)
    stopped_recipients = ArrayField(models.TextField(), default=list, db_default=[])
    effective_from = models.DateTimeField()
    language = models.CharField(max_length=2, choices=Language, default=Language.EN)
    revision = models.PositiveIntegerField(default=0)
    send_time = models.TimeField(default=default_send_time, db_default=DEFAULT_SEND_TIME)
    updates = models.CharField(
        max_length=4,
        choices=ForecastUpdates,
        default=ForecastUpdates.PLAN,
        db_default=ForecastUpdates.PLAN,
    )
    # The days of the mails that asked the workspace administrators for the step the first email
    # waits for, written once such a mail left or may have left. Nothing clears them: a plant gets
    # two at most.
    step_asked_on = models.DateField(null=True)
    step_asked_again_on = models.DateField(null=True)

    class Meta:
        constraints = (
            models.UniqueConstraint(fields=("region",), name="%(class)s_region_uniq"),
            models.CheckConstraint(
                condition=models.Q(step_asked_again_on__isnull=True)
                | models.Q(
                    step_asked_on__isnull=False,
                    step_asked_again_on__gt=models.F("step_asked_on"),
                ),
                name="%(class)s_step_asked_chk",
            ),
            choices_check("language", Language),
            choices_check("updates", ForecastUpdates),
            models.CheckConstraint(
                condition=models.Q(send_time__in=SEND_TIMES), name="%(class)s_send_time_chk"
            ),
        )

    def __str__(self) -> str:
        return f"Forecast email of region {self.region_id}"


class Cardinality(models.Func):
    function = "cardinality"
    output_field = models.IntegerField()


class Dimensions(models.Func):
    function = "array_ndims"
    output_field = models.IntegerField()


class AllPositive(models.Func):
    # A null element makes the comparison unknown, which IS TRUE refuses like an id below 1.
    template = "(1 <= ALL(%(expressions)s)) IS TRUE"
    output_field = models.BooleanField()


class ReminderRecipient(models.Model):
    schedule = models.ForeignKey(
        ReminderSchedule, on_delete=models.CASCADE, related_name="recipient_rows"
    )
    address = models.TextField()
    # `recipients.recipient_key(address)`, the identity: for uniqueness and departure selection.
    key = models.TextField()
    role = models.CharField(max_length=3, choices=RecipientRole, blank=True, default="")
    address_only_bcc = models.BooleanField(default=False)
    # Plain membership ids, like the ties: the address's members when its To or Cc was chosen.
    role_members = ArrayField(models.BigIntegerField(), blank=True, default=list)

    class Meta:
        ordering = ("pk",)
        constraints = (
            models.UniqueConstraint(fields=("schedule", "key"), name="%(class)s_schedule_key_uniq"),
            choices_check("role", RecipientRole, blank=True),
            models.CheckConstraint(
                condition=models.Q(address_only_bcc=False) | models.Q(role=RecipientRole.BCC),
                name="%(class)s_address_only_bcc_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(models.lookups.Exact(Cardinality("role_members"), 0))
                | models.Q(
                    models.lookups.Exact(Dimensions("role_members"), 1),
                    AllPositive("role_members"),
                    role__in=[RecipientRole.TO, RecipientRole.CC],
                ),
                name="%(class)s_role_members_chk",
            ),
        )

    def __str__(self) -> str:
        return f"Recipient {self.pk} of schedule {self.schedule_id}"


class ReminderRecipientTie(models.Model):
    recipient = models.ForeignKey(ReminderRecipient, on_delete=models.CASCADE, related_name="ties")
    # A plain id, not a foreign key: a tie to a removed membership keeps its address ineligible.
    membership_id = models.PositiveBigIntegerField()

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("recipient", "membership_id"), name="%(class)s_recipient_membership_uniq"
            ),
        )

    def __str__(self) -> str:
        return f"Recipient {self.recipient_id} tied to membership {self.membership_id}"


class ReminderMemberRole(models.Model):
    schedule = models.ForeignKey(
        ReminderSchedule, on_delete=models.CASCADE, related_name="member_roles"
    )
    membership = models.ForeignKey(Membership, on_delete=models.CASCADE)
    role = models.CharField(max_length=3, choices=RecipientRole)

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("schedule", "membership"), name="%(class)s_schedule_membership_uniq"
            ),
            choices_check("role", RecipientRole),
        )

    def __str__(self) -> str:
        return f"Role of membership {self.membership_id} in schedule {self.schedule_id}"


class NotificationDeliveryError(models.TextChoices):
    MISSED_SCHEDULE = "missed_schedule", gettext_lazy("Missed schedule")
    DELIVERY_DEADLINE_EXCEEDED = (
        "delivery_deadline_exceeded",
        gettext_lazy("Delivery deadline exceeded"),
    )
    CANCELLED_BY_SETTINGS_CHANGE = (
        "cancelled_by_settings_change",
        gettext_lazy("Cancelled by settings change"),
    )
    SCHEDULE_OR_AUTHORITY_CHANGED = (
        "schedule_or_authority_changed",
        gettext_lazy("Schedule or authority changed"),
    )
    NO_RECIPIENTS = "no_recipients", gettext_lazy("No recipients")
    INVALID_RECIPIENT = "invalid_recipient", gettext_lazy("Invalid recipient")
    RECIPIENT_LIMIT_EXCEEDED = "recipient_limit_exceeded", gettext_lazy("Recipient limit exceeded")
    DEFINITION_TRASHED = "definition_trashed", gettext_lazy("Plant in recycle bin")
    INTERRUPTED_SEND = "interrupted_send", gettext_lazy("Interrupted during sending")
    INTERRUPTED_CONNECTION = "interrupted_connection", gettext_lazy("Interrupted before sending")
    # Every MailFailure code is a member: send failures store error.code here.
    MAIL_NOT_SENT = "mail_not_sent", gettext_lazy("Mail not sent")
    MAIL_CONFIGURATION_INVALID = (
        "mail_configuration_invalid",
        gettext_lazy("Mail configuration invalid"),
    )
    MAIL_CREDENTIALS_REJECTED = (
        "mail_credentials_rejected",
        gettext_lazy("Mail credentials rejected"),
    )
    MAIL_AUTHORIZATION_REVOKED = (
        "mail_authorization_revoked",
        gettext_lazy("Mail authorization revoked"),
    )
    MAIL_RATE_LIMITED = "mail_rate_limited", gettext_lazy("Mail rate limited")
    MAIL_REJECTED = "mail_rejected", gettext_lazy("Mail rejected")
    MAIL_SENDER_FORBIDDEN = "mail_sender_forbidden", gettext_lazy("Mail sender forbidden")
    MAIL_PREPARATION_FAILED = "mail_preparation_failed", gettext_lazy("Mail preparation failed")
    MAIL_OUTCOME_UNCERTAIN = "mail_outcome_uncertain", gettext_lazy("Mail outcome uncertain")
    # A slot an older database may have sent before it was restored: never sent again.
    RESTORED = "restored", gettext_lazy("Delivery could not be confirmed after recovery")
    PROVISIONAL_FORECAST = "provisional_forecast", gettext_lazy("Forecast still provisional")


PAUSED_DELIVERY_ERRORS = (
    NotificationDeliveryError.RECIPIENT_LIMIT_EXCEEDED,
    NotificationDeliveryError.NO_RECIPIENTS,
    NotificationDeliveryError.INVALID_RECIPIENT,
)


class PreparedMessageFormat(models.TextChoices):
    XLSX = "xlsx", "Workbook"
    PLAIN = "plain", "Plain text"


class PreparedMessageKind(models.TextChoices):
    CURRENT = "current", "Current forecast"
    SAVED_COMPLETE = "saved_complete", "Saved complete forecast"
    UNAVAILABLE = "unavailable", "Unavailable"


class ForecastMailUpdateStatus(models.TextChoices):
    UPDATING = "updating", "Updating"
    FAILED = "failed", "Could not update"


class NotificationDeliveryStatus(models.TextChoices):
    PENDING = "pending", gettext_lazy("Preparing")
    RETRY = "retry", gettext_lazy("Will retry")
    SENDING = "sending", gettext_lazy("Sending")
    SENT = "sent", gettext_lazy("Sent")
    FAILED = "failed", gettext_lazy("Not sent")
    UNCERTAIN = "uncertain", gettext_lazy("Not known whether sent")
    SKIPPED = "skipped", gettext_lazy("Skipped")
    CANCELLED = "cancelled", gettext_lazy("Cancelled")


class ForecastUpdateGate(models.TextChoices):
    SALE = "sale", gettext_lazy("Before 12:30 bids")
    PLAN = "plan", gettext_lazy("Before 15:30 plan")
    DAY = "day", gettext_lazy("Between 15:30 and 20:00")


class ForecastUpdateMailReason(models.TextChoices):
    DEFERRED_FOR_HANDOFF = (
        "deferred_for_handoff",
        gettext_lazy("Waiting for in-flight forecast email"),
    )
    # History only: from when a plant could have a second regular email a day.
    COVERED_BY_REGULAR_SLOT = (
        "covered_by_regular_slot",
        gettext_lazy("Covered by scheduled forecast email"),
    )
    NO_LONGER_MATERIAL = "no_longer_material", gettext_lazy("Change no longer material")
    AFTER_LAST_SAFE_DISPATCH = (
        "after_last_safe_dispatch",
        gettext_lazy("Changed past last safe dispatch time"),
    )
    CUTOFF_PASSED = "cutoff_passed", gettext_lazy("Gate cutoff passed")
    # History only: from when an uncertain send blocked every later update.
    AMBIGUOUS_PREDECESSOR = (
        "ambiguous_predecessor",
        gettext_lazy("Blocked by uncertain prior email"),
    )
    UNCOMPARABLE_PREDECESSOR = (
        "uncomparable_predecessor",
        gettext_lazy("Prior email evidence incomplete"),
    )
    RESTORED = "restored", gettext_lazy("Suppressed after database recovery")


class NotificationDelivery(models.Model):
    gate = models.CharField(
        max_length=8, choices=ForecastUpdateGate, blank=True, default="", db_default=""
    )
    target_date = models.DateField(null=True)
    cutoff_at = models.DateTimeField(null=True)
    predecessor = models.ForeignKey("self", on_delete=models.PROTECT, null=True, related_name="+")
    source_changed_at = models.DateTimeField(null=True)
    update_decision_reason = models.CharField(
        max_length=32, choices=ForecastUpdateMailReason, blank=True, default="", db_default=""
    )
    schedule = models.ForeignKey(ReminderSchedule, on_delete=models.CASCADE)
    scheduled_for = models.DateTimeField()
    status = models.CharField(
        max_length=20,
        choices=NotificationDeliveryStatus,
        default=NotificationDeliveryStatus.PENDING,
    )
    available_at = models.DateTimeField()
    attempts = models.PositiveIntegerField(default=0)
    # Attempts in a row whose worker died before the transmit marker.
    interrupted_attempts = models.PositiveSmallIntegerField(default=0, db_default=0)
    lease_token = models.UUIDField(null=True)
    lease_expires_at = models.DateTimeField(null=True)
    language = models.CharField(max_length=2, choices=Language, default=Language.EN)
    method_issue = models.ForeignKey(MethodIssue, on_delete=models.PROTECT, null=True)
    today_issue = models.ForeignKey(
        MethodIssue, on_delete=models.PROTECT, null=True, related_name="+"
    )
    method_issue_version = models.ForeignKey(
        MethodIssueVersion, on_delete=models.PROTECT, null=True, related_name="+"
    )
    today_issue_version = models.ForeignKey(
        MethodIssueVersion, on_delete=models.PROTECT, null=True, related_name="+"
    )
    # NULL beside served minutes means that the outages could not be read, without them that
    # there is no issue; [] means proven empty overlay for that day.
    today_overlay_revision_ids = models.JSONField(null=True)
    tomorrow_overlay_revision_ids = models.JSONField(null=True)
    today_served_minutes = models.PositiveSmallIntegerField(null=True)
    tomorrow_served_minutes = models.PositiveSmallIntegerField(null=True)
    today_update_status = models.CharField(
        max_length=16, choices=ForecastMailUpdateStatus, blank=True, default=""
    )
    tomorrow_update_status = models.CharField(
        max_length=16, choices=ForecastMailUpdateStatus, blank=True, default=""
    )
    forecast_update_waited_at = models.DateTimeField(null=True)
    region_revision = models.PositiveIntegerField(gettext_lazy("Location revision"))
    preparation_deadline = models.DateTimeField()
    # The retention sweep clears the rendered mail and recipient rows together.
    prepared_message = models.JSONField(null=True)
    recipient_count = models.PositiveIntegerField(null=True)
    forecast_kind = models.CharField(
        max_length=14, choices=PreparedMessageKind, blank=True, default=""
    )
    # Whether tomorrow's energy was complete; unknown for an unavailable forecast.
    forecast_complete = models.BooleanField(null=True)
    prepared_at = models.DateTimeField(null=True)
    transmit_started_at = models.DateTimeField(null=True)
    sent_at = models.DateTimeField(null=True)
    last_error = models.CharField(
        max_length=40, choices=NotificationDeliveryError, blank=True, default=""
    )
    message_token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("schedule", "scheduled_for"),
                condition=models.Q(gate=""),
                name="%(class)s_schedule_scheduled_for_uniq",
            ),
            models.UniqueConstraint(
                fields=("schedule", "region_revision", "target_date", "gate"),
                condition=~models.Q(gate="")
                & models.Q(
                    status__in=(
                        NotificationDeliveryStatus.PENDING,
                        NotificationDeliveryStatus.RETRY,
                        NotificationDeliveryStatus.SENDING,
                    )
                ),
                name="%(class)s_update_gate_uniq",
            ),
            choices_check("gate", ForecastUpdateGate, blank=True),
            choices_check("update_decision_reason", ForecastUpdateMailReason, blank=True),
            models.CheckConstraint(
                condition=models.Q(
                    gate="",
                    target_date__isnull=True,
                    cutoff_at__isnull=True,
                    predecessor__isnull=True,
                    source_changed_at__isnull=True,
                    update_decision_reason="",
                )
                | (
                    ~models.Q(gate="")
                    & models.Q(
                        target_date__isnull=False,
                        cutoff_at__isnull=False,
                        predecessor__isnull=False,
                        source_changed_at__isnull=False,
                        scheduled_for__lte=models.F("cutoff_at"),
                        preparation_deadline__lte=models.F("cutoff_at"),
                    )
                ),
                name="%(class)s_update_gate_shape_chk",
            ),
            choices_check("language", Language),
            choices_check("status", NotificationDeliveryStatus),
            choices_check("last_error", NotificationDeliveryError, blank=True),
            # A NULL message or a missing key passes: PostgreSQL treats the unknown result as true.
            choices_check(
                "prepared_message__format",
                PreparedMessageFormat,
                name="notificationdelivery_prepared_format_chk",
            ),
            choices_check("forecast_kind", PreparedMessageKind, blank=True),
            choices_check("today_update_status", ForecastMailUpdateStatus, blank=True),
            choices_check("tomorrow_update_status", ForecastMailUpdateStatus, blank=True),
            models.CheckConstraint(
                condition=models.Q(method_issue_version__isnull=True)
                | models.Q(method_issue__isnull=False),
                name="%(class)s_method_issue_version_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(today_issue_version__isnull=True)
                | models.Q(today_issue__isnull=False),
                name="%(class)s_today_issue_version_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(today_overlay_revision_ids__isnull=True)
                | (
                    models.Q(today_issue__isnull=False)
                    & json_shape("today_overlay_revision_ids", "array")
                ),
                name="%(class)s_today_overlay_revs_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(tomorrow_overlay_revision_ids__isnull=True)
                | (
                    models.Q(method_issue__isnull=False)
                    & json_shape("tomorrow_overlay_revision_ids", "array")
                ),
                name="%(class)s_tomorrow_overlay_revs_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(today_served_minutes__isnull=True)
                | models.Q(today_issue__isnull=False, today_served_minutes__in=(15, 60)),
                name="%(class)s_today_served_minutes_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(tomorrow_served_minutes__isnull=True)
                | models.Q(method_issue__isnull=False, tomorrow_served_minutes__in=(15, 60)),
                name="%(class)s_tomorrow_served_minutes_chk",
            ),
            models.CheckConstraint(
                condition=(models.Q(today_update_status="") | models.Q(today_issue__isnull=False))
                & (models.Q(tomorrow_update_status="") | models.Q(method_issue__isnull=False)),
                name="%(class)s_update_status_requires_issue_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    forecast_kind="", forecast_complete__isnull=True, prepared_at__isnull=True
                )
                | (~models.Q(forecast_kind="") & models.Q(prepared_at__isnull=False)),
                name="%(class)s_prepared_at_chk",
            ),
            # A sending row is unprepared only while it is preparing, never past its marker.
            models.CheckConstraint(
                condition=~models.Q(status=NotificationDeliveryStatus.SENDING)
                | models.Q(transmit_started_at__isnull=True)
                | models.Q(prepared_message__isnull=False),
                name="%(class)s_prepared_message_chk",
            ),
            # An uncertain delivery keeps the lease of the send whose late outcome it awaits.
            lease_check(
                (NotificationDeliveryStatus.SENDING,), kept=(NotificationDeliveryStatus.UNCERTAIN,)
            ),
        )
        indexes = (
            models.Index(
                fields=("available_at", "id"),
                condition=models.Q(
                    status__in=(
                        NotificationDeliveryStatus.PENDING,
                        NotificationDeliveryStatus.RETRY,
                        NotificationDeliveryStatus.SENDING,
                    )
                ),
                name="%(class)s_due_idx",
            ),
        )

    @property
    def is_update(self) -> bool:
        return bool(self.gate)

    def __str__(self) -> str:
        return f"Forecast email {self.pk} of schedule {self.schedule_id}: {self.status}"


class DeliveryRecipient(models.Model):
    """After handoff, the recorded role and pause describe that attempt. Revocation excludes safe
    retries."""

    delivery = models.ForeignKey(
        NotificationDelivery, on_delete=models.CASCADE, related_name="recipient_rows"
    )
    address = models.TextField()
    key = models.TextField()
    revoked = models.BooleanField(default=False)
    # Left out of the attempt; the day's next email may still reach the address.
    paused = models.BooleanField(default=False, db_default=False)
    role = models.CharField(max_length=3, choices=RecipientRole, default=RecipientRole.BCC)

    class Meta:
        ordering = ("pk",)
        constraints = (
            models.UniqueConstraint(fields=("delivery", "key"), name="%(class)s_delivery_key_uniq"),
            choices_check("role", RecipientRole),
        )

    def __str__(self) -> str:
        return f"Recipient {self.pk} of delivery {self.delivery_id}"


class UnreachableState(models.TextChoices):
    TOLD = "told", "Told"
    PAUSED = "paused", "Paused"
    DOMAIN = "domain", "Whole domain"
    REFUSED = "refused", "Refused"


class UnreachableEnding(models.TextChoices):
    WORKS = "works", "Still works"
    REMOVED = "removed", "Removed"
    CODE = "code", "Code typed"
    MISTAKE = "mistake", "Recorded by mistake"


class UnreachableAddress(models.Model):
    """What we know of an address that forecast emails do not reach, until somebody decides."""

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE)
    # The person, whom the entry follows through a change of address; empty for a typed address.
    membership = models.ForeignKey(Membership, on_delete=models.SET_NULL, null=True)
    address = models.TextField()
    key = models.TextField()
    state = models.CharField(max_length=7, choices=UnreachableState)
    returned_on = models.DateField()
    # The days of the first and the latest mail that came back with "no such mailbox".
    first_gone_on = models.DateField(null=True)
    last_gone_on = models.DateField(null=True)
    # Somebody said before that the address works: the next return pauses at once.
    vouched = models.BooleanField(default=False)
    # Ours to solve, also after another member became the administrator.
    of_administrator = models.BooleanField(default=False)
    opened_at = models.DateTimeField()
    told_at = models.DateTimeField(null=True)
    closed_at = models.DateTimeField(null=True)
    closed_as = models.CharField(max_length=7, choices=UnreachableEnding, blank=True, default="")
    reason = models.CharField(max_length=UNREACHABLE_REASON_MAX_LENGTH, blank=True, default="")

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("tenant", "key"),
                condition=models.Q(closed_at__isnull=True),
                name="%(class)s_open_uniq",
            ),
            choices_check("state", UnreachableState),
            choices_check("closed_as", UnreachableEnding, blank=True),
            models.CheckConstraint(
                condition=models.Q(closed_at__isnull=True, closed_as="")
                | models.Q(closed_at__isnull=False) & ~models.Q(closed_as=""),
                name="%(class)s_closed_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(closed_as=UnreachableEnding.MISTAKE) & ~models.Q(reason="")
                | ~models.Q(closed_as=UnreachableEnding.MISTAKE) & models.Q(reason=""),
                name="%(class)s_reason_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    state=UnreachableState.REFUSED,
                    first_gone_on__isnull=True,
                    last_gone_on__isnull=True,
                )
                | ~models.Q(state=UnreachableState.REFUSED)
                & models.Q(
                    first_gone_on__isnull=False, last_gone_on__gte=models.F("first_gone_on")
                ),
                name="%(class)s_gone_chk",
            ),
        )

    def __str__(self) -> str:
        return f"Unreachable address {self.pk}"


class ReturnKind(models.TextChoices):
    GONE = "gone", gettext_lazy("No such mailbox")
    REFUSED = "refused", gettext_lazy("The server refused our email")
    FULL = "full", gettext_lazy("The mailbox is full or slow")


class MailReturn(models.Model):
    """A forecast email that came back for one of its addresses."""

    delivery = models.ForeignKey(
        NotificationDelivery, on_delete=models.CASCADE, related_name="returns"
    )
    # Empty where nothing waits for a decision, as for a full mailbox.
    entry = models.ForeignKey(
        UnreachableAddress, on_delete=models.CASCADE, null=True, related_name="returns"
    )
    key = models.TextField()
    kind = models.CharField(max_length=7, choices=ReturnKind)
    returned_on = models.DateField()
    recorded_at = models.DateTimeField()

    class Meta:
        constraints = (
            models.UniqueConstraint(fields=("delivery", "key"), name="%(class)s_address_uniq"),
            choices_check("kind", ReturnKind),
        )

    def __str__(self) -> str:
        return f"Return of delivery {self.delivery_id}"


class ReminderState(models.TextChoices):
    SENDING = "sending", "Sending"
    FORECASTS_OFF = "forecasts_off", "Off until the operator turns the forecasts on again"
    PAUSED_BY_USER = "paused_by_user", "Paused"
    WAITING_FOR_APPROVAL = "waiting_for_approval", "Waiting for approval"
    NO_RECIPIENTS = "no_recipients", "No recipients"
    INVALID_RECIPIENT = "invalid_recipient", "Invalid recipient"
    OVER_RECIPIENT_LIMIT = "over_recipient_limit", "Over the recipient limit"
