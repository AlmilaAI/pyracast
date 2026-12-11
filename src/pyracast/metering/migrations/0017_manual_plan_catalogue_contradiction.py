from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation

from pyracast import schema_objects


class Migration(migrations.Migration):
    dependencies: ClassVar = [("metering", "0016_market_response_changed")]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="officialschedulemapping",
            name="catalogue_contradicted_on",
            field=models.DateField(null=True),
        ),
        migrations.RemoveConstraint(
            model_name="officialschedulemapping",
            name="officialschedulemapping_provenance_chk",
        ),
        migrations.AddConstraint(
            model_name="officialschedulemapping",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        models.Q(
                            ("plant_eic__isnull", True),
                            ("plant_eic", ""),
                            ("plant_eic__regex", "^[A-Z0-9-]{16}$"),
                            _connector="OR",
                        ),
                        ("connection_revision__isnull", True),
                        ("pms_plant_id__isnull", True),
                        ("source", "manual"),
                        ("verified_revision__isnull", True),
                    ),
                    models.Q(
                        ("catalogue_contradicted_on__isnull", True),
                        ("configured_by__isnull", True),
                        ("connection_revision__isnull", False),
                        ("measurement_basis__isnull", True),
                        ("plant_eic__isnull", False),
                        ("plant_eic__regex", "^[A-Z0-9-]{16}$"),
                        ("pms_plant_id__gte", 1),
                        ("pms_plant_id__isnull", False),
                        ("source", "epias_pms"),
                        ("verified_revision__isnull", False),
                    ),
                    _connector="OR",
                ),
                name="officialschedulemapping_provenance_chk",
            ),
        ),
        *schema_objects.operations("metering", "0017_manual_plan_catalogue_contradiction"),
    ]
