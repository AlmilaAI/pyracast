from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    retired_data: ClassVar[bool] = True
    dependencies: ClassVar = [("metering", "0020_meter_editions")]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="plantcodeproposal",
            name="accepted_eic",
            field=models.CharField(blank=True, default="", max_length=16),
        ),
        migrations.AddField(
            model_name="plantcodeproposal",
            name="accepted_realtime_id",
            field=models.PositiveBigIntegerField(null=True),
        ),
        migrations.AddField(
            model_name="plantcodeproposal",
            name="accepted_registered_name",
            field=models.CharField(blank=True, default="", max_length=300),
        ),
        migrations.AddField(
            model_name="plantcodeproposal",
            name="accepted_settlement_id",
            field=models.PositiveBigIntegerField(null=True),
        ),
        migrations.AddField(
            model_name="plantcodeproposal",
            name="offer_realtime_id",
            field=models.PositiveBigIntegerField(null=True),
        ),
        migrations.AddField(
            model_name="plantcodeproposal",
            name="offer_registered_name",
            field=models.CharField(blank=True, default="", max_length=300),
        ),
        migrations.AddField(
            model_name="plantcodeproposal",
            name="offer_settlement_id",
            field=models.PositiveBigIntegerField(null=True),
        ),
        migrations.RemoveConstraint(
            model_name="plantcodeproposal",
            name="plantcodeproposal_accepted_chk",
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("offer_realtime_id__isnull", True),
                        ("offer_registered_name", ""),
                        ("offer_settlement_id__isnull", True),
                    ),
                    models.Q(
                        ("offer_realtime_id__gte", 1),
                        ("offer_realtime_id__isnull", False),
                        ("offer_registered_name__regex", "\\S"),
                        models.Q(
                            ("offer_settlement_id__isnull", True),
                            ("offer_settlement_id__gte", 1),
                            _connector="OR",
                        ),
                    ),
                    _connector="OR",
                ),
                name="plantcodeproposal_offer_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("accepted_eic", ""),
                        ("accepted_realtime_id__isnull", True),
                        ("accepted_registered_name", ""),
                        ("accepted_settlement_id__isnull", True),
                    ),
                    models.Q(
                        ("accepted_eic", models.F("eic")),
                        ("accepted_realtime_id__gte", 1),
                        ("accepted_realtime_id__isnull", False),
                        ("accepted_registered_name__regex", "\\S"),
                        models.Q(
                            ("accepted_settlement_id__isnull", True),
                            ("accepted_settlement_id__gte", 1),
                            _connector="OR",
                        ),
                    ),
                    _connector="OR",
                ),
                name="plantcodeproposal_accepted_proof_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("accepted_at__isnull", True),
                        ("accepted_by__isnull", True),
                        ("accepted_origin", ""),
                        ("accepted_realtime_id__isnull", True),
                        ("accepted_version", ""),
                    ),
                    models.Q(
                        ("accepted_at__isnull", False),
                        ("accepted_by__isnull", False),
                        models.Q(("accepted_origin", ""), _negated=True),
                        models.Q(
                            ("accepted_version__regex", "^[0-9a-f]{64}$"),
                            models.Q(("accepted_version", ""), ("restored_from__isnull", False)),
                            _connector="OR",
                        ),
                        models.Q(
                            ("retired_at__isnull", False),
                            models.Q(
                                ("accepted_realtime_id__isnull", False),
                                ("offer_realtime_id__isnull", False),
                            ),
                            _connector="OR",
                        ),
                    ),
                    _connector="OR",
                ),
                name="plantcodeproposal_accepted_chk",
            ),
        ),
    ]
