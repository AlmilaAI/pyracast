from django.conf import settings
from django.db import models
from django.db.models import Q

from pyracast.accounts.models import Tenant
from pyracast.db import choices_check, lease_check


class ContactReason(models.TextChoices):
    ASKED = "asked"
    GENERAL_ADDRESS = "general_address"


class Contact(models.Model):
    """Someone a firm is written to who is not a member of its workspace."""

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, null=True)
    # The typed name of a firm that has no workspace.
    firm_name = models.CharField(max_length=120, blank=True, default="")
    name = models.CharField(max_length=120)
    address = models.EmailField(max_length=254)
    reason = models.CharField(max_length=15, choices=ContactReason)
    request = models.CharField(max_length=200, blank=True, default="")
    # When the operator looked the general address up in İYS, the state's consent register.
    iys_checked_at = models.DateTimeField(null=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField()

    class Meta:
        constraints = (
            choices_check("reason", ContactReason),
            models.CheckConstraint(
                condition=Q(tenant__isnull=False, firm_name="")
                | (Q(tenant__isnull=True) & ~Q(firm_name="")),
                name="%(class)s_firm_chk",
            ),
            models.CheckConstraint(
                condition=~Q(reason=ContactReason.ASKED) | ~Q(request=""),
                name="%(class)s_request_chk",
            ),
            models.UniqueConstraint(
                fields=("tenant", "address"),
                condition=Q(tenant__isnull=False),
                name="%(class)s_tenant_address_uniq",
            ),
            models.UniqueConstraint(
                fields=("firm_name", "address"),
                condition=Q(tenant__isnull=True),
                name="%(class)s_firm_name_address_uniq",
            ),
        )

    def __str__(self) -> str:
        return f"Contact {self.pk}"


class OutreachKind(models.TextChoices):
    OWN_TEXT = "own_text"


class OutreachStatus(models.TextChoices):
    # Every mail that never reached the transmission returns here, with the reason.
    DRAFT = "draft"
    PLANNED = "planned"
    SENDING = "sending"
    SENT = "sent"
    UNCERTAIN = "uncertain"


# A mail the day's limit counts and the history shows.
COMMITTED = (
    OutreachStatus.PLANNED,
    OutreachStatus.SENDING,
    OutreachStatus.SENT,
    OutreachStatus.UNCERTAIN,
)
TRANSMITTED = (OutreachStatus.SENT, OutreachStatus.UNCERTAIN)


class HeldBack(models.TextChoices):
    """Why a mail is a draft again, or why it is tried again."""

    STOPPED = "stopped"
    REFUSED = "refused"
    NOT_OF_THE_FIRM = "not_of_the_firm"
    SENDER_INCOMPLETE = "sender_incomplete"
    NOT_CONNECTED = "not_connected"
    CREDENTIAL_REFUSED = "credential_refused"
    ADDRESS_REJECTED = "address_rejected"
    DAILY_LIMIT = "daily_limit"
    NOT_SENT = "not_sent"
    DAY_OVER = "day_over"
    RESTORED = "restored"


class OutreachOutcome(models.TextChoices):
    ANSWERED = "answered"
    NOT_DELIVERED = "not_delivered"
    NO_MORE_MAIL = "no_more_mail"


class OutreachMail(models.Model):
    """One mail to one person; the row is its own queue entry and its own record."""

    kind = models.CharField(max_length=8, choices=OutreachKind, default=OutreachKind.OWN_TEXT)
    # The form that wrote it: one row for each person, however often the form is sent.
    submission = models.UUIDField()
    copy_of = models.ForeignKey("self", on_delete=models.CASCADE, null=True)
    tenant = models.ForeignKey(Tenant, on_delete=models.SET_NULL, null=True)
    # Stays when the workspace is deleted, so its mails never join a typed firm of the same name.
    of_workspace = models.BooleanField(default=False)
    firm_name = models.CharField(max_length=200)
    contact = models.ForeignKey(Contact, on_delete=models.SET_NULL, null=True)
    member = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+"
    )
    # A member's first and last name have 150 characters each.
    recipient_name = models.CharField(max_length=301)
    address = models.EmailField(max_length=254)
    subject = models.CharField(max_length=120)
    message = models.TextField()
    # What the reader gets, frozen when the operator sends it.
    sender_name = models.CharField(max_length=80, blank=True, default="")
    text = models.TextField(blank=True, default="")
    html = models.TextField(blank=True, default="")
    status = models.CharField(max_length=9, choices=OutreachStatus, default=OutreachStatus.DRAFT)
    held_back = models.CharField(max_length=18, choices=HeldBack, blank=True, default="")
    # Raised by each change of the text and each return to a draft; a form of an older revision
    # sends nothing.
    revision = models.PositiveIntegerField(default=1)
    planned_at = models.DateTimeField(null=True)
    published_at = models.DateTimeField(null=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    lease_token = models.UUIDField(null=True)
    lease_expires_at = models.DateTimeField(null=True)
    transmit_started_at = models.DateTimeField(null=True)
    finished_at = models.DateTimeField(null=True)
    refusal_token_hash = models.CharField(max_length=64, null=True, unique=True)
    outcome = models.CharField(max_length=13, choices=OutreachOutcome, blank=True, default="")
    note = models.TextField(blank=True, default="")
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField()

    class Meta:
        constraints = (
            choices_check("kind", OutreachKind),
            choices_check("status", OutreachStatus),
            choices_check("held_back", HeldBack, blank=True),
            choices_check("outcome", OutreachOutcome, blank=True),
            lease_check((OutreachStatus.SENDING,), kept=(OutreachStatus.UNCERTAIN,)),
            models.CheckConstraint(
                condition=Q(status=OutreachStatus.DRAFT, planned_at__isnull=True)
                | (Q(status__in=COMMITTED, planned_at__isnull=False) & ~Q(text="") & ~Q(html="")),
                name="%(class)s_frozen_chk",
            ),
            models.CheckConstraint(
                condition=Q(transmit_started_at__isnull=True)
                | Q(status__in=(OutreachStatus.SENDING, *TRANSMITTED)),
                name="%(class)s_transmit_chk",
            ),
            models.CheckConstraint(
                condition=Q(contact__isnull=True) | Q(member__isnull=True),
                name="%(class)s_recipient_chk",
            ),
            models.UniqueConstraint(
                fields=("submission", "address"),
                condition=Q(copy_of__isnull=True),
                name="%(class)s_submission_address_uniq",
            ),
        )
        indexes = (
            models.Index(
                fields=("planned_at", "id"),
                condition=Q(status__in=(OutreachStatus.PLANNED, OutreachStatus.SENDING)),
                name="%(class)s_due_idx",
            ),
        )

    def __str__(self) -> str:
        return f"Outreach mail {self.pk}: {self.status}"

    @property
    def workspace_deleted(self) -> bool:
        return self.of_workspace and self.tenant_id is None


class RefusalSource(models.TextChoices):
    LINK = "link"
    TOLD = "told"


class MailRefusal(models.Model):
    """An address that gets none of these mails again, from any firm; the forecast goes on."""

    address_digest = models.CharField(max_length=64, unique=True)
    mail = models.ForeignKey(OutreachMail, on_delete=models.PROTECT)
    source = models.CharField(max_length=4, choices=RefusalSource)
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True)
    refused_at = models.DateTimeField()

    class Meta:
        constraints = (choices_check("source", RefusalSource),)

    def __str__(self) -> str:
        return f"Mail refusal {self.pk}"


class SenderDetails(models.Model):
    """Who signs every mail; the row exists only when it is complete."""

    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    name = models.CharField(max_length=80)
    phone = models.CharField(max_length=30)
    address = models.CharField(max_length=200)
    registration_number = models.CharField(max_length=30, blank=True, default="")
    iys_registered_on = models.DateField(null=True)
    # Set by a refused credential and cleared only by a mail the mailbox sent.
    mailbox_refused_at = models.DateTimeField(null=True)
    daily_limit_at = models.DateTimeField(null=True)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    updated_at = models.DateTimeField()

    class Meta:
        constraints = (
            models.CheckConstraint(condition=Q(pk=1), name="%(class)s_id_chk"),
            models.CheckConstraint(
                condition=~Q(name="") & ~Q(phone="") & ~Q(address=""),
                name="%(class)s_complete_chk",
            ),
        )

    def __str__(self) -> str:
        return "Sender details"
