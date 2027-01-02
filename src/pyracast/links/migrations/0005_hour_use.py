import django.contrib.postgres.fields
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = (("links", "0004_live_evidence"),)

    operations = (
        migrations.AddField(
            model_name="sourcegrant",
            name="hour_revision",
            field=models.BigIntegerField(null=True),
        ),
        migrations.AddField(
            model_name="linkedhour",
            name="grant_revision",
            field=models.BigIntegerField(null=True),
        ),
        migrations.CreateModel(
            name="HourUse",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("plant_id", models.BigIntegerField()),
                ("tenant_id", models.BigIntegerField()),
                ("user_id", models.BigIntegerField(null=True)),
                ("capacity_id", models.BigIntegerField()),
                ("confirmed_kw", models.FloatField()),
                ("needs_confirmation", models.BooleanField(default=False)),
                ("configuration_id", models.BigIntegerField()),
                ("decided_at", models.DateTimeField()),
                ("starts_at", models.DateTimeField()),
                ("ends_at", models.DateTimeField(null=True)),
                ("basis", models.CharField(max_length=20)),
                ("minutes", models.SmallIntegerField()),
                (
                    "grant_ids",
                    django.contrib.postgres.fields.ArrayField(base_field=models.BigIntegerField()),
                ),
                (
                    "expected",
                    django.contrib.postgres.fields.ArrayField(base_field=models.IntegerField()),
                ),
                ("inventory_sha256", models.CharField(max_length=64)),
                ("capacity_confirmed", models.BooleanField()),
            ],
            options={
                "indexes": [models.Index(fields=["plant_id", "-id"], name="houruse_plant_idx")],
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(
                            ("basis__in", ["net_export", "ac_generation"]),
                            ("minutes__in", [15, 60]),
                            models.Q(
                                ("ends_at", None),
                                ("ends_at__gt", models.F("starts_at")),
                                _connector="OR",
                            ),
                            ("grant_ids__len", models.F("expected__len")),
                        ),
                        name="houruse_scope_chk",
                    )
                ],
            },
        ),
        migrations.RunSQL(
            """
CREATE FUNCTION refuse_houruse_update() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Recorded link decisions are immutable' USING ERRCODE = '23514';
            END;
            $$;
CREATE TRIGGER houruse_immutable
    BEFORE UPDATE ON links_houruse
    FOR EACH ROW EXECUTE FUNCTION refuse_houruse_update();
""",
            reverse_sql="""
DROP TRIGGER houruse_immutable ON links_houruse;
DROP FUNCTION refuse_houruse_update();
""",
        ),
    )
