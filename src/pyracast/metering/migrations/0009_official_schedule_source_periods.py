from typing import ClassVar

from django.contrib.postgres.constraints import ExclusionConstraint
from django.contrib.postgres.fields import RangeBoundary, RangeOperators
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

from pyracast.metering.official_schedule_models import DateRange


class Migration(migrations.Migration):
    dependencies: ClassVar = [("metering", "0008_official_schedule_discovery")]
    operations: ClassVar[list[Operation]] = [
        migrations.RemoveConstraint(
            model_name="officialschedulemapping",
            name="officialschedulemapping_plant_period_excl",
        ),
        migrations.AddConstraint(
            model_name="officialschedulemapping",
            constraint=ExclusionConstraint(
                name="officialschedulemapping_plant_period_excl",
                condition=models.Q(revoked_at__isnull=True),
                expressions=(
                    ("plant", RangeOperators.EQUAL),
                    ("source", RangeOperators.EQUAL),
                    (
                        DateRange("starts_on", "ends_before", RangeBoundary()),
                        RangeOperators.OVERLAPS,
                    ),
                ),
            ),
        ),
    ]
