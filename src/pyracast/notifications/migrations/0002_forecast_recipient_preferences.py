import django.contrib.postgres.fields
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = (
        ("accounts", "0002_terms_acceptance"),
        ("notifications", "0001_initial"),
        ("plants", "0001_initial"),
        ("regions", "0001_initial"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    )

    operations = (
        migrations.RemoveConstraint(
            model_name="outboundmail",
            name="outboundmail_plant_notice_chk",
        ),
        migrations.RemoveConstraint(
            model_name="outboundmail",
            name="outboundmail_kind_chk",
        ),
        migrations.AddField(
            model_name="notificationdelivery",
            name="recipient_count",
            field=models.PositiveIntegerField(null=True),
        ),
        migrations.AddField(
            model_name="reminderschedule",
            name="stopped_recipients",
            field=django.contrib.postgres.fields.ArrayField(
                base_field=models.TextField(), db_default=[], default=list
            ),
        ),
        migrations.AlterField(
            model_name="outboundmail",
            name="kind",
            field=models.CharField(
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
                    ("socialaccount/email/account_disconnected", "Sign-in provider disconnected"),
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
                    ("forecast_stop_confirmation", "Forecast email stop confirmation"),
                    ("forecast_recipient_stopped", "Forecast email stopped"),
                    ("first_email_step", "Step the first forecast email waits for"),
                ],
                max_length=48,
            ),
        ),
        migrations.AddConstraint(
            model_name="outboundmail",
            constraint=models.CheckConstraint(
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
                            "forecast_stop_confirmation",
                            "forecast_recipient_stopped",
                            "first_email_step",
                        ],
                    )
                ),
                name="outboundmail_kind_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="outboundmail",
            constraint=models.CheckConstraint(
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
                        models.Q(
                            models.Q(("recipient", ""), _negated=True),
                            ("kind", "forecast_recipient_stopped"),
                            _connector="OR",
                        ),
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
                                    ("status__in", ("pending", "retry", "sending")), _negated=True
                                ),
                            ),
                            _connector="OR",
                        ),
                    ),
                    _connector="OR",
                ),
                name="outboundmail_plant_notice_chk",
            ),
        ),
    )
