from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("hosted_weather", "0001_initial"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.RemoveConstraint(
            model_name="hostedrun",
            name="hostedrun_point_model_kind_hour_mode_uniq",
        ),
        migrations.AddField(
            model_name="hostedrun",
            name="version",
            field=models.PositiveSmallIntegerField(
                db_comment="Acquisition version in order of storage, starting at one.", default=1
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrun",
            constraint=models.UniqueConstraint(
                fields=("latitude", "longitude", "model", "kind", "first_hour", "mode", "version"),
                name="hostedrun_point_model_kind_hour_mode_version_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrun",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("version__gte", 1),
                    models.Q(("kind", "single_run"), ("version", 1), _connector="OR"),
                ),
                name="hostedrun_version_chk",
            ),
        ),
    ]
