import datetime
import uuid
from typing import ClassVar

import django.contrib.postgres.fields
import django.core.validators
import django.db.models.deletion
import django.db.models.lookups
from django.conf import settings
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

import pyracast.db
import pyracast.notifications.models


class Migration(migrations.Migration):
    initial = True

    dependencies: ClassVar = [
        ("accounts", "0001_initial"),
        ("incidents", "0001_initial"),
        ("plants", "0001_initial"),
        ("regions", "0001_initial"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="NotificationSettings",
            fields=[
                (
                    "id",
                    models.PositiveSmallIntegerField(
                        default=1, editable=False, primary_key=True, serialize=False
                    ),
                ),
                (
                    "max_recipients",
                    models.PositiveSmallIntegerField(
                        default=5,
                        help_text="Lowering the limit pauses the forecast email of plants whose saved recipient list is over it. The lists are kept. Once a list is shortened or the limit is raised, the next forecast emails are sent at their scheduled times.",  # noqa: E501
                        validators=[
                            django.core.validators.MinValueValidator(1),
                            django.core.validators.MaxValueValidator(100),
                        ],
                        verbose_name="Recipients per plant",
                    ),
                ),
            ],
            options={
                "verbose_name": "forecast email settings",
                "verbose_name_plural": "forecast email settings",
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(("pk", 1)), name="notificationsettings_id_chk"
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("max_recipients__gte", 1), ("max_recipients__lte", 100)
                        ),
                        name="notificationsettings_max_recipients_chk",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="ReminderSchedule",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("enabled", models.BooleanField(default=False)),
                ("include_workspace_members", models.BooleanField(default=False)),
                ("hide_recipients", models.BooleanField(default=True)),
                ("effective_from", models.DateTimeField()),
                (
                    "language",
                    models.CharField(
                        choices=[("en", "English"), ("tr", "Türkçe")], default="en", max_length=2
                    ),
                ),
                ("revision", models.PositiveIntegerField(default=0)),
                (
                    "send_time",
                    models.TimeField(
                        db_default=datetime.time(9, 0),
                        default=pyracast.notifications.models.default_send_time,
                    ),
                ),
                (
                    "updates",
                    models.CharField(
                        choices=[
                            ("none", "Do not send again"),
                            ("plan", "Send again until 15:30"),
                            ("day", "Send again throughout the day"),
                        ],
                        db_default="plan",
                        default="plan",
                        max_length=4,
                    ),
                ),
                ("step_asked_on", models.DateField(null=True)),
                ("step_asked_again_on", models.DateField(null=True)),
                (
                    "configured_by",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "region",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, to="regions.region"
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="ReminderRecipient",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("address", models.TextField()),
                ("key", models.TextField()),
                (
                    "role",
                    models.CharField(
                        blank=True,
                        choices=[("to", "To"), ("cc", "Cc"), ("bcc", "Bcc")],
                        default="",
                        max_length=3,
                    ),
                ),
                ("address_only_bcc", models.BooleanField(default=False)),
                (
                    "role_members",
                    django.contrib.postgres.fields.ArrayField(
                        base_field=models.BigIntegerField(), blank=True, default=list
                    ),
                ),
                (
                    "schedule",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="recipient_rows",
                        to="notifications.reminderschedule",
                    ),
                ),
            ],
            options={
                "ordering": ("pk",),
            },
        ),
        migrations.CreateModel(
            name="ReminderMemberRole",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "role",
                    models.CharField(
                        choices=[("to", "To"), ("cc", "Cc"), ("bcc", "Bcc")], max_length=3
                    ),
                ),
                (
                    "membership",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, to="accounts.membership"
                    ),
                ),
                (
                    "schedule",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="member_roles",
                        to="notifications.reminderschedule",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="NotificationDelivery",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "gate",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("sale", "Before 12:30 bids"),
                            ("plan", "Before 15:30 plan"),
                            ("day", "Between 15:30 and 20:00"),
                        ],
                        db_default="",
                        default="",
                        max_length=8,
                    ),
                ),
                ("target_date", models.DateField(null=True)),
                ("cutoff_at", models.DateTimeField(null=True)),
                ("source_changed_at", models.DateTimeField(null=True)),
                (
                    "update_decision_reason",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("deferred_for_handoff", "Waiting for in-flight forecast email"),
                            ("covered_by_regular_slot", "Covered by scheduled forecast email"),
                            ("no_longer_material", "Change no longer material"),
                            ("after_last_safe_dispatch", "Changed past last safe dispatch time"),
                            ("cutoff_passed", "Gate cutoff passed"),
                            ("ambiguous_predecessor", "Blocked by uncertain prior email"),
                            ("uncomparable_predecessor", "Prior email evidence incomplete"),
                            ("restored", "Suppressed after database recovery"),
                        ],
                        db_default="",
                        default="",
                        max_length=32,
                    ),
                ),
                ("scheduled_for", models.DateTimeField()),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("pending", "Preparing"),
                            ("retry", "Will retry"),
                            ("sending", "Sending"),
                            ("sent", "Sent"),
                            ("failed", "Not sent"),
                            ("uncertain", "Not known whether sent"),
                            ("skipped", "Skipped"),
                            ("cancelled", "Cancelled"),
                        ],
                        default="pending",
                        max_length=20,
                    ),
                ),
                ("available_at", models.DateTimeField()),
                ("attempts", models.PositiveIntegerField(default=0)),
                ("interrupted_attempts", models.PositiveSmallIntegerField(db_default=0, default=0)),
                ("lease_token", models.UUIDField(null=True)),
                ("lease_expires_at", models.DateTimeField(null=True)),
                (
                    "language",
                    models.CharField(
                        choices=[("en", "English"), ("tr", "Türkçe")], default="en", max_length=2
                    ),
                ),
                ("today_overlay_revision_ids", models.JSONField(null=True)),
                ("tomorrow_overlay_revision_ids", models.JSONField(null=True)),
                ("today_served_minutes", models.PositiveSmallIntegerField(null=True)),
                ("tomorrow_served_minutes", models.PositiveSmallIntegerField(null=True)),
                (
                    "today_update_status",
                    models.CharField(
                        blank=True,
                        choices=[("updating", "Updating"), ("failed", "Could not update")],
                        default="",
                        max_length=16,
                    ),
                ),
                (
                    "tomorrow_update_status",
                    models.CharField(
                        blank=True,
                        choices=[("updating", "Updating"), ("failed", "Could not update")],
                        default="",
                        max_length=16,
                    ),
                ),
                ("forecast_update_waited_at", models.DateTimeField(null=True)),
                ("region_revision", models.PositiveIntegerField(verbose_name="Location revision")),
                ("preparation_deadline", models.DateTimeField()),
                ("prepared_message", models.JSONField(null=True)),
                (
                    "forecast_kind",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("current", "Current forecast"),
                            ("saved_complete", "Saved complete forecast"),
                            ("unavailable", "Unavailable"),
                        ],
                        default="",
                        max_length=14,
                    ),
                ),
                ("forecast_complete", models.BooleanField(null=True)),
                ("prepared_at", models.DateTimeField(null=True)),
                ("transmit_started_at", models.DateTimeField(null=True)),
                ("sent_at", models.DateTimeField(null=True)),
                (
                    "last_error",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("missed_schedule", "Missed schedule"),
                            ("delivery_deadline_exceeded", "Delivery deadline exceeded"),
                            ("cancelled_by_settings_change", "Cancelled by settings change"),
                            ("schedule_or_authority_changed", "Schedule or authority changed"),
                            ("no_recipients", "No recipients"),
                            ("invalid_recipient", "Invalid recipient"),
                            ("recipient_limit_exceeded", "Recipient limit exceeded"),
                            ("definition_trashed", "Plant in recycle bin"),
                            ("interrupted_send", "Interrupted during sending"),
                            ("interrupted_connection", "Interrupted before sending"),
                            ("mail_not_sent", "Mail not sent"),
                            ("mail_configuration_invalid", "Mail configuration invalid"),
                            ("mail_credentials_rejected", "Mail credentials rejected"),
                            ("mail_authorization_revoked", "Mail authorization revoked"),
                            ("mail_rate_limited", "Mail rate limited"),
                            ("mail_rejected", "Mail rejected"),
                            ("mail_sender_forbidden", "Mail sender forbidden"),
                            ("mail_preparation_failed", "Mail preparation failed"),
                            ("mail_outcome_uncertain", "Mail outcome uncertain"),
                            ("restored", "Delivery could not be confirmed after recovery"),
                            ("provisional_forecast", "Forecast still provisional"),
                        ],
                        default="",
                        max_length=40,
                    ),
                ),
                (
                    "message_token",
                    models.UUIDField(default=uuid.uuid4, editable=False, unique=True),
                ),
                (
                    "method_issue",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to="plants.methodissue",
                    ),
                ),
                (
                    "method_issue_version",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="plants.methodissueversion",
                    ),
                ),
                (
                    "predecessor",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="notifications.notificationdelivery",
                    ),
                ),
                (
                    "today_issue",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="plants.methodissue",
                    ),
                ),
                (
                    "today_issue_version",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="plants.methodissueversion",
                    ),
                ),
                (
                    "schedule",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        to="notifications.reminderschedule",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="DeliveryRecipient",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("address", models.TextField()),
                ("key", models.TextField()),
                ("revoked", models.BooleanField(default=False)),
                (
                    "role",
                    models.CharField(
                        choices=[("to", "To"), ("cc", "Cc"), ("bcc", "Bcc")],
                        default="bcc",
                        max_length=3,
                    ),
                ),
                (
                    "delivery",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="recipient_rows",
                        to="notifications.notificationdelivery",
                    ),
                ),
            ],
            options={
                "ordering": ("pk",),
                "constraints": [
                    models.UniqueConstraint(
                        fields=("delivery", "key"), name="deliveryrecipient_delivery_key_uniq"
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("role__in", ["to", "cc", "bcc"])),
                        name="deliveryrecipient_role_chk",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="OutboundMail",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "kind",
                    models.CharField(
                        choices=[
                            ("workspace_invitation", "Workspace invitation"),
                            ("account/email/email_confirmation_signup", "Sign-up code"),
                            ("account/email/email_confirmation", "Verification code"),
                            ("account/email/password_reset_code", "Password reset code"),
                            ("account/email/login_code", "Confirmation code"),
                            ("account/email/password_changed", "Password changed"),
                            ("account/email/password_set", "Password set"),
                            ("account/email/password_reset", "Password reset"),
                            ("account/email/email_changed", "Email address changed"),
                            ("account/email/email_confirm", "Email address verified"),
                            ("account/email/email_deleted", "Email address removed"),
                            ("mfa/email/totp_activated", "Two-factor authentication on"),
                            ("mfa/email/totp_deactivated", "Two-factor authentication off"),
                            ("mfa/email/webauthn_added", "Passkey added"),
                            ("mfa/email/webauthn_removed", "Passkey removed"),
                            ("account/email/second_factor_reset", "Second factor reset"),
                            ("mfa/email/recovery_codes_generated", "Recovery codes generated"),
                            ("socialaccount/email/account_connected", "Sign-in provider connected"),
                            (
                                "socialaccount/email/account_disconnected",
                                "Sign-in provider disconnected",
                            ),
                            ("account/email/unknown_account", "Account not found"),
                            ("account/email/account_already_exists", "Account already exists"),
                            ("account/email/login_locked", "Password sign-in paused"),
                            ("plant_approved", "Plant approved"),
                            ("plant_rejected", "Plant not approved"),
                            ("plant_suspended", "Plant suspended"),
                            ("workspace_admin_assigned", "Workspace administrator role received"),
                            ("workspace_admin_released", "Workspace administrator role moved away"),
                            ("plant_purge_warning", "Plant deletion warning"),
                            ("zero_price_hours", "Zero-price hours tomorrow"),
                            ("waiting_tasks", "Tasks that wait for the platform administrators"),
                            ("first_email_step", "Step the first forecast email waits for"),
                        ],
                        max_length=48,
                    ),
                ),
                ("recipient", models.EmailField(blank=True, default="", max_length=320)),
                ("tenant_id", models.PositiveBigIntegerField(null=True)),
                (
                    "language",
                    models.CharField(choices=[("en", "English"), ("tr", "Türkçe")], max_length=2),
                ),
                ("owner_language", models.BooleanField(default=False)),
                ("context", models.JSONField(default=dict)),
                ("sealed_code", models.TextField(blank=True, default="")),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("pending", "Preparing"),
                            ("retry", "Will retry"),
                            ("sending", "Sending"),
                            ("sent", "Sent"),
                            ("failed", "Not sent"),
                            ("uncertain", "Not known whether sent"),
                            ("skipped", "Skipped"),
                        ],
                        default="pending",
                        max_length=9,
                    ),
                ),
                ("created_at", models.DateTimeField()),
                ("available_at", models.DateTimeField()),
                ("expires_at", models.DateTimeField()),
                ("published_at", models.DateTimeField(null=True)),
                ("attempts", models.PositiveSmallIntegerField(default=0)),
                ("lease_token", models.UUIDField(null=True)),
                ("lease_expires_at", models.DateTimeField(null=True)),
                ("transmit_started_at", models.DateTimeField(null=True)),
                ("finished_at", models.DateTimeField(null=True)),
                (
                    "last_error",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("expired", "Expired before sending"),
                            ("budget_exhausted", "Hourly budget exhausted"),
                            ("invitation_unavailable", "Invitation closed"),
                            ("no_account", "No account"),
                            ("subject_unavailable", "Reported item no longer available"),
                            ("recipient_unavailable", "Recipient no longer a member"),
                            ("interrupted_send", "Interrupted during sending"),
                            ("interrupted_connection", "Interrupted before sending"),
                            ("mail_not_sent", "Mail not sent"),
                            ("mail_configuration_invalid", "Mail configuration invalid"),
                            ("mail_credentials_rejected", "Mail credentials rejected"),
                            ("mail_authorization_revoked", "Mail authorization revoked"),
                            ("mail_rate_limited", "Mail rate limited"),
                            ("mail_rejected", "Mail rejected"),
                            ("mail_sender_forbidden", "Mail sender forbidden"),
                            ("mail_preparation_failed", "Mail preparation failed"),
                            ("mail_outcome_uncertain", "Mail outcome uncertain"),
                            ("restored", "Delivery could not be confirmed after recovery"),
                        ],
                        default="",
                        max_length=30,
                    ),
                ),
                (
                    "audit_event",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to="regions.auditevent",
                    ),
                ),
                (
                    "invitation",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        to="accounts.workspaceinvitation",
                    ),
                ),
                (
                    "plant",
                    models.ForeignKey(
                        null=True, on_delete=django.db.models.deletion.PROTECT, to="plants.plant"
                    ),
                ),
                (
                    "recipient_user",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "indexes": [
                    models.Index(
                        condition=models.Q(("status__in", ("pending", "retry", "sending"))),
                        fields=["available_at", "id"],
                        name="outboundmail_due_idx",
                    )
                ],
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(
                            (
                                "kind__in",
                                [
                                    "workspace_invitation",
                                    "account/email/email_confirmation_signup",
                                    "account/email/email_confirmation",
                                    "account/email/password_reset_code",
                                    "account/email/login_code",
                                    "account/email/password_changed",
                                    "account/email/password_set",
                                    "account/email/password_reset",
                                    "account/email/email_changed",
                                    "account/email/email_confirm",
                                    "account/email/email_deleted",
                                    "mfa/email/totp_activated",
                                    "mfa/email/totp_deactivated",
                                    "mfa/email/webauthn_added",
                                    "mfa/email/webauthn_removed",
                                    "account/email/second_factor_reset",
                                    "mfa/email/recovery_codes_generated",
                                    "socialaccount/email/account_connected",
                                    "socialaccount/email/account_disconnected",
                                    "account/email/unknown_account",
                                    "account/email/account_already_exists",
                                    "account/email/login_locked",
                                    "plant_approved",
                                    "plant_rejected",
                                    "plant_suspended",
                                    "workspace_admin_assigned",
                                    "workspace_admin_released",
                                    "plant_purge_warning",
                                    "zero_price_hours",
                                    "waiting_tasks",
                                    "first_email_step",
                                ],
                            )
                        ),
                        name="outboundmail_kind_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            (
                                "status__in",
                                [
                                    "pending",
                                    "retry",
                                    "sending",
                                    "sent",
                                    "failed",
                                    "uncertain",
                                    "skipped",
                                ],
                            )
                        ),
                        name="outboundmail_status_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("language__in", ["en", "tr"])),
                        name="outboundmail_language_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            (
                                "last_error__in",
                                [
                                    "",
                                    "expired",
                                    "budget_exhausted",
                                    "invitation_unavailable",
                                    "no_account",
                                    "subject_unavailable",
                                    "recipient_unavailable",
                                    "interrupted_send",
                                    "interrupted_connection",
                                    "mail_not_sent",
                                    "mail_configuration_invalid",
                                    "mail_credentials_rejected",
                                    "mail_authorization_revoked",
                                    "mail_rate_limited",
                                    "mail_rejected",
                                    "mail_sender_forbidden",
                                    "mail_preparation_failed",
                                    "mail_outcome_uncertain",
                                    "restored",
                                ],
                            )
                        ),
                        name="outboundmail_last_error_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(
                                ("lease_expires_at__isnull", False),
                                ("lease_token__isnull", False),
                                ("status__in", ["sending", "uncertain"]),
                            ),
                            models.Q(
                                ("lease_expires_at__isnull", True),
                                ("lease_token__isnull", True),
                                models.Q(("status__in", ["sending"]), _negated=True),
                            ),
                            _connector="OR",
                        ),
                        name="outboundmail_lease_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("sealed_code", ""),
                            models.Q(
                                (
                                    "kind__in",
                                    (
                                        "account/email/email_confirmation_signup",
                                        "account/email/email_confirmation",
                                        "account/email/password_reset_code",
                                        "account/email/login_code",
                                    ),
                                ),
                                ("status__in", ("pending", "retry", "sending")),
                            ),
                            _connector="OR",
                        ),
                        name="outboundmail_sealed_code_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(
                                ("invitation__isnull", False), ("kind", "workspace_invitation")
                            ),
                            models.Q(
                                models.Q(("kind", "workspace_invitation"), _negated=True),
                                ("invitation__isnull", True),
                            ),
                            _connector="OR",
                        ),
                        name="outboundmail_invitation_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(
                                models.Q(
                                    (
                                        "kind__in",
                                        (
                                            "plant_approved",
                                            "plant_rejected",
                                            "plant_suspended",
                                            "plant_purge_warning",
                                        ),
                                    ),
                                    _negated=True,
                                ),
                                ("audit_event__isnull", True),
                                ("plant__isnull", True),
                                ("recipient_user__isnull", True),
                                ("tenant_id__isnull", True),
                                models.Q(("recipient", ""), _negated=True),
                            ),
                            models.Q(
                                (
                                    "kind__in",
                                    (
                                        "plant_approved",
                                        "plant_rejected",
                                        "plant_suspended",
                                        "plant_purge_warning",
                                    ),
                                ),
                                ("context", {}),
                                models.Q(
                                    models.Q(
                                        ("audit_event__isnull", False),
                                        ("recipient_user__isnull", False),
                                        ("tenant_id__isnull", False),
                                        models.Q(("recipient", ""), _negated=True),
                                    ),
                                    models.Q(
                                        ("audit_event__isnull", True),
                                        ("plant__isnull", True),
                                        ("recipient_user__isnull", True),
                                        ("tenant_id__isnull", True),
                                        ("finished_at__isnull", False),
                                        ("recipient", ""),
                                        models.Q(
                                            ("status__in", ("pending", "retry", "sending")),
                                            _negated=True,
                                        ),
                                    ),
                                    _connector="OR",
                                ),
                            ),
                            _connector="OR",
                        ),
                        name="outboundmail_plant_notice_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            django.db.models.lookups.Exact(
                                pyracast.db.JsonType("context"), "object"
                            ),
                            models.Q(
                                pyracast.db.JsonPathExists(
                                    "context",
                                    models.Value(
                                        'strict $.keyvalue() ? (@.value.type() != "string" || !(@.key like_regex "^(from_email|to_email|deleted_email|provider|timestamp|ip|user_agent|subject_id|told)$"))'  # noqa: E501
                                    ),
                                ),
                                _negated=True,
                            ),
                        ),
                        name="outboundmail_context_chk",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="ReminderRecipientTie",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("membership_id", models.PositiveBigIntegerField()),
                (
                    "recipient",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="ties",
                        to="notifications.reminderrecipient",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("recipient", "membership_id"),
                        name="reminderrecipienttie_recipient_membership_uniq",
                    )
                ],
            },
        ),
        migrations.AddConstraint(
            model_name="reminderschedule",
            constraint=models.UniqueConstraint(
                fields=("region",), name="reminderschedule_region_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="reminderschedule",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("step_asked_again_on__isnull", True),
                    models.Q(
                        ("step_asked_again_on__gt", models.F("step_asked_on")),
                        ("step_asked_on__isnull", False),
                    ),
                    _connector="OR",
                ),
                name="reminderschedule_step_asked_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="reminderschedule",
            constraint=models.CheckConstraint(
                condition=models.Q(("language__in", ["en", "tr"])),
                name="reminderschedule_language_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="reminderschedule",
            constraint=models.CheckConstraint(
                condition=models.Q(("updates__in", ["none", "plan", "day"])),
                name="reminderschedule_updates_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="reminderschedule",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "send_time__in",
                        (
                            datetime.time(9, 0),
                            datetime.time(9, 30),
                            datetime.time(10, 0),
                            datetime.time(10, 30),
                            datetime.time(11, 0),
                            datetime.time(11, 30),
                            datetime.time(12, 0),
                            datetime.time(12, 30),
                            datetime.time(13, 0),
                            datetime.time(13, 30),
                            datetime.time(14, 0),
                            datetime.time(14, 30),
                            datetime.time(15, 0),
                            datetime.time(15, 30),
                            datetime.time(16, 0),
                            datetime.time(16, 30),
                            datetime.time(17, 0),
                            datetime.time(17, 30),
                            datetime.time(18, 0),
                            datetime.time(18, 30),
                            datetime.time(19, 0),
                            datetime.time(19, 30),
                            datetime.time(20, 0),
                        ),
                    )
                ),
                name="reminderschedule_send_time_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="reminderrecipient",
            constraint=models.UniqueConstraint(
                fields=("schedule", "key"), name="reminderrecipient_schedule_key_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="reminderrecipient",
            constraint=models.CheckConstraint(
                condition=models.Q(("role__in", ["", "to", "cc", "bcc"])),
                name="reminderrecipient_role_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="reminderrecipient",
            constraint=models.CheckConstraint(
                condition=models.Q(("address_only_bcc", False), ("role", "bcc"), _connector="OR"),
                name="reminderrecipient_address_only_bcc_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="reminderrecipient",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    django.db.models.lookups.Exact(
                        pyracast.notifications.models.Cardinality("role_members"), 0
                    ),
                    models.Q(
                        django.db.models.lookups.Exact(
                            pyracast.notifications.models.Dimensions("role_members"), 1
                        ),
                        pyracast.notifications.models.AllPositive("role_members"),
                        ("role__in", ["to", "cc"]),
                    ),
                    _connector="OR",
                ),
                name="reminderrecipient_role_members_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="remindermemberrole",
            constraint=models.UniqueConstraint(
                fields=("schedule", "membership"),
                name="remindermemberrole_schedule_membership_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="remindermemberrole",
            constraint=models.CheckConstraint(
                condition=models.Q(("role__in", ["to", "cc", "bcc"])),
                name="remindermemberrole_role_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="notificationdelivery",
            index=models.Index(
                condition=models.Q(("status__in", ("pending", "retry", "sending"))),
                fields=["available_at", "id"],
                name="notificationdelivery_due_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="notificationdelivery",
            constraint=models.UniqueConstraint(
                condition=models.Q(("gate", "")),
                fields=("schedule", "scheduled_for"),
                name="notificationdelivery_schedule_scheduled_for_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="notificationdelivery",
            constraint=models.UniqueConstraint(
                condition=models.Q(
                    models.Q(("gate", ""), _negated=True),
                    ("status__in", ("pending", "retry", "sending")),
                ),
                fields=("schedule", "region_revision", "target_date", "gate"),
                name="notificationdelivery_update_gate_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="notificationdelivery",
            constraint=models.CheckConstraint(
                condition=models.Q(("gate__in", ["", "sale", "plan", "day"])),
                name="notificationdelivery_gate_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="notificationdelivery",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "update_decision_reason__in",
                        [
                            "",
                            "deferred_for_handoff",
                            "covered_by_regular_slot",
                            "no_longer_material",
                            "after_last_safe_dispatch",
                            "cutoff_passed",
                            "ambiguous_predecessor",
                            "uncomparable_predecessor",
                            "restored",
                        ],
                    )
                ),
                name="notificationdelivery_update_decision_reason_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="notificationdelivery",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("cutoff_at__isnull", True),
                        ("gate", ""),
                        ("predecessor__isnull", True),
                        ("source_changed_at__isnull", True),
                        ("target_date__isnull", True),
                        ("update_decision_reason", ""),
                    ),
                    models.Q(
                        models.Q(("gate", ""), _negated=True),
                        ("cutoff_at__isnull", False),
                        ("predecessor__isnull", False),
                        ("preparation_deadline__lte", models.F("cutoff_at")),
                        ("scheduled_for__lte", models.F("cutoff_at")),
                        ("source_changed_at__isnull", False),
                        ("target_date__isnull", False),
                    ),
                    _connector="OR",
                ),
                name="notificationdelivery_update_gate_shape_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="notificationdelivery",
            constraint=models.CheckConstraint(
                condition=models.Q(("language__in", ["en", "tr"])),
                name="notificationdelivery_language_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="notificationdelivery",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "status__in",
                        [
                            "pending",
                            "retry",
                            "sending",
                            "sent",
                            "failed",
                            "uncertain",
                            "skipped",
                            "cancelled",
                        ],
                    )
                ),
                name="notificationdelivery_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="notificationdelivery",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "last_error__in",
                        [
                            "",
                            "missed_schedule",
                            "delivery_deadline_exceeded",
                            "cancelled_by_settings_change",
                            "schedule_or_authority_changed",
                            "no_recipients",
                            "invalid_recipient",
                            "recipient_limit_exceeded",
                            "definition_trashed",
                            "interrupted_send",
                            "interrupted_connection",
                            "mail_not_sent",
                            "mail_configuration_invalid",
                            "mail_credentials_rejected",
                            "mail_authorization_revoked",
                            "mail_rate_limited",
                            "mail_rejected",
                            "mail_sender_forbidden",
                            "mail_preparation_failed",
                            "mail_outcome_uncertain",
                            "restored",
                            "provisional_forecast",
                        ],
                    )
                ),
                name="notificationdelivery_last_error_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="notificationdelivery",
            constraint=models.CheckConstraint(
                condition=models.Q(("prepared_message__format__in", ["xlsx", "plain"])),
                name="notificationdelivery_prepared_format_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="notificationdelivery",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("forecast_kind__in", ["", "current", "saved_complete", "unavailable"])
                ),
                name="notificationdelivery_forecast_kind_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="notificationdelivery",
            constraint=models.CheckConstraint(
                condition=models.Q(("today_update_status__in", ["", "updating", "failed"])),
                name="notificationdelivery_today_update_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="notificationdelivery",
            constraint=models.CheckConstraint(
                condition=models.Q(("tomorrow_update_status__in", ["", "updating", "failed"])),
                name="notificationdelivery_tomorrow_update_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="notificationdelivery",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("method_issue_version__isnull", True),
                    ("method_issue__isnull", False),
                    _connector="OR",
                ),
                name="notificationdelivery_method_issue_version_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="notificationdelivery",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("today_issue_version__isnull", True),
                    ("today_issue__isnull", False),
                    _connector="OR",
                ),
                name="notificationdelivery_today_issue_version_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="notificationdelivery",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("today_overlay_revision_ids__isnull", True),
                    models.Q(
                        ("today_issue__isnull", False),
                        django.db.models.lookups.Exact(
                            pyracast.db.JsonType("today_overlay_revision_ids"), "array"
                        ),
                    ),
                    _connector="OR",
                ),
                name="notificationdelivery_today_overlay_revs_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="notificationdelivery",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("tomorrow_overlay_revision_ids__isnull", True),
                    models.Q(
                        ("method_issue__isnull", False),
                        django.db.models.lookups.Exact(
                            pyracast.db.JsonType("tomorrow_overlay_revision_ids"), "array"
                        ),
                    ),
                    _connector="OR",
                ),
                name="notificationdelivery_tomorrow_overlay_revs_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="notificationdelivery",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("today_served_minutes__isnull", True),
                    models.Q(
                        ("today_issue__isnull", False), ("today_served_minutes__in", (15, 60))
                    ),
                    _connector="OR",
                ),
                name="notificationdelivery_today_served_minutes_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="notificationdelivery",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("tomorrow_served_minutes__isnull", True),
                    models.Q(
                        ("method_issue__isnull", False), ("tomorrow_served_minutes__in", (15, 60))
                    ),
                    _connector="OR",
                ),
                name="notificationdelivery_tomorrow_served_minutes_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="notificationdelivery",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("today_update_status", ""), ("today_issue__isnull", False), _connector="OR"
                    ),
                    models.Q(
                        ("tomorrow_update_status", ""),
                        ("method_issue__isnull", False),
                        _connector="OR",
                    ),
                ),
                name="notificationdelivery_update_status_requires_issue_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="notificationdelivery",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("forecast_complete__isnull", True),
                        ("forecast_kind", ""),
                        ("prepared_at__isnull", True),
                    ),
                    models.Q(
                        models.Q(("forecast_kind", ""), _negated=True),
                        ("prepared_at__isnull", False),
                    ),
                    _connector="OR",
                ),
                name="notificationdelivery_prepared_at_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="notificationdelivery",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("status", "sending"), _negated=True),
                    ("transmit_started_at__isnull", True),
                    ("prepared_message__isnull", False),
                    _connector="OR",
                ),
                name="notificationdelivery_prepared_message_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="notificationdelivery",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("lease_expires_at__isnull", False),
                        ("lease_token__isnull", False),
                        ("status__in", ["sending", "uncertain"]),
                    ),
                    models.Q(
                        ("lease_expires_at__isnull", True),
                        ("lease_token__isnull", True),
                        models.Q(("status__in", ["sending"]), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="notificationdelivery_lease_chk",
            ),
        ),
        migrations.RunSQL(
            [
                """
CREATE FUNCTION guard_remindermemberrole_workspace() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1
                    FROM notifications_reminderschedule AS schedule
                    JOIN regions_region AS region ON region.id = schedule.region_id
                    JOIN accounts_membership AS membership
                      ON membership.tenant_id = region.tenant_id
                    WHERE schedule.id = NEW.schedule_id
                      AND membership.id = NEW.membership_id
                ) THEN
                    RAISE EXCEPTION 'A reminder member role names a member of its workspace'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END;
            $$
""",
                """
CREATE TRIGGER remindermemberrole_workspace_guard
    BEFORE INSERT OR UPDATE ON notifications_remindermemberrole
    FOR EACH ROW EXECUTE FUNCTION guard_remindermemberrole_workspace()
""",
                """
CREATE FUNCTION refuse_shadow_delivery_issue() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF (
                NEW.method_issue_id IS NOT NULL
                AND EXISTS (
                    SELECT 1 FROM plants_methodissue
                    WHERE id = NEW.method_issue_id AND origin = 'shadow'
                )
            ) OR (
                NEW.today_issue_id IS NOT NULL
                AND EXISTS (
                    SELECT 1 FROM plants_methodissue
                    WHERE id = NEW.today_issue_id AND origin = 'shadow'
                )
            ) THEN
                RAISE EXCEPTION 'Shadow forecast issues cannot be sent in customer email'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
""",
                """
CREATE TRIGGER notificationdelivery_no_shadow_issue_guard
    BEFORE INSERT OR UPDATE ON notifications_notificationdelivery
    FOR EACH ROW EXECUTE FUNCTION refuse_shadow_delivery_issue()
""",
                """
CREATE FUNCTION guard_notificationdelivery_figure_identity() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            expected_plant_id bigint;
            issue_row record;
            elem jsonb;
            matched_count integer;
        BEGIN
            IF TG_OP = 'UPDATE'
                AND NEW.schedule_id IS NOT DISTINCT FROM OLD.schedule_id
                AND NEW.target_date IS NOT DISTINCT FROM OLD.target_date
                AND NEW.scheduled_for IS NOT DISTINCT FROM OLD.scheduled_for
                AND NEW.method_issue_id IS NOT DISTINCT FROM OLD.method_issue_id
                AND NEW.today_issue_id IS NOT DISTINCT FROM OLD.today_issue_id
                AND NEW.method_issue_version_id IS NOT DISTINCT FROM OLD.method_issue_version_id
                AND NEW.today_issue_version_id IS NOT DISTINCT FROM OLD.today_issue_version_id
                AND NEW.today_overlay_revision_ids
                    IS NOT DISTINCT FROM OLD.today_overlay_revision_ids
                AND NEW.tomorrow_overlay_revision_ids
                    IS NOT DISTINCT FROM OLD.tomorrow_overlay_revision_ids
            THEN
                RETURN NEW;
            END IF;

            IF NEW.method_issue_id IS NULL
                AND NEW.today_issue_id IS NULL
                AND NEW.method_issue_version_id IS NULL
                AND NEW.today_issue_version_id IS NULL
                AND NEW.today_overlay_revision_ids IS NULL
                AND NEW.tomorrow_overlay_revision_ids IS NULL
            THEN
                RETURN NEW;
            END IF;

            SELECT plant.id INTO expected_plant_id
            FROM notifications_reminderschedule AS schedule
            JOIN plants_plant AS plant ON plant.region_id = schedule.region_id
            WHERE schedule.id = NEW.schedule_id;

            IF expected_plant_id IS NULL THEN
                RAISE EXCEPTION 'Delivery forecast identity requires a plant on the schedule region'
                    USING ERRCODE = '23514';
            END IF;

            IF NEW.method_issue_id IS NOT NULL THEN
                SELECT issue.plant_id, issue.origin, issue.status, issue.mode, issue.target_date,
                       cfg.timezone
                INTO issue_row
                FROM plants_methodissue AS issue
                JOIN plants_plantconfiguration AS cfg ON cfg.id = issue.configuration_id
                WHERE issue.id = NEW.method_issue_id
                FOR KEY SHARE OF issue;

                IF NOT FOUND
                    OR issue_row.plant_id <> expected_plant_id
                    OR issue_row.status <> 'issued'
                    OR issue_row.mode <> 'paid'
                    OR issue_row.origin <> 'live'
                THEN
                    RAISE EXCEPTION
                        'Delivery tomorrow issue must be a live paid issued issue of this plant'
                        USING ERRCODE = '23514';
                END IF;

                IF issue_row.target_date
                    <> COALESCE(NEW.target_date, (NEW.scheduled_for AT TIME ZONE issue_row.timezone)::date + 1)
                THEN
                    RAISE EXCEPTION
                        'Delivery tomorrow issue target date must match local tomorrow'
                        USING ERRCODE = '23514';
                END IF;
            END IF;

            IF NEW.today_issue_id IS NOT NULL THEN
                SELECT issue.plant_id, issue.origin, issue.status, issue.mode, issue.target_date,
                       cfg.timezone
                INTO issue_row
                FROM plants_methodissue AS issue
                JOIN plants_plantconfiguration AS cfg ON cfg.id = issue.configuration_id
                WHERE issue.id = NEW.today_issue_id
                FOR KEY SHARE OF issue;

                IF NOT FOUND
                    OR issue_row.plant_id <> expected_plant_id
                    OR issue_row.status <> 'issued'
                    OR issue_row.mode <> 'paid'
                    OR issue_row.origin <> 'live'
                THEN
                    RAISE EXCEPTION
                        'Delivery today issue must be a live paid issued issue of this plant'
                        USING ERRCODE = '23514';
                END IF;

                IF issue_row.target_date
                    <> COALESCE(NEW.target_date - 1, (NEW.scheduled_for AT TIME ZONE issue_row.timezone)::date)
                THEN
                    RAISE EXCEPTION
                        'Delivery today issue target date must match the scheduled local today'
                        USING ERRCODE = '23514';
                END IF;
            END IF;

            IF NEW.method_issue_version_id IS NOT NULL THEN
                IF NEW.method_issue_id IS NULL OR NOT EXISTS (
                    SELECT 1
                    FROM plants_methodissueversion AS ver
                    WHERE ver.id = NEW.method_issue_version_id
                      AND ver.issue_id = NEW.method_issue_id
                      AND ver.plant_id = expected_plant_id
                ) THEN
                    RAISE EXCEPTION
                        'Delivery tomorrow issue version must match tomorrow issue and plant'
                        USING ERRCODE = '23514';
                END IF;
            END IF;

            IF NEW.today_issue_version_id IS NOT NULL THEN
                IF NEW.today_issue_id IS NULL OR NOT EXISTS (
                    SELECT 1
                    FROM plants_methodissueversion AS ver
                    WHERE ver.id = NEW.today_issue_version_id
                      AND ver.issue_id = NEW.today_issue_id
                      AND ver.plant_id = expected_plant_id
                ) THEN
                    RAISE EXCEPTION
                        'Delivery today issue version must belong to the today issue and plant'
                        USING ERRCODE = '23514';
                END IF;
            END IF;

            IF NEW.today_overlay_revision_ids IS NOT NULL THEN
                IF jsonb_typeof(NEW.today_overlay_revision_ids) <> 'array' THEN
                    RAISE EXCEPTION 'Delivery today overlay revisions must be a JSON array'
                        USING ERRCODE = '23514';
                END IF;
                FOR elem IN
                    SELECT value
                    FROM jsonb_array_elements(NEW.today_overlay_revision_ids) AS t(value)
                LOOP
                    IF jsonb_typeof(elem) <> 'number'
                        OR elem::text !~ '^[1-9][0-9]*$'
                        OR elem::numeric > 9223372036854775807
                    THEN
                        RAISE EXCEPTION
                            'Delivery today overlay revision ids must be positive integers'
                            USING ERRCODE = '23514';
                    END IF;
                END LOOP;
                SELECT COUNT(DISTINCT rev.id) INTO matched_count
                FROM jsonb_array_elements_text(NEW.today_overlay_revision_ids) AS elem_text(val)
                JOIN incidents_incidentrevision AS rev ON rev.id = elem_text.val::bigint
                JOIN incidents_plantincident AS inc ON inc.id = rev.incident_id
                WHERE inc.plant_id = expected_plant_id;
                IF matched_count <> jsonb_array_length(NEW.today_overlay_revision_ids) THEN
                    RAISE EXCEPTION
                        'Delivery today overlay revisions must be distinct revisions of this plant'
                        USING ERRCODE = '23514';
                END IF;
            END IF;

            IF NEW.tomorrow_overlay_revision_ids IS NOT NULL THEN
                IF jsonb_typeof(NEW.tomorrow_overlay_revision_ids) <> 'array' THEN
                    RAISE EXCEPTION 'Delivery tomorrow overlay revisions must be a JSON array'
                        USING ERRCODE = '23514';
                END IF;
                FOR elem IN
                    SELECT value
                    FROM jsonb_array_elements(NEW.tomorrow_overlay_revision_ids) AS t(value)
                LOOP
                    IF jsonb_typeof(elem) <> 'number'
                        OR elem::text !~ '^[1-9][0-9]*$'
                        OR elem::numeric > 9223372036854775807
                    THEN
                        RAISE EXCEPTION
                            'Delivery tomorrow overlay revision ids must be positive integers'
                            USING ERRCODE = '23514';
                    END IF;
                END LOOP;
                SELECT COUNT(DISTINCT rev.id) INTO matched_count
                FROM jsonb_array_elements_text(NEW.tomorrow_overlay_revision_ids) AS elem_text(val)
                JOIN incidents_incidentrevision AS rev ON rev.id = elem_text.val::bigint
                JOIN incidents_plantincident AS inc ON inc.id = rev.incident_id
                WHERE inc.plant_id = expected_plant_id;
                IF matched_count <> jsonb_array_length(NEW.tomorrow_overlay_revision_ids) THEN
                    RAISE EXCEPTION
                        'Delivery tomorrow overlay revisions must be distinct for this plant'
                        USING ERRCODE = '23514';
                END IF;
            END IF;

            RETURN NEW;
        END;
        $$
""",  # noqa: E501
                """
CREATE TRIGGER notificationdelivery_figure_identity_guard
    BEFORE INSERT OR UPDATE ON notifications_notificationdelivery
    FOR EACH ROW EXECUTE FUNCTION guard_notificationdelivery_figure_identity()
""",
                """
CREATE FUNCTION guard_notificationdelivery_update_mail() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            pred record;
        BEGIN
            IF TG_OP = 'UPDATE' AND (
                NEW.gate IS DISTINCT FROM OLD.gate
                OR NEW.target_date IS DISTINCT FROM OLD.target_date
                OR NEW.cutoff_at IS DISTINCT FROM OLD.cutoff_at
                OR (OLD.gate <> '' AND (
                    NEW.schedule_id IS DISTINCT FROM OLD.schedule_id
                    OR NEW.region_revision IS DISTINCT FROM OLD.region_revision
                    OR (OLD.transmit_started_at IS NOT NULL AND (
                        NEW.predecessor_id IS DISTINCT FROM OLD.predecessor_id
                        OR NEW.scheduled_for IS DISTINCT FROM OLD.scheduled_for
                    ))
                ))
            ) THEN
                RAISE EXCEPTION 'Cannot change the identity of a forecast email'
                    USING ERRCODE = '23514';
            END IF;
            IF NEW.gate = '' THEN
                RETURN NEW;
            END IF;
            IF TG_OP = 'INSERT' OR NEW.predecessor_id IS DISTINCT FROM OLD.predecessor_id
                OR NEW.region_revision IS DISTINCT FROM OLD.region_revision
                OR NEW.schedule_id IS DISTINCT FROM OLD.schedule_id
            THEN
                SELECT prior.*, issue.target_date AS issue_day, reg.timezone
                INTO pred
                FROM notifications_notificationdelivery AS prior
                JOIN notifications_reminderschedule AS schedule ON schedule.id = prior.schedule_id
                JOIN regions_region AS reg ON reg.id = schedule.region_id
                LEFT JOIN plants_methodissue AS issue ON issue.id = prior.method_issue_id
                WHERE prior.id = NEW.predecessor_id
                FOR KEY SHARE OF prior;

                IF NOT FOUND OR pred.id = NEW.id OR (pred.status NOT IN ('sent', 'uncertain')
                        OR pred.transmit_started_at IS NULL)
                    OR pred.schedule_id <> NEW.schedule_id
                    OR pred.region_revision <> NEW.region_revision
                    OR pred.forecast_kind NOT IN
                        ('current', 'saved_complete', 'unavailable')
                    OR (pred.method_issue_id IS NULL AND (
                        pred.gate <> '' OR pred.forecast_kind <> 'unavailable'
                        OR (pred.scheduled_for AT TIME ZONE pred.timezone)::date + 1
                            IS DISTINCT FROM NEW.target_date
                    ))
                    OR (pred.method_issue_id IS NOT NULL AND
                        COALESCE(pred.target_date, pred.issue_day) IS DISTINCT FROM NEW.target_date)
                    OR (pred.gate <> '' AND (
                        pred.id > NEW.id
                        OR (NEW.gate = 'sale' AND pred.gate IN ('plan', 'day'))
                        OR (NEW.gate = 'plan' AND pred.gate = 'day')
                        OR pred.method_issue_id IS NULL
                        OR pred.forecast_kind NOT IN ('current', 'saved_complete')
                    ))
                THEN
                    RAISE EXCEPTION 'Invalid predecessor for an updated forecast email'
                        USING ERRCODE = '23514';
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$
""",
                """
CREATE TRIGGER notificationdelivery_update_mail_guard
    BEFORE INSERT OR UPDATE ON notifications_notificationdelivery
    FOR EACH ROW EXECUTE FUNCTION guard_notificationdelivery_update_mail()
""",
            ]
        ),
    ]
