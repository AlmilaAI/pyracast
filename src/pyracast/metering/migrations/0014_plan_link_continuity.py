from typing import ClassVar

from django.apps.registry import Apps
from django.conf import settings
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation

from pyracast import schema_objects
from pyracast.db import fire_deferred_checks, stored_rows

DISCOVERY_ERRORS = [
    ("unmatched", "No verified market unit matched"),
    ("ambiguous", "Multiple market units or organizations matched"),
    ("mapping_changed", "The verified market unit mapping changed"),
    ("provider_failure", "Market catalog request failed"),
    ("credentials_unavailable", "EPİAŞ access unavailable"),
    ("revoked", "A platform administrator removed this plan link"),
]


def verified_by_first_revision(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    stored_rows(apps, schema_editor, "metering.OfficialScheduleMapping").filter(
        source="epias_pms"
    ).update(verified_revision=models.F("connection_revision"))
    fire_deferred_checks(schema_editor)


def forget_manual_plant_codes(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    # The earlier check allows no manual plant code, and the identity guard refuses changing one.
    schema_editor.execute(
        "ALTER TABLE metering_officialschedulemapping "
        "DISABLE TRIGGER officialschedulemapping_identity_guard"
    )
    stored_rows(apps, schema_editor, "metering.OfficialScheduleMapping").filter(
        source="manual", plant_eic__isnull=False
    ).update(plant_eic=None)
    fire_deferred_checks(schema_editor)
    schema_editor.execute(
        "ALTER TABLE metering_officialschedulemapping "
        "ENABLE TRIGGER officialschedulemapping_identity_guard"
    )


def forget_revoked_discoveries(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    # Reverse only: the earlier code queues a new discovery for a revision without a job.
    stored_rows(apps, schema_editor, "metering.ScheduleDiscoveryJob").filter(
        last_error="revoked"
    ).delete()
    fire_deferred_checks(schema_editor)


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("metering", "0013_background_collection"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="officialschedulemapping",
            name="verified_revision",
            field=models.ForeignKey(
                null=True,
                on_delete=models.PROTECT,
                related_name="+",
                to="metering.epiasconnectionrevision",
            ),
        ),
        migrations.AddField(
            model_name="officialschedulemapping",
            name="revoked_by",
            field=models.ForeignKey(
                null=True,
                on_delete=models.PROTECT,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.RemoveConstraint(
            model_name="officialschedulemapping", name="officialschedulemapping_provenance_chk"
        ),
        migrations.RunPython(verified_by_first_revision, forget_manual_plant_codes),
        migrations.AddConstraint(
            model_name="officialschedulemapping",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    source="manual",
                    connection_revision__isnull=True,
                    verified_revision__isnull=True,
                    pms_plant_id__isnull=True,
                )
                | models.Q(
                    source="epias_pms",
                    connection_revision__isnull=False,
                    verified_revision__isnull=False,
                    configured_by__isnull=True,
                    measurement_basis__isnull=True,
                    plant_eic__isnull=False,
                    plant_eic__regex="^[A-Z0-9-]{16}$",
                    pms_plant_id__isnull=False,
                    pms_plant_id__gte=1,
                ),
                name="officialschedulemapping_provenance_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialschedulemapping",
            constraint=models.CheckConstraint(
                condition=models.Q(revoked_by__isnull=True) | models.Q(revoked_at__isnull=False),
                name="officialschedulemapping_revoked_by_chk",
            ),
        ),
        migrations.RemoveConstraint(
            model_name="schedulediscoveryjob", name="schedulediscoveryjob_last_error_chk"
        ),
        migrations.RunPython(migrations.RunPython.noop, forget_revoked_discoveries),
        migrations.AlterField(
            model_name="schedulediscoveryjob",
            name="last_error",
            field=models.CharField(blank=True, choices=DISCOVERY_ERRORS, default="", max_length=24),
        ),
        migrations.AddConstraint(
            model_name="schedulediscoveryjob",
            constraint=models.CheckConstraint(
                condition=models.Q(last_error__in=["", *(error for error, _ in DISCOVERY_ERRORS)]),
                name="schedulediscoveryjob_last_error_chk",
            ),
        ),
        *schema_objects.operations("metering", "0014_plan_link_continuity"),
    ]
