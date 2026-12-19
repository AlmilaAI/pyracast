from typing import ClassVar

import django.db.models.lookups
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

import pyracast.db


class Migration(migrations.Migration):
    retired_data: ClassVar[bool] = True
    dependencies: ClassVar = [
        ("forecasts", "0004_schema_naming_convention"),
        ("regions", "0003_schema_naming_convention"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AddConstraint(
            model_name="collectionschedule",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    django.db.models.lookups.Exact(pyracast.db.JsonType("times"), "array"),
                    models.Q(
                        pyracast.db.JsonPathExists(
                            "times",
                            models.Value(
                                'strict $[*] ? (@.type() != "string"'
                                ' || !(@ like_regex "^([01][0-9]|2[0-3]):[0-5][0-9]$"))'
                            ),
                        ),
                        _negated=True,
                    ),
                ),
                name="collectionschedule_times_chk",
            ),
        ),
    ]
