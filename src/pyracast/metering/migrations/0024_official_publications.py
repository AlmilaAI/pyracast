from typing import ClassVar

import django.db.models.deletion
import django.db.models.lookups
from django.apps.registry import Apps
from django.conf import settings
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation
from django.utils import timezone

from pyracast import schema_objects
from pyracast.db import JsonType, fire_deferred_checks, stored_rows


def enroll_existing_official_mappings(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    now = timezone.now()
    resources = stored_rows(apps, schema_editor, "metering.OfficialResource")
    links = stored_rows(apps, schema_editor, "metering.OfficialSubscription")
    units = stored_rows(apps, schema_editor, "metering.OfficialScheduleUnit")
    current = models.Q(
        mapping__verified_revision__connection__enabled=True,
        mapping__verified_revision__connection__plant_id=models.F("mapping__plant_id"),
        mapping__verified_revision__connection__revision=models.F(
            "mapping__verified_revision__revision"
        ),
        mapping__verified_revision__connection__provider_plant_id=models.F(
            "mapping__verified_revision__provider_plant_id"
        ),
        mapping__verified_revision__connection__eic=models.F("mapping__plant_eic"),
        mapping__verified_revision__eic=models.F("mapping__plant_eic"),
    )
    eligible = units.filter(
        models.Q(mapping__source="manual") | current,
        mapping__revoked_at__isnull=True,
        mapping__plant__region__deleted_at__isnull=True,
    ).select_related("mapping")
    for unit in eligible.order_by("mapping_id", "uevcb_eic", "pk").iterator():
        resource, _ = resources.get_or_create(
            provider="epias",
            market_zone="TR1",
            contract_version="dpp_first_v1",
            uevcb_eic=unit.uevcb_eic,
            defaults={"opened_at": now},
        )
        if (
            resource.last_identity_date is None
            or resource.last_identity_date <= unit.mapping.starts_on
        ):
            resources.filter(pk=resource.pk).update(
                last_identity_date=unit.mapping.starts_on,
                last_org_id=unit.organization_id,
                last_uevcb_id=unit.uevcb_id,
            )
        links.get_or_create(mapping_id=unit.mapping_id, resource=resource)
    fire_deferred_checks(schema_editor)


def remove_enrollment(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    stored_rows(apps, schema_editor, "metering.OfficialSubscription").delete()
    stored_rows(apps, schema_editor, "metering.OfficialResource").filter(
        officialrequest__isnull=True
    ).delete()
    fire_deferred_checks(schema_editor)


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("metering", "0023_shared_market_directory"),
        ("plants", "0034_production_import_job"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="OfficialAttempt",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("permit_token", models.UUIDField(null=True)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("started", "Started"),
                            ("succeeded", "Succeeded"),
                            ("unpublished", "Unpublished"),
                            ("partial", "Partial"),
                            ("failed", "Failed"),
                            ("contradiction", "Contradiction"),
                            ("uncertain", "Uncertain"),
                        ],
                        default="started",
                        max_length=20,
                    ),
                ),
                ("started_at", models.DateTimeField()),
                ("finished_at", models.DateTimeField(null=True)),
                (
                    "last_call",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("sign_in", "Sign-in"),
                            ("plant_list", "Plant list"),
                            ("units_by_plant", "Units by plant"),
                            ("units_by_org", "Units by organization"),
                            ("organization_list", "Organization list"),
                            ("unit_check", "Unit check"),
                            ("plan", "Plan"),
                        ],
                        max_length=20,
                    ),
                ),
                ("last_call_status", models.CharField(blank=True, max_length=12)),
                ("error_code", models.CharField(blank=True, max_length=100)),
                ("organization_id", models.PositiveBigIntegerField(null=True)),
                ("uevcb_id", models.PositiveBigIntegerField(null=True)),
                ("page_count", models.PositiveIntegerField(null=True)),
                ("page_digests", models.JSONField(default=list)),
                ("provider_revision_token", models.CharField(blank=True, max_length=128)),
                ("quarantine_payload", models.JSONField(null=True)),
            ],
        ),
        migrations.CreateModel(
            name="OfficialEdition",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "product",
                    models.CharField(
                        choices=[
                            ("plant_list", "Plant list"),
                            ("units_by_plant", "Units by plant"),
                            ("organization_list", "Organization list"),
                            ("units_by_org", "Units by organization"),
                            ("unit_check", "Unit check"),
                            ("plan", "Plan"),
                        ],
                        max_length=24,
                    ),
                ),
                ("target_date", models.DateField()),
                ("scope_key", models.CharField(max_length=128)),
                ("provider", models.CharField(default="epias", max_length=32)),
                ("market_zone", models.CharField(default="TR1", max_length=16)),
                ("contract_version", models.CharField(default="dpp_first_v1", max_length=32)),
                ("edition_number", models.PositiveIntegerField()),
                ("content_sha256", models.CharField(max_length=64)),
                ("page_count", models.PositiveIntegerField()),
                ("page_digests", models.JSONField()),
                ("provider_revision_token", models.CharField(blank=True, max_length=128)),
                (
                    "coherence_proof",
                    models.CharField(
                        choices=[
                            ("single_page", "Single Page"),
                            ("provider_revision", "Provider Revision"),
                            ("unproven_multipage", "Unproven Multipage"),
                        ],
                        max_length=24,
                    ),
                ),
                ("organization_id", models.PositiveBigIntegerField(null=True)),
                ("uevcb_id", models.PositiveBigIntegerField(null=True)),
                ("uevcb_eic", models.CharField(blank=True, max_length=16)),
                ("payload", models.JSONField()),
                ("retrieved_at", models.DateTimeField()),
                ("created_at", models.DateTimeField(auto_now_add=True)),
            ],
        ),
        migrations.CreateModel(
            name="OfficialIncident",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "product",
                    models.CharField(
                        choices=[
                            ("plant_list", "Plant list"),
                            ("units_by_plant", "Units by plant"),
                            ("organization_list", "Organization list"),
                            ("units_by_org", "Units by organization"),
                            ("unit_check", "Unit check"),
                            ("plan", "Plan"),
                        ],
                        max_length=24,
                    ),
                ),
                ("target_date", models.DateField()),
                ("scope_key", models.CharField(max_length=128)),
                (
                    "kind",
                    models.CharField(
                        choices=[
                            ("response_changed", "Provider response changed"),
                            ("revision_conflict", "Revision conflict"),
                            ("identity_broken", "Unit identity unresolved"),
                            ("collection_failed", "Collection failed"),
                        ],
                        max_length=24,
                    ),
                ),
                (
                    "status",
                    models.CharField(
                        choices=[("open", "Open"), ("resolved", "Resolved")],
                        default="open",
                        max_length=16,
                    ),
                ),
                ("opened_at", models.DateTimeField()),
                ("last_seen_at", models.DateTimeField()),
                ("last_recheck_requested_at", models.DateTimeField(null=True)),
                ("occurrence_count", models.PositiveIntegerField(default=1)),
                ("last_error", models.CharField(max_length=100)),
                (
                    "last_call",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("sign_in", "Sign-in"),
                            ("plant_list", "Plant list"),
                            ("units_by_plant", "Units by plant"),
                            ("units_by_org", "Units by organization"),
                            ("organization_list", "Organization list"),
                            ("unit_check", "Unit check"),
                            ("plan", "Plan"),
                        ],
                        max_length=20,
                    ),
                ),
                ("last_call_status", models.CharField(blank=True, max_length=12)),
                ("details", models.JSONField(default=dict)),
                ("resolved_at", models.DateTimeField(null=True)),
            ],
        ),
        migrations.CreateModel(
            name="OfficialInput",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("uevcb_eic", models.CharField(max_length=16)),
                ("organization_id", models.PositiveBigIntegerField()),
                ("uevcb_id", models.PositiveBigIntegerField()),
                ("created_at", models.DateTimeField(auto_now_add=True)),
            ],
        ),
        migrations.CreateModel(
            name="OfficialReceipt",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("observed_at", models.DateTimeField()),
                ("created_at", models.DateTimeField(auto_now_add=True)),
            ],
        ),
        migrations.CreateModel(
            name="OfficialRequest",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "product",
                    models.CharField(
                        choices=[
                            ("plant_list", "Plant list"),
                            ("units_by_plant", "Units by plant"),
                            ("organization_list", "Organization list"),
                            ("units_by_org", "Units by organization"),
                            ("unit_check", "Unit check"),
                            ("plan", "Plan"),
                        ],
                        max_length=24,
                    ),
                ),
                ("target_date", models.DateField()),
                ("scope_key", models.CharField(max_length=128)),
                ("provider", models.CharField(default="epias", max_length=32)),
                ("market_zone", models.CharField(default="TR1", max_length=16)),
                ("contract_version", models.CharField(default="dpp_first_v1", max_length=32)),
                ("scope_params", models.JSONField(default=dict)),
                (
                    "purpose",
                    models.CharField(
                        choices=[
                            ("daily", "Daily"),
                            ("catalogue", "Catalogue"),
                            ("recheck", "Recheck"),
                            ("history", "History"),
                            ("repair", "Repair"),
                            ("console", "Console"),
                        ],
                        max_length=16,
                    ),
                ),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("pending", "Pending"),
                            ("running", "Running"),
                            ("succeeded", "Succeeded"),
                            ("failed", "Failed"),
                            ("superseded", "Superseded"),
                            ("awaiting_publication", "Awaiting publication"),
                        ],
                        default="pending",
                        max_length=20,
                    ),
                ),
                ("available_at", models.DateTimeField()),
                ("retry_until", models.DateTimeField(null=True)),
                ("provider_pause_until", models.DateTimeField(null=True)),
                ("dispatched_at", models.DateTimeField(null=True)),
                ("lease_token", models.UUIDField(null=True)),
                ("lease_expires_at", models.DateTimeField(null=True)),
                ("attempts", models.PositiveIntegerField(default=0)),
                ("automatic_returns", models.PositiveSmallIntegerField(default=0)),
                ("last_error", models.CharField(blank=True, max_length=100)),
                (
                    "last_call",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("sign_in", "Sign-in"),
                            ("plant_list", "Plant list"),
                            ("units_by_plant", "Units by plant"),
                            ("units_by_org", "Units by organization"),
                            ("organization_list", "Organization list"),
                            ("unit_check", "Unit check"),
                            ("plan", "Plan"),
                        ],
                        max_length=20,
                    ),
                ),
                ("last_call_status", models.CharField(blank=True, max_length=12)),
                ("finished_at", models.DateTimeField(null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
        ),
        migrations.CreateModel(
            name="OfficialResource",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("provider", models.CharField(default="epias", max_length=32)),
                ("market_zone", models.CharField(default="TR1", max_length=16)),
                ("contract_version", models.CharField(default="dpp_first_v1", max_length=32)),
                ("uevcb_eic", models.CharField(max_length=16)),
                (
                    "state",
                    models.CharField(
                        choices=[("active", "Active"), ("stopped", "Stopped")],
                        default="active",
                        max_length=16,
                    ),
                ),
                ("revision", models.PositiveIntegerField(default=1)),
                ("opened_at", models.DateTimeField()),
                ("stopped_at", models.DateTimeField(null=True)),
                ("stop_reason", models.CharField(blank=True, max_length=500)),
                ("reopened_at", models.DateTimeField(null=True)),
                ("reopen_reason", models.CharField(blank=True, max_length=500)),
                (
                    "reopen_origin",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("operator", "Reopened by operator"),
                            ("subscriber", "Reopened by returning subscriber"),
                        ],
                        max_length=20,
                    ),
                ),
                ("last_org_id", models.PositiveBigIntegerField(null=True)),
                ("last_uevcb_id", models.PositiveBigIntegerField(null=True)),
                ("last_identity_date", models.DateField(null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
        ),
        migrations.CreateModel(
            name="OfficialSubscription",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("active", models.BooleanField(default=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("deactivated_at", models.DateTimeField(null=True)),
            ],
        ),
        migrations.RemoveConstraint(
            model_name="directoryrefresh",
            name="directoryrefresh_last_error_chk",
        ),
        migrations.RemoveConstraint(
            model_name="epiascollectionjob",
            name="epiascollectionjob_last_error_chk",
        ),
        migrations.RemoveConstraint(
            model_name="officialschedulejob",
            name="officialschedulejob_last_error_chk",
        ),
        migrations.AddField(
            model_name="officialschedulejob",
            name="repair_requested",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="officialschedulejob",
            name="capacity_refused_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="officialschedulejob",
            name="capacity_refused_capacity",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="plants.plantcapacity",
            ),
        ),
        migrations.AddField(
            model_name="officialschedulejob",
            name="capacity_refused_configuration",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="plants.plantconfiguration",
            ),
        ),
        migrations.AlterField(
            model_name="directoryrefresh",
            name="last_error",
            field=models.CharField(
                blank=True,
                choices=[
                    ("coherence_unproven", "Plan revision unproven"),
                    ("capacity_refused", "Exceeds plant capacity"),
                    ("retry_window_expired", "Retry window expired"),
                    ("attempts_exhausted", "Attempts exhausted"),
                    ("epias_provider_failure", "Epias provider failure"),
                    ("epias_credentials_missing", "EPIAS credentials missing"),
                    ("epias_credentials_rejected", "EPIAS credentials rejected"),
                    ("unpublished_data", "Unpublished data"),
                    ("partial_data", "Partial data"),
                    ("epias_response_changed", "Market response changed"),
                ],
                default="",
                max_length=32,
            ),
        ),
        migrations.AlterField(
            model_name="epiascollectionjob",
            name="last_error",
            field=models.CharField(
                blank=True,
                choices=[
                    ("coherence_unproven", "Plan revision unproven"),
                    ("capacity_refused", "Exceeds plant capacity"),
                    ("retry_window_expired", "Retry window expired"),
                    ("attempts_exhausted", "Attempts exhausted"),
                    ("epias_provider_failure", "Epias provider failure"),
                    ("epias_credentials_missing", "EPIAS credentials missing"),
                    ("epias_credentials_rejected", "EPIAS credentials rejected"),
                    ("unpublished_data", "Unpublished data"),
                    ("partial_data", "Partial data"),
                    ("epias_response_changed", "Market response changed"),
                ],
                default="",
                max_length=40,
            ),
        ),
        migrations.AlterField(
            model_name="officialschedulejob",
            name="last_error",
            field=models.CharField(
                blank=True,
                choices=[
                    ("coherence_unproven", "Plan revision unproven"),
                    ("capacity_refused", "Exceeds plant capacity"),
                    ("retry_window_expired", "Retry window expired"),
                    ("attempts_exhausted", "Attempts exhausted"),
                    ("epias_provider_failure", "Epias provider failure"),
                    ("epias_credentials_missing", "EPIAS credentials missing"),
                    ("epias_credentials_rejected", "EPIAS credentials rejected"),
                    ("unpublished_data", "Unpublished data"),
                    ("partial_data", "Partial data"),
                    ("epias_response_changed", "Market response changed"),
                ],
                default="",
                max_length=40,
            ),
        ),
        migrations.AddConstraint(
            model_name="directoryrefresh",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "last_error__in",
                        [
                            "",
                            "coherence_unproven",
                            "capacity_refused",
                            "retry_window_expired",
                            "attempts_exhausted",
                            "epias_provider_failure",
                            "epias_credentials_missing",
                            "epias_credentials_rejected",
                            "unpublished_data",
                            "partial_data",
                            "epias_response_changed",
                        ],
                    )
                ),
                name="directoryrefresh_last_error_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiascollectionjob",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "last_error__in",
                        [
                            "",
                            "coherence_unproven",
                            "capacity_refused",
                            "retry_window_expired",
                            "attempts_exhausted",
                            "epias_provider_failure",
                            "epias_credentials_missing",
                            "epias_credentials_rejected",
                            "unpublished_data",
                            "partial_data",
                            "epias_response_changed",
                        ],
                    )
                ),
                name="epiascollectionjob_last_error_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialschedulejob",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "last_error__in",
                        [
                            "",
                            "coherence_unproven",
                            "capacity_refused",
                            "retry_window_expired",
                            "attempts_exhausted",
                            "epias_provider_failure",
                            "epias_credentials_missing",
                            "epias_credentials_rejected",
                            "unpublished_data",
                            "partial_data",
                            "epias_response_changed",
                        ],
                    )
                ),
                name="officialschedulejob_last_error_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialschedulejob",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("capacity_refused_at__isnull", True),
                        ("capacity_refused_capacity__isnull", True),
                        ("capacity_refused_configuration__isnull", True),
                    ),
                    models.Q(
                        ("capacity_refused_at__isnull", False),
                        ("capacity_refused_capacity__isnull", False),
                        ("capacity_refused_configuration__isnull", False),
                    ),
                    _connector="OR",
                ),
                name="officialschedulejob_capacity_chk",
            ),
        ),
        migrations.AddField(
            model_name="officialedition",
            name="attempt",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT, to="metering.officialattempt"
            ),
        ),
        migrations.AddField(
            model_name="officialincident",
            name="first_attempt",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="metering.officialattempt",
            ),
        ),
        migrations.AddField(
            model_name="officialincident",
            name="last_attempt",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="metering.officialattempt",
            ),
        ),
        migrations.AddField(
            model_name="officialincident",
            name="resolved_by_attempt",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="metering.officialattempt",
            ),
        ),
        migrations.AddField(
            model_name="officialincident",
            name="resolved_by_edition",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                to="metering.officialedition",
            ),
        ),
        migrations.AddField(
            model_name="officialinput",
            name="edition",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT, to="metering.officialedition"
            ),
        ),
        migrations.AddField(
            model_name="officialinput",
            name="snapshot",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="inputs",
                to="metering.officialschedulesnapshot",
            ),
        ),
        migrations.AddField(
            model_name="officialreceipt",
            name="attempt",
            field=models.OneToOneField(
                on_delete=django.db.models.deletion.PROTECT, to="metering.officialattempt"
            ),
        ),
        migrations.AddField(
            model_name="officialreceipt",
            name="edition",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT, to="metering.officialedition"
            ),
        ),
        migrations.AddField(
            model_name="officialrequest",
            name="result_edition",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="metering.officialedition",
            ),
        ),
        migrations.AddField(
            model_name="officialattempt",
            name="request",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT, to="metering.officialrequest"
            ),
        ),
        migrations.AddField(
            model_name="officialresource",
            name="reopened_by",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="officialresource",
            name="stopped_by",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="officialrequest",
            name="resource",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                to="metering.officialresource",
            ),
        ),
        migrations.AddField(
            model_name="officialincident",
            name="resource",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                to="metering.officialresource",
            ),
        ),
        migrations.AddField(
            model_name="officialedition",
            name="resource",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                to="metering.officialresource",
            ),
        ),
        migrations.AddField(
            model_name="officialsubscription",
            name="mapping",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="subscriptions",
                to="metering.officialschedulemapping",
            ),
        ),
        migrations.AddField(
            model_name="officialsubscription",
            name="resource",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="subscriptions",
                to="metering.officialresource",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialinput",
            constraint=models.UniqueConstraint(
                fields=("snapshot", "uevcb_eic"), name="officialinput_unit_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="officialinput",
            constraint=models.UniqueConstraint(
                fields=("snapshot", "edition"), name="officialinput_edition_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="officialinput",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("organization_id__gte", 1),
                    ("uevcb_eic__regex", "^[A-Z0-9-]{16}$"),
                    ("uevcb_id__gte", 1),
                ),
                name="officialinput_identity_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="officialreceipt",
            index=models.Index(fields=["edition", "-observed_at"], name="officialreceipt_ed_idx"),
        ),
        migrations.AddIndex(
            model_name="officialattempt",
            index=models.Index(fields=["request", "-id"], name="officialattempt_req_idx"),
        ),
        migrations.AddConstraint(
            model_name="officialattempt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "last_call__in",
                        [
                            "",
                            "sign_in",
                            "plant_list",
                            "units_by_plant",
                            "units_by_org",
                            "organization_list",
                            "unit_check",
                            "plan",
                        ],
                    )
                ),
                name="officialattempt_last_call_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialattempt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "last_call_status__regex",
                        "^([1-9][0-9]{2}|timeout|network|too_large|slow_body)?$",
                    )
                ),
                name="officialattempt_last_call_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialattempt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("last_call", ""), ("last_call_status", "")),
                    models.Q(
                        models.Q(("last_call", ""), _negated=True),
                        models.Q(("last_call_status", ""), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="officialattempt_last_call_pair_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialattempt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "status__in",
                        [
                            "started",
                            "succeeded",
                            "unpublished",
                            "partial",
                            "failed",
                            "contradiction",
                            "uncertain",
                        ],
                    )
                ),
                name="officialattempt_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialattempt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    django.db.models.lookups.Exact(JsonType("page_digests"), "array")
                ),
                name="officialattempt_page_digests_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialattempt",
            constraint=models.UniqueConstraint(
                condition=models.Q(("status", "started")),
                fields=("request",),
                name="officialattempt_started_uniq",
            ),
        ),
        migrations.AddIndex(
            model_name="officialresource",
            index=models.Index(fields=["state", "id"], name="officialresource_state_idx"),
        ),
        migrations.AddIndex(
            model_name="officialresource",
            index=models.Index(fields=["uevcb_eic"], name="officialresource_eic_idx"),
        ),
        migrations.AddConstraint(
            model_name="officialresource",
            constraint=models.CheckConstraint(
                condition=models.Q(("state__in", ["active", "stopped"])),
                name="officialresource_state_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialresource",
            constraint=models.CheckConstraint(
                condition=models.Q(("reopen_origin__in", ["", "operator", "subscriber"])),
                name="officialresource_reopen_origin_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialresource",
            constraint=models.UniqueConstraint(
                fields=("provider", "market_zone", "contract_version", "uevcb_eic"),
                name="officialresource_scope_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialresource",
            constraint=models.CheckConstraint(
                condition=models.Q(("revision__gte", 1), ("uevcb_eic__regex", "^[A-Z0-9-]{16}$")),
                name="officialresource_identity_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialresource",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("last_identity_date__isnull", True),
                        ("last_org_id__isnull", True),
                        ("last_uevcb_id__isnull", True),
                    ),
                    models.Q(
                        ("last_identity_date__isnull", False),
                        ("last_org_id__gte", 1),
                        ("last_org_id__isnull", False),
                        ("last_uevcb_id__gte", 1),
                        ("last_uevcb_id__isnull", False),
                    ),
                    _connector="OR",
                ),
                name="officialresource_hint_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialresource",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("state", "active"),
                        ("stop_reason", ""),
                        ("stopped_at__isnull", True),
                        ("stopped_by__isnull", True),
                    ),
                    models.Q(
                        ("state", "stopped"),
                        ("stop_reason__regex", "\\S"),
                        ("stopped_at__isnull", False),
                        ("stopped_by__isnull", False),
                    ),
                    _connector="OR",
                ),
                name="officialresource_stop_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialresource",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("reopen_origin", ""),
                        ("reopen_reason", ""),
                        ("reopened_at__isnull", True),
                        ("reopened_by__isnull", True),
                    ),
                    models.Q(
                        ("reopen_origin", "subscriber"),
                        ("reopen_reason", ""),
                        ("reopened_at__isnull", False),
                        ("reopened_by__isnull", True),
                    ),
                    models.Q(
                        ("reopen_origin", "operator"),
                        ("reopen_reason__regex", "\\S"),
                        ("reopened_at__isnull", False),
                        ("reopened_by__isnull", False),
                    ),
                    _connector="OR",
                ),
                name="officialresource_reopen_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="officialrequest",
            index=models.Index(
                fields=["status", "available_at", "id"], name="officialrequest_due_idx"
            ),
        ),
        migrations.AddIndex(
            model_name="officialrequest",
            index=models.Index(fields=["scope_key", "-id"], name="officialrequest_key_idx"),
        ),
        migrations.AddIndex(
            model_name="officialrequest",
            index=models.Index(fields=["resource", "target_date"], name="officialrequest_res_idx"),
        ),
        migrations.AddConstraint(
            model_name="officialrequest",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "product__in",
                        [
                            "plant_list",
                            "units_by_plant",
                            "organization_list",
                            "units_by_org",
                            "unit_check",
                            "plan",
                        ],
                    )
                ),
                name="officialrequest_product_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialrequest",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("product", "plan"), ("resource__isnull", False)),
                    models.Q(
                        models.Q(("product", "plan"), _negated=True), ("resource__isnull", True)
                    ),
                    _connector="OR",
                ),
                name="officialrequest_resource_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialrequest",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "last_call__in",
                        [
                            "",
                            "sign_in",
                            "plant_list",
                            "units_by_plant",
                            "units_by_org",
                            "organization_list",
                            "unit_check",
                            "plan",
                        ],
                    )
                ),
                name="officialrequest_last_call_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialrequest",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "last_call_status__regex",
                        "^([1-9][0-9]{2}|timeout|network|too_large|slow_body)?$",
                    )
                ),
                name="officialrequest_last_call_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialrequest",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("last_call", ""), ("last_call_status", "")),
                    models.Q(
                        models.Q(("last_call", ""), _negated=True),
                        models.Q(("last_call_status", ""), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="officialrequest_last_call_pair_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialrequest",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "purpose__in",
                        ["daily", "catalogue", "recheck", "history", "repair", "console"],
                    )
                ),
                name="officialrequest_purpose_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialrequest",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "status__in",
                        [
                            "pending",
                            "running",
                            "succeeded",
                            "failed",
                            "superseded",
                            "awaiting_publication",
                        ],
                    )
                ),
                name="officialrequest_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialrequest",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("lease_expires_at__isnull", False),
                        ("lease_token__isnull", False),
                        ("status__in", ["running"]),
                    ),
                    models.Q(
                        ("lease_expires_at__isnull", True),
                        ("lease_token__isnull", True),
                        models.Q(("status__in", ["running"]), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="officialrequest_lease_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialrequest",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    django.db.models.lookups.Exact(JsonType("scope_params"), "object")
                ),
                name="officialrequest_scope_params_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialrequest",
            constraint=models.UniqueConstraint(
                condition=models.Q(("status__in", ("pending", "running", "awaiting_publication"))),
                fields=("scope_key",),
                name="officialrequest_open_scope_uniq",
            ),
        ),
        migrations.AddIndex(
            model_name="officialincident",
            index=models.Index(
                fields=["status", "-last_seen_at"], name="officialincident_open_idx"
            ),
        ),
        migrations.AddIndex(
            model_name="officialincident",
            index=models.Index(fields=["resource", "status"], name="officialincident_res_idx"),
        ),
        migrations.AddConstraint(
            model_name="officialincident",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "product__in",
                        [
                            "plant_list",
                            "units_by_plant",
                            "organization_list",
                            "units_by_org",
                            "unit_check",
                            "plan",
                        ],
                    )
                ),
                name="officialincident_product_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialincident",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("product", "plan"), ("resource__isnull", False)),
                    models.Q(
                        models.Q(("product", "plan"), _negated=True), ("resource__isnull", True)
                    ),
                    _connector="OR",
                ),
                name="officialincident_resource_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialincident",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "last_call__in",
                        [
                            "",
                            "sign_in",
                            "plant_list",
                            "units_by_plant",
                            "units_by_org",
                            "organization_list",
                            "unit_check",
                            "plan",
                        ],
                    )
                ),
                name="officialincident_last_call_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialincident",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "last_call_status__regex",
                        "^([1-9][0-9]{2}|timeout|network|too_large|slow_body)?$",
                    )
                ),
                name="officialincident_last_call_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialincident",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("last_call", ""), ("last_call_status", "")),
                    models.Q(
                        models.Q(("last_call", ""), _negated=True),
                        models.Q(("last_call_status", ""), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="officialincident_last_call_pair_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialincident",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "kind__in",
                        [
                            "response_changed",
                            "revision_conflict",
                            "identity_broken",
                            "collection_failed",
                        ],
                    )
                ),
                name="officialincident_kind_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialincident",
            constraint=models.CheckConstraint(
                condition=models.Q(("status__in", ["open", "resolved"])),
                name="officialincident_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialincident",
            constraint=models.CheckConstraint(
                condition=models.Q(django.db.models.lookups.Exact(JsonType("details"), "object")),
                name="officialincident_details_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialincident",
            constraint=models.UniqueConstraint(
                condition=models.Q(("status", "open")),
                fields=("scope_key", "kind"),
                name="officialincident_open_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialincident",
            constraint=models.CheckConstraint(
                condition=models.Q(("occurrence_count__gte", 1)), name="officialincident_count_chk"
            ),
        ),
        migrations.AddConstraint(
            model_name="officialincident",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("resolved_at__isnull", False),
                        ("resolved_by_attempt__isnull", False),
                        ("resolved_by_edition__isnull", False),
                        ("status", "resolved"),
                    ),
                    models.Q(
                        ("resolved_at__isnull", True),
                        ("resolved_by_attempt__isnull", True),
                        ("resolved_by_edition__isnull", True),
                        ("status", "open"),
                    ),
                    _connector="OR",
                ),
                name="officialincident_resolution_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="officialedition",
            index=models.Index(fields=["resource", "-target_date"], name="officialedition_res_idx"),
        ),
        migrations.AddConstraint(
            model_name="officialedition",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "product__in",
                        [
                            "plant_list",
                            "units_by_plant",
                            "organization_list",
                            "units_by_org",
                            "unit_check",
                            "plan",
                        ],
                    )
                ),
                name="officialedition_product_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialedition",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("product", "plan"), ("resource__isnull", False)),
                    models.Q(
                        models.Q(("product", "plan"), _negated=True), ("resource__isnull", True)
                    ),
                    _connector="OR",
                ),
                name="officialedition_resource_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialedition",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "coherence_proof__in",
                        ["single_page", "provider_revision", "unproven_multipage"],
                    )
                ),
                name="officialedition_coherence_proof_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialedition",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    django.db.models.lookups.Exact(JsonType("page_digests"), "array")
                ),
                name="officialedition_page_digests_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialedition",
            constraint=models.CheckConstraint(
                condition=models.Q(django.db.models.lookups.Exact(JsonType("payload"), "array")),
                name="officialedition_payload_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialedition",
            constraint=models.UniqueConstraint(
                fields=("scope_key", "edition_number"), name="officialedition_number_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="officialedition",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("content_sha256__regex", "^[0-9a-f]{64}$"),
                    ("edition_number__gte", 1),
                    ("page_count__gte", 1),
                ),
                name="officialedition_content_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialedition",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("product", "plan"), _negated=True),
                    models.Q(
                        ("organization_id__gte", 1),
                        ("organization_id__isnull", False),
                        ("uevcb_eic__regex", "^[A-Z0-9-]{16}$"),
                        ("uevcb_id__gte", 1),
                        ("uevcb_id__isnull", False),
                    ),
                    _connector="OR",
                ),
                name="officialedition_identity_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialedition",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("coherence_proof", "single_page"), ("page_count", 1)),
                    models.Q(
                        ("coherence_proof", "unproven_multipage"),
                        ("page_count__gt", 1),
                        ("provider_revision_token", ""),
                    ),
                    models.Q(
                        ("coherence_proof", "provider_revision"),
                        ("page_count__gt", 1),
                        models.Q(("provider_revision_token", ""), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="officialedition_proof_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="officialsubscription",
            index=models.Index(fields=["resource", "active"], name="officialsubscription_res_idx"),
        ),
        migrations.AddConstraint(
            model_name="officialsubscription",
            constraint=models.UniqueConstraint(
                fields=("mapping", "resource"), name="officialsubscription_pair_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="officialsubscription",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("active", True), ("deactivated_at__isnull", True)),
                    models.Q(("active", False), ("deactivated_at__isnull", False)),
                    _connector="OR",
                ),
                name="officialsubscription_active_chk",
            ),
        ),
        *schema_objects.operations("metering", "0024_official_publications"),
        migrations.RunPython(enroll_existing_official_mappings, remove_enrollment),
    ]
