from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation

REASONS = (
    ("fit_not_established", "Baseline could not freeze"),
    ("paired_inconsistent_weeks", "Candidate references disagreed across weeks"),
    ("single_source_accuracy_refused", "Holdout error or bias exceeded limit"),
    ("satellite_area_unsupported", "Outside satellite coverage area"),
    ("paired_reference_unavailable", "Bound reference connection unavailable"),
    ("satellite_access_unavailable", "Satellite weather access unavailable"),
)


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("incidents", "0017_withdraw_partial_loss_cards")
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AlterField(
            model_name="outagedetectionscan",
            name="reference_unresolved_reason",
            field=models.CharField(blank=True, choices=REASONS, default="", max_length=40),
        ),
        migrations.RemoveConstraint(
            model_name="outagedetectionscan",
            name="outagedetectionscan_reference_unresolved_reason_chk",
        ),
        migrations.AddConstraint(
            model_name="outagedetectionscan",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    reference_unresolved_reason__in=["", *(value for value, _ in REASONS)]
                ),
                name="outagedetectionscan_reference_unresolved_reason_chk",
            ),
        ),
    ]
