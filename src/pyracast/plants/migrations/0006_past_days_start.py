from typing import ClassVar

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("plants", "0005_filed_plan_confirmation"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[migrations.operations.base.Operation]] = [
        migrations.CreateModel(
            name="PastDaysStart",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("first_day", models.DateField()),
                ("recorded_at", models.DateTimeField()),
                (
                    "recorded_by",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
        ),
        migrations.RunSQL(
            """
CREATE FUNCTION refuse_pastdaysstart_change() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'The first past day is append-only' USING ERRCODE = '23514';
        END;
        $$;
CREATE TRIGGER pastdaysstart_append_only
    BEFORE DELETE OR UPDATE ON plants_pastdaysstart
    FOR EACH ROW EXECUTE FUNCTION refuse_pastdaysstart_change();
""",
            reverse_sql="""
DROP TRIGGER pastdaysstart_append_only ON plants_pastdaysstart;
DROP FUNCTION refuse_pastdaysstart_change();
""",
        ),
    ]
