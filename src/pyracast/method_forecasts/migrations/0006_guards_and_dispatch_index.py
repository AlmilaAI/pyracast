from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("incidents", "0010_price_stop_choices"),
        ("method_forecasts", "0005_settled_terms_month"),
        ("plants", "0007_support_price"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AddIndex(
            model_name="retrospectiveunit",
            index=models.Index(
                condition=models.Q(("dispatched_at__isnull", False)),
                fields=["dispatched_at"],
                name="retrospectiveunit_dispatch_idx",
            ),
        ),
        migrations.RunSQL(
            """
CREATE FUNCTION refuse_incidentrevision_update() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Recorded incident revisions are immutable' USING ERRCODE = '23514';
            END;
            $$;
CREATE TRIGGER incidentrevision_immutable
    BEFORE UPDATE ON incidents_incidentrevision
    FOR EACH ROW EXECUTE FUNCTION refuse_incidentrevision_update();
""",
            reverse_sql="""
DROP TRIGGER incidentrevision_immutable ON incidents_incidentrevision;
DROP FUNCTION refuse_incidentrevision_update();
""",
        ),
        migrations.RunSQL(
            """
CREATE FUNCTION refuse_plantconfiguration_update() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF OLD.code_run = 0
                    AND NEW.code_run > 0
                    AND btrim(NEW.eic) <> ''
                    AND (OLD.eic = '' OR NEW.eic = OLD.eic)
                    AND to_jsonb(NEW) - ARRAY['eic', 'code_run']
                        = to_jsonb(OLD) - ARRAY['eic', 'code_run']
                THEN
                    RETURN NEW;
                END IF;
                RAISE EXCEPTION 'Recorded plant configurations are immutable'
                    USING ERRCODE = '23514';
            END;
            $$;
CREATE TRIGGER plantconfiguration_immutable
    BEFORE UPDATE ON plants_plantconfiguration
    FOR EACH ROW EXECUTE FUNCTION refuse_plantconfiguration_update();
""",
            reverse_sql="""
DROP TRIGGER plantconfiguration_immutable ON plants_plantconfiguration;
DROP FUNCTION refuse_plantconfiguration_update();
""",
        ),
    ]
