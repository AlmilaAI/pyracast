from typing import ClassVar

import django.db.models.deletion
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

# A pin beyond the id column's range names no membership; tie 0 keeps it naming none.


class Migration(migrations.Migration):
    retired_data: ClassVar[bool] = True
    dependencies: ClassVar = [
        ("notifications", "0006_outbound_mail"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="reminderschedule",
            name="revision",
            field=models.PositiveIntegerField(default=0),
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
                "constraints": [
                    models.UniqueConstraint(
                        fields=("schedule", "key"), name="reminderrecipient_schedule_key_uniq"
                    )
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
                    )
                ],
            },
        ),
        migrations.RemoveConstraint(
            model_name="notificationdelivery",
            name="notificationdelivery_recipients_chk",
        ),
        migrations.RemoveConstraint(
            model_name="notificationdelivery",
            name="notificationdelivery_recipient_memberships_chk",
        ),
        migrations.RemoveConstraint(
            model_name="notificationdelivery",
            name="notificationdelivery_revoked_recipients_chk",
        ),
        migrations.RemoveConstraint(
            model_name="reminderschedule",
            name="reminderschedule_recipients_chk",
        ),
        migrations.RemoveConstraint(
            model_name="reminderschedule",
            name="reminderschedule_recipient_memberships_chk",
        ),
        migrations.RemoveField(
            model_name="notificationdelivery",
            name="recipient_memberships",
        ),
        migrations.RemoveField(
            model_name="notificationdelivery",
            name="recipients",
        ),
        migrations.RemoveField(
            model_name="notificationdelivery",
            name="revoked_recipients",
        ),
        migrations.RemoveField(
            model_name="reminderschedule",
            name="recipient_memberships",
        ),
        migrations.RemoveField(
            model_name="reminderschedule",
            name="recipients",
        ),
    ]
