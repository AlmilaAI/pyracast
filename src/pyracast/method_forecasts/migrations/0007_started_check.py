from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation

import pyracast.db

# The morning grid of this release, frozen so that a later grid change cannot alter the backfill.


class Migration(migrations.Migration):
    retired_data: ClassVar[bool] = True
    dependencies: ClassVar = [
        ("method_forecasts", "0006_retrospective_capacity"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="methodslotjob",
            name="started_check_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.RemoveConstraint(
            model_name="methodslotjob",
            name="methodslotjob_check_retry_chk",
        ),
        migrations.AddConstraint(
            model_name="methodslotjob",
            constraint=models.CheckConstraint(
                condition=pyracast.db.json_shape("check_retry", "object")
                & models.Q(
                    check_retry__has_keys=[
                        "check_at",
                        "started_at",
                        "snapshot_at",
                        "weather_ids",
                        "runs",
                        "outcomes",
                    ]
                )
                & pyracast.db.json_shape("check_retry__check_at", "string")
                & pyracast.db.json_shape("check_retry__started_at", "string")
                & pyracast.db.json_shape("check_retry__snapshot_at", "string")
                & pyracast.db.json_shape(
                    "check_retry__weather_ids", "array", '$[*] ? (@.type() != "number")'
                )
                & pyracast.db.json_shape(
                    "check_retry__runs", "array", '$[*] ? (@.type() != "object")'
                )
                & pyracast.db.json_shape("check_retry__outcomes", "object"),
                name="methodslotjob_check_retry_chk",
            ),
        ),
    ]
