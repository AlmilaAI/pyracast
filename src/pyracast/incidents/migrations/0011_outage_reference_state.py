from typing import ClassVar

import django.db.models.deletion
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

UNRESOLVED_REASONS = (
    ("fit_not_established", "Baseline could not freeze"),
    ("paired_inconsistent_weeks", "Candidate references disagreed across weeks"),
    ("single_source_accuracy_refused", "Holdout error or bias exceeded limit"),
    ("single_source_seasonal_refused", "Opposite-season holdout coverage required"),
    ("satellite_area_unsupported", "Outside satellite coverage area"),
    ("paired_reference_unavailable", "Bound reference connection unavailable"),
    ("satellite_access_unavailable", "Satellite weather access unavailable"),
)


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("incidents", "0010_detection_restart_debt"),
        ("metering", "0027_independent_connections"),
        ("plants", "0036_shadow_method_issues"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="outagedetectionscan",
            name="reference_unresolved_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="outagedetectionscan",
            name="reference_unresolved_configuration",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="+",
                to="plants.plantconfiguration",
            ),
        ),
        migrations.AddField(
            model_name="outagedetectionscan",
            name="reference_unresolved_meter",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="+",
                to="metering.epiasconnectionrevision",
            ),
        ),
        migrations.AddField(
            model_name="outagedetectionscan",
            name="reference_unresolved_models",
            field=models.JSONField(default=dict),
        ),
        migrations.AddField(
            model_name="outagedetectionscan",
            name="reference_unresolved_reason",
            field=models.CharField(
                blank=True, choices=UNRESOLVED_REASONS, default="", max_length=40
            ),
        ),
        migrations.AddField(
            model_name="outagedetectionscan",
            name="reference_work",
            field=models.JSONField(default=dict),
        ),
        migrations.AddField(
            model_name="outagedetectionscan",
            name="satellite_attempt_day",
            field=models.DateField(null=True),
        ),
        migrations.AddField(
            model_name="outagedetectionscan",
            name="satellite_attempts",
            field=models.PositiveSmallIntegerField(default=0),
        ),
        migrations.AddConstraint(
            model_name="outagedetectionscan",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    reference_unresolved_reason__in=["", *(v for v, _ in UNRESOLVED_REASONS)]
                ),
                name="outagedetectionscan_reference_unresolved_reason_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="outagedetectionscan",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    reference_unresolved_at__isnull=True,
                    reference_unresolved_configuration__isnull=True,
                    reference_unresolved_meter__isnull=True,
                    reference_unresolved_models={},
                    reference_unresolved_reason="",
                )
                | (
                    ~models.Q(reference_unresolved_reason="")
                    & models.Q(
                        reference_unresolved_at__isnull=False,
                        reference_unresolved_configuration__isnull=False,
                    )
                    & ~models.Q(reference_unresolved_models={})
                ),
                name="outagedetectionscan_reference_unresolved_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="outagedetectionscan",
            constraint=models.CheckConstraint(
                condition=models.Q(satellite_attempt_day__isnull=True, satellite_attempts=0)
                | models.Q(satellite_attempt_day__isnull=False, satellite_attempts__gte=1),
                name="outagedetectionscan_satellite_attempts_chk",
            ),
        ),
    ]
