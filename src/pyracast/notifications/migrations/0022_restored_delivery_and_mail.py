from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation

DELIVERY_ERRORS = {
    "missed_schedule": "Missed schedule",
    "delivery_deadline_exceeded": "Delivery deadline exceeded",
    "cancelled_by_settings_change": "Cancelled by settings change",
    "schedule_or_authority_changed": "Schedule or authority changed",
    "no_recipients": "No recipients",
    "invalid_recipient": "Invalid recipient",
    "recipient_limit_exceeded": "Recipient limit exceeded",
    "definition_trashed": "Plant in recycle bin",
    "interrupted_send": "Interrupted during sending",
    "interrupted_connection": "Interrupted before sending",
    "mail_not_sent": "Mail not sent",
    "mail_configuration_invalid": "Mail configuration invalid",
    "mail_credentials_rejected": "Mail credentials rejected",
    "mail_authorization_revoked": "Mail authorization revoked",
    "mail_rate_limited": "Mail rate limited",
    "mail_rejected": "Mail rejected",
    "mail_sender_forbidden": "Mail sender forbidden",
    "mail_preparation_failed": "Mail preparation failed",
    "mail_outcome_uncertain": "Mail outcome uncertain",
    "restored": "Delivery could not be confirmed after recovery",
}

MAIL_ERRORS = {
    "expired": "Expired before sending",
    "budget_exhausted": "Hourly budget exhausted",
    "invitation_unavailable": "Invitation closed",
    "no_account": "No account",
    "subject_unavailable": "Reported item no longer available",
    "recipient_unavailable": "Recipient no longer a member",
    "interrupted_send": "Interrupted during sending",
    "interrupted_connection": "Interrupted before sending",
    "mail_not_sent": "Mail not sent",
    "mail_configuration_invalid": "Mail configuration invalid",
    "mail_credentials_rejected": "Mail credentials rejected",
    "mail_authorization_revoked": "Mail authorization revoked",
    "mail_rate_limited": "Mail rate limited",
    "mail_rejected": "Mail rejected",
    "mail_sender_forbidden": "Mail sender forbidden",
    "mail_preparation_failed": "Mail preparation failed",
    "mail_outcome_uncertain": "Mail outcome uncertain",
    "restored": "Delivery could not be confirmed after recovery",
}


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("notifications", "0021_validate_prepared_message_before_marker"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.RemoveConstraint(
            model_name="notificationdelivery",
            name="notificationdelivery_last_error_chk",
        ),
        migrations.RemoveConstraint(
            model_name="outboundmail",
            name="outboundmail_last_error_chk",
        ),
        migrations.AlterField(
            model_name="notificationdelivery",
            name="last_error",
            field=models.CharField(
                blank=True, choices=list(DELIVERY_ERRORS.items()), default="", max_length=40
            ),
        ),
        migrations.AlterField(
            model_name="outboundmail",
            name="last_error",
            field=models.CharField(
                blank=True, choices=list(MAIL_ERRORS.items()), default="", max_length=30
            ),
        ),
        migrations.AddConstraint(
            model_name="notificationdelivery",
            constraint=models.CheckConstraint(
                condition=models.Q(last_error__in=["", *DELIVERY_ERRORS]),
                name="notificationdelivery_last_error_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="outboundmail",
            constraint=models.CheckConstraint(
                condition=models.Q(last_error__in=["", *MAIL_ERRORS]),
                name="outboundmail_last_error_chk",
            ),
        ),
    ]
