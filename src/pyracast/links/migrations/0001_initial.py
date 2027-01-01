import django.contrib.postgres.fields
import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models

import pyracast.links.models


class Migration(migrations.Migration):
    initial = True

    dependencies = (
        ("accounts", "0005_workspace_deletion"),
        ("plants", "0007_support_price"),
    )

    operations = (
        migrations.CreateModel(
            name="SourceAccount",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("maker", models.CharField(max_length=40)),
                ("host", models.CharField(max_length=128)),
                ("username", models.CharField(max_length=128)),
                ("secret", models.BinaryField()),
                ("candidate", models.BinaryField(default=bytes)),
                ("session", models.BinaryField(default=bytes)),
                ("expires_at", models.DateTimeField(null=True)),
                ("renewing", models.BooleanField(default=False)),
                ("pace", models.JSONField(default=dict)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("ready", "Ready"),
                            ("running", "Running"),
                            ("blocked", "Blocked"),
                        ],
                        default="ready",
                        max_length=10,
                    ),
                ),
                ("refusal", models.CharField(blank=True, max_length=32)),
                ("attempts", models.PositiveIntegerField(default=0)),
                ("lease_token", models.UUIDField(null=True)),
                ("lease_expires_at", models.DateTimeField(null=True)),
                (
                    "due_at",
                    models.DateTimeField(
                        db_index=True, default=django.utils.timezone.now, null=True
                    ),
                ),
                ("dispatched_at", models.DateTimeField(null=True)),
                ("last_success", models.DateTimeField(null=True)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("maker", "host", "username"), name="sourceaccount_login_uniq"
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(
                                ("lease_expires_at__isnull", False),
                                ("lease_token__isnull", False),
                                ("status__in", ["running"]),
                            ),
                            models.Q(
                                ("lease_expires_at__isnull", True),
                                ("lease_token__isnull", True),
                                models.Q(("status__in", ["running"]), _negated=True),
                            ),
                            _connector="OR",
                        ),
                        name="sourceaccount_lease_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("status__in", ["ready", "running", "blocked"])),
                        name="sourceaccount_status_chk",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="SourceGrant",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("external_id", models.CharField(max_length=128)),
                ("granted_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("revoked_at", models.DateTimeField(null=True)),
                ("refusal", models.CharField(blank=True, max_length=32)),
                ("progress", models.JSONField(default=dict)),
                (
                    "account",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="links.sourceaccount"
                    ),
                ),
                (
                    "granted_by",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        to="accounts.membership",
                    ),
                ),
                (
                    "plant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="plants.plant"
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="LinkedHour",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("basis", models.CharField(max_length=20)),
                ("start", models.DateTimeField()),
                ("minutes", models.PositiveSmallIntegerField(default=60)),
                ("stated_kwh", models.DecimalField(decimal_places=6, max_digits=18, null=True)),
                ("mwh", models.DecimalField(decimal_places=9, max_digits=18, null=True)),
                ("reported", models.PositiveIntegerField()),
                ("expected", models.PositiveIntegerField()),
                ("quality", models.CharField(max_length=24)),
                ("revision", models.PositiveIntegerField()),
                ("arrived_at", models.DateTimeField()),
                ("available_at", models.DateTimeField()),
                ("withdrawn_at", models.DateTimeField(null=True)),
                (
                    "grant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="links.sourcegrant"
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="Device",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("external_id", models.CharField(max_length=128)),
                ("serial", models.CharField(max_length=128)),
                ("kind", models.CharField(max_length=32)),
                ("model", models.CharField(max_length=128)),
                ("rated_kw", models.FloatField(null=True)),
                ("group", models.CharField(blank=True, max_length=128)),
                ("point", models.CharField(max_length=32)),
                ("sign", models.SmallIntegerField(null=True)),
                ("scale", models.FloatField(null=True)),
                ("present_from", models.DateTimeField(null=True)),
                ("retired_at", models.DateTimeField(null=True)),
                ("first_seen", models.DateTimeField()),
                ("last_seen", models.DateTimeField()),
                ("polled_at", models.DateTimeField(null=True)),
                ("sample_at", models.DateTimeField(null=True)),
                ("fresh", models.BooleanField(default=False)),
                ("latest", models.JSONField(default=dict)),
                ("repair", models.JSONField(default=dict)),
                (
                    "replaces",
                    models.ForeignKey(
                        null=True, on_delete=django.db.models.deletion.PROTECT, to="links.device"
                    ),
                ),
                (
                    "grant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="links.sourcegrant"
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="SourceInvite",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("digest", models.CharField(max_length=64, unique=True)),
                ("expires_at", models.DateTimeField()),
                ("used_at", models.DateTimeField(null=True)),
                ("revoked_at", models.DateTimeField(null=True)),
                (
                    "plant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="plants.plant"
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="SourceReply",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("endpoint", models.CharField(max_length=32)),
                ("arrived_at", models.DateTimeField(db_index=True)),
                ("payload", models.BinaryField()),
                (
                    "grant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="links.sourcegrant"
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="DeviceDay",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("quantity", models.CharField(max_length=48)),
                ("unit", models.CharField(max_length=32)),
                ("day", models.DateField()),
                ("step", models.PositiveSmallIntegerField()),
                (
                    "values",
                    django.contrib.postgres.fields.ArrayField(
                        base_field=pyracast.links.models.RealField(null=True)
                    ),
                ),
                ("arrived_at", models.DateTimeField()),
                ("revision", models.PositiveIntegerField(default=1)),
                (
                    "device",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="links.device"
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("device", "day", "step", "quantity"), name="deviceday_slot_uniq"
                    )
                ],
            },
        ),
        migrations.AddConstraint(
            model_name="sourcegrant",
            constraint=models.UniqueConstraint(
                condition=models.Q(("revoked_at", None)),
                fields=("account", "external_id"),
                name="sourcegrant_active_grant_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="linkedhour",
            constraint=models.UniqueConstraint(
                fields=("grant", "basis", "start", "minutes", "revision"),
                name="linkedhour_revision_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="linkedhour",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("mwh", None),
                    models.Q(
                        ("expected__gt", 0),
                        ("mwh__gte", 0),
                        ("reported", models.F("expected")),
                        ("withdrawn_at", None),
                    ),
                    _connector="OR",
                ),
                name="linkedhour_complete_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="device",
            constraint=models.UniqueConstraint(
                condition=models.Q(("retired_at", None)),
                fields=("grant", "serial"),
                name="device_serial_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="device",
            constraint=models.UniqueConstraint(
                condition=models.Q(("retired_at", None)),
                fields=("grant", "external_id"),
                name="device_address_uniq",
            ),
        ),
        migrations.RunSQL(
            """
CREATE FUNCTION refuse_linkedhour_update() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Recorded link hours are immutable' USING ERRCODE = '23514';
            END;
            $$;
CREATE TRIGGER linkedhour_immutable
    BEFORE UPDATE ON links_linkedhour
    FOR EACH ROW EXECUTE FUNCTION refuse_linkedhour_update();
""",
            reverse_sql="""
DROP TRIGGER linkedhour_immutable ON links_linkedhour;
DROP FUNCTION refuse_linkedhour_update();
""",
        ),
    )
