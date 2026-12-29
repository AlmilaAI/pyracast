from typing import ClassVar

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("incidents", "0007_stop_question_period"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="IncidentAcknowledgement",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("acknowledged_at", models.DateTimeField()),
                ("estimated_impact_mwh", models.FloatField(null=True)),
                (
                    "acknowledged_by",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "revision",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="acknowledgement",
                        to="incidents.incidentrevision",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(
                            ("estimated_impact_mwh__isnull", True),
                            models.Q(
                                ("estimated_impact_mwh__gte", 0),
                                ("estimated_impact_mwh__lt", float("inf")),
                            ),
                            _connector="OR",
                        ),
                        name="incidentacknowledgement_impact_chk",
                    )
                ],
            },
        ),
        migrations.RunSQL(
            sql=[
                """
CREATE FUNCTION refuse_incidentacknowledgement_update() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Recorded incident acknowledgements are immutable' USING ERRCODE = '23514';
            END;
            $$
""",  # noqa: E501
                """
CREATE TRIGGER incidentacknowledgement_immutable
    BEFORE UPDATE ON incidents_incidentacknowledgement
    FOR EACH ROW EXECUTE FUNCTION refuse_incidentacknowledgement_update()
""",
            ],
            reverse_sql=[
                (
                    "DROP TRIGGER IF EXISTS incidentacknowledgement_immutable"
                    " ON incidents_incidentacknowledgement"
                ),
                "DROP FUNCTION IF EXISTS refuse_incidentacknowledgement_update()",
            ],
        ),
    ]
