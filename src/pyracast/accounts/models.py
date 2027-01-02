from datetime import datetime, timedelta
from typing import Self

from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy

from pyracast.db import choices_check, json_shape_check, lease_check
from pyracast.mail.errors import MailFailure

# The template values that hold an address; account mail names only its account's addresses.
MAIL_ADDRESS_KEYS = ("from_email", "to_email", "deleted_email")
# Template values an outbound mail may keep: strings only, never a code, key or link.
MAIL_CONTEXT_KEYS = (
    *MAIL_ADDRESS_KEYS,
    "provider",
    "timestamp",
    "ip",
    "user_agent",
    "subject_id",
    "told",
)
CONTEXT_ITEMS = (
    'strict $.keyvalue() ? (@.value.type() != "string"'
    f' || !(@.key like_regex "^({"|".join(MAIL_CONTEXT_KEYS)})$"))'
)


class Language(models.TextChoices):
    EN = "en", "English"
    TR = "tr", "Türkçe"


class TermsAcceptanceWay(models.TextChoices):
    SIGNUP = "signup", "Sign-up"
    NOTICE = "notice", "Notice"


class TermsAcceptance(models.Model):
    account = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    version = models.DateField()
    accepted_at = models.DateTimeField()
    way = models.CharField(max_length=6, choices=TermsAcceptanceWay)

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("account", "version"), name="termsacceptance_account_version_uniq"
            ),
            choices_check("way", TermsAcceptanceWay),
        )


class WorkspaceRole(models.TextChoices):
    ADMIN = "admin", "Administrator"
    VIEWER = "viewer", "Viewer"


class InvitationDeliveryStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    SENT = "sent", "Sent"
    FAILED = "failed", "Failed"
    UNCERTAIN = "uncertain", "Uncertain"


class InvitationState(models.TextChoices):
    PENDING = "pending", "Pending"
    ACCEPTED = "accepted", "Accepted"
    REVOKED = "revoked", "Revoked"
    EXPIRED = "expired", "Expired"
    SUPERSEDED = "superseded", "Superseded"


class InvitationRevocation(models.TextChoices):
    CANCELLED = "cancelled", "Cancelled"
    SUPERSEDED = "superseded", "Superseded"
    MEMBER_REMOVED = "member_removed", "Member removed"
    ADMINISTRATOR_CHANGED = "administrator_changed", "Administrator changed"


class Tenant(models.Model):
    is_internal = models.BooleanField(default=False, db_default=False)
    designation_revision = models.PositiveIntegerField(default=1, db_default=1)
    name = models.CharField(max_length=200)
    # While set, the workspace is in the recycle bin and nobody enters it. The plants deleted with
    # it carry the same moment; one deleted before keeps its own.
    deleted_at = models.DateTimeField(null=True)
    # Both as on a plant location: a lifted restore hold's grace, and the deletion begun for good.
    purge_not_before = models.DateTimeField(null=True)
    purge_started_at = models.DateTimeField(null=True)

    class Meta:
        constraints = (
            models.CheckConstraint(
                condition=models.Q(deleted_at__isnull=False)
                | models.Q(purge_not_before__isnull=True, purge_started_at__isnull=True),
                name="tenant_purge_deleted_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(designation_revision__gte=1), name="tenant_designation_rev_chk"
            ),
            models.CheckConstraint(
                condition=~models.Q(name__regex=r"^\s*$"), name="%(class)s_name_chk"
            ),
        )

    def __str__(self) -> str:
        return self.name


def active_workspace(path: str = "") -> models.Q:
    """Rows whose workspace, reached through `path`, is not in the recycle bin."""
    return models.Q(**{f"{path}deleted_at__isnull": True})


class ErrorCostBearer(models.TextChoices):
    PLANT = "plant", gettext_lazy("Plant")
    AGGREGATOR = "aggregator", gettext_lazy("Aggregator")
    SUPPLIER = "supplier", gettext_lazy("Supplier")
    UNKNOWN = "unknown", gettext_lazy("Unknown")


SINGLE_LINE_ROLE_LABEL_REGEX = r"^\S([^\r\n\u2028\u2029]*\S)?$"


class WorkspaceTrialRoles(models.Model):
    """Optional workspace-level defaults for the three trial role-split questions."""

    tenant = models.OneToOneField(
        Tenant, primary_key=True, on_delete=models.CASCADE, related_name="+"
    )
    error_cost_bearer = models.CharField(
        max_length=10, choices=ErrorCostBearer, blank=True, default=""
    )
    kgup_filer_label = models.CharField(max_length=100, blank=True, default="")
    outage_reporter_label = models.CharField(max_length=100, blank=True, default="")
    revision = models.PositiveIntegerField(default=1)
    updated_at = models.DateTimeField()

    class Meta:
        constraints = (
            choices_check("error_cost_bearer", ErrorCostBearer, blank=True),
            models.CheckConstraint(
                condition=models.Q(revision__gte=1), name="%(class)s_revision_chk"
            ),
            models.CheckConstraint(
                condition=models.Q(kgup_filer_label="")
                | models.Q(kgup_filer_label__regex=SINGLE_LINE_ROLE_LABEL_REGEX),
                name="%(class)s_kgup_filer_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(outage_reporter_label="")
                | models.Q(outage_reporter_label__regex=SINGLE_LINE_ROLE_LABEL_REGEX),
                name="%(class)s_outage_reporter_chk",
            ),
        )

    def __str__(self) -> str:
        return f"Trial roles {self.tenant_id}"


class ServiceCursor(models.Model):
    scope = models.CharField(max_length=64)
    # Zero identifies the lane. A workspace row remembers its own last plant.
    workspace_id = models.PositiveBigIntegerField(default=0)
    last_workspace_id = models.PositiveBigIntegerField(default=0)
    last_item_id = models.PositiveBigIntegerField(default=0)
    ordinary_claims = models.PositiveBigIntegerField(default=0)
    internal_claims = models.PositiveBigIntegerField(default=0)
    updated_at = models.DateTimeField()

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("scope", "workspace_id"), name="servicecursor_scope_ws_uniq"
            ),
            models.CheckConstraint(condition=~models.Q(scope=""), name="servicecursor_scope_chk"),
        )


class Membership(models.Model):
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    role = models.CharField(max_length=6, choices=WorkspaceRole, default=WorkspaceRole.VIEWER)

    class Meta:
        constraints = (
            models.UniqueConstraint(fields=("tenant", "user"), name="%(class)s_tenant_user_uniq"),
            models.UniqueConstraint(
                fields=("tenant",),
                condition=models.Q(role=WorkspaceRole.ADMIN),
                name="%(class)s_tenant_administrator_uniq",
            ),
            choices_check("role", WorkspaceRole),
        )


class PortfolioFeedToken(models.Model):
    membership = models.ForeignKey(Membership, on_delete=models.CASCADE)
    label = models.CharField(max_length=80)
    token_hash = models.CharField(max_length=64, unique=True, null=True)
    generation = models.PositiveIntegerField(default=1, db_default=1)
    created_at = models.DateTimeField()
    rotated_at = models.DateTimeField(null=True)
    expires_at = models.DateTimeField()
    last_used_at = models.DateTimeField(null=True)
    revoked_at = models.DateTimeField(null=True)

    class Meta:
        indexes = (
            models.Index(
                fields=("membership", "-created_at"),
                name="portfoliofeedtoken_member_idx",
            ),
        )
        constraints = (
            models.CheckConstraint(
                condition=~models.Q(label__regex=r"^\s*$"),
                name="portfoliofeedtoken_label_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    revoked_at__isnull=True,
                    token_hash__isnull=False,
                    token_hash__regex=r"^[0-9a-f]{64}$",  # noqa: S106
                )
                | models.Q(revoked_at__isnull=False, token_hash__isnull=True),
                name="portfoliofeedtoken_hash_state_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(generation__gte=1),
                name="portfoliofeedtoken_generation_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(expires_at__gt=models.F("created_at")),
                name="portfoliofeedtoken_expires_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(rotated_at__isnull=True)
                | models.Q(rotated_at__gte=models.F("created_at")),
                name="portfoliofeedtoken_rotated_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(last_used_at__isnull=True)
                | models.Q(last_used_at__gte=models.F("created_at")),
                name="portfoliofeedtoken_last_used_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(revoked_at__isnull=True)
                | models.Q(revoked_at__gte=models.F("created_at")),
                name="portfoliofeedtoken_revoked_chk",
            ),
        )


class SupportClosing(models.TextChoices):
    LEFT = "left", gettext_lazy("Left")
    EXPIRED = "expired", gettext_lazy("Expired")
    REPLACED = "replaced", gettext_lazy("Replaced")
    SIGNED_OUT = "signed_out", gettext_lazy("Signed out")
    REVOKED = "revoked", gettext_lazy("Rights lost")


class SupportVisit(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    tenant_id = models.PositiveBigIntegerField(db_index=True)
    workspace = models.CharField(max_length=200)
    reason = models.CharField(max_length=200)
    session_digest = models.CharField(max_length=64)
    started_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    closed_at = models.DateTimeField(null=True, blank=True)
    closing = models.CharField(max_length=10, choices=SupportClosing, null=True)

    class Meta:
        verbose_name = gettext_lazy("Support visit")
        verbose_name_plural = gettext_lazy("Support visits")
        constraints = (
            models.UniqueConstraint(
                fields=("user",),
                condition=models.Q(closed_at__isnull=True),
                name="supportvisit_one_open_uniq",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    ends_at__gt=models.F("started_at"),
                    ends_at__lte=models.F("started_at") + timedelta(minutes=30),
                ),
                name="supportvisit_window_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(closed_at__isnull=True, closing__isnull=True)
                | (
                    models.Q(
                        closing__isnull=False,
                        closed_at__isnull=False,
                        closed_at__gte=models.F("started_at"),
                        closed_at__lte=models.F("ends_at"),
                    )
                    & (
                        ~models.Q(closing=SupportClosing.EXPIRED)
                        | models.Q(closed_at=models.F("ends_at"))
                    )
                ),
                name="supportvisit_closing_chk",
            ),
            choices_check("closing", SupportClosing, name="supportvisit_closing_reason_chk"),
            models.CheckConstraint(
                condition=~models.Q(reason__regex=r"^\s*$"), name="supportvisit_reason_chk"
            ),
        )

    def __str__(self) -> str:
        return self.workspace


class SupportRead(models.Model):
    visit = models.ForeignKey(SupportVisit, on_delete=models.PROTECT, related_name="reads")
    resource = models.CharField(max_length=100)
    site_id = models.PositiveBigIntegerField(null=True)
    read_at = models.DateTimeField()

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("visit", "resource", "site_id"),
                nulls_distinct=False,
                name="supportread_once_uniq",
            ),
        )


class SupportEditing(models.Model):
    # The last row inserted sets the state, including when the clock has moved backwards.
    visit = models.ForeignKey(SupportVisit, on_delete=models.PROTECT, related_name="editings")
    at = models.DateTimeField()
    editing = models.BooleanField()


class SupportChange(models.Model):
    visit = models.ForeignKey(SupportVisit, on_delete=models.PROTECT, related_name="changes")
    at = models.DateTimeField()
    method = models.CharField(max_length=6)
    resource = models.CharField(max_length=100)
    site_id = models.PositiveBigIntegerField(null=True)
    # One per request: an operation that runs others in the same request records once.
    mark = models.UUIDField()

    class Meta:
        constraints = (
            models.UniqueConstraint(fields=("visit", "mark"), name="supportchange_once_uniq"),
        )


class WorkspaceInvitationQuerySet[M: WorkspaceInvitation = WorkspaceInvitation, Row = M](
    models.QuerySet[M, Row]
):
    def open(self) -> Self:
        return self.filter(accepted_at__isnull=True, revoked_at__isnull=True)

    def pending(self, now: datetime) -> Self:
        return self.open().filter(expires_at__gt=now)

    def revoke(self, now: datetime, reason: InvitationRevocation) -> int:
        return self.open().update(revoked_at=now, revoked_reason=reason)


class WorkspaceInvitation(models.Model):
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE)
    email = models.EmailField()
    # The digest of the newest token the mailer minted; none until it first prepares the mail.
    token_hash = models.CharField(max_length=64, unique=True, null=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)
    # The natural deadline; closing an invitation never moves it.
    expires_at = models.DateTimeField()
    accepted_at = models.DateTimeField(null=True)
    accepted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, related_name="+"
    )
    revoked_at = models.DateTimeField(null=True)
    # Empty on rows revoked before reasons were stored.
    revoked_reason = models.CharField(
        max_length=21, choices=InvitationRevocation, blank=True, default=""
    )
    delivery_status = models.CharField(
        max_length=9, choices=InvitationDeliveryStatus, default=InvitationDeliveryStatus.PENDING
    )
    role = models.CharField(max_length=6, choices=WorkspaceRole, default=WorkspaceRole.VIEWER)

    objects = WorkspaceInvitationQuerySet.as_manager()

    class Meta:
        constraints = (
            choices_check("delivery_status", InvitationDeliveryStatus),
            choices_check("role", WorkspaceRole),
            choices_check("revoked_reason", InvitationRevocation, blank=True),
            models.CheckConstraint(
                condition=models.Q(revoked_at__isnull=True, revoked_reason="")
                | models.Q(revoked_at__isnull=False, accepted_at__isnull=True),
                name="%(class)s_revoked_at_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(accepted_by__isnull=True) | models.Q(accepted_at__isnull=False),
                name="%(class)s_accepted_by_chk",
            ),
            models.UniqueConstraint(
                fields=("tenant", "email"),
                condition=models.Q(accepted_at__isnull=True, revoked_at__isnull=True),
                name="%(class)s_tenant_email_uniq",
            ),
            models.UniqueConstraint(
                fields=("tenant",),
                condition=models.Q(
                    role=WorkspaceRole.ADMIN, accepted_at__isnull=True, revoked_at__isnull=True
                ),
                name="%(class)s_tenant_administrator_uniq",
            ),
        )

    def state_at(self, now: datetime) -> InvitationState:
        if self.accepted_at is not None:
            return InvitationState.ACCEPTED
        if self.revoked_reason == InvitationRevocation.SUPERSEDED:
            return InvitationState.SUPERSEDED
        if self.revoked_at is not None:
            return InvitationState.REVOKED
        return InvitationState.PENDING if self.expires_at > now else InvitationState.EXPIRED


class WorkspaceAdminChange(models.Model):
    tenant = models.ForeignKey(Tenant, on_delete=models.PROTECT)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="workspace_admin_changes"
    )
    administrator = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name=gettext_lazy("Workspace administrator"),
        on_delete=models.PROTECT,
        related_name="workspace_admin_assignments",
    )
    previous_administrator = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name=gettext_lazy("Previous workspace administrator"),
        on_delete=models.PROTECT,
        null=True,
        related_name="previous_workspace_admin_assignments",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = gettext_lazy("workspace administrator change")
        verbose_name_plural = gettext_lazy("workspace administrator changes")
        constraints = (
            models.CheckConstraint(
                condition=~models.Q(administrator=models.F("previous_administrator")),
                name="%(class)s_administrator_chk",
            ),
        )

    def __str__(self) -> str:
        return (
            f"Workspace administrator of workspace {self.tenant_id} set to {self.administrator_id}"
        )


class WorkspaceMemberRemoval(models.Model):
    tenant = models.ForeignKey(Tenant, on_delete=models.PROTECT)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="workspace_member_removals"
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="workspace_removals"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self) -> str:
        return f"Member {self.user_id} removed from workspace {self.tenant_id}"


class AuthenticationCacheEntry(models.Model):
    cache_key = models.CharField(max_length=255, primary_key=True)
    value = models.JSONField()
    expires = models.DateTimeField(null=True, db_index=True)

    class Meta:
        db_table = "pyracast_authentication_cache"


class UserLanguagePreference(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    language = models.CharField(max_length=2, choices=Language)

    class Meta:
        constraints = (choices_check("language", Language),)


class UserActivity(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, primary_key=True, on_delete=models.CASCADE
    )
    last_used_at = models.DateTimeField()


class OutboundMailKind(models.TextChoices):
    WORKSPACE_INVITATION = "workspace_invitation", "Workspace invitation"
    EMAIL_CONFIRMATION_SIGNUP = "account/email/email_confirmation_signup", "Sign-up code"
    EMAIL_CONFIRMATION = "account/email/email_confirmation", "Verification code"
    PASSWORD_RESET_CODE = "account/email/password_reset_code", "Password reset code"
    LOGIN_CODE = "account/email/login_code", "Confirmation code"
    PASSWORD_CHANGED = "account/email/password_changed", "Password changed"
    PASSWORD_SET = "account/email/password_set", "Password set"
    PASSWORD_RESET = "account/email/password_reset", "Password reset"
    EMAIL_CHANGED = "account/email/email_changed", "Email address changed"
    EMAIL_CONFIRM = "account/email/email_confirm", "Email address verified"
    EMAIL_DELETED = "account/email/email_deleted", "Email address removed"
    TOTP_ACTIVATED = "mfa/email/totp_activated", "Two-factor authentication on"
    TOTP_DEACTIVATED = "mfa/email/totp_deactivated", "Two-factor authentication off"
    WEBAUTHN_ADDED = "mfa/email/webauthn_added", "Passkey added"
    WEBAUTHN_REMOVED = "mfa/email/webauthn_removed", "Passkey removed"
    SECOND_FACTOR_RESET = "account/email/second_factor_reset", "Second factor reset"
    RECOVERY_CODES_GENERATED = "mfa/email/recovery_codes_generated", "Recovery codes generated"
    ACCOUNT_CONNECTED = "socialaccount/email/account_connected", "Sign-in provider connected"
    ACCOUNT_DISCONNECTED = (
        "socialaccount/email/account_disconnected",
        "Sign-in provider disconnected",
    )
    UNKNOWN_ACCOUNT = "account/email/unknown_account", "Account not found"
    ACCOUNT_ALREADY_EXISTS = "account/email/account_already_exists", "Account already exists"
    LOGIN_LOCKED = "account/email/login_locked", "Password sign-in paused"
    PLANT_APPROVED = "plant_approved", gettext_lazy("Plant approved")
    PLANT_REJECTED = "plant_rejected", gettext_lazy("Plant not approved")
    PLANT_SUSPENDED = "plant_suspended", gettext_lazy("Plant suspended")
    WORKSPACE_ADMIN_ASSIGNED = (
        "workspace_admin_assigned",
        gettext_lazy("Workspace administrator role received"),
    )
    WORKSPACE_ADMIN_RELEASED = (
        "workspace_admin_released",
        gettext_lazy("Workspace administrator role moved away"),
    )
    PURGE_WARNING = "plant_purge_warning", "Plant deletion warning"
    ZERO_PRICE_HOURS = "zero_price_hours", "Zero-price hours tomorrow"
    WAITING_TASKS = "waiting_tasks", "Tasks that wait for the platform administrators"
    FORECAST_STOP_CONFIRMATION = "forecast_stop_confirmation", "Forecast email stop confirmation"
    FORECAST_RECIPIENT_STOPPED = "forecast_recipient_stopped", "Forecast email stopped"
    FIRST_EMAIL_STEP = "first_email_step", "Step the first forecast email waits for"
    ADDRESS_UNREACHABLE = "address_unreachable", "Forecast email did not reach an address"


PLANT_NOTICE_MAIL = (
    OutboundMailKind.PLANT_APPROVED,
    OutboundMailKind.PLANT_REJECTED,
    OutboundMailKind.PLANT_SUSPENDED,
    OutboundMailKind.PURGE_WARNING,
)
ROLE_MAIL = (
    OutboundMailKind.WORKSPACE_ADMIN_ASSIGNED,
    OutboundMailKind.WORKSPACE_ADMIN_RELEASED,
)
EVENT_MAIL = (
    *PLANT_NOTICE_MAIL,
    *ROLE_MAIL,
    OutboundMailKind.ZERO_PRICE_HOURS,
    OutboundMailKind.FIRST_EMAIL_STEP,
    OutboundMailKind.FORECAST_RECIPIENT_STOPPED,
    OutboundMailKind.FORECAST_STOP_CONFIRMATION,
    OutboundMailKind.ADDRESS_UNREACHABLE,
)
# Written without an address: the worker sends them to whoever is the administrator then.
ADMINISTRATOR_MAIL = (
    OutboundMailKind.FORECAST_RECIPIENT_STOPPED,
    OutboundMailKind.ADDRESS_UNREACHABLE,
)
# Codes an existing account holder waits for at the screen: these go ahead of due forecasts.
WAITING_ACCOUNT_MAIL = (
    OutboundMailKind.EMAIL_CONFIRMATION,
    OutboundMailKind.PASSWORD_RESET_CODE,
    OutboundMailKind.LOGIN_CODE,
)
CODED_MAIL = (OutboundMailKind.EMAIL_CONFIRMATION_SIGNUP, *WAITING_ACCOUNT_MAIL)
# What a person asks for and waits on: it goes out while a restore holds every other mail.
REQUESTED_MAIL = (*CODED_MAIL, OutboundMailKind.WORKSPACE_INVITATION)
# Anyone can trigger these for any address, so the worker sends them within one shared budget.
ANONYMOUS_MAIL = (OutboundMailKind.UNKNOWN_ACCOUNT, OutboundMailKind.ACCOUNT_ALREADY_EXISTS)


class OutboundMailStatus(models.TextChoices):
    PENDING = "pending", gettext_lazy("Preparing")
    RETRY = "retry", gettext_lazy("Will retry")
    SENDING = "sending", gettext_lazy("Sending")
    SENT = "sent", gettext_lazy("Sent")
    FAILED = "failed", gettext_lazy("Not sent")
    UNCERTAIN = "uncertain", gettext_lazy("Not known whether sent")
    SKIPPED = "skipped", gettext_lazy("Skipped")


OPEN_MAIL = (OutboundMailStatus.PENDING, OutboundMailStatus.RETRY, OutboundMailStatus.SENDING)


class OutboundMailError(models.TextChoices):
    EXPIRED = "expired", "Expired before sending"
    BUDGET_EXHAUSTED = "budget_exhausted", "Hourly budget exhausted"
    INVITATION_UNAVAILABLE = "invitation_unavailable", "Invitation closed"
    NO_ACCOUNT = "no_account", "No account"
    SUBJECT_UNAVAILABLE = "subject_unavailable", "Reported item no longer available"
    RECIPIENT_UNAVAILABLE = "recipient_unavailable", "Recipient no longer a member"
    INTERRUPTED_SEND = "interrupted_send", "Interrupted during sending"
    INTERRUPTED_CONNECTION = "interrupted_connection", "Interrupted before sending"
    MAIL_NOT_SENT = MailFailure.NOT_SENT, "Mail not sent"
    MAIL_CONFIGURATION_INVALID = MailFailure.CONFIGURATION_INVALID, "Mail configuration invalid"
    MAIL_CREDENTIALS_REJECTED = MailFailure.CREDENTIALS_REJECTED, "Mail credentials rejected"
    MAIL_AUTHORIZATION_REVOKED = MailFailure.AUTHORIZATION_REVOKED, "Mail authorization revoked"
    MAIL_RATE_LIMITED = MailFailure.RATE_LIMITED, "Mail rate limited"
    MAIL_REJECTED = MailFailure.REJECTED, "Mail rejected"
    MAIL_SENDER_FORBIDDEN = MailFailure.SENDER_FORBIDDEN, "Mail sender forbidden"
    MAIL_PREPARATION_FAILED = MailFailure.PREPARATION_FAILED, "Mail preparation failed"
    MAIL_OUTCOME_UNCERTAIN = MailFailure.OUTCOME_UNCERTAIN, "Mail outcome uncertain"
    RESTORED = "restored", "Delivery could not be confirmed after recovery"


def _plant_notice_constraint() -> models.CheckConstraint:
    plant_notice = models.Q(kind__in=PLANT_NOTICE_MAIL)
    unlinked = models.Q(
        recipient_user__isnull=True,
        audit_event__isnull=True,
        tenant_id__isnull=True,
        plant__isnull=True,
    )
    bound = models.Q(
        recipient_user__isnull=False, audit_event__isnull=False, tenant_id__isnull=False
    ) & ~models.Q(recipient="")
    scrubbed = (
        unlinked
        & models.Q(recipient="", finished_at__isnull=False)
        & ~models.Q(status__in=OPEN_MAIL)
    )
    return models.CheckConstraint(
        condition=(
            ~plant_notice
            & unlinked
            & (~models.Q(recipient="") | models.Q(kind__in=ADMINISTRATOR_MAIL))
        )
        | (plant_notice & models.Q(context={}) & (bound | scrubbed)),
        name="%(class)s_plant_notice_chk",
    )


class OutboundMail(models.Model):
    kind = models.CharField(max_length=48, choices=OutboundMailKind)
    # The address the request named; the daily-lock notice goes to its account's primary one.
    # As long as the account inputs accept (Django's `EmailValidator`), longer than an account's.
    recipient = models.EmailField(max_length=320, blank=True, default="")
    recipient_user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True
    )
    audit_event = models.ForeignKey("regions.AuditEvent", on_delete=models.PROTECT, null=True)
    plant = models.ForeignKey("plants.Plant", on_delete=models.PROTECT, null=True)
    # A tenant FK would take a key lock after the region lock, reversing workspace lock order.
    tenant_id = models.PositiveBigIntegerField(null=True)
    invitation = models.ForeignKey(WorkspaceInvitation, on_delete=models.CASCADE, null=True)
    language = models.CharField(max_length=2, choices=Language)
    # Set when no signed-in account asked for the mail: the worker then uses the language of the
    # address's account, so the request never looks the account up.
    owner_language = models.BooleanField(default=False)
    context = models.JSONField(default=dict)
    # A one-time code sealed by `accounts.mail_intents.seal_code`; erased when the intent ends.
    sealed_code = models.TextField(blank=True, default="")
    status = models.CharField(
        max_length=9, choices=OutboundMailStatus, default=OutboundMailStatus.PENDING
    )
    created_at = models.DateTimeField()
    available_at = models.DateTimeField()
    expires_at = models.DateTimeField()
    published_at = models.DateTimeField(null=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    lease_token = models.UUIDField(null=True)
    lease_expires_at = models.DateTimeField(null=True)
    transmit_started_at = models.DateTimeField(null=True)
    finished_at = models.DateTimeField(null=True)
    last_error = models.CharField(max_length=30, choices=OutboundMailError, blank=True, default="")

    class Meta:
        # The notifications app keeps this table and its migrations; account flows write the
        # intents in their own transactions, so the model is defined beside them.
        app_label = "notifications"
        constraints = (
            choices_check("kind", OutboundMailKind),
            choices_check("status", OutboundMailStatus),
            choices_check("language", Language),
            choices_check("last_error", OutboundMailError, blank=True),
            lease_check((OutboundMailStatus.SENDING,), kept=(OutboundMailStatus.UNCERTAIN,)),
            models.CheckConstraint(
                condition=models.Q(sealed_code="")
                | models.Q(kind__in=CODED_MAIL, status__in=OPEN_MAIL),
                name="%(class)s_sealed_code_chk",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    kind=OutboundMailKind.WORKSPACE_INVITATION, invitation__isnull=False
                )
                | (
                    ~models.Q(kind=OutboundMailKind.WORKSPACE_INVITATION)
                    & models.Q(invitation__isnull=True)
                ),
                name="%(class)s_invitation_chk",
            ),
            _plant_notice_constraint(),
            json_shape_check("context", "object", CONTEXT_ITEMS),
        )
        indexes = (
            models.Index(
                fields=("available_at", "id"),
                condition=models.Q(status__in=OPEN_MAIL),
                name="%(class)s_due_idx",
            ),
        )

    def __str__(self) -> str:
        return f"Outbound mail {self.pk} ({self.kind}): {self.status}"
