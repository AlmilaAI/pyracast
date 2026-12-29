from decimal import Decimal
from typing import ClassVar

import django.db.models.deletion
import django.db.models.lookups
from django.conf import settings
from django.db import migrations, models

import pyracast.db


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("plants", "0004_panel_care"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[migrations.operations.base.Operation]] = [
        migrations.CreateModel(
            name="FiledPlanConfirmation",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("target_date", models.DateField()),
                (
                    "filing_kind",
                    models.CharField(
                        choices=[("first_kgup", "First KGÜP")], default="first_kgup", max_length=16
                    ),
                ),
                ("revision", models.PositiveIntegerField()),
                (
                    "action",
                    models.CharField(
                        choices=[
                            ("copied_forecast", "Copied forecast confirmed"),
                            ("entered_values", "Entered values confirmed"),
                            ("retracted", "Confirmation retracted"),
                        ],
                        max_length=20,
                    ),
                ),
                (
                    "measurement_basis",
                    models.CharField(
                        choices=[
                            ("net_export", "Energy delivered to the grid"),
                            ("ac_generation", "Inverter output"),
                        ],
                        max_length=16,
                    ),
                ),
                ("plant_eic", models.CharField(blank=True, default="", max_length=16)),
                ("declared_filed_at", models.DateTimeField(null=True)),
                ("recorded_at", models.DateTimeField()),
                ("available_at", models.DateTimeField(null=True)),
                ("hour_count", models.PositiveSmallIntegerField()),
                ("content_sha256", models.CharField(blank=True, default="", max_length=64)),
                ("incident_revision_ids", models.JSONField(default=list)),
                ("figure_stamp", models.CharField(blank=True, default="", max_length=16)),
                ("copied_from_trial", models.BooleanField(default=False)),
                (
                    "configuration",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="plants.plantconfiguration",
                    ),
                ),
                (
                    "method_issue",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="filed_plan_confirmations",
                        to="plants.methodissue",
                    ),
                ),
                (
                    "method_issue_version",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="filed_plan_confirmations",
                        to="plants.methodissueversion",
                    ),
                ),
                (
                    "plant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="filed_plan_confirmations",
                        to="plants.plant",
                    ),
                ),
                (
                    "recorded_by",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "supersedes",
                    models.OneToOneField(
                        null=True,
                        on_delete=django.db.models.deletion.RESTRICT,
                        related_name="superseded_by",
                        to="plants.filedplanconfirmation",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="FiledPlanConfirmationHour",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("starts_at", models.DateTimeField()),
                ("energy_mwh", models.DecimalField(decimal_places=6, max_digits=15)),
                (
                    "confirmation",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="hours",
                        to="plants.filedplanconfirmation",
                    ),
                ),
            ],
        ),
        migrations.AddIndex(
            model_name="filedplanconfirmation",
            index=models.Index(
                condition=models.Q(("available_at__isnull", True)),
                fields=["plant", "id"],
                name="filedplanconfirmation_wait_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="filedplanconfirmation",
            constraint=models.UniqueConstraint(
                fields=("id", "plant"), name="filedplanconfirmation_id_plant_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="filedplanconfirmation",
            constraint=models.UniqueConstraint(
                fields=("plant", "target_date", "filing_kind", "revision"),
                name="filedplanconfirmation_rev_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="filedplanconfirmation",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("revision", 1), ("supersedes__isnull", True)),
                    models.Q(("revision__gt", 1), ("supersedes__isnull", False)),
                    _connector="OR",
                ),
                name="filedplanconfirmation_chain_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="filedplanconfirmation",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("available_at__isnull", True),
                    ("available_at__gte", models.F("recorded_at")),
                    _connector="OR",
                ),
                name="filedplanconfirmation_avail_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="filedplanconfirmation",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("declared_filed_at__isnull", True),
                    models.Q(
                        models.Q(("action", "retracted"), _negated=True),
                        ("declared_filed_at__lte", models.F("recorded_at")),
                    ),
                    _connector="OR",
                ),
                name="filedplanconfirmation_filed_at_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="filedplanconfirmation",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("plant_eic", ""), ("plant_eic__regex", "^[A-Z0-9-]{16}$"), _connector="OR"
                ),
                name="filedplanconfirmation_eic_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="filedplanconfirmation",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("action", "retracted"),
                        ("content_sha256", ""),
                        ("copied_from_trial", False),
                        ("figure_stamp", ""),
                        ("hour_count", 0),
                        ("incident_revision_ids", []),
                        ("method_issue__isnull", True),
                        ("method_issue_version__isnull", True),
                    ),
                    models.Q(
                        models.Q(("action", "retracted"), _negated=True),
                        ("content_sha256__regex", "^[0-9a-f]{64}$"),
                        ("hour_count__in", (23, 24, 25)),
                    ),
                    _connector="OR",
                ),
                name="filedplanconfirmation_shape_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="filedplanconfirmation",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("action", "copied_forecast"), ("figure_stamp__regex", "^([0-9a-f]{16})?$")
                    ),
                    models.Q(
                        models.Q(("action", "copied_forecast"), _negated=True),
                        ("copied_from_trial", False),
                        ("figure_stamp", ""),
                        ("incident_revision_ids", []),
                        ("method_issue__isnull", True),
                        ("method_issue_version__isnull", True),
                    ),
                    _connector="OR",
                ),
                name="filedplanconfirmation_provenance_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="filedplanconfirmation",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("method_issue_version__isnull", True),
                    ("method_issue__isnull", False),
                    _connector="OR",
                ),
                name="filedplanconfirmation_ver_issue_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="filedplanconfirmation",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    django.db.models.lookups.Exact(
                        pyracast.db.JsonType("incident_revision_ids"), "array"
                    )
                ),
                name="filedplanconfirmation_incidents_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="filedplanconfirmation",
            constraint=models.CheckConstraint(
                condition=models.Q(("filing_kind__in", ["first_kgup"])),
                name="filedplanconfirmation_filing_kind_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="filedplanconfirmation",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("action__in", ["copied_forecast", "entered_values", "retracted"])
                ),
                name="filedplanconfirmation_action_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="filedplanconfirmation",
            constraint=models.CheckConstraint(
                condition=models.Q(("measurement_basis__in", ["net_export", "ac_generation"])),
                name="filedplanconfirmation_measurement_basis_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="filedplanconfirmationhour",
            constraint=models.UniqueConstraint(
                fields=("confirmation", "starts_at"), name="filedplanconfirmationhour_start_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="filedplanconfirmationhour",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("energy_mwh__gte", 0), ("energy_mwh__lt", Decimal("1000000000"))
                ),
                name="filedplanconfirmationhour_energy_chk",
            ),
        ),
        migrations.RunSQL(
            """
ALTER TABLE plants_filedplanconfirmation
    ADD CONSTRAINT filedplanconfirmation_configuration_plant_fk
    FOREIGN KEY (configuration_id, plant_id)
    REFERENCES plants_plantconfiguration (id, plant_id)
    DEFERRABLE INITIALLY DEFERRED
""",
            reverse_sql="""
ALTER TABLE plants_filedplanconfirmation
    DROP CONSTRAINT filedplanconfirmation_configuration_plant_fk
""",
        ),
        migrations.RunSQL(
            """
ALTER TABLE plants_filedplanconfirmation
    ADD CONSTRAINT filedplanconfirmation_method_issue_plant_fk
    FOREIGN KEY (method_issue_id, plant_id)
    REFERENCES plants_methodissue (id, plant_id)
    DEFERRABLE INITIALLY DEFERRED
""",
            reverse_sql="""
ALTER TABLE plants_filedplanconfirmation
    DROP CONSTRAINT filedplanconfirmation_method_issue_plant_fk
""",
        ),
        migrations.RunSQL(
            """
CREATE FUNCTION guard_filedplanconfirmation_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'UPDATE' THEN
                IF OLD.available_at IS NULL AND NEW.available_at >= OLD.recorded_at
                   AND to_jsonb(NEW) - 'available_at' = to_jsonb(OLD) - 'available_at' THEN
                    RETURN NEW;
                END IF;
                IF OLD.method_issue_id IS NOT NULL AND NEW.method_issue_id IS NULL
                   AND NEW.method_issue_version_id IS NULL
                   AND to_jsonb(NEW) - ARRAY['method_issue_id', 'method_issue_version_id']
                     = to_jsonb(OLD) - ARRAY['method_issue_id', 'method_issue_version_id'] THEN
                    RETURN NEW;
                END IF;
                RAISE EXCEPTION 'Filed plan confirmations are immutable' USING ERRCODE = '23514';
            END IF;
            IF NEW.supersedes_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM plants_filedplanconfirmation p
                WHERE p.id = NEW.supersedes_id AND p.plant_id = NEW.plant_id
                  AND p.target_date = NEW.target_date AND p.filing_kind = NEW.filing_kind
                  AND p.revision = NEW.revision - 1
            ) THEN
                RAISE EXCEPTION 'Invalid filed plan predecessor' USING ERRCODE = '23514';
            END IF;
            IF NEW.method_issue_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM plants_methodissue i
                WHERE i.id = NEW.method_issue_id AND i.plant_id = NEW.plant_id
                  AND i.target_date = NEW.target_date
                  AND i.status = 'issued' AND i.origin = 'live'
            ) THEN
                RAISE EXCEPTION 'Invalid filed plan forecast' USING ERRCODE = '23514';
            END IF;
            IF NEW.method_issue_version_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM plants_methodissueversion v
                WHERE v.id = NEW.method_issue_version_id AND v.issue_id = NEW.method_issue_id
                  AND v.plant_id = NEW.plant_id
            ) THEN
                RAISE EXCEPTION 'Invalid filed plan forecast version' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$;
CREATE TRIGGER filedplanconfirmation_immutable
    BEFORE INSERT OR UPDATE ON plants_filedplanconfirmation
    FOR EACH ROW EXECUTE FUNCTION guard_filedplanconfirmation_immutable();
""",
            reverse_sql="""
DROP TRIGGER filedplanconfirmation_immutable ON plants_filedplanconfirmation;
DROP FUNCTION guard_filedplanconfirmation_immutable();
""",
        ),
        migrations.RunSQL(
            """
CREATE FUNCTION refuse_filedplanconfirmationhour_update() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Recorded filed plan confirmation hours are immutable'"""
            """ USING ERRCODE = '23514';
            END;
            $$;
CREATE TRIGGER filedplanconfirmationhour_immutable
    BEFORE UPDATE ON plants_filedplanconfirmationhour
    FOR EACH ROW EXECUTE FUNCTION refuse_filedplanconfirmationhour_update();
""",
            reverse_sql="""
DROP TRIGGER filedplanconfirmationhour_immutable ON plants_filedplanconfirmationhour;
DROP FUNCTION refuse_filedplanconfirmationhour_update();
""",
        ),
        migrations.RunSQL(
            """
CREATE FUNCTION check_filedplanconfirmation_hours() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.hour_count <> (
                SELECT count(*) FROM plants_filedplanconfirmationhour
                WHERE confirmation_id = NEW.id
            ) THEN
                RAISE EXCEPTION 'Incomplete filed plan' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$;
CREATE CONSTRAINT TRIGGER filedplanconfirmation_hours_chk
    AFTER INSERT ON plants_filedplanconfirmation
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_filedplanconfirmation_hours();
""",
            reverse_sql="""
DROP TRIGGER filedplanconfirmation_hours_chk ON plants_filedplanconfirmation;
DROP FUNCTION check_filedplanconfirmation_hours();
""",
        ),
    ]
