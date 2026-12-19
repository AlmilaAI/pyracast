from typing import ClassVar

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    retired_data: ClassVar[bool] = True
    dependencies: ClassVar = [
        ("hosted_weather", "0001_initial"),
        ("plants", "0031_open_blend_v4"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="plantmethodfacts",
            name="origin",
            field=models.CharField(
                choices=[("person", "Person"), ("system", "System")],
                db_default="person",
                default="person",
                max_length=6,
            ),
        ),
        migrations.AddField(
            model_name="plantmethodfacts",
            name="source_run",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                to="hosted_weather.hostedrun",
            ),
        ),
        migrations.AlterField(
            model_name="plantmethodfacts",
            name="actor",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AlterField(
            model_name="plantmethodfacts",
            name="reason",
            field=models.TextField(blank=True, default=""),
        ),
        migrations.AddConstraint(
            model_name="plantmethodfacts",
            constraint=models.CheckConstraint(
                condition=models.Q(origin__in=["person", "system"]),
                name="plantmethodfacts_origin_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantmethodfacts",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    origin="system",
                    source_run__isnull=False,
                    actor__isnull=True,
                    reason="",
                )
                | (
                    models.Q(
                        origin="person",
                        source_run__isnull=True,
                        actor__isnull=False,
                    )
                    & ~models.Q(reason__regex=r"^\s*$")
                ),
                name="plantmethodfacts_source_chk",
            ),
        ),
    ]
