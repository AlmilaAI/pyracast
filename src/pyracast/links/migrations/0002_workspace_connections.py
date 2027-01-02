from decimal import Decimal

import django.contrib.postgres.fields
import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = (
        ("accounts", "0005_workspace_deletion"),
        ("links", "0001_initial"),
    )

    operations = (
        migrations.AddField(
            model_name="sourceaccount",
            name="accepted_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="sourceaccount",
            name="deadline",
            field=models.DateField(null=True),
        ),
        migrations.AddField(
            model_name="sourceaccount",
            name="discard_at",
            field=models.DateTimeField(db_index=True, null=True),
        ),
        migrations.AddField(
            model_name="sourceaccount",
            name="discovery",
            field=models.BinaryField(db_default=b"", default=bytes),
        ),
        migrations.AddField(
            model_name="sourceaccount",
            name="failure",
            field=models.CharField(blank=True, db_default="", max_length=32),
        ),
        migrations.AddField(
            model_name="sourceaccount",
            name="lost_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="sourceaccount",
            name="next_attempt",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="sourceaccount",
            name="page",
            field=models.PositiveIntegerField(db_default=1, default=1),
        ),
        migrations.AddField(
            model_name="sourceaccount",
            name="phase",
            field=models.CharField(
                choices=[
                    ("guide", "Guide"),
                    ("checking", "Checking"),
                    ("choose", "Choose"),
                    ("active", "Active"),
                    ("reconnect", "Reconnect"),
                ],
                db_default="active",
                default="active",
                max_length=16,
            ),
        ),
        migrations.AddField(
            model_name="sourceaccount",
            name="revision",
            field=models.PositiveIntegerField(db_default=1, default=1),
        ),
        migrations.AddField(
            model_name="sourceaccount",
            name="step",
            field=models.PositiveSmallIntegerField(db_default=1, default=1),
        ),
        migrations.AddField(
            model_name="sourceaccount",
            name="workspace",
            field=models.ForeignKey(
                null=True, on_delete=django.db.models.deletion.CASCADE, to="accounts.tenant"
            ),
        ),
        migrations.AddField(
            model_name="sourcegrant",
            name="denied_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="sourcegrant",
            name="granted_user_id",
            field=models.BigIntegerField(null=True),
        ),
        migrations.AddField(
            model_name="sourcegrant",
            name="last_data_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="sourcegrant",
            name="last_poll_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="sourcegrant",
            name="missed_since",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="sourcegrant",
            name="missing",
            field=models.BooleanField(db_default=False, default=False),
        ),
        migrations.AddField(
            model_name="sourcegrant",
            name="repaired_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="sourcegrant",
            name="revoked_user_id",
            field=models.BigIntegerField(null=True),
        ),
        migrations.AddField(
            model_name="sourcegrant",
            name="station_name",
            field=models.CharField(blank=True, db_default="", max_length=256),
        ),
        migrations.AlterField(
            model_name="deviceday",
            name="values",
            field=django.contrib.postgres.fields.ArrayField(
                base_field=models.FloatField(null=True)
            ),
        ),
        migrations.AddConstraint(
            model_name="device",
            constraint=models.CheckConstraint(
                condition=models.Q(("sign__in", [-1, 1])), name="device_sign_chk"
            ),
        ),
        migrations.AddConstraint(
            model_name="device",
            constraint=models.CheckConstraint(
                condition=models.Q(("scale__gt", 0), ("scale__lt", float("inf"))),
                name="device_scale_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="device",
            constraint=models.CheckConstraint(
                condition=models.Q(("rated_kw__gte", 0), ("rated_kw__lt", float("inf"))),
                name="device_rating_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="deviceday",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("step", 5), ("values__len", 288)),
                    models.Q(("step", 15), ("values__len", 96)),
                    _connector="OR",
                ),
                name="deviceday_slots_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="linkedhour",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("basis__in", ["export", "inverter"]),
                    ("minutes__in", [15, 60]),
                    models.Q(
                        models.Q(("mwh__isnull", False), ("quality", "complete")),
                        models.Q(("mwh", None), ("quality", "incomplete")),
                        _connector="OR",
                    ),
                    ("mwh__lt", Decimal("1E+9")),
                    ("stated_kwh__gte", 0),
                    ("stated_kwh__lt", Decimal("1E+12")),
                ),
                name="linkedhour_reading_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="sourceaccount",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("phase__in", ["guide", "checking", "choose", "active", "reconnect"])
                ),
                name="sourceaccount_phase_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="sourceaccount",
            constraint=models.UniqueConstraint(
                condition=models.Q(("accepted_at", None)),
                fields=("workspace",),
                name="sourceaccount_draft_uniq",
            ),
        ),
        migrations.RunSQL(
            [
                """
CREATE FUNCTION guard_sourcegrant_workspace() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.granted_by_id IS NOT NULL THEN
                SELECT m.user_id INTO NEW.granted_user_id
                FROM plants_plant p JOIN regions_region r ON r.id = p.region_id
                JOIN accounts_membership m ON m.tenant_id = r.tenant_id
                WHERE p.id = NEW.plant_id AND m.id = NEW.granted_by_id;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'A grant requires a member of the plant workspace'
                        USING ERRCODE = '23514';
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$""",
                """
CREATE TRIGGER sourcegrant_workspace_guard
                BEFORE INSERT OR UPDATE OF granted_by_id, plant_id, granted_user_id
                ON links_sourcegrant
                FOR EACH ROW EXECUTE FUNCTION guard_sourcegrant_workspace()""",
                """UPDATE links_sourcegrant SET granted_by_id = granted_by_id
                WHERE granted_by_id IS NOT NULL""",
            ],
            [
                "DROP TRIGGER sourcegrant_workspace_guard ON links_sourcegrant",
                "DROP FUNCTION guard_sourcegrant_workspace()",
            ],
        ),
    )
