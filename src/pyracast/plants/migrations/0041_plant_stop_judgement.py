from typing import ClassVar

from django.conf import settings
from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("plants", "0040_plant_next_stop_check_at"),
        ("regions", "0013_region_purge_not_before"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="plant",
            name="stop_judgement_due_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="plant",
            name="stop_evidence_changed_since",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="plant",
            name="stops_unjudged_since",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddIndex(
            model_name="plant",
            index=models.Index(
                condition=models.Q(("stop_judgement_due_at__isnull", False)),
                fields=["stop_judgement_due_at"],
                name="plant_stop_judgement_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="plant",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("stop_judgement_due_at__isnull", True),
                        ("stops_unjudged_since__isnull", True),
                    ),
                    models.Q(
                        ("stop_judgement_due_at__isnull", False),
                        ("stops_unjudged_since__isnull", False),
                    ),
                    _connector="OR",
                ),
                name="plant_stop_judgement_chk",
            ),
        ),
    ]
