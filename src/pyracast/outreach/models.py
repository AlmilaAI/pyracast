from datetime import date, timedelta

from django.conf import settings
from django.contrib.postgres.constraints import ExclusionConstraint
from django.contrib.postgres.fields import DateRangeField, RangeBoundary, RangeOperators
from django.db import models
from django.db.models import Case, F, Q, Value, When
from django.db.models.functions import Coalesce, Lower
from django.utils.translation import gettext_lazy as _

from pyracast.accounts.models import Language, Tenant
from pyracast.db import choices_check, lease_check
from pyracast.eic import EIC_PATTERN
from pyracast.plants.models import Plant
from pyracast.regions.models import NAME_MAX_LENGTH


class ContactReason(models.TextChoices):
    ASKED = "asked"
    GENERAL_ADDRESS = "general_address"


class Contact(models.Model):
    """Someone a firm is written to who is not a member of its workspace."""

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, null=True)
    # The typed name of a firm that has no workspace.
    firm_name = models.CharField(max_length=120, blank=True, default="")
    name = models.CharField(max_length=120, blank=True, default="")
    address = models.EmailField(max_length=254)
    reason = models.CharField(max_length=15, choices=ContactReason, blank=True, default="")
    request = models.CharField(max_length=200, blank=True, default="")
    requested_on = models.DateField(null=True)
    # Where the address came from; the first mail to it says so.
    source = models.CharField(max_length=120, blank=True, default="", db_default="")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField()

    class Meta:
        constraints = (
            choices_check("reason", ContactReason, blank=True),
            models.CheckConstraint(
                condition=Q(tenant__isnull=False, firm_name="")
                | (Q(tenant__isnull=True) & ~Q(firm_name="")),
                name="%(class)s_firm_chk",
            ),
            models.CheckConstraint(
                condition=~Q(reason=ContactReason.ASKED) | ~Q(request=""),
                name="%(class)s_request_chk",
            ),
            models.CheckConstraint(
                condition=Q(requested_on__isnull=True) | ~Q(request=""),
                name="%(class)s_requested_chk",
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

    @property
    def asked_us(self) -> bool:
        """Their request is on record with its day, so our mail is an answer."""
        return self.requested_on is not None

    @property
    def grounds(self) -> str:
        asked_on = f"{self.requested_on:%d.%m.%Y}" if self.requested_on else ""
        return " · ".join(part for part in (self.request, asked_on, self.source) if part)


class OutreachKind(models.TextChoices):
    OWN_TEXT = "own_text"
    COMPARISON = "comparison"
    # The hourly table of a comparison, sent when its reader asked for it.
    TABLE = "table"
    OFFER = "offer"
    REMINDER = "reminder"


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
    PLANT_GONE = "plant_gone"
    SENDER_INCOMPLETE = "sender_incomplete"
    NOT_CONNECTED = "not_connected"
    CREDENTIAL_REFUSED = "credential_refused"
    ADDRESS_REJECTED = "address_rejected"
    DAILY_LIMIT = "daily_limit"
    NOT_SENT = "not_sent"
    DAY_OVER = "day_over"
    RESTORED = "restored"
    OFFER_EXPIRED = "offer_expired"
    OFFER_ANSWERED = "offer_answered"
    # Forecasts under its comparison were deleted.
    DAYS_DELETED = "days_deleted"
    # An address was not entered in İYS, or nobody looked there lately.
    NOT_IN_REGISTER = "not_in_register"


class OutreachOutcome(models.TextChoices):
    ANSWERED = "answered"
    NOT_DELIVERED = "not_delivered"
    NO_MORE_MAIL = "no_more_mail"


class Comparison(models.Model):
    """What mails say about one plant beside its own plan. Written once: a later correction of
    the readings changes neither the figures nor the table."""

    plant = models.ForeignKey(Plant, on_delete=models.SET_NULL, null=True)
    plant_name = models.CharField(max_length=NAME_MAX_LENGTH)
    # First days of the chosen period's first and last month.
    first_month = models.DateField()
    last_month = models.DateField()
    # Whether anyone can read the production; if not, only members of the workspace see it.
    public = models.BooleanField()
    statement = models.JSONField()
    table = models.BinaryField()
    table_name = models.CharField(max_length=80)
    created_at = models.DateTimeField()

    class Meta:
        constraints = (
            models.CheckConstraint(
                condition=Q(first_month__lte=F("last_month")), name="%(class)s_period_chk"
            ),
        )

    def __str__(self) -> str:
        return f"Comparison {self.pk}"

    def belongs_to(self, tenant_id: int | None) -> bool:
        """Now, not when it was written: a plant can move to another workspace or the trash."""
        return (
            self.plant_id is not None
            and tenant_id is not None
            and (
                Plant.objects.active()
                .filter(pk=self.plant_id, region__tenant_id=tenant_id)
                .exists()
            )
        )

    def says_the_same_as(self, other: Comparison) -> bool:
        return (self.plant_id, self.first_month, self.last_month, self.statement) == (
            other.plant_id,
            other.first_month,
            other.last_month,
            other.statement,
        )


class RecipientRole(models.TextChoices):
    TO = "to"
    CC = "cc"
    BCC = "bcc"


class OutreachMail(models.Model):
    """One mail to one company; the row is its own queue entry and its own record."""

    kind = models.CharField(max_length=10, choices=OutreachKind, default=OutreachKind.OWN_TEXT)
    # The form that wrote it: one row for each company, however often the form is sent.
    submission = models.UUIDField()
    copy_of = models.ForeignKey("self", on_delete=models.CASCADE, null=True)
    tenant = models.ForeignKey(Tenant, on_delete=models.SET_NULL, null=True)
    # Stays when the workspace is deleted, so its mails never join a typed firm of the same name.
    of_workspace = models.BooleanField(default=False)
    firm_name = models.CharField(max_length=200)
    subject = models.CharField(max_length=120)
    message = models.TextField()
    comparison = models.ForeignKey(Comparison, on_delete=models.PROTECT, null=True)
    # Stands after the figures of the comparison.
    closing = models.CharField(max_length=300, blank=True, default="")
    # What the reader gets, frozen when the operator sends it.
    sender_name = models.CharField(max_length=80, blank=True, default="")
    text = models.TextField(blank=True, default="")
    html = models.TextField(blank=True, default="")
    status = models.CharField(max_length=9, choices=OutreachStatus, default=OutreachStatus.DRAFT)
    held_back = models.CharField(max_length=18, choices=HeldBack, blank=True, default="")
    # Names who caused the mail to return to its draft (refused, departed, unverified).
    held_back_detail = models.CharField(max_length=300, blank=True, default="", db_default="")
    # Raised by each change of the text, recipients or an offer's answer and by each return to a
    # draft; a form of an older revision sends and records nothing.
    revision = models.PositiveIntegerField(default=1)
    # Names the text and recipients the operator last opened alone; another counts as not opened.
    opened_digest = models.CharField(max_length=64, blank=True, default="", db_default="")
    planned_at = models.DateTimeField(null=True)
    published_at = models.DateTimeField(null=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    lease_token = models.UUIDField(null=True)
    lease_expires_at = models.DateTimeField(null=True)
    transmit_started_at = models.DateTimeField(null=True)
    # The Message-ID the mail left with; a reminder answers it.
    message_id = models.CharField(max_length=320, blank=True, default="")
    finished_at = models.DateTimeField(null=True)
    refusal_token_hash = models.CharField(max_length=64, null=True, unique=True)
    # The operator's answer. Link refusals follow the active address refusals.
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
                condition=~Q(kind__in=(OutreachKind.COMPARISON, OutreachKind.TABLE))
                | Q(comparison__isnull=False),
                name="%(class)s_comparison_chk",
            ),
            models.UniqueConstraint(
                fields=("submission", "tenant"),
                condition=Q(copy_of__isnull=True, tenant__isnull=False),
                name="%(class)s_submission_tenant_uniq",
            ),
            models.UniqueConstraint(
                fields=("submission", "firm_name"),
                condition=Q(copy_of__isnull=True, of_workspace=False),
                name="%(class)s_submission_firm_uniq",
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
    def for_the_team_only(self) -> bool:
        return self.comparison is not None and not self.comparison.public

    @property
    def workspace_deleted(self) -> bool:
        return self.of_workspace and self.tenant_id is None


class OutreachRecipient(models.Model):
    """One person on an outreach mail, in To, Cc or Bcc."""

    mail = models.ForeignKey(OutreachMail, on_delete=models.CASCADE, related_name="recipients")
    role = models.CharField(max_length=3, choices=RecipientRole)
    contact = models.ForeignKey(Contact, on_delete=models.SET_NULL, null=True)
    member = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+"
    )
    # A member's first and last name have 150 characters each.
    name = models.CharField(max_length=301, blank=True, default="")
    address = models.EmailField(max_length=254)
    # Why we wrote, as the contact's card said when the mail was planned; it outlives the card.
    grounds = models.CharField(max_length=400, blank=True, default="", db_default="")

    class Meta:
        ordering = ("pk",)
        constraints = (
            choices_check("role", RecipientRole),
            models.CheckConstraint(
                condition=Q(contact__isnull=True) | Q(member__isnull=True),
                name="%(class)s_source_chk",
            ),
            models.UniqueConstraint(
                Lower("address"),
                "mail",
                name="%(class)s_mail_address_uniq",
            ),
        )
        indexes = (
            models.Index(
                Lower("address"),
                name="%(class)s_address_idx",
            ),
        )

    def __str__(self) -> str:
        return f"Outreach recipient {self.pk}: {self.role}"


class OutreachFile(models.Model):
    """A file the mail carries, frozen with its text."""

    mail = models.ForeignKey(OutreachMail, on_delete=models.CASCADE, related_name="files")
    name = models.CharField(max_length=120)
    content = models.BinaryField()

    class Meta:
        constraints = (
            models.UniqueConstraint(fields=("mail", "name"), name="%(class)s_name_uniq"),
        )

    def __str__(self) -> str:
        return self.name


class OfferState(models.TextChoices):
    DRAFT = "draft"
    # From the operator's press on: the mail waits, left or may have left.
    OPEN = "open"
    TALKING = "talking"
    ACCEPTED = "accepted"
    DECLINED = "declined"
    # The firm asked for other terms in writing.
    NEW_TERMS = "new_terms"
    UNDELIVERED = "undelivered"
    # Its plant or its workspace was deleted for good before the firm said yes.
    CLOSED = "closed"


# An offer that expired keeps its state; its date says that it binds no longer.
UNSETTLED = (OfferState.OPEN, OfferState.TALKING)
HOLDING = (*UNSETTLED, OfferState.ACCEPTED)
# `Offer.last_day` and `Offer.covered_until` for a query or a constraint.
LAST_DAY = Coalesce("extended_until", "valid_until")
COVERED_UNTIL = Coalesce("ended_on", "ends_on")


class DaysInclusive(models.Func):
    function = "DATERANGE"
    output_field = DateRangeField()

    def __init__(self, first: str, last: str | Case | Coalesce) -> None:
        super().__init__(first, last, RangeBoundary(inclusive_lower=True, inclusive_upper=True))


def _one_offer(name: str, *plant: str, condition: Q) -> ExclusionConstraint:
    """No two offers for one plant hold overlapping service periods on the same day: an open one
    until its last day, an accepted one without end."""
    held_until = Case(When(state=OfferState.ACCEPTED, then=None), default=LAST_DAY)
    return ExclusionConstraint(
        name=name,
        expressions=[
            *((field, RangeOperators.EQUAL) for field in plant),
            (DaysInclusive("starts_on", COVERED_UNTIL), RangeOperators.OVERLAPS),
            (DaysInclusive("issued_on", held_until), RangeOperators.OVERLAPS),
        ],
        # One that ended before its first day holds none; its range would be refused.
        condition=Q(state__in=HOLDING)
        & (Q(ended_on__isnull=True) | Q(ended_on__gte=F("starts_on")))
        & condition,
    )


class Offer(models.Model):
    """A numbered offer to one firm for one plant. From the operator's press on only its state, its
    last day and its acceptance change; a mail that did not leave gives the draft a new number."""

    year = models.PositiveSmallIntegerField()
    counter = models.PositiveIntegerField()
    mail = models.OneToOneField(OutreachMail, on_delete=models.CASCADE, related_name="offer")
    reminder = models.OneToOneField(
        OutreachMail, on_delete=models.SET_NULL, null=True, related_name="reminded_offer"
    )
    plant = models.ForeignKey(Plant, on_delete=models.SET_NULL, null=True)
    # `wording.name_key` of the typed name of a firm that has no workspace.
    typed_firm_key = models.TextField(blank=True, default="")
    plant_name = models.CharField(max_length=200)
    plant_key = models.TextField()
    legal_name = models.CharField(max_length=200)
    # Turkish lira; the total includes the VAT.
    net_price = models.DecimalField(max_digits=9, decimal_places=2)
    vat_rate = models.DecimalField(max_digits=4, decimal_places=2)
    total_price = models.DecimalField(max_digits=10, decimal_places=2)
    starts_on = models.DateField()
    ends_on = models.DateField()
    # What the paper says; `last_day` is the day that counts.
    valid_until = models.DateField()
    # The later day we promised while we talk; a late acceptance leaves it alone.
    extended_until = models.DateField(null=True)
    terms_version = models.CharField(max_length=10)
    issued_on = models.DateField(null=True)
    # The offer whose place this one takes, as its paper says.
    replaces = models.ForeignKey("self", on_delete=models.SET_NULL, null=True, related_name="+")
    seller_name = models.CharField(max_length=80, blank=True, default="")
    seller_phone = models.CharField(max_length=30, blank=True, default="")
    seller_registration = models.CharField(max_length=30, blank=True, default="")
    seller_mailbox = models.EmailField(max_length=254, blank=True, default="")
    state = models.CharField(max_length=11, choices=OfferState, default=OfferState.DRAFT)
    accepted_by = models.CharField(max_length=120, blank=True, default="")
    accepted_role = models.CharField(max_length=120, blank=True, default="")
    accepted_on = models.DateField(null=True)
    acceptance = models.CharField(max_length=500, blank=True, default="")
    # The day we confirmed the acceptance to the firm by hand.
    confirmed_on = models.DateField(null=True)
    # An accepted offer the firm left early covers no later day; it stays accepted and paid.
    ended_on = models.DateField(null=True)
    end_asked_by = models.CharField(max_length=200, blank=True, default="", db_default="")

    class Meta:
        constraints = (
            choices_check("state", OfferState),
            models.UniqueConstraint(fields=("year", "counter"), name="%(class)s_number_uniq"),
            models.CheckConstraint(
                condition=Q(typed_firm_key="") | Q(plant__isnull=True), name="%(class)s_firm_chk"
            ),
            models.CheckConstraint(
                condition=Q(net_price__gt=0, vat_rate__gte=0, total_price__gte=F("net_price")),
                name="%(class)s_price_chk",
            ),
            models.CheckConstraint(
                condition=Q(ends_on__gt=F("starts_on"), valid_until__lte=F("ends_on")),
                name="%(class)s_dates_chk",
            ),
            models.CheckConstraint(
                condition=Q(extended_until__isnull=True)
                | Q(extended_until__gt=F("valid_until"), extended_until__lte=F("ends_on")),
                name="%(class)s_extended_chk",
            ),
            models.CheckConstraint(
                condition=Q(state=OfferState.DRAFT, issued_on__isnull=True)
                | (
                    ~Q(state=OfferState.DRAFT)
                    & Q(issued_on__isnull=False, issued_on__lte=F("valid_until"))
                    & ~Q(seller_name="")
                    & ~Q(seller_mailbox="")
                ),
                name="%(class)s_issued_chk",
            ),
            models.CheckConstraint(
                condition=(
                    Q(state=OfferState.ACCEPTED, accepted_on__isnull=False)
                    & Q(accepted_on__gte=F("issued_on"), accepted_on__lte=F("ends_on"))
                    & ~Q(accepted_by="")
                    & ~Q(accepted_role="")
                    & ~Q(acceptance="")
                )
                | (~Q(state=OfferState.ACCEPTED) & Q(accepted_on__isnull=True, acceptance="")),
                name="%(class)s_accepted_chk",
            ),
            models.CheckConstraint(
                condition=Q(confirmed_on__isnull=True)
                | Q(state=OfferState.ACCEPTED, confirmed_on__gte=F("accepted_on")),
                name="%(class)s_confirmed_chk",
            ),
            models.CheckConstraint(
                condition=Q(ended_on__isnull=True, end_asked_by="")
                | (
                    Q(state=OfferState.ACCEPTED)
                    & Q(ended_on__gte=F("accepted_on"), ended_on__lte=F("ends_on"))
                    & ~Q(end_asked_by="")
                ),
                name="%(class)s_ended_chk",
            ),
            _one_offer("%(class)s_plant_excl", "plant", condition=Q(plant__isnull=False)),
            _one_offer(
                "%(class)s_typed_plant_excl",
                "typed_firm_key",
                "plant_key",
                condition=~Q(typed_firm_key=""),
            ),
        )

    def __str__(self) -> str:
        return f"Offer {self.number}"

    @property
    def number(self) -> str:
        return f"{self.year}-{self.counter}"

    @property
    def last_day(self) -> date:
        return self.extended_until or self.valid_until

    @property
    def covered_until(self) -> date:
        return self.ended_on or self.ends_on

    def binds(self, today: date) -> bool:
        """The firm may still accept it, or has."""
        if self.state == OfferState.ACCEPTED:
            return self.covered_until >= today
        return self.state in UNSETTLED and self.last_day >= today


class Invoice(models.Model):
    """The invoice we wrote elsewhere for an accepted offer. One the firm returned is cancelled and
    a new one is typed."""

    offer = models.ForeignKey(Offer, on_delete=models.PROTECT, related_name="invoices")
    number = models.CharField(max_length=30)
    issued_on = models.DateField()
    due_on = models.DateField()
    order_number = models.CharField(max_length=60, blank=True, default="")
    note = models.TextField(blank=True, default="")
    promised_on = models.DateField(null=True)
    paid_on = models.DateField(null=True)
    cancelled_on = models.DateField(null=True)

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("offer",),
                condition=Q(cancelled_on__isnull=True),
                name="%(class)s_one_valid_uniq",
            ),
            models.CheckConstraint(
                condition=~Q(number="") & Q(due_on__gte=F("issued_on")), name="%(class)s_typed_chk"
            ),
        )

    def __str__(self) -> str:
        return f"Invoice {self.number}"


# The firm knows at least this long before its forecasts end.
NOTICE = timedelta(days=7)


class LastMailDayEnd(models.TextChoices):
    MOVED = "moved"
    ACCEPTED = "accepted"
    WITHDRAWN = "withdrawn"
    STOPPED = "stopped"
    RESTORED = "restored"


class LastMailDay(models.Model):
    """The day the operator named for a plant's last forecast email; without a row nothing ends,
    and no day ends anything by itself. A day that moves is a new row."""

    plant = models.ForeignKey(Plant, on_delete=models.CASCADE)
    day = models.DateField()
    trial = models.BooleanField()
    set_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    set_at = models.DateTimeField()
    # The day we wrote to the firm; from then on the emails and the Forecast page say it too.
    told_on = models.DateField(null=True)
    told_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, related_name="+"
    )
    closed_as = models.CharField(max_length=9, choices=LastMailDayEnd, blank=True, default="")
    closed_at = models.DateTimeField(null=True)

    class Meta:
        constraints = (
            choices_check("closed_as", LastMailDayEnd, blank=True),
            models.UniqueConstraint(
                fields=("plant",), condition=Q(closed_as=""), name="%(class)s_one_open_uniq"
            ),
            models.CheckConstraint(
                condition=Q(closed_as="", closed_at__isnull=True)
                | (~Q(closed_as="") & Q(closed_at__isnull=False)),
                name="%(class)s_closed_chk",
            ),
            models.CheckConstraint(
                condition=Q(told_on__isnull=True, told_by__isnull=True)
                | Q(
                    told_on__isnull=False,
                    told_by__isnull=False,
                    day__gte=F("told_on") + Value(NOTICE),
                ),
                name="%(class)s_told_chk",
            ),
        )

    def __str__(self) -> str:
        return f"Last mail day {self.day}"


class OfferCounter(models.Model):
    """The last number taken in a year. It only grows, so no number names two offers."""

    year = models.PositiveSmallIntegerField(primary_key=True)
    last = models.PositiveIntegerField()

    def __str__(self) -> str:
        return f"{self.year}-{self.last}"


class RefusalSource(models.TextChoices):
    LINK = "link"
    TOLD = "told"


class MailRefusal(models.Model):
    """An address that gets none of these mails again, from any firm; the forecast goes on."""

    address_digest = models.CharField(max_length=64, unique=True)
    recipient = models.ForeignKey(
        OutreachRecipient, on_delete=models.PROTECT, related_name="refusals"
    )
    source = models.CharField(max_length=4, choices=RefusalSource)
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True)
    refused_at = models.DateTimeField()
    withdrawn_at = models.DateTimeField(null=True)
    withdrawn_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, related_name="+"
    )
    withdrawal_note = models.CharField(max_length=300, blank=True, default="", db_default="")

    class Meta:
        constraints = (
            choices_check("source", RefusalSource),
            models.CheckConstraint(
                condition=Q(
                    withdrawn_at__isnull=True, withdrawn_by__isnull=True, withdrawal_note=""
                )
                | (
                    Q(withdrawn_at__isnull=False, withdrawn_by__isnull=False)
                    & ~Q(withdrawal_note="")
                ),
                name="%(class)s_withdrawn_chk",
            ),
        )

    def __str__(self) -> str:
        return f"Mail refusal {self.pk}"


class RegisterEventKind(models.TextChoices):
    ENTERED = "entered"
    STILL_OPEN = "still_open"
    REFUSED_THERE = "refused_there"
    # A refusal we received was entered there.
    REFUSAL_TOLD = "refusal_told"


# The newest event of an address says how it stands in the register.
REFUSED_IN_REGISTER = (RegisterEventKind.REFUSED_THERE, RegisterEventKind.REFUSAL_TOLD)


class RegisterEvent(models.Model):
    """What the operator did or saw in İYS, the state's register of commercial messages, for one
    address. Rows are only added, and the law keeps them ten years, longer than any contact."""

    address = models.EmailField(max_length=254)
    event = models.CharField(max_length=13, choices=RegisterEventKind)
    happened_at = models.DateTimeField()
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    # Who allowed our mails again, and when.
    note = models.CharField(max_length=300, blank=True, default="")

    class Meta:
        constraints = (choices_check("event", RegisterEventKind),)
        indexes = (models.Index(fields=("address", "-id"), name="%(class)s_newest_idx"),)

    def __str__(self) -> str:
        return f"Register event {self.pk}: {self.event}"

    @property
    def refused(self) -> bool:
        return self.event in REFUSED_IN_REGISTER


class SenderDetails(models.Model):
    """Who signs every mail; the row exists only when it is complete."""

    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    name = models.CharField(max_length=80)
    phone = models.CharField(max_length=30)
    address = models.CharField(max_length=200)
    trade_name = models.CharField(max_length=200, blank=True, default="", db_default="")
    registration_number = models.CharField(max_length=30, blank=True, default="")
    # From then on each address of a contact is looked up in İYS before a mail.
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

    @property
    def registration(self) -> str:
        number = self.registration_number
        label = {10: "VKN", 16: "MERSİS No"}.get(len(number)) if number.isdecimal() else None
        return f"{label} {number}" if label else number


class WorkspaceCallRecord(models.Model):
    """Internal super-admin CRM call note and do-not-call flag for an ordinary workspace."""

    tenant = models.OneToOneField(
        Tenant, primary_key=True, on_delete=models.CASCADE, related_name="+"
    )
    call_note = models.CharField(max_length=1000, blank=True, default="")
    do_not_call = models.BooleanField(default=False)
    revision = models.PositiveIntegerField(default=1)
    updated_at = models.DateTimeField()

    class Meta:
        constraints = (
            models.CheckConstraint(condition=Q(revision__gte=1), name="%(class)s_revision_chk"),
            models.CheckConstraint(
                condition=Q(call_note="") | ~Q(call_note__regex=r"^\s*$"),
                name="%(class)s_call_note_chk",
            ),
        )

    def __str__(self) -> str:
        return f"Call record {self.tenant_id}"


class ProofRequestStatus(models.TextChoices):
    SUBMITTED = "submitted", _("Submitted")
    VERIFIED = "verified", _("Verified")
    RELEASED = "released", _("Released")
    INSUFFICIENT_HISTORY = "insufficient_history", _("Waiting for settlement")
    DECLINED = "declined", _("Declined")
    EXPIRED = "expired", _("Expired")


class RequesterRole(models.TextChoices):
    PLANT_OWNER = "plant_owner", _("Plant owner")
    OPERATIONS_ENGINEER = "operations_engineer", _("Operations engineer")
    TRADING_DESK = "trading_desk", _("Trading desk")
    AGGREGATOR = "aggregator", _("Aggregator")
    AUTHORIZED_REPRESENTATIVE = "authorized_representative", _("Authorized representative")


class AuthorityVerificationMethod(models.TextChoices):
    DOMAIN_MATCH = "domain_match", _("Company email domain")
    EMAIL_CONFIRMATION = "email_confirmation", _("Email confirmation")
    PHONE_CALLBACK = "phone_callback", _("Phone call")
    EXISTING_WORKSPACE = "existing_workspace", _("Workspace membership")


class ProofDeclineReason(models.TextChoices):
    AUTHORITY_UNVERIFIED = "authority_unverified", _("Authority not confirmed")
    DATA_QUALITY_REFUSED = "data_quality_refused", _("Insufficient data quality")
    UNSUPPORTED_PLANT = "unsupported_plant", _("Unsupported plant")
    DUPLICATE_OR_SPAM = "duplicate_or_spam", _("Duplicate or spam")
    REQUESTER_WITHDREW = "requester_withdrew", _("Withdrawn by requester")


OPEN_PROOF_STATUSES = (
    ProofRequestStatus.SUBMITTED,
    ProofRequestStatus.VERIFIED,
    ProofRequestStatus.INSUFFICIENT_HISTORY,
)
_HEX_DIGEST = r"^[0-9a-f]{64}$"


class ProofRequest(models.Model):
    status = models.CharField(
        max_length=20, choices=ProofRequestStatus, default=ProofRequestStatus.SUBMITTED
    )
    revision = models.PositiveIntegerField(default=1)
    requested_plant_name = models.CharField(max_length=200, blank=True, default="")
    requested_eic = models.CharField(max_length=16, blank=True, default="")
    requested_province = models.CharField(max_length=80, blank=True, default="")
    requested_capacity_mw = models.DecimalField(max_digits=7, decimal_places=3, null=True)
    requester_email = models.EmailField(blank=True, default="")
    requester_email_digest = models.CharField(max_length=64, blank=True, default="")
    requester_role = models.CharField(max_length=25, choices=RequesterRole)
    requester_company = models.CharField(max_length=120, blank=True, default="")
    language = models.CharField(max_length=2, choices=Language, default=Language.TR)
    kvkk_notice_version = models.CharField(max_length=16)
    kvkk_acknowledged_at = models.DateTimeField()
    dedup_key = models.CharField(max_length=64, blank=True, default="")
    submitted_at = models.DateTimeField()
    verification_method = models.CharField(
        max_length=24, choices=AuthorityVerificationMethod, blank=True, default=""
    )
    verification_note = models.CharField(max_length=300, blank=True, default="")
    verified_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, related_name="+"
    )
    verified_at = models.DateTimeField(null=True)
    plant = models.ForeignKey(Plant, on_delete=models.SET_NULL, null=True, related_name="+")
    display_plant_name = models.CharField(max_length=200, blank=True, default="")
    period_first_day = models.DateField(null=True)
    period_last_day = models.DateField(null=True)
    released_payload = models.JSONField(null=True)
    token_hash = models.CharField(max_length=64, null=True, unique=True)
    first_released_at = models.DateTimeField(null=True)
    released_at = models.DateTimeField(null=True)
    released_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, related_name="+"
    )
    expires_at = models.DateTimeField(null=True)
    revoked_at = models.DateTimeField(null=True)
    revoked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, related_name="+"
    )
    decline_reason = models.CharField(
        max_length=24, choices=ProofDeclineReason, blank=True, default=""
    )
    declined_at = models.DateTimeField(null=True)
    declined_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, related_name="+"
    )
    first_viewed_at = models.DateTimeField(null=True)
    last_viewed_at = models.DateTimeField(null=True)
    view_count = models.PositiveIntegerField(default=0)
    erased_at = models.DateTimeField(null=True)

    class Meta:
        indexes = (
            models.Index(fields=("status", "-submitted_at"), name="proofrequest_queue_idx"),
            models.Index(
                fields=("expires_at",),
                condition=Q(token_hash__isnull=False),
                name="proofrequest_active_exp_idx",
            ),
            models.Index(
                fields=("requester_email_digest",),
                condition=Q(erased_at__isnull=True),
                name="proofrequest_email_digest_idx",
            ),
            models.Index(
                fields=("submitted_at",),
                condition=Q(erased_at__isnull=True),
                name="proofrequest_retention_idx",
            ),
        )
        constraints = (
            models.UniqueConstraint(
                fields=("dedup_key",),
                condition=Q(status__in=OPEN_PROOF_STATUSES),
                name="proofrequest_open_dedup_uniq",
            ),
            choices_check("status", ProofRequestStatus),
            choices_check("requester_role", RequesterRole, name="proofrequest_role_chk"),
            choices_check("language", Language),
            choices_check(
                "verification_method",
                AuthorityVerificationMethod,
                blank=True,
                name="proofrequest_method_chk",
            ),
            choices_check(
                "decline_reason", ProofDeclineReason, blank=True, name="proofrequest_reason_chk"
            ),
            models.CheckConstraint(
                name="proofrequest_bounds_chk",
                condition=Q(revision__gte=1, kvkk_notice_version__regex=r"^\d{4}-\d{2}-\d{2}$")
                & (Q(requested_eic="") | Q(requested_eic__regex=rf"^{EIC_PATTERN}$"))
                & (
                    Q(requested_capacity_mw__isnull=True)
                    | Q(requested_capacity_mw__gt=0, requested_capacity_mw__lte=5000)
                )
                & (
                    Q(period_first_day=None, period_last_day=None)
                    | Q(
                        period_first_day__isnull=False,
                        period_last_day__isnull=False,
                        period_first_day__lte=F("period_last_day"),
                    )
                ),
            ),
            models.CheckConstraint(
                name="proofrequest_verified_chk",
                condition=(
                    Q(
                        verified_at=None,
                        verified_by=None,
                        verification_method="",
                        verification_note="",
                        first_released_at=None,
                    )
                    & ~Q(
                        status__in=(
                            ProofRequestStatus.VERIFIED,
                            ProofRequestStatus.INSUFFICIENT_HISTORY,
                            ProofRequestStatus.RELEASED,
                        )
                    )
                )
                | (
                    Q(
                        verified_at__isnull=False,
                        verified_by__isnull=False,
                        verified_at__gte=F("submitted_at"),
                    )
                    & ~Q(verification_method="")
                    & ~Q(status=ProofRequestStatus.SUBMITTED)
                    & (Q(erased_at__isnull=False) | Q(verification_note__regex=r"\S"))
                ),
            ),
            models.CheckConstraint(
                name="proofrequest_token_chk",
                condition=Q(
                    status=ProofRequestStatus.RELEASED,
                    token_hash__isnull=False,
                    token_hash__regex=_HEX_DIGEST,
                    released_payload__isnull=False,
                    released_at__isnull=False,
                    erased_at=None,
                    revoked_at=None,
                )
                | (~Q(status=ProofRequestStatus.RELEASED) & Q(token_hash=None)),
            ),
            models.CheckConstraint(
                name="proofrequest_release_chk",
                condition=(
                    Q(
                        first_released_at=None,
                        released_at=None,
                        released_by=None,
                        expires_at=None,
                        released_payload__isnull=True,
                    )
                    & (~Q(status=ProofRequestStatus.EXPIRED) | Q(erased_at__isnull=False))
                )
                | (
                    Q(
                        status__in=(ProofRequestStatus.RELEASED, ProofRequestStatus.EXPIRED),
                        first_released_at__isnull=False,
                        first_released_at__gte=F("submitted_at"),
                        released_at__isnull=False,
                        released_by__isnull=False,
                        released_at__gte=F("first_released_at"),
                        expires_at__isnull=False,
                        expires_at__gt=F("released_at"),
                        expires_at__lte=F("released_at") + timedelta(days=30),
                    )
                    & Q(released_at__gte=F("verified_at"))
                    & (
                        Q(erased_at__isnull=False)
                        | Q(period_first_day__isnull=False, display_plant_name__regex=r"\S")
                    )
                    & (
                        Q(released_payload__isnull=True)
                        | Q(released_payload__contains={"kind": "evidence", "status": "ready"})
                    )
                ),
            ),
            models.CheckConstraint(
                name="proofrequest_decline_chk",
                condition=(
                    Q(
                        status=ProofRequestStatus.DECLINED,
                        declined_at__isnull=False,
                        declined_by__isnull=False,
                        declined_at__gte=F("submitted_at"),
                    )
                    & ~Q(decline_reason="")
                )
                | (
                    ~Q(status=ProofRequestStatus.DECLINED)
                    & Q(declined_at=None, declined_by=None, decline_reason="")
                ),
            ),
            models.CheckConstraint(
                name="proofrequest_revoke_chk",
                condition=Q(revoked_at=None, revoked_by=None)
                | Q(
                    status=ProofRequestStatus.EXPIRED,
                    revoked_at__isnull=False,
                    revoked_by__isnull=False,
                    released_at__isnull=False,
                    revoked_at__gte=F("released_at"),
                    revoked_at__lt=F("expires_at"),
                ),
            ),
            models.CheckConstraint(
                name="proofrequest_views_chk",
                condition=Q(view_count=0, first_viewed_at=None, last_viewed_at=None)
                | Q(
                    view_count__gte=1,
                    first_viewed_at__isnull=False,
                    last_viewed_at__isnull=False,
                    first_released_at__isnull=False,
                    first_viewed_at__gte=F("first_released_at"),
                    last_viewed_at__gte=F("first_viewed_at"),
                ),
            ),
            models.CheckConstraint(
                name="proofrequest_erasure_chk",
                condition=(
                    Q(
                        erased_at=None,
                        requester_email_digest__regex=_HEX_DIGEST,
                        dedup_key__regex=_HEX_DIGEST,
                        requested_plant_name__regex=r"\S",
                        requester_email__regex=r"\S",
                    )
                    & (~Q(requested_eic="") | Q(requested_province__regex=r"\S"))
                )
                | Q(
                    erased_at__isnull=False,
                    erased_at__gte=F("submitted_at"),
                    status__in=(ProofRequestStatus.DECLINED, ProofRequestStatus.EXPIRED),
                    requested_plant_name="",
                    requested_eic="",
                    requested_province="",
                    requested_capacity_mw=None,
                    requester_email="",
                    requester_email_digest="",
                    requester_company="",
                    verification_note="",
                    display_plant_name="",
                    dedup_key="",
                    released_payload__isnull=True,
                    plant=None,
                    period_first_day=None,
                    period_last_day=None,
                ),
            ),
        )
