from decimal import Decimal
from typing import ClassVar

import django.contrib.postgres.constraints
import django.contrib.postgres.fields.ranges
import django.db.models.deletion
import django.db.models.functions.datetime
import django.db.models.functions.math
import django.db.models.functions.text
import django.db.models.lookups
import django.utils.timezone
from django.apps.registry import Apps
from django.conf import settings
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation

import pyracast.db
import pyracast.plants.models
from pyracast.db import stored_rows


def seed_market_account(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    stored_rows(apps, schema_editor, "metering.MarketAccount").create(pk=1)


def seed_directories(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    now = django.utils.timezone.now()
    heads = stored_rows(apps, schema_editor, "metering.DirectoryHead")
    for scope in ("realtime", "settlement"):
        heads.create(scope=scope, updated_at=now)


class Migration(migrations.Migration):
    initial = True

    dependencies: ClassVar = [
        ("plants", "0001_initial"),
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
            name="DirectoryContent",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "scope",
                    models.CharField(
                        choices=[("realtime", "Realtime"), ("settlement", "Settlement")],
                        max_length=10,
                    ),
                ),
                ("content_sha256", models.CharField(max_length=64)),
                ("entry_count", models.PositiveIntegerField()),
                ("keyed_entry_count", models.PositiveIntegerField()),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(("scope__in", ["realtime", "settlement"])),
                        name="directorycontent_scope_chk",
                    ),
                    models.UniqueConstraint(
                        fields=("scope", "content_sha256"), name="directorycontent_scope_sha_uniq"
                    ),
                    models.UniqueConstraint(
                        fields=("id", "scope"), name="directorycontent_id_scope_uniq"
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("content_sha256__regex", "^[0-9a-f]{64}$")),
                        name="directorycontent_sha_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("entry_count__gte", 1),
                            ("keyed_entry_count__gte", 1),
                            ("keyed_entry_count__lte", models.F("entry_count")),
                        ),
                        name="directorycontent_counts_chk",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="DirectoryEdition",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "scope",
                    models.CharField(
                        choices=[("realtime", "Realtime"), ("settlement", "Settlement")],
                        max_length=10,
                    ),
                ),
                ("acquired_at", models.DateTimeField()),
                ("published_at", models.DateTimeField()),
                ("content_changed", models.BooleanField()),
                (
                    "content",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="metering.directorycontent"
                    ),
                ),
                (
                    "previous_edition",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to="metering.directoryedition",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="DirectoryEntry",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "scope",
                    models.CharField(
                        choices=[("realtime", "Realtime"), ("settlement", "Settlement")],
                        max_length=10,
                    ),
                ),
                ("provider_plant_id", models.PositiveBigIntegerField()),
                ("eic", models.CharField(blank=True, default="", max_length=100)),
                ("match_eic", models.CharField(blank=True, default="", max_length=100)),
                ("name", models.CharField(blank=True, default="", max_length=300)),
                ("short_name", models.CharField(max_length=300)),
                (
                    "content",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="metering.directorycontent"
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="DirectoryHead",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "scope",
                    models.CharField(
                        choices=[("realtime", "Realtime"), ("settlement", "Settlement")],
                        max_length=10,
                    ),
                ),
                ("updated_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "current_edition",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to="metering.directoryedition",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="DirectoryNameNotice",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "scope",
                    models.CharField(
                        choices=[("realtime", "Realtime"), ("settlement", "Settlement")],
                        max_length=10,
                    ),
                ),
                ("provider_plant_id", models.PositiveBigIntegerField()),
                ("eic", models.CharField(blank=True, default="", max_length=100)),
                ("previous_name", models.CharField(max_length=300)),
                ("new_name", models.CharField(max_length=300)),
                ("recorded_at", models.DateTimeField()),
                (
                    "edition",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="metering.directoryedition"
                    ),
                ),
                (
                    "previous_edition",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="metering.directoryedition",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="DirectoryRefresh",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "scope",
                    models.CharField(
                        choices=[("realtime", "Realtime"), ("settlement", "Settlement")],
                        max_length=10,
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
                        ],
                        default="pending",
                        max_length=10,
                    ),
                ),
                ("requested_at", models.DateTimeField()),
                ("available_at", models.DateTimeField()),
                ("attempts", models.PositiveSmallIntegerField(default=0)),
                ("lease_token", models.UUIDField(null=True)),
                ("lease_expires_at", models.DateTimeField(null=True)),
                ("finished_at", models.DateTimeField(null=True)),
                (
                    "last_error",
                    models.CharField(
                        blank=True,
                        choices=[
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
                            ("realtime_directory", "Realtime directory"),
                            ("settlement_directory", "Settlement directory"),
                            ("realtime_generation", "Realtime generation"),
                            ("settlement_injection", "Settlement injection"),
                            ("day_ahead_price", "Day-ahead price"),
                        ],
                        default="",
                        max_length=20,
                    ),
                ),
                ("last_call_status", models.CharField(blank=True, default="", max_length=12)),
                (
                    "published_edition",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to="metering.directoryedition",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="EpiasConnection",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("provider_plant_id", models.PositiveBigIntegerField()),
                ("settlement_plant_id", models.PositiveBigIntegerField(null=True)),
                ("settlement_candidates", models.JSONField(default=list)),
                ("settlement_checked_at", models.DateTimeField(null=True)),
                ("eic", models.CharField(max_length=100)),
                ("name", models.CharField(max_length=300)),
                ("enabled", models.BooleanField(default=True)),
                ("revision", models.PositiveIntegerField(default=1)),
                ("reconnect_required", models.BooleanField(default=False)),
                (
                    "disconnect_cause",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("plant_code_changed", "Plant code changed"),
                            ("code_removed", "Plant code removed"),
                            ("operator", "Disconnected by hand"),
                            ("bin", "Plant moved to recycle bin"),
                        ],
                        max_length=24,
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "connected_by",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "disconnected_by",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "plant",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.PROTECT, to="plants.plant"
                    ),
                ),
                (
                    "realtime_edition",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="metering.directoryedition",
                    ),
                ),
                (
                    "settlement_edition",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="metering.directoryedition",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="EpiasCollectionJob",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("background", models.BooleanField(default=False)),
                ("dispatched_at", models.DateTimeField(null=True)),
                ("connection_revision", models.PositiveIntegerField()),
                ("provider_plant", models.JSONField()),
                ("target_date", models.DateField()),
                ("period_end_day", models.DateField(null=True)),
                (
                    "source_kind",
                    models.CharField(
                        choices=[
                            ("realtime_generation", "Real-time generation"),
                            ("settlement_injection", "Settlement injection"),
                        ],
                        default="realtime_generation",
                        max_length=30,
                    ),
                ),
                ("scheduled_for", models.DateTimeField()),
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
                ("lease_token", models.UUIDField(null=True)),
                ("lease_expires_at", models.DateTimeField(null=True)),
                ("attempts", models.PositiveSmallIntegerField(default=0)),
                ("available_at", models.DateTimeField()),
                ("retry_until", models.DateTimeField(null=True)),
                (
                    "last_error",
                    models.CharField(
                        blank=True,
                        choices=[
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
                            ("realtime_directory", "Realtime directory"),
                            ("settlement_directory", "Settlement directory"),
                            ("realtime_generation", "Realtime generation"),
                            ("settlement_injection", "Settlement injection"),
                            ("day_ahead_price", "Day-ahead price"),
                        ],
                        default="",
                        max_length=20,
                    ),
                ),
                ("last_call_status", models.CharField(blank=True, default="", max_length=12)),
                ("attempt_ended_at", models.DateTimeField(null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "configuration",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="plants.plantconfiguration"
                    ),
                ),
                (
                    "plant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="plants.plant"
                    ),
                ),
                (
                    "connection",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="metering.epiasconnection"
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="EpiasConnectionRevision",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("revision", models.PositiveIntegerField()),
                ("provider_plant_id", models.PositiveBigIntegerField()),
                ("eic", models.CharField(max_length=100)),
                ("connected_at", models.DateTimeField()),
                ("meter_period_start", models.PositiveIntegerField()),
                ("code_run_start", models.PositiveIntegerField()),
                (
                    "connection",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="metering.epiasconnection"
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="EpiasMeterEvidence",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "entry_kind",
                    models.CharField(
                        choices=[("opening", "Opening"), ("update", "Update")], max_length=16
                    ),
                ),
                (
                    "source",
                    models.CharField(
                        choices=[
                            ("migration_seed", "Migration Seed"),
                            ("activation", "Activation"),
                            ("reconnect", "Reconnect"),
                            ("scheduled_settlement", "Scheduled Settlement"),
                            ("contradiction_resolution", "Contradiction Resolution"),
                        ],
                        max_length=32,
                    ),
                ),
                (
                    "outcome",
                    models.CharField(
                        choices=[
                            ("unknown", "Unknown"),
                            ("established", "Established"),
                            ("absent", "Absent"),
                            ("ambiguous", "Ambiguous"),
                            ("contradicted", "Contradicted"),
                        ],
                        max_length=16,
                    ),
                ),
                ("settlement_plant_id", models.PositiveBigIntegerField(null=True)),
                ("settlement_candidates", models.JSONField(default=list)),
                (
                    "local_replacement_reason",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("realtime_changed", "Realtime Changed"),
                            ("settlement_changed", "Settlement Changed"),
                            ("eic_changed", "Eic Changed"),
                        ],
                        max_length=24,
                    ),
                ),
                ("observed_at", models.DateTimeField()),
                ("effective_at", models.DateTimeField()),
                ("known_at", models.DateTimeField()),
                (
                    "connection",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="metering.epiasconnection"
                    ),
                ),
                (
                    "connection_revision",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        to="metering.epiasconnectionrevision",
                    ),
                ),
                (
                    "operator",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "resolves",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="resolved_by",
                        to="metering.epiasmeterevidence",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="MarketAccount",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("kind", models.CharField(blank=True, default="", max_length=32)),
                ("work_id", models.PositiveBigIntegerField(null=True)),
                ("reserved_until", models.DateTimeField(null=True)),
                ("lease_token", models.UUIDField(null=True)),
                ("lease_expires_at", models.DateTimeField(null=True)),
                ("provider_pause_until", models.DateTimeField(null=True)),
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
                            ("realtime_directory", "Realtime directory"),
                            ("settlement_directory", "Settlement directory"),
                            ("realtime_generation", "Realtime generation"),
                            ("settlement_injection", "Settlement injection"),
                            ("day_ahead_price", "Day-ahead price"),
                        ],
                        default="",
                        max_length=20,
                    ),
                ),
                ("last_call_status", models.CharField(blank=True, default="", max_length=12)),
            ],
            options={
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(("pk", 1)), name="marketaccount_singleton_chk"
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(
                                ("lease_expires_at__isnull", True), ("lease_token__isnull", True)
                            ),
                            models.Q(
                                ("lease_expires_at__isnull", False), ("lease_token__isnull", False)
                            ),
                            _connector="OR",
                        ),
                        name="marketaccount_paired_lease_chk",
                    ),
                    models.CheckConstraint(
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
                                    "realtime_directory",
                                    "settlement_directory",
                                    "realtime_generation",
                                    "settlement_injection",
                                    "day_ahead_price",
                                ],
                            )
                        ),
                        name="marketaccount_last_call_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            (
                                "last_call_status__regex",
                                "^([1-9][0-9]{2}|timeout|network|too_large|slow_body)?$",
                            )
                        ),
                        name="marketaccount_last_call_status_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(("last_call", ""), ("last_call_status", "")),
                            models.Q(
                                models.Q(("last_call", ""), _negated=True),
                                models.Q(("last_call_status", ""), _negated=True),
                            ),
                            _connector="OR",
                        ),
                        name="marketaccount_last_call_pair_chk",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="MarketDispatchCleanup",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "kind",
                    models.CharField(
                        choices=[
                            ("collect_first_kgup", "Plan"),
                            ("collect_official_publication", "Publication"),
                            ("discover_first_kgup", "Discovery"),
                        ],
                        max_length=32,
                    ),
                ),
                ("work_id", models.PositiveBigIntegerField()),
                ("dispatched_at", models.DateTimeField()),
            ],
            options={
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(
                            (
                                "kind__in",
                                [
                                    "collect_first_kgup",
                                    "collect_official_publication",
                                    "discover_first_kgup",
                                ],
                            )
                        ),
                        name="marketdispatchcleanup_kind_chk",
                    ),
                    models.UniqueConstraint(
                        fields=("kind", "work_id", "dispatched_at"),
                        name="marketdispatchcleanup_key_uniq",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="MarketPrice",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "series",
                    models.CharField(choices=[("day_ahead", "Day-ahead price")], max_length=16),
                ),
                ("starts_at", models.DateTimeField()),
                ("publication", models.PositiveSmallIntegerField()),
                ("price", models.DecimalField(decimal_places=6, max_digits=12)),
                ("first_seen_at", models.DateTimeField()),
            ],
            options={
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(("series__in", ["day_ahead"])),
                        name="marketprice_series_chk",
                    ),
                    models.UniqueConstraint(
                        fields=("series", "starts_at", "publication"),
                        name="marketprice_publication_uniq",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("publication__gte", 1)),
                        name="marketprice_publication_chk",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="MarketPriceFeed",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "series",
                    models.CharField(choices=[("day_ahead", "Day-ahead price")], max_length=16),
                ),
                ("available_at", models.DateTimeField()),
                ("answered_at", models.DateTimeField(null=True)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(("series__in", ["day_ahead"])),
                        name="marketpricefeed_series_chk",
                    ),
                    models.UniqueConstraint(fields=("series",), name="marketpricefeed_series_uniq"),
                ],
            },
        ),
        migrations.CreateModel(
            name="MeterCollection",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("provider", models.CharField(default="epias", max_length=32)),
                (
                    "source_kind",
                    models.CharField(
                        choices=[
                            ("realtime_generation", "Real-time generation"),
                            ("settlement_injection", "Settlement injection"),
                        ],
                        max_length=30,
                    ),
                ),
                ("timezone_name", models.CharField(default="Europe/Istanbul", max_length=64)),
                ("eic", models.CharField(max_length=100)),
                ("provider_plant_id", models.PositiveBigIntegerField()),
                ("public_scope_key", models.CharField(blank=True, max_length=64)),
                (
                    "contract_version",
                    models.CharField(default="hour-start-istanbul-v1", max_length=40),
                ),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("active", "Active"),
                            ("stopped", "Stopped"),
                            ("blocked_directory", "Blocked Directory"),
                        ],
                        default="active",
                        max_length=24,
                    ),
                ),
                ("block_reason", models.CharField(blank=True, max_length=32)),
                ("state_version", models.PositiveIntegerField(default=1)),
                ("opened_at", models.DateTimeField()),
                ("stopped_at", models.DateTimeField(null=True)),
                ("stopped_reason", models.CharField(blank=True, max_length=500)),
                ("last_served_at", models.DateTimeField(null=True)),
            ],
            options={
                "indexes": [
                    models.Index(
                        fields=["status", "last_served_at", "id"], name="metercollection_active_idx"
                    )
                ],
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(
                            ("source_kind__in", ["realtime_generation", "settlement_injection"])
                        ),
                        name="metercollection_source_kind_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("status__in", ["active", "stopped", "blocked_directory"])
                        ),
                        name="metercollection_status_chk",
                    ),
                    models.UniqueConstraint(
                        fields=(
                            "provider",
                            "source_kind",
                            "timezone_name",
                            "eic",
                            "provider_plant_id",
                            "public_scope_key",
                            "contract_version",
                        ),
                        name="metercollection_identity_uniq",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("eic__regex", "^[A-Z0-9-]{16}$"),
                            ("provider", "epias"),
                            ("provider_plant_id__gte", 1),
                            ("timezone_name", "Europe/Istanbul"),
                            models.Q(("contract_version", ""), _negated=True),
                        ),
                        name="metercollection_identity_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(
                                ("status", "stopped"),
                                ("stopped_at__isnull", False),
                                ("stopped_reason__regex", "\\S"),
                            ),
                            models.Q(
                                models.Q(("status", "stopped"), _negated=True),
                                ("stopped_at__isnull", True),
                                ("stopped_reason", ""),
                            ),
                            _connector="OR",
                        ),
                        name="metercollection_stopped_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(
                                (
                                    "block_reason__in",
                                    [
                                        "directory_omitted",
                                        "directory_ambiguous",
                                        "directory_contradiction",
                                    ],
                                ),
                                ("status", "blocked_directory"),
                            ),
                            models.Q(
                                models.Q(("status", "blocked_directory"), _negated=True),
                                ("block_reason", ""),
                            ),
                            _connector="OR",
                        ),
                        name="metercollection_blocked_chk",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="MeterEdition",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "provider",
                    models.CharField(choices=[("epias", "Epias")], default="epias", max_length=16),
                ),
                (
                    "product",
                    models.CharField(
                        choices=[
                            ("realtime_generation", "Real-time generation"),
                            ("settlement_injection", "Settlement injection"),
                        ],
                        max_length=30,
                    ),
                ),
                ("market_zone", models.CharField(max_length=64)),
                ("provider_identifier", models.BigIntegerField()),
                ("wire_start_day", models.DateField()),
                ("wire_end_day", models.DateField()),
                ("period_start", models.DateTimeField()),
                ("period_end", models.DateTimeField()),
                ("normalization_contract", models.CharField(max_length=40)),
                ("edition_key", models.CharField(max_length=160)),
                ("supplied_revision", models.CharField(blank=True, default="", max_length=150)),
                ("content_sha256", models.CharField(max_length=64)),
                (
                    "energy_unit",
                    models.CharField(choices=[("MWh", "Mwh")], default="MWh", max_length=8),
                ),
                ("readings", models.JSONField()),
                ("raw_items", models.JSONField()),
                ("expected_hours", models.PositiveIntegerField()),
                ("reported_hours", models.PositiveIntegerField()),
                ("period_complete", models.BooleanField()),
                ("day_completeness", models.JSONField()),
                ("first_acquired_at", models.DateTimeField()),
            ],
            options={
                "indexes": [
                    models.Index(
                        fields=[
                            "provider",
                            "product",
                            "market_zone",
                            "provider_identifier",
                            "period_start",
                            "period_end",
                        ],
                        name="meteredition_period_idx",
                    )
                ],
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(("provider__in", ["epias"])),
                        name="meteredition_provider_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("product__in", ["realtime_generation", "settlement_injection"])
                        ),
                        name="meteredition_product_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("period_end__gt", models.F("period_start")),
                            ("provider_identifier__gt", 0),
                            ("wire_end_day__gte", models.F("wire_start_day")),
                            models.Q(("market_zone", ""), _negated=True),
                            models.Q(("normalization_contract", ""), _negated=True),
                            models.Q(
                                ("product", "settlement_injection"),
                                ("wire_end_day", models.F("wire_start_day")),
                                _connector="OR",
                            ),
                        ),
                        name="meteredition_period_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("energy_unit__in", ["MWh"])),
                        name="meteredition_energy_unit_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("content_sha256__regex", "^[0-9a-f]{64}$"),
                            models.Q(
                                models.Q(
                                    (
                                        "edition_key",
                                        django.db.models.functions.text.Concat(
                                            models.Value("content:"), "content_sha256"
                                        ),
                                    ),
                                    ("supplied_revision", ""),
                                ),
                                models.Q(
                                    models.Q(("supplied_revision", ""), _negated=True),
                                    (
                                        "edition_key",
                                        django.db.models.functions.text.Concat(
                                            models.Value("supplied:"), "supplied_revision"
                                        ),
                                    ),
                                ),
                                _connector="OR",
                            ),
                        ),
                        name="meteredition_key_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("expected_hours__gt", 0),
                            ("reported_hours__lte", models.F("expected_hours")),
                            models.Q(
                                ("period_complete", False),
                                ("reported_hours", models.F("expected_hours")),
                                _connector="OR",
                            ),
                        ),
                        name="meteredition_coverage_chk",
                    ),
                    models.UniqueConstraint(
                        fields=(
                            "provider",
                            "product",
                            "market_zone",
                            "provider_identifier",
                            "period_start",
                            "period_end",
                            "normalization_contract",
                            "edition_key",
                        ),
                        name="meteredition_natural_key_uniq",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="MeterPublication",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("available_at", models.DateTimeField()),
                (
                    "edition",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="publication",
                        to="metering.meteredition",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="EpiasSnapshot",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("attempt", models.PositiveSmallIntegerField()),
                ("target_date", models.DateField()),
                (
                    "source_kind",
                    models.CharField(
                        choices=[
                            ("realtime_generation", "Real-time generation"),
                            ("settlement_injection", "Settlement injection"),
                        ],
                        default="realtime_generation",
                        max_length=30,
                    ),
                ),
                ("provider_plant", models.JSONField(default=dict)),
                ("endpoint", models.URLField(default="")),
                (
                    "normalization_policy",
                    models.CharField(default="hour-start-istanbul-v1", max_length=40),
                ),
                ("collected_at", models.DateTimeField()),
                ("available_at", models.DateTimeField()),
                ("raw_payload", models.JSONField()),
                ("readings", models.JSONField()),
                ("content_sha256", models.CharField(max_length=64)),
                ("complete", models.BooleanField(default=False)),
                (
                    "configuration",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="plants.plantconfiguration"
                    ),
                ),
                (
                    "connection",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="metering.epiasconnection"
                    ),
                ),
                (
                    "job",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        to="metering.epiascollectionjob",
                    ),
                ),
                (
                    "meter_publication",
                    models.ForeignKey(
                        db_index=False,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to="metering.meterpublication",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="MeterReceipt",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "outcome",
                    models.CharField(
                        choices=[
                            ("admitted", "Admitted"),
                            ("quarantined_conflict", "Conflict"),
                            ("quarantined_destructive", "Destructive"),
                            ("invalid_response", "Invalid"),
                            ("interrupted", "Interrupted"),
                            ("rate_limited", "Rate Limited"),
                            ("credentials_failed", "Credentials"),
                            ("transport_failed", "Transport"),
                        ],
                        max_length=32,
                    ),
                ),
                ("acquired_at", models.DateTimeField()),
                ("recorded_at", models.DateTimeField()),
                ("http_status", models.PositiveSmallIntegerField(null=True)),
                (
                    "call_name",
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
                            ("realtime_directory", "Realtime directory"),
                            ("settlement_directory", "Settlement directory"),
                            ("realtime_generation", "Realtime generation"),
                            ("settlement_injection", "Settlement injection"),
                            ("day_ahead_price", "Day-ahead price"),
                        ],
                        default="",
                        max_length=20,
                    ),
                ),
                ("call_status", models.CharField(blank=True, default="", max_length=12)),
                ("retryable", models.BooleanField(default=False)),
                ("error_code", models.CharField(blank=True, default="", max_length=64)),
                ("retry_after_seconds", models.PositiveBigIntegerField(null=True)),
                ("pages", models.JSONField(default=list)),
                ("page_count", models.PositiveIntegerField(default=0)),
                ("total_bytes", models.PositiveBigIntegerField(default=0)),
                ("received_item_count", models.PositiveIntegerField(default=0)),
                ("pages_sha256", models.CharField(blank=True, default="", max_length=64)),
                ("supplied_revision", models.CharField(blank=True, default="", max_length=150)),
                (
                    "candidate_content_sha256",
                    models.CharField(blank=True, default="", max_length=64),
                ),
                ("candidate_readings", models.JSONField(null=True)),
                ("candidate_raw_items", models.JSONField(null=True)),
                ("quarantine_reason", models.CharField(blank=True, default="", max_length=64)),
                (
                    "conflicting_edition",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="metering.meteredition",
                    ),
                ),
                (
                    "edition",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="receipts",
                        to="metering.meteredition",
                    ),
                ),
            ],
        ),
        migrations.AddField(
            model_name="meterpublication",
            name="receipt",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT, to="metering.meterreceipt"
            ),
        ),
        migrations.CreateModel(
            name="MeterPeriod",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("period_start", models.DateField()),
                ("period_end", models.DateField()),
                (
                    "coverage_state",
                    models.CharField(
                        choices=[
                            ("unknown", "Unknown"),
                            ("complete", "Complete"),
                            ("partial", "Partial"),
                            ("empty", "Empty"),
                            ("withdrawn", "Withdrawn"),
                            ("unresolved_conflict", "Conflict"),
                        ],
                        default="unknown",
                        max_length=24,
                    ),
                ),
                ("missing_hours", models.PositiveSmallIntegerField(default=0)),
                ("latest_complete_at", models.DateTimeField(null=True)),
                ("latest_checked_at", models.DateTimeField(null=True)),
                ("repair_nights_used", models.PositiveSmallIntegerField(default=0)),
                ("last_repair_night", models.DateField(null=True)),
                ("repair_exhausted_at", models.DateTimeField(null=True)),
                ("next_generation", models.PositiveIntegerField(default=1)),
                (
                    "collection",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="metering.metercollection"
                    ),
                ),
                (
                    "latest_receipt",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="metering.meterreceipt",
                    ),
                ),
            ],
        ),
        migrations.AddField(
            model_name="epiascollectionjob",
            name="receipt",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="metering.meterreceipt",
            ),
        ),
        migrations.CreateModel(
            name="MeterRequest",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "provider",
                    models.CharField(choices=[("epias", "Epias")], default="epias", max_length=16),
                ),
                (
                    "product",
                    models.CharField(
                        choices=[
                            ("realtime_generation", "Real-time generation"),
                            ("settlement_injection", "Settlement injection"),
                        ],
                        max_length=30,
                    ),
                ),
                ("market_zone", models.CharField(max_length=64)),
                ("provider_identifier", models.BigIntegerField()),
                ("wire_start_day", models.DateField()),
                ("wire_end_day", models.DateField()),
                ("period_start", models.DateTimeField()),
                ("period_end", models.DateTimeField()),
                ("normalization_contract", models.CharField(max_length=40)),
                ("request_uuid", models.UUIDField(unique=True)),
                ("endpoint", models.URLField()),
                ("eic", models.CharField(blank=True, default="", max_length=100)),
                ("directory_matched_at", models.DateTimeField(null=True)),
                ("directory_edition_ref", models.CharField(blank=True, default="", max_length=160)),
                ("requested_at", models.DateTimeField()),
            ],
            options={
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(("provider__in", ["epias"])),
                        name="meterrequest_provider_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("product__in", ["realtime_generation", "settlement_injection"])
                        ),
                        name="meterrequest_product_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("period_end__gt", models.F("period_start")),
                            ("provider_identifier__gt", 0),
                            ("wire_end_day__gte", models.F("wire_start_day")),
                            models.Q(("market_zone", ""), _negated=True),
                            models.Q(("normalization_contract", ""), _negated=True),
                            models.Q(
                                ("product", "settlement_injection"),
                                ("wire_end_day", models.F("wire_start_day")),
                                _connector="OR",
                            ),
                        ),
                        name="meterrequest_period_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(("endpoint", ""), _negated=True),
                            models.Q(
                                models.Q(
                                    ("directory_edition_ref", ""),
                                    ("directory_matched_at__isnull", True),
                                    ("eic", ""),
                                ),
                                models.Q(
                                    models.Q(("eic", ""), _negated=True),
                                    ("directory_matched_at__isnull", False),
                                ),
                                _connector="OR",
                            ),
                        ),
                        name="meterrequest_identity_chk",
                    ),
                ],
            },
        ),
        migrations.AddField(
            model_name="meterreceipt",
            name="request",
            field=models.OneToOneField(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="receipt",
                to="metering.meterrequest",
            ),
        ),
        migrations.AddField(
            model_name="epiascollectionjob",
            name="active_meter_request",
            field=models.ForeignKey(
                db_index=False,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                to="metering.meterrequest",
            ),
        ),
        migrations.CreateModel(
            name="MeterRequirement",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("check_key", models.CharField(max_length=64)),
                (
                    "reason",
                    models.CharField(
                        choices=[
                            ("initial", "Initial"),
                            ("reopen", "Reopen"),
                            ("nightly", "Nightly"),
                            ("repair", "Repair"),
                            ("publication_recheck", "Publication"),
                            ("withdrawal_recheck", "Withdrawal"),
                            ("incident_recheck", "Incident"),
                        ],
                        max_length=24,
                    ),
                ),
                ("background", models.BooleanField(default=False)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("pending", "Pending"),
                            ("running", "Running"),
                            ("completed", "Complete"),
                            ("completed_partial", "Partial"),
                            ("completed_empty", "Empty"),
                            ("failed", "Failed"),
                            ("superseded", "Superseded"),
                        ],
                        default="pending",
                        max_length=24,
                    ),
                ),
                ("scheduled_for", models.DateTimeField()),
                ("available_at", models.DateTimeField()),
                ("retry_until", models.DateTimeField(null=True)),
                ("dispatched_at", models.DateTimeField(null=True)),
                ("provider_pause_until", models.DateTimeField(null=True)),
                ("attempts", models.PositiveSmallIntegerField(default=0)),
                ("publication_checks", models.PositiveSmallIntegerField(default=0)),
                ("generation", models.PositiveIntegerField(default=0)),
                ("lease_token", models.UUIDField(null=True)),
                ("lease_expires_at", models.DateTimeField(null=True)),
                (
                    "last_error",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("ok_complete", "Complete"),
                            ("ok_partial", "Partial"),
                            ("ok_empty", "Empty"),
                            ("page_received", "Page"),
                            ("signed_in", "Signed In"),
                            ("rate_limited", "Rate Limited"),
                            ("credentials_missing", "Missing"),
                            ("credentials_rejected", "Rejected"),
                            ("retry_window_expired", "Deadline"),
                            ("timeout", "Timeout"),
                            ("network", "Network"),
                            ("slow_body", "Slow Body"),
                            ("http_5xx", "Server"),
                            ("http_4xx", "Client"),
                            ("invalid_pagination", "Pagination"),
                            ("response_changed", "Changed"),
                            ("identity_mismatch", "Mismatch"),
                            ("response_too_large", "Too Large"),
                            ("unsafe_response", "Unsafe"),
                        ],
                        max_length=40,
                    ),
                ),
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
                            ("realtime_directory", "Realtime directory"),
                            ("settlement_directory", "Settlement directory"),
                            ("realtime_generation", "Realtime generation"),
                            ("settlement_injection", "Settlement injection"),
                            ("day_ahead_price", "Day-ahead price"),
                        ],
                        max_length=20,
                    ),
                ),
                ("last_call_status", models.CharField(blank=True, max_length=12)),
                ("attempt_ended_at", models.DateTimeField(null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "active_meter_request",
                    models.ForeignKey(
                        db_index=False,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="metering.meterrequest",
                    ),
                ),
                (
                    "period",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="metering.meterperiod"
                    ),
                ),
                (
                    "receipt",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="metering.meterreceipt",
                    ),
                ),
            ],
        ),
        migrations.AddField(
            model_name="epiascollectionjob",
            name="requirement",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                to="metering.meterrequirement",
            ),
        ),
        migrations.CreateModel(
            name="MeterSend",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("sequence", models.PositiveIntegerField()),
                (
                    "call_kind",
                    models.CharField(
                        choices=[
                            ("sign_in", "Sign In"),
                            ("realtime_generation", "Realtime Generation"),
                            ("settlement_injection", "Settlement Injection"),
                        ],
                        max_length=30,
                    ),
                ),
                ("page_number", models.PositiveIntegerField(null=True)),
                ("page_size", models.PositiveIntegerField(null=True)),
                ("started_at", models.DateTimeField()),
                (
                    "request",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="metering.meterrequest"
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="MeterSubscription",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("meter_period_start", models.PositiveIntegerField()),
                (
                    "source_kind",
                    models.CharField(
                        choices=[
                            ("realtime_generation", "Real-time generation"),
                            ("settlement_injection", "Settlement injection"),
                        ],
                        max_length=30,
                    ),
                ),
                ("entry_market_day", models.DateField()),
                ("entry_floor_day", models.DateField()),
                ("entered_at", models.DateTimeField()),
                ("settlement_enriched_at", models.DateTimeField(null=True)),
                ("active", models.BooleanField(default=True)),
                (
                    "collection",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="metering.metercollection"
                    ),
                ),
                (
                    "connection",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="metering.epiasconnection"
                    ),
                ),
                (
                    "plant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="plants.plant"
                    ),
                ),
            ],
        ),
        migrations.AddField(
            model_name="epiascollectionjob",
            name="subscription",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                to="metering.metersubscription",
            ),
        ),
        migrations.CreateModel(
            name="MeterTransmission",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("token", models.UUIDField()),
                ("generation", models.PositiveIntegerField()),
                ("page_number", models.PositiveSmallIntegerField(default=1)),
                (
                    "call_kind",
                    models.CharField(
                        choices=[("data_page", "Page"), ("sign_in", "Sign In")],
                        default="data_page",
                        max_length=12,
                    ),
                ),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("reserved", "Reserved"),
                            ("armed", "Armed"),
                            ("settled", "Settled"),
                            ("expired_in_flight", "Expired"),
                            ("cancelled_unsent", "Cancelled"),
                            ("abandoned_unsent", "Abandoned"),
                        ],
                        default="reserved",
                        max_length=24,
                    ),
                ),
                ("reserved_at", models.DateTimeField()),
                ("armed_at", models.DateTimeField(null=True)),
                ("claim_expires_at", models.DateTimeField(null=True)),
                ("settled_at", models.DateTimeField(null=True)),
                ("expired_at", models.DateTimeField(null=True)),
                ("http_status", models.PositiveSmallIntegerField(null=True)),
                (
                    "outcome_code",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("ok_complete", "Complete"),
                            ("ok_partial", "Partial"),
                            ("ok_empty", "Empty"),
                            ("page_received", "Page"),
                            ("signed_in", "Signed In"),
                            ("rate_limited", "Rate Limited"),
                            ("credentials_missing", "Missing"),
                            ("credentials_rejected", "Rejected"),
                            ("retry_window_expired", "Deadline"),
                            ("timeout", "Timeout"),
                            ("network", "Network"),
                            ("slow_body", "Slow Body"),
                            ("http_5xx", "Server"),
                            ("http_4xx", "Client"),
                            ("invalid_pagination", "Pagination"),
                            ("response_changed", "Changed"),
                            ("identity_mismatch", "Mismatch"),
                            ("response_too_large", "Too Large"),
                            ("unsafe_response", "Unsafe"),
                        ],
                        max_length=32,
                    ),
                ),
                (
                    "requirement",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="metering.meterrequirement"
                    ),
                ),
                (
                    "stored_receipt",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="metering.meterreceipt",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="MeterIncident",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("required_edition", models.CharField(blank=True, max_length=64)),
                (
                    "fault_kind",
                    models.CharField(
                        choices=[
                            ("response_changed", "Changed"),
                            ("invalid_pagination", "Pagination"),
                            ("identity_mismatch", "Mismatch"),
                            ("response_too_large", "Too Large"),
                            ("unsafe_response", "Unsafe"),
                            ("repair_exhausted", "Exhausted"),
                            ("directory_omitted", "Omitted"),
                            ("directory_ambiguous", "Ambiguous"),
                            ("directory_contradiction", "Contradiction"),
                            ("withdrawal_conflict", "Withdrawal"),
                        ],
                        max_length=32,
                    ),
                ),
                ("opened_at", models.DateTimeField()),
                ("resolved_at", models.DateTimeField(null=True)),
                (
                    "collection",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="metering.metercollection"
                    ),
                ),
                (
                    "period",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to="metering.meterperiod",
                    ),
                ),
                (
                    "causal_transmission",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="metering.metertransmission",
                    ),
                ),
                (
                    "resolved_by_transmission",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="metering.metertransmission",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="MeterWithdrawal",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("starts_at", models.DateTimeField()),
                ("ends_at", models.DateTimeField()),
                ("notice_reference", models.CharField(max_length=256)),
                ("notice_sha256", models.CharField(max_length=64)),
                ("reason", models.CharField(max_length=512)),
                ("effective_at", models.DateTimeField()),
                (
                    "edition",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="withdrawals",
                        to="metering.meteredition",
                    ),
                ),
                (
                    "recorded_by",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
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
                (
                    "attempt",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="metering.officialattempt"
                    ),
                ),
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
                (
                    "attempt",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.PROTECT, to="metering.officialattempt"
                    ),
                ),
                (
                    "edition",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="metering.officialedition"
                    ),
                ),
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
                (
                    "result_edition",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="metering.officialedition",
                    ),
                ),
            ],
        ),
        migrations.AddField(
            model_name="officialattempt",
            name="request",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT, to="metering.officialrequest"
            ),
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
                (
                    "reopened_by",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "stopped_by",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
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
                (
                    "first_attempt",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="metering.officialattempt",
                    ),
                ),
                (
                    "last_attempt",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="metering.officialattempt",
                    ),
                ),
                (
                    "resolved_by_attempt",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="metering.officialattempt",
                    ),
                ),
                (
                    "resolved_by_edition",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to="metering.officialedition",
                    ),
                ),
                (
                    "resource",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to="metering.officialresource",
                    ),
                ),
            ],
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
        migrations.CreateModel(
            name="OfficialScheduleMapping",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("starts_on", models.DateField()),
                ("ends_before", models.DateField(null=True)),
                (
                    "measurement_basis",
                    models.CharField(
                        choices=[
                            ("net_export", "Energy delivered to the grid"),
                            ("ac_generation", "Inverter output"),
                        ],
                        max_length=16,
                        null=True,
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("revoked_at", models.DateTimeField(null=True)),
                (
                    "source",
                    models.CharField(
                        choices=[
                            ("manual", "Manually verified"),
                            ("epias_pms", "EPİAŞ plant catalog"),
                        ],
                        default="manual",
                        max_length=12,
                    ),
                ),
                ("plant_eic", models.CharField(max_length=16, null=True)),
                ("pms_plant_id", models.PositiveBigIntegerField(null=True)),
                ("catalogue_contradicted_on", models.DateField(null=True)),
                (
                    "configured_by",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "connection_revision",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="metering.epiasconnectionrevision",
                    ),
                ),
                (
                    "plant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="plants.plant"
                    ),
                ),
                (
                    "revoked_by",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "verified_revision",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="metering.epiasconnectionrevision",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="OfficialScheduleJob",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("target_date", models.DateField()),
                ("available_at", models.DateTimeField()),
                ("retry_until", models.DateTimeField(null=True)),
                ("dispatched_at", models.DateTimeField(null=True)),
                ("provider_pause_until", models.DateTimeField(db_index=True, null=True)),
                ("recheck_requested_at", models.DateTimeField(null=True)),
                ("lease_token", models.UUIDField(null=True)),
                ("lease_expires_at", models.DateTimeField(null=True)),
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
                (
                    "last_error",
                    models.CharField(
                        blank=True,
                        choices=[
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
                        db_default="",
                        default="",
                        max_length=20,
                    ),
                ),
                (
                    "last_call_status",
                    models.CharField(blank=True, db_default="", default="", max_length=12),
                ),
                ("attempts", models.PositiveSmallIntegerField(default=0)),
                ("automatic_returns", models.PositiveSmallIntegerField(default=0)),
                ("repair_requested", models.BooleanField(default=False)),
                ("capacity_refused_at", models.DateTimeField(null=True)),
                ("response_changed_at", models.DateTimeField(null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "capacity_refused_capacity",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="plants.plantcapacity",
                    ),
                ),
                (
                    "capacity_refused_configuration",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="plants.plantconfiguration",
                    ),
                ),
                (
                    "mapping",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="collection_jobs",
                        to="metering.officialschedulemapping",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="OfficialScheduleBasis",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("starts_on", models.DateField()),
                (
                    "measurement_basis",
                    models.CharField(
                        choices=[
                            ("net_export", "Energy delivered to the grid"),
                            ("ac_generation", "Inverter output"),
                        ],
                        max_length=16,
                    ),
                ),
                ("confirmed_at", models.DateTimeField()),
                (
                    "confirmed_by",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "mapping",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="basis_confirmations",
                        to="metering.officialschedulemapping",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="OfficialScheduleSnapshot",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("target_date", models.DateField()),
                ("retrieved_at", models.DateTimeField()),
                ("content_sha256", models.CharField(max_length=64)),
                ("unit_series", models.JSONField(default=list)),
                (
                    "mapping",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        to="metering.officialschedulemapping",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="OfficialScheduleHour",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("interval_start", models.DateTimeField()),
                ("planned_mwh", models.DecimalField(decimal_places=6, max_digits=15)),
                (
                    "snapshot",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        to="metering.officialschedulesnapshot",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="OfficialScheduleUnit",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("organization_id", models.PositiveBigIntegerField()),
                ("uevcb_id", models.PositiveBigIntegerField()),
                ("uevcb_eic", models.CharField(max_length=16)),
                ("name", models.CharField(blank=True, default="", max_length=300)),
                (
                    "mapping",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="units",
                        to="metering.officialschedulemapping",
                    ),
                ),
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
                (
                    "mapping",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="subscriptions",
                        to="metering.officialschedulemapping",
                    ),
                ),
                (
                    "resource",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="subscriptions",
                        to="metering.officialresource",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="PlantCodeProposal",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("eic", models.CharField(max_length=16)),
                ("proposed_at", models.DateTimeField(null=True)),
                (
                    "origin",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("workspace", "Workspace"),
                            ("support_visit", "Support visit"),
                            ("platform", "Platform"),
                            ("system", "System"),
                        ],
                        max_length=20,
                    ),
                ),
                ("accepted_at", models.DateTimeField(null=True)),
                (
                    "accepted_origin",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("workspace", "Workspace"),
                            ("support_visit", "Support visit"),
                            ("platform", "Platform"),
                            ("system", "System"),
                        ],
                        max_length=20,
                    ),
                ),
                ("accepted_version", models.CharField(blank=True, max_length=64)),
                ("accepted_receipt_digest", models.BinaryField(max_length=32, null=True)),
                ("offer_realtime_id", models.PositiveBigIntegerField(null=True)),
                ("offer_settlement_id", models.PositiveBigIntegerField(null=True)),
                ("offer_registered_name", models.CharField(blank=True, default="", max_length=300)),
                ("accepted_eic", models.CharField(blank=True, default="", max_length=16)),
                ("accepted_realtime_id", models.PositiveBigIntegerField(null=True)),
                ("accepted_settlement_id", models.PositiveBigIntegerField(null=True)),
                (
                    "accepted_registered_name",
                    models.CharField(blank=True, default="", max_length=300),
                ),
                ("operator_verified", models.BooleanField(default=False)),
                (
                    "resolution",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("connected", "Connected"),
                            ("withdrawn", "Withdrawn"),
                            ("replaced", "Replaced"),
                            ("superseded", "Superseded"),
                        ],
                        max_length=16,
                    ),
                ),
                ("connected_revision", models.PositiveIntegerField(null=True)),
                (
                    "outcome",
                    models.CharField(
                        choices=[
                            ("pending", "Pending"),
                            ("matched", "Matched"),
                            ("not_found", "Not found"),
                            ("ambiguous", "Ambiguous"),
                        ],
                        default="pending",
                        max_length=12,
                    ),
                ),
                ("provider_plant_id", models.PositiveBigIntegerField(null=True)),
                ("settlement_plant_id", models.PositiveBigIntegerField(null=True)),
                ("epias_name", models.CharField(blank=True, max_length=300)),
                ("candidates", models.JSONField(default=list)),
                ("available_at", models.DateTimeField()),
                ("requested_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("looked_up_at", models.DateTimeField(null=True)),
                ("retired_at", models.DateTimeField(null=True)),
                ("manual_only", models.BooleanField(default=False)),
                ("manual_error", models.CharField(blank=True, max_length=60)),
                ("manual_candidates", models.JSONField(default=list)),
                (
                    "accepted_by",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "plant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="plants.plant"
                    ),
                ),
                (
                    "proposed_by",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "realtime_edition",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="metering.directoryedition",
                    ),
                ),
                (
                    "restored_from",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="metering.plantcodeproposal",
                    ),
                ),
                (
                    "settlement_edition",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="metering.directoryedition",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="EicVerification",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "action",
                    models.CharField(
                        choices=[
                            ("connect", "Connect"),
                            ("reconnect", "Reconnect"),
                            ("resolve_contradiction", "Resolve contradiction"),
                        ],
                        max_length=24,
                    ),
                ),
                ("connection_revision", models.PositiveIntegerField(null=True)),
                ("expected_eic", models.CharField(max_length=16)),
                ("provider_plant_id", models.PositiveBigIntegerField()),
                ("settlement_plant_id", models.PositiveBigIntegerField(null=True)),
                ("requested_at", models.DateTimeField()),
                (
                    "operator",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, to=settings.AUTH_USER_MODEL
                    ),
                ),
                (
                    "contradiction",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="metering.epiasmeterevidence",
                    ),
                ),
                (
                    "lookup",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="verification",
                        to="metering.plantcodeproposal",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="ScheduleDiscoveryJob",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("available_at", models.DateTimeField()),
                ("dispatched_at", models.DateTimeField(null=True)),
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
                            ("realtime_directory", "Realtime directory"),
                            ("settlement_directory", "Settlement directory"),
                            ("realtime_generation", "Realtime generation"),
                            ("settlement_injection", "Settlement injection"),
                            ("day_ahead_price", "Day-ahead price"),
                        ],
                        default="",
                        max_length=20,
                    ),
                ),
                ("last_call_status", models.CharField(blank=True, default="", max_length=12)),
                ("provider_pause_until", models.DateTimeField(db_index=True, null=True)),
                ("lease_token", models.UUIDField(null=True)),
                ("lease_expires_at", models.DateTimeField(null=True)),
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
                (
                    "last_error",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("unmatched", "No verified market unit matched"),
                            ("ambiguous", "Multiple market units or organizations matched"),
                            ("mapping_changed", "The verified market unit mapping changed"),
                            ("provider_failure", "Market catalog request failed"),
                            ("credentials_unavailable", "EPİAŞ access unavailable"),
                            ("revoked", "A platform administrator removed this plan link"),
                        ],
                        default="",
                        max_length=24,
                    ),
                ),
                ("attempts", models.PositiveSmallIntegerField(default=0)),
                (
                    "connection_revision",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="official_schedule_discovery",
                        to="metering.epiasconnectionrevision",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="ScheduleKnowledge",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("sequence", models.PositiveBigIntegerField()),
                ("recorded_at", models.DateTimeField()),
                ("available_at", models.DateTimeField(null=True)),
                ("comparison_eic", models.CharField(max_length=16, null=True)),
                ("history_uncertain_before", models.DateTimeField(null=True)),
                (
                    "basis",
                    models.OneToOneField(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="knowledge",
                        to="metering.officialschedulebasis",
                    ),
                ),
                (
                    "configuration",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="plants.plantconfiguration",
                    ),
                ),
                (
                    "enabled_connection_revision",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="metering.epiasconnectionrevision",
                    ),
                ),
                (
                    "plant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="plants.plant"
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="ScheduleReceipt",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("target_date", models.DateField()),
                (
                    "completeness",
                    models.CharField(
                        choices=[("complete", "Complete"), ("incomplete", "Incomplete")],
                        max_length=12,
                    ),
                ),
                (
                    "outcome",
                    models.CharField(
                        choices=[
                            ("coherent", "Coherent"),
                            ("withheld", "Withheld"),
                            ("partial", "Partial"),
                        ],
                        max_length=12,
                    ),
                ),
                (
                    "proof_kind",
                    models.CharField(
                        choices=[
                            ("single_response", "Single Response"),
                            ("attested_edition", "Attested Edition"),
                            ("unproven", "Unproven"),
                        ],
                        max_length=20,
                    ),
                ),
                ("proof_edition", models.CharField(blank=True, default="", max_length=128)),
                ("retrieved_at", models.DateTimeField()),
                ("content_sha256", models.CharField(blank=True, default="", max_length=64)),
                ("unchanged", models.BooleanField(default=False)),
                ("recheck_requested_at", models.DateTimeField(null=True)),
                ("unit_evidence", models.JSONField(default=list)),
                (
                    "knowledge",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="receipts",
                        to="metering.scheduleknowledge",
                    ),
                ),
                (
                    "mapping",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="receipts",
                        to="metering.officialschedulemapping",
                    ),
                ),
                (
                    "snapshot",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="receipts",
                        to="metering.officialschedulesnapshot",
                    ),
                ),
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
                (
                    "edition",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="metering.officialedition"
                    ),
                ),
                (
                    "receipt",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="inputs",
                        to="metering.schedulereceipt",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="ScheduleState",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("ends_before", models.DateField(null=True)),
                ("revoked_at", models.DateTimeField(null=True)),
                ("vetoed", models.BooleanField(default=False)),
                ("catalogue_contradicted_on", models.DateField(null=True)),
                ("pms_plant_id", models.PositiveBigIntegerField(null=True)),
                ("verified_units", models.JSONField(default=list)),
                ("uncertain_before", models.DateTimeField(null=True)),
                (
                    "knowledge",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="mapping_states",
                        to="metering.scheduleknowledge",
                    ),
                ),
                (
                    "mapping",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="states",
                        to="metering.officialschedulemapping",
                    ),
                ),
                (
                    "verified_revision",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="metering.epiasconnectionrevision",
                    ),
                ),
            ],
        ),
        migrations.AddIndex(
            model_name="directoryedition",
            index=models.Index(
                fields=["scope", "-acquired_at", "-id"], name="directoryedition_scope_idx"
            ),
        ),
        migrations.AddConstraint(
            model_name="directoryedition",
            constraint=models.CheckConstraint(
                condition=models.Q(("scope__in", ["realtime", "settlement"])),
                name="directoryedition_scope_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="directoryedition",
            constraint=models.CheckConstraint(
                condition=models.Q(("previous_edition_id", models.F("id")), _negated=True),
                name="directoryedition_prev_diff_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="directoryedition",
            constraint=models.CheckConstraint(
                condition=models.Q(("acquired_at__lte", models.F("published_at"))),
                name="directoryedition_times_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="directoryentry",
            index=models.Index(
                condition=models.Q(("match_eic", ""), _negated=True),
                fields=["content", "match_eic"],
                name="directoryentry_eic_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="directoryentry",
            constraint=models.CheckConstraint(
                condition=models.Q(("scope__in", ["realtime", "settlement"])),
                name="directoryentry_scope_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="directoryentry",
            constraint=models.UniqueConstraint(
                fields=("content", "provider_plant_id"), name="directoryentry_content_plant_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="directoryentry",
            constraint=models.CheckConstraint(
                condition=models.Q(("provider_plant_id__gte", 1)),
                name="directoryentry_plant_id_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="directoryentry",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("short_name__regex", "\\S"),
                    models.Q(("scope", "realtime"), ("name__regex", "\\S"), _connector="OR"),
                ),
                name="directoryentry_names_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="directoryhead",
            constraint=models.CheckConstraint(
                condition=models.Q(("scope__in", ["realtime", "settlement"])),
                name="directoryhead_scope_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="directoryhead",
            constraint=models.UniqueConstraint(fields=("scope",), name="directoryhead_scope_uniq"),
        ),
        migrations.AddIndex(
            model_name="directorynamenotice",
            index=models.Index(
                fields=["scope", "provider_plant_id", "-recorded_at"],
                name="directorynamenotice_id_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="directorynamenotice",
            constraint=models.CheckConstraint(
                condition=models.Q(("scope__in", ["realtime", "settlement"])),
                name="directorynamenotice_scope_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="directorynamenotice",
            constraint=models.UniqueConstraint(
                fields=("edition", "provider_plant_id"), name="directorynamenotice_ed_plant_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="directorynamenotice",
            constraint=models.CheckConstraint(
                condition=models.Q(("provider_plant_id__gte", 1)),
                name="directorynamenotice_plant_id_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="directorynamenotice",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("previous_name", models.F("new_name")), _negated=True),
                    ("new_name__regex", "\\S"),
                    ("previous_name__regex", "\\S"),
                ),
                name="directorynamenotice_diff_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="directorynamenotice",
            constraint=models.CheckConstraint(
                condition=models.Q(("edition", models.F("previous_edition")), _negated=True),
                name="directorynamenotice_ed_diff_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="directoryrefresh",
            index=models.Index(
                condition=models.Q(("status__in", ("pending", "running"))),
                fields=["available_at", "id"],
                name="directoryrefresh_due_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="directoryrefresh",
            constraint=models.UniqueConstraint(
                condition=models.Q(("status__in", ("pending", "running"))),
                fields=("scope",),
                name="directoryrefresh_open_scope_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="directoryrefresh",
            constraint=models.CheckConstraint(
                condition=models.Q(("scope__in", ["realtime", "settlement"])),
                name="directoryrefresh_scope_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="directoryrefresh",
            constraint=models.CheckConstraint(
                condition=models.Q(("status__in", ["pending", "running", "succeeded", "failed"])),
                name="directoryrefresh_status_chk",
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
            model_name="directoryrefresh",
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
                name="directoryrefresh_lease_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="directoryrefresh",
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
                            "realtime_directory",
                            "settlement_directory",
                            "realtime_generation",
                            "settlement_injection",
                            "day_ahead_price",
                        ],
                    )
                ),
                name="directoryrefresh_last_call_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="directoryrefresh",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "last_call_status__regex",
                        "^([1-9][0-9]{2}|timeout|network|too_large|slow_body)?$",
                    )
                ),
                name="directoryrefresh_last_call_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="directoryrefresh",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("last_call", ""), ("last_call_status", "")),
                    models.Q(
                        models.Q(("last_call", ""), _negated=True),
                        models.Q(("last_call_status", ""), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="directoryrefresh_last_call_pair_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="directoryrefresh",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("finished_at__isnull", False),
                        ("last_error", ""),
                        ("published_edition__isnull", False),
                        ("status", "succeeded"),
                    ),
                    models.Q(
                        ("finished_at__isnull", False),
                        ("published_edition__isnull", True),
                        ("status", "failed"),
                        models.Q(("last_error", ""), _negated=True),
                    ),
                    models.Q(
                        ("finished_at__isnull", True),
                        ("published_edition__isnull", True),
                        ("status__in", ("pending", "running")),
                    ),
                    _connector="OR",
                ),
                name="directoryrefresh_terminal_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasconnection",
            constraint=models.UniqueConstraint(
                fields=("id", "plant"), name="epiasconnection_id_plant_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasconnection",
            constraint=models.CheckConstraint(
                condition=models.Q(("revision__gte", 1)), name="epiasconnection_revision_chk"
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasconnection",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "disconnect_cause__in",
                        ["", "plant_code_changed", "code_removed", "operator", "bin"],
                    )
                ),
                name="epiasconnection_disconnect_cause_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasconnection",
            constraint=models.CheckConstraint(
                condition=models.Q(("enabled", False), ("disconnect_cause", ""), _connector="OR"),
                name="epiasconnection_enabled_disconnect_cause_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasconnection",
            constraint=models.CheckConstraint(
                condition=models.Q(("eic__regex", "^[A-Z0-9-]{16}$")),
                name="epiasconnection_eic_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasconnectionrevision",
            constraint=models.UniqueConstraint(
                fields=("id", "connection"), name="epiasconnectionrevision_id_connection_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasconnectionrevision",
            constraint=models.UniqueConstraint(
                fields=("connection", "revision"),
                name="epiasconnectionrevision_connection_revision_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasconnectionrevision",
            constraint=models.CheckConstraint(
                condition=models.Q(("revision__gte", 1)),
                name="epiasconnectionrevision_revision_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasconnectionrevision",
            constraint=models.CheckConstraint(
                condition=models.Q(("provider_plant_id__gte", 1)),
                name="epiasconnectionrevision_provider_plant_id_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasconnectionrevision",
            constraint=models.CheckConstraint(
                condition=models.Q(("eic", ""), _negated=True),
                name="epiasconnectionrevision_eic_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasconnectionrevision",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("meter_period_start__gte", 1),
                    ("meter_period_start__lte", models.F("revision")),
                ),
                name="epiasconnectionrevision_meter_period_start_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasconnectionrevision",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("code_run_start__gte", 1),
                    ("code_run_start__lte", models.F("meter_period_start")),
                ),
                name="epiasconnectionrevision_code_run_start_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="epiasmeterevidence",
            index=models.Index(
                fields=["connection_revision", "known_at", "id"], name="epiasmeterevidence_rev_idx"
            ),
        ),
        migrations.AddIndex(
            model_name="epiasmeterevidence",
            index=models.Index(
                fields=["connection", "known_at", "id"], name="epiasmeterevidence_con_idx"
            ),
        ),
        migrations.AddIndex(
            model_name="epiasmeterevidence",
            index=models.Index(
                fields=["connection", "effective_at", "known_at", "id"],
                name="epiasmeterevidence_eff_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="epiasmeterevidence",
            index=models.Index(
                condition=models.Q(("outcome", "contradicted")),
                fields=["connection", "connection_revision", "id"],
                name="epiasmeterevidence_hld_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasmeterevidence",
            constraint=models.UniqueConstraint(
                fields=("id", "connection"), name="epiasmeterevidence_id_connection_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasmeterevidence",
            constraint=models.UniqueConstraint(
                condition=models.Q(("entry_kind", "opening")),
                fields=("connection_revision",),
                name="epiasmeterevidence_opening_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasmeterevidence",
            constraint=models.UniqueConstraint(
                condition=models.Q(("resolves__isnull", False)),
                fields=("resolves",),
                name="epiasmeterevidence_resolves_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasmeterevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(("entry_kind__in", ["opening", "update"])),
                name="epiasmeterevidence_entry_kind_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasmeterevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "source__in",
                        [
                            "migration_seed",
                            "activation",
                            "reconnect",
                            "scheduled_settlement",
                            "contradiction_resolution",
                        ],
                    )
                ),
                name="epiasmeterevidence_source_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasmeterevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "outcome__in",
                        ["unknown", "established", "absent", "ambiguous", "contradicted"],
                    )
                ),
                name="epiasmeterevidence_outcome_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasmeterevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "local_replacement_reason__in",
                        ["", "realtime_changed", "settlement_changed", "eic_changed"],
                    )
                ),
                name="epiasmeterevidence_local_replacement_reason_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasmeterevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("settlement_plant_id__isnull", True),
                    ("settlement_plant_id__gte", 1),
                    _connector="OR",
                ),
                name="epiasmeterevidence_settlement_id_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasmeterevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    django.db.models.lookups.Exact(
                        pyracast.db.JsonType("settlement_candidates"), "array"
                    ),
                    models.Q(
                        pyracast.db.JsonPathExists(
                            "settlement_candidates",
                            models.Value(
                                'strict $[*] ? (@.type() != "object" || @.directory != "settlement" || @.id.type() != "number" || @.id < 1 || @.name.type() != "string")'  # noqa: E501
                            ),
                        ),
                        _negated=True,
                    ),
                ),
                name="epiasmeterevidence_settlement_candidates_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasmeterevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("outcome", "established"),
                        ("settlement_candidates", []),
                        ("settlement_plant_id__isnull", False),
                    ),
                    models.Q(
                        ("outcome", "unknown"),
                        ("settlement_candidates", []),
                        ("settlement_plant_id__isnull", True),
                    ),
                    models.Q(("outcome", "absent"), ("settlement_candidates", [])),
                    models.Q(
                        ("outcome", "ambiguous"),
                        models.Q(("settlement_candidates", []), _negated=True),
                    ),
                    models.Q(
                        ("entry_kind", "update"),
                        ("outcome", "contradicted"),
                        ("settlement_plant_id__isnull", False),
                        models.Q(("settlement_candidates", []), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="epiasmeterevidence_outcome_shape_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasmeterevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("local_replacement_reason", ""),
                    models.Q(
                        ("entry_kind", "opening"),
                        models.Q(("source", "migration_seed"), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="epiasmeterevidence_replacement_opening_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasmeterevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("effective_at__lte", models.F("known_at")),
                    ("observed_at__lte", models.F("known_at")),
                ),
                name="epiasmeterevidence_times_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasmeterevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("resolves__isnull", True),
                    ("source", "contradiction_resolution"),
                    models.Q(("entry_kind", "opening"), ("source", "activation")),
                    _connector="OR",
                ),
                name="epiasmeterevidence_resolves_source_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="epiassnapshot",
            index=models.Index(fields=["meter_publication"], name="epiassnapshot_pub_idx"),
        ),
        migrations.AddIndex(
            model_name="epiassnapshot",
            index=models.Index(
                fields=["connection", "target_date", "available_at"],
                name="epiassnapshot_connection_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiassnapshot",
            constraint=models.UniqueConstraint(
                fields=("job", "attempt", "target_date"),
                name="epiassnapshot_job_attempt_target_date_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiassnapshot",
            constraint=models.CheckConstraint(
                condition=models.Q(("attempt__gte", 1)), name="epiassnapshot_attempt_chk"
            ),
        ),
        migrations.AddConstraint(
            model_name="epiassnapshot",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("source_kind__in", ["realtime_generation", "settlement_injection"])
                ),
                name="epiassnapshot_source_kind_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="meterperiod",
            index=models.Index(
                fields=["collection", "coverage_state", "period_start"],
                name="meterperiod_repair_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="meterperiod",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "coverage_state__in",
                        [
                            "unknown",
                            "complete",
                            "partial",
                            "empty",
                            "withdrawn",
                            "unresolved_conflict",
                        ],
                    )
                ),
                name="meterperiod_coverage_state_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="meterperiod",
            constraint=models.UniqueConstraint(
                fields=("collection", "period_start", "period_end"),
                name="meterperiod_collection_period_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="meterperiod",
            constraint=models.CheckConstraint(
                condition=models.Q(("period_end__gte", models.F("period_start"))),
                name="meterperiod_bounds_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="meterperiod",
            constraint=models.CheckConstraint(
                condition=models.Q(("repair_nights_used__lte", 3)), name="meterperiod_budget_chk"
            ),
        ),
        migrations.AddConstraint(
            model_name="meterreceipt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "outcome__in",
                        [
                            "admitted",
                            "quarantined_conflict",
                            "quarantined_destructive",
                            "invalid_response",
                            "interrupted",
                            "rate_limited",
                            "credentials_failed",
                            "transport_failed",
                        ],
                    )
                ),
                name="meterreceipt_outcome_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="meterreceipt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "call_name__in",
                        [
                            "",
                            "sign_in",
                            "plant_list",
                            "units_by_plant",
                            "units_by_org",
                            "organization_list",
                            "unit_check",
                            "plan",
                            "realtime_directory",
                            "settlement_directory",
                            "realtime_generation",
                            "settlement_injection",
                            "day_ahead_price",
                        ],
                    )
                ),
                name="meterreceipt_call_name_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="meterreceipt",
            constraint=models.UniqueConstraint(
                fields=("id", "edition"), name="meterreceipt_id_edition_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="meterreceipt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "call_status__regex",
                        "^([1-9][0-9]{2}|timeout|network|too_large|slow_body)?$",
                    ),
                    models.Q(
                        models.Q(("call_name", ""), ("call_status", "")),
                        models.Q(
                            models.Q(("call_status", ""), _negated=True),
                            models.Q(("call_name", ""), _negated=True),
                        ),
                        _connector="OR",
                    ),
                ),
                name="meterreceipt_call_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="meterreceipt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("edition__isnull", False), ("outcome", "admitted")),
                    models.Q(
                        models.Q(("outcome", "admitted"), _negated=True), ("edition__isnull", True)
                    ),
                    _connector="OR",
                ),
                name="meterreceipt_edition_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="meterreceipt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("candidate_content_sha256__regex", "^[0-9a-f]{64}$"),
                        ("candidate_raw_items__isnull", False),
                        ("candidate_readings__isnull", False),
                        ("conflicting_edition__isnull", False),
                        ("outcome__in", ("quarantined_conflict", "quarantined_destructive")),
                        models.Q(("quarantine_reason", ""), _negated=True),
                    ),
                    models.Q(
                        models.Q(
                            ("outcome__in", ("quarantined_conflict", "quarantined_destructive")),
                            _negated=True,
                        ),
                        ("candidate_content_sha256", ""),
                        ("candidate_raw_items__isnull", True),
                        ("candidate_readings__isnull", True),
                        ("conflicting_edition__isnull", True),
                        ("quarantine_reason", ""),
                    ),
                    _connector="OR",
                ),
                name="meterreceipt_candidate_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="meterrequirement",
            index=models.Index(
                condition=models.Q(("status__in", ("pending", "running"))),
                fields=["available_at", "id"],
                name="meterrequirement_due_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="meterrequirement",
            index=models.Index(
                condition=models.Q(("active_meter_request__isnull", False)),
                fields=["active_meter_request"],
                name="meterrequirement_req_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="meterrequirement",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "reason__in",
                        [
                            "initial",
                            "reopen",
                            "nightly",
                            "repair",
                            "publication_recheck",
                            "withdrawal_recheck",
                            "incident_recheck",
                        ],
                    )
                ),
                name="meterrequirement_reason_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="meterrequirement",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "status__in",
                        [
                            "pending",
                            "running",
                            "completed",
                            "completed_partial",
                            "completed_empty",
                            "failed",
                            "superseded",
                        ],
                    )
                ),
                name="meterrequirement_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="meterrequirement",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "last_error__in",
                        [
                            "",
                            "ok_complete",
                            "ok_partial",
                            "ok_empty",
                            "page_received",
                            "signed_in",
                            "rate_limited",
                            "credentials_missing",
                            "credentials_rejected",
                            "retry_window_expired",
                            "timeout",
                            "network",
                            "slow_body",
                            "http_5xx",
                            "http_4xx",
                            "invalid_pagination",
                            "response_changed",
                            "identity_mismatch",
                            "response_too_large",
                            "unsafe_response",
                        ],
                    )
                ),
                name="meterrequirement_last_error_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="meterrequirement",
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
                            "realtime_directory",
                            "settlement_directory",
                            "realtime_generation",
                            "settlement_injection",
                            "day_ahead_price",
                        ],
                    )
                ),
                name="meterrequirement_last_call_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="meterrequirement",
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
                name="meterrequirement_lease_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="meterrequirement",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("status", "running"), ("active_meter_request__isnull", True), _connector="OR"
                ),
                name="meterrequirement_active_req_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="meterrequirement",
            constraint=models.CheckConstraint(
                condition=models.Q(("check_key", ""), _negated=True),
                name="meterrequirement_key_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="meterrequirement",
            constraint=models.UniqueConstraint(
                fields=("period", "check_key"), name="meterrequirement_period_key_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="meterrequirement",
            constraint=models.UniqueConstraint(
                condition=models.Q(("status__in", ("pending", "running"))),
                fields=("period",),
                name="meterrequirement_one_open_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="metersend",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("call_kind__in", ["sign_in", "realtime_generation", "settlement_injection"])
                ),
                name="metersend_call_kind_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="metersend",
            constraint=models.UniqueConstraint(
                fields=("request", "sequence"), name="metersend_request_sequence_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="metersend",
            constraint=models.UniqueConstraint(
                condition=models.Q(("page_number__isnull", False)),
                fields=("request", "call_kind", "page_number"),
                name="metersend_request_page_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="metersend",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("sequence__gt", 0),
                    models.Q(
                        models.Q(
                            ("call_kind", "sign_in"),
                            ("page_number__isnull", True),
                            ("page_size__isnull", True),
                        ),
                        models.Q(
                            models.Q(("call_kind", "sign_in"), _negated=True),
                            ("page_number__gt", 0),
                            ("page_number__isnull", False),
                            models.Q(
                                ("page_size__isnull", True), ("page_size__gt", 0), _connector="OR"
                            ),
                        ),
                        _connector="OR",
                    ),
                ),
                name="metersend_page_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="metersubscription",
            index=models.Index(fields=["collection", "active"], name="metersubscription_col_idx"),
        ),
        migrations.AddConstraint(
            model_name="metersubscription",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("source_kind__in", ["realtime_generation", "settlement_injection"])
                ),
                name="metersubscription_source_kind_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="metersubscription",
            constraint=models.UniqueConstraint(
                fields=("connection", "meter_period_start", "source_kind"),
                name="metersubscription_conn_run_kind_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="metersubscription",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("entry_floor_day__lte", models.F("entry_market_day")),
                    ("meter_period_start__gte", 1),
                ),
                name="metersubscription_entry_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="epiascollectionjob",
            index=models.Index(
                fields=["status", "available_at"], name="epiascollectionjob_due_idx"
            ),
        ),
        migrations.AddIndex(
            model_name="epiascollectionjob",
            index=models.Index(
                condition=models.Q(("active_meter_request__isnull", False)),
                fields=["active_meter_request"],
                name="epiascollectionjob_req_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiascollectionjob",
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
                            "realtime_directory",
                            "settlement_directory",
                            "realtime_generation",
                            "settlement_injection",
                            "day_ahead_price",
                        ],
                    )
                ),
                name="epiascollectionjob_last_call_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiascollectionjob",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "last_call_status__regex",
                        "^([1-9][0-9]{2}|timeout|network|too_large|slow_body)?$",
                    )
                ),
                name="epiascollectionjob_last_call_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiascollectionjob",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("last_call", ""), ("last_call_status", "")),
                    models.Q(
                        models.Q(("last_call", ""), _negated=True),
                        models.Q(("last_call_status", ""), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="epiascollectionjob_last_call_pair_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiascollectionjob",
            constraint=models.UniqueConstraint(
                condition=models.Q(("requirement__isnull", False), ("subscription__isnull", False)),
                fields=("subscription", "connection_revision", "configuration", "requirement"),
                name="epiascollectionjob_projection_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiascollectionjob",
            constraint=models.UniqueConstraint(
                condition=models.Q(
                    ("receipt__isnull", False),
                    ("requirement__isnull", True),
                    ("subscription__isnull", False),
                ),
                fields=("subscription", "connection_revision", "configuration", "receipt"),
                name="epiascollectionjob_receipt_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiascollectionjob",
            constraint=models.UniqueConstraint(
                condition=models.Q(
                    ("subscription__isnull", True),
                    models.Q(("status", "superseded"), _negated=True),
                ),
                fields=(
                    "connection",
                    "connection_revision",
                    "configuration",
                    "source_kind",
                    "target_date",
                    "scheduled_for",
                ),
                name="epiascollectionjob_slot_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiascollectionjob",
            constraint=models.UniqueConstraint(
                fields=("id", "connection", "configuration"),
                name="epiascollectionjob_id_connection_configuration_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiascollectionjob",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("period_end_day__isnull", True),
                    ("period_end_day__gte", models.F("target_date")),
                    _connector="OR",
                ),
                name="epiascollectionjob_period_end_day_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiascollectionjob",
            constraint=models.CheckConstraint(
                condition=models.Q(("connection_revision__gte", 1)),
                name="epiascollectionjob_connection_revision_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiascollectionjob",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("source_kind__in", ["realtime_generation", "settlement_injection"])
                ),
                name="epiascollectionjob_source_kind_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiascollectionjob",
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
                name="epiascollectionjob_status_chk",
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
            model_name="epiascollectionjob",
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
                name="epiascollectionjob_lease_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiascollectionjob",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("status", "running"), ("active_meter_request__isnull", True), _connector="OR"
                ),
                name="epiascollectionjob_active_req_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="metertransmission",
            constraint=models.CheckConstraint(
                condition=models.Q(("call_kind__in", ["data_page", "sign_in"])),
                name="metertransmission_call_kind_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="metertransmission",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "status__in",
                        [
                            "reserved",
                            "armed",
                            "settled",
                            "expired_in_flight",
                            "cancelled_unsent",
                            "abandoned_unsent",
                        ],
                    )
                ),
                name="metertransmission_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="metertransmission",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "outcome_code__in",
                        [
                            "",
                            "ok_complete",
                            "ok_partial",
                            "ok_empty",
                            "page_received",
                            "signed_in",
                            "rate_limited",
                            "credentials_missing",
                            "credentials_rejected",
                            "retry_window_expired",
                            "timeout",
                            "network",
                            "slow_body",
                            "http_5xx",
                            "http_4xx",
                            "invalid_pagination",
                            "response_changed",
                            "identity_mismatch",
                            "response_too_large",
                            "unsafe_response",
                        ],
                    )
                ),
                name="metertransmission_outcome_code_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="metertransmission",
            constraint=models.UniqueConstraint(
                fields=("requirement", "generation", "call_kind", "page_number"),
                name="metertransmission_page_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="metertransmission",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("armed_at__isnull", True),
                        ("claim_expires_at__isnull", True),
                        ("status__in", ["reserved", "abandoned_unsent", "cancelled_unsent"]),
                    ),
                    models.Q(
                        ("armed_at__isnull", False),
                        ("claim_expires_at__gt", models.F("armed_at")),
                        ("claim_expires_at__isnull", False),
                        ("status__in", ["armed", "expired_in_flight", "settled"]),
                    ),
                    _connector="OR",
                ),
                name="metertransmission_arming_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="metertransmission",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("settled_at__isnull", False),
                        ("status", "settled"),
                        models.Q(("outcome_code", ""), _negated=True),
                    ),
                    models.Q(
                        models.Q(("status", "settled"), _negated=True),
                        ("http_status__isnull", True),
                        ("outcome_code", ""),
                        ("settled_at__isnull", True),
                        ("stored_receipt__isnull", True),
                    ),
                    _connector="OR",
                ),
                name="metertransmission_result_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="metertransmission",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("expired_at__isnull", False), ("status", "expired_in_flight")),
                    ("status", "settled"),
                    models.Q(
                        models.Q(("status", "expired_in_flight"), _negated=True),
                        ("expired_at__isnull", True),
                    ),
                    _connector="OR",
                ),
                name="metertransmission_expiry_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="meterincident",
            index=models.Index(fields=["resolved_at", "opened_at"], name="meterincident_open_idx"),
        ),
        migrations.AddConstraint(
            model_name="meterincident",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "fault_kind__in",
                        [
                            "response_changed",
                            "invalid_pagination",
                            "identity_mismatch",
                            "response_too_large",
                            "unsafe_response",
                            "repair_exhausted",
                            "directory_omitted",
                            "directory_ambiguous",
                            "directory_contradiction",
                            "withdrawal_conflict",
                        ],
                    )
                ),
                name="meterincident_fault_kind_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="meterincident",
            constraint=models.UniqueConstraint(
                condition=models.Q(("resolved_at__isnull", True)),
                fields=("collection", "period", "required_edition", "fault_kind"),
                name="meterincident_open_scope_uniq",
                nulls_distinct=False,
            ),
        ),
        migrations.AddIndex(
            model_name="meterwithdrawal",
            index=models.Index(
                fields=["edition", "effective_at"], name="meterwithdrawal_ed_eff_idx"
            ),
        ),
        migrations.AddConstraint(
            model_name="meterwithdrawal",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("ends_at__gt", models.F("starts_at")),
                    ("notice_sha256__regex", "^[0-9a-f]{64}$"),
                    models.Q(("reason", ""), _negated=True),
                    models.Q(("notice_reference", ""), _negated=True),
                ),
                name="meterwithdrawal_notice_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="meterwithdrawal",
            constraint=models.UniqueConstraint(
                fields=("edition", "starts_at", "ends_at", "notice_reference", "notice_sha256"),
                name="meterwithdrawal_idempotent_uniq",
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
                    django.db.models.lookups.Exact(pyracast.db.JsonType("page_digests"), "array")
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
                    django.db.models.lookups.Exact(pyracast.db.JsonType("scope_params"), "object")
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
                condition=models.Q(
                    django.db.models.lookups.Exact(pyracast.db.JsonType("details"), "object")
                ),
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
                    django.db.models.lookups.Exact(pyracast.db.JsonType("page_digests"), "array")
                ),
                name="officialedition_page_digests_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialedition",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    django.db.models.lookups.Exact(pyracast.db.JsonType("payload"), "array")
                ),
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
        migrations.AddConstraint(
            model_name="officialschedulemapping",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("ends_before__isnull", True),
                    ("ends_before__gt", models.F("starts_on")),
                    _connector="OR",
                ),
                name="officialschedulemapping_ends_before_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialschedulemapping",
            constraint=models.CheckConstraint(
                condition=models.Q(("measurement_basis__in", ["net_export", "ac_generation"])),
                name="officialschedulemapping_measurement_basis_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialschedulemapping",
            constraint=models.CheckConstraint(
                condition=models.Q(("source__in", ["manual", "epias_pms"])),
                name="officialschedulemapping_source_chk",
            ),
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
        migrations.AddConstraint(
            model_name="officialschedulemapping",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("revoked_by__isnull", True), ("revoked_at__isnull", False), _connector="OR"
                ),
                name="officialschedulemapping_revoked_by_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialschedulemapping",
            constraint=django.contrib.postgres.constraints.ExclusionConstraint(
                condition=models.Q(("revoked_at__isnull", True)),
                expressions=(
                    ("plant", "="),
                    ("source", "="),
                    (
                        pyracast.plants.models.DateRange(
                            "starts_on",
                            "ends_before",
                            django.contrib.postgres.fields.ranges.RangeBoundary(),
                        ),
                        "&&",
                    ),
                ),
                name="officialschedulemapping_plant_period_excl",
            ),
        ),
        migrations.AddIndex(
            model_name="officialschedulejob",
            index=models.Index(
                condition=models.Q(("status__in", ("pending", "running"))),
                fields=["available_at", "id"],
                name="officialschedulejob_due_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialschedulejob",
            constraint=models.UniqueConstraint(
                fields=("mapping", "target_date"), name="officialschedulejob_mapping_day_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="officialschedulejob",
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
                name="officialschedulejob_status_chk",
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
                name="officialschedulejob_last_call_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialschedulejob",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "last_call_status__regex",
                        "^([1-9][0-9]{2}|timeout|network|too_large|slow_body)?$",
                    )
                ),
                name="officialschedulejob_last_call_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialschedulejob",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("last_call", ""), ("last_call_status", "")),
                    models.Q(
                        models.Q(("last_call", ""), _negated=True),
                        models.Q(("last_call_status", ""), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="officialschedulejob_last_call_pair_chk",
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
        migrations.AddConstraint(
            model_name="officialschedulejob",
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
                name="officialschedulejob_lease_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="officialschedulebasis",
            index=models.Index(
                fields=["mapping", "-starts_on", "-confirmed_at"],
                name="officialschedulebasis_date_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialschedulebasis",
            constraint=models.CheckConstraint(
                condition=models.Q(("measurement_basis__in", ["net_export", "ac_generation"])),
                name="officialschedulebasis_measurement_basis_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialschedulesnapshot",
            constraint=models.CheckConstraint(
                condition=models.Q(("content_sha256__regex", "^[0-9a-f]{64}$")),
                name="officialschedulesnapshot_content_sha256_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialschedulehour",
            constraint=models.UniqueConstraint(
                fields=("snapshot", "interval_start"),
                name="officialschedulehour_snapshot_start_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialschedulehour",
            constraint=models.CheckConstraint(
                condition=django.db.models.lookups.Exact(
                    django.db.models.functions.math.Mod(
                        django.db.models.functions.datetime.Extract("interval_start", "epoch"), 3600
                    ),
                    0,
                ),
                name="officialschedulehour_interval_start_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialschedulehour",
            constraint=models.CheckConstraint(
                condition=models.Q(("planned_mwh__gte", 0), ("planned_mwh__lt", Decimal("1E+9"))),
                name="officialschedulehour_planned_mwh_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialscheduleunit",
            constraint=models.UniqueConstraint(
                fields=("mapping", "uevcb_id"), name="officialscheduleunit_mapping_id_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="officialscheduleunit",
            constraint=models.UniqueConstraint(
                fields=("mapping", "uevcb_eic"), name="officialscheduleunit_mapping_eic_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="officialscheduleunit",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("organization_id__gte", 1),
                    ("uevcb_eic__regex", "^[A-Z0-9-]{16}$"),
                    ("uevcb_id__gte", 1),
                ),
                name="officialscheduleunit_identity_chk",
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
        migrations.AddIndex(
            model_name="plantcodeproposal",
            index=models.Index(
                condition=models.Q(
                    ("manual_only", False), ("outcome", "pending"), ("retired_at__isnull", True)
                ),
                fields=["available_at", "id"],
                name="plantcodeproposal_due_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.UniqueConstraint(
                condition=models.Q(("retired_at__isnull", True)),
                fields=("plant",),
                name="plantcodeproposal_open_plant_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("outcome__in", ["pending", "matched", "not_found", "ambiguous"])
                ),
                name="plantcodeproposal_outcome_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("origin__in", ["", "workspace", "support_visit", "platform", "system"])
                ),
                name="plantcodeproposal_origin_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "accepted_origin__in",
                        ["", "workspace", "support_visit", "platform", "system"],
                    )
                ),
                name="plantcodeproposal_accepted_origin_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("resolution__in", ["", "connected", "withdrawn", "replaced", "superseded"])
                ),
                name="plantcodeproposal_resolution_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(("eic__regex", "^[A-Z0-9-]{16}$")),
                name="plantcodeproposal_eic_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("outcome", "matched"), _negated=True),
                    models.Q(("provider_plant_id__gte", 1), ("provider_plant_id__isnull", False)),
                    _connector="OR",
                ),
                name="plantcodeproposal_matched_plant_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("resolution", ""), ("retired_at__isnull", True)),
                    models.Q(
                        ("retired_at__isnull", False), models.Q(("resolution", ""), _negated=True)
                    ),
                    _connector="OR",
                ),
                name="plantcodeproposal_retired_resolution_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("origin", ""), ("proposed_at__isnull", True), ("proposed_by__isnull", True)
                    ),
                    models.Q(
                        ("proposed_at__isnull", False),
                        ("proposed_by__isnull", False),
                        models.Q(("origin", ""), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="plantcodeproposal_proposed_chk",
            ),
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
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("connected_revision__gte", 1),
                        ("connected_revision__isnull", False),
                        ("resolution", "connected"),
                    ),
                    models.Q(
                        models.Q(("resolution", "connected"), _negated=True),
                        ("connected_revision__isnull", True),
                    ),
                    _connector="OR",
                ),
                name="plantcodeproposal_connected_revision_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("operator_verified", False),
                    models.Q(("manual_error", ""), ("provider_plant_id__isnull", False)),
                    _connector="OR",
                ),
                name="plantcodeproposal_operator_verified_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="eicverification",
            index=models.Index(fields=["requested_at", "id"], name="eicverification_due_idx"),
        ),
        migrations.AddConstraint(
            model_name="eicverification",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("action__in", ["connect", "reconnect", "resolve_contradiction"])
                ),
                name="eicverification_action_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="eicverification",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("expected_eic__regex", "^[A-Z0-9-]{16}$"),
                    ("provider_plant_id__gte", 1),
                    models.Q(
                        ("settlement_plant_id__isnull", True),
                        ("settlement_plant_id__gte", 1),
                        _connector="OR",
                    ),
                    models.Q(
                        models.Q(("action", "connect"), ("connection_revision__isnull", True)),
                        models.Q(
                            ("connection_revision__gte", 1), ("connection_revision__isnull", False)
                        ),
                        _connector="OR",
                    ),
                    models.Q(
                        models.Q(
                            ("action", "resolve_contradiction"), ("contradiction__isnull", False)
                        ),
                        models.Q(
                            models.Q(("action", "resolve_contradiction"), _negated=True),
                            ("contradiction__isnull", True),
                        ),
                        _connector="OR",
                    ),
                ),
                name="eicverification_identity_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="schedulediscoveryjob",
            index=models.Index(
                condition=models.Q(("status__in", ("pending", "running"))),
                fields=["available_at", "id"],
                name="schedulediscoveryjob_due_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="schedulediscoveryjob",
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
                            "realtime_directory",
                            "settlement_directory",
                            "realtime_generation",
                            "settlement_injection",
                            "day_ahead_price",
                        ],
                    )
                ),
                name="schedulediscoveryjob_last_call_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="schedulediscoveryjob",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "last_call_status__regex",
                        "^([1-9][0-9]{2}|timeout|network|too_large|slow_body)?$",
                    )
                ),
                name="schedulediscoveryjob_last_call_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="schedulediscoveryjob",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("last_call", ""), ("last_call_status", "")),
                    models.Q(
                        models.Q(("last_call", ""), _negated=True),
                        models.Q(("last_call_status", ""), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="schedulediscoveryjob_last_call_pair_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="schedulediscoveryjob",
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
                name="schedulediscoveryjob_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="schedulediscoveryjob",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "last_error__in",
                        [
                            "",
                            "unmatched",
                            "ambiguous",
                            "mapping_changed",
                            "provider_failure",
                            "credentials_unavailable",
                            "revoked",
                        ],
                    )
                ),
                name="schedulediscoveryjob_last_error_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="schedulediscoveryjob",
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
                name="schedulediscoveryjob_lease_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="scheduleknowledge",
            index=models.Index(
                fields=["plant", "available_at", "sequence"], name="scheduleknowledge_avail_idx"
            ),
        ),
        migrations.AddIndex(
            model_name="scheduleknowledge",
            index=models.Index(
                condition=models.Q(("available_at__isnull", True)),
                fields=["plant", "sequence"],
                name="scheduleknowledge_pend_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="scheduleknowledge",
            constraint=models.UniqueConstraint(
                fields=("plant", "sequence"), name="scheduleknowledge_plant_seq_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="scheduleknowledge",
            constraint=models.CheckConstraint(
                condition=models.Q(("sequence__gte", 1)), name="scheduleknowledge_sequence_chk"
            ),
        ),
        migrations.AddConstraint(
            model_name="scheduleknowledge",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("available_at__isnull", True),
                    ("available_at__gte", models.F("recorded_at")),
                    _connector="OR",
                ),
                name="scheduleknowledge_available_at_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="scheduleknowledge",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("comparison_eic__isnull", True),
                    ("comparison_eic", ""),
                    ("comparison_eic__regex", "^[A-Z0-9-]{16}$"),
                    _connector="OR",
                ),
                name="scheduleknowledge_eic_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="schedulereceipt",
            index=models.Index(
                fields=["mapping", "target_date", "completeness", "retrieved_at"],
                name="schedulereceipt_day_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="schedulereceipt",
            constraint=models.CheckConstraint(
                condition=models.Q(("completeness__in", ["complete", "incomplete"])),
                name="schedulereceipt_completeness_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="schedulereceipt",
            constraint=models.CheckConstraint(
                condition=models.Q(("outcome__in", ["coherent", "withheld", "partial"])),
                name="schedulereceipt_outcome_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="schedulereceipt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("proof_kind__in", ["single_response", "attested_edition", "unproven"])
                ),
                name="schedulereceipt_proof_kind_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="schedulereceipt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("completeness", "complete"),
                        ("content_sha256__regex", "^[0-9a-f]{64}$"),
                        models.Q(
                            models.Q(
                                ("outcome", "coherent"),
                                ("proof_kind__in", ("single_response", "attested_edition")),
                                ("snapshot__isnull", False),
                            ),
                            models.Q(("outcome", "withheld"), ("proof_kind", "unproven")),
                            _connector="OR",
                        ),
                    ),
                    models.Q(
                        ("completeness", "incomplete"),
                        ("outcome", "partial"),
                        ("proof_kind", "unproven"),
                        ("snapshot__isnull", True),
                        ("unchanged", False),
                    ),
                    _connector="OR",
                ),
                name="schedulereceipt_evidence_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="schedulereceipt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("proof_kind", "attested_edition"), ("proof_edition__regex", "\\S")),
                    models.Q(
                        models.Q(("proof_kind", "attested_edition"), _negated=True),
                        ("proof_edition", ""),
                    ),
                    _connector="OR",
                ),
                name="schedulereceipt_edition_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="schedulereceipt",
            constraint=models.UniqueConstraint(
                fields=("knowledge", "mapping", "target_date"),
                name="schedulereceipt_knowledge_day_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialinput",
            constraint=models.UniqueConstraint(
                fields=("receipt", "uevcb_eic"), name="officialinput_unit_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="officialinput",
            constraint=models.UniqueConstraint(
                fields=("receipt", "edition"), name="officialinput_edition_uniq"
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
            model_name="schedulestate",
            index=models.Index(fields=["mapping", "knowledge"], name="schedulestate_mapping_idx"),
        ),
        migrations.AddConstraint(
            model_name="schedulestate",
            constraint=models.UniqueConstraint(
                fields=("knowledge", "mapping"), name="schedulestate_knowledge_map_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="schedulestate",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("vetoed", False), ("revoked_at__isnull", False), _connector="OR"
                ),
                name="schedulestate_vetoed_chk",
            ),
        ),
        migrations.RunPython(seed_market_account),
        migrations.RunPython(seed_directories),
        migrations.RunSQL(
            [
                """
ALTER TABLE metering_epiascollectionjob
    ADD CONSTRAINT epiascollectionjob_connection_plant_fk
    FOREIGN KEY (connection_id, plant_id)
    REFERENCES metering_epiasconnection (id, plant_id)
    DEFERRABLE INITIALLY DEFERRED
""",
                """
ALTER TABLE metering_epiascollectionjob
    ADD CONSTRAINT epiascollectionjob_configuration_plant_fk
    FOREIGN KEY (configuration_id, plant_id)
    REFERENCES plants_plantconfiguration (id, plant_id)
    DEFERRABLE INITIALLY DEFERRED
""",
                """
ALTER TABLE metering_epiassnapshot
    ADD CONSTRAINT epiassnapshot_job_connection_configuration_fk
    FOREIGN KEY (job_id, connection_id, configuration_id)
    REFERENCES metering_epiascollectionjob (id, connection_id, configuration_id)
    DEFERRABLE INITIALLY DEFERRED
""",
                """
ALTER TABLE metering_meterpublication
    ADD CONSTRAINT meterpublication_receipt_edition_fk
    FOREIGN KEY (receipt_id, edition_id)
    REFERENCES metering_meterreceipt (id, edition_id)
    DEFERRABLE INITIALLY DEFERRED
""",
                """
CREATE FUNCTION guard_meterwithdrawal_period() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF date_trunc('hour', NEW.starts_at, 'UTC') <> NEW.starts_at
                   OR date_trunc('hour', NEW.ends_at, 'UTC') <> NEW.ends_at
                   OR NOT EXISTS (
                       SELECT 1 FROM metering_meteredition WHERE id = NEW.edition_id
                       AND period_start <= NEW.starts_at AND period_end >= NEW.ends_at
                   ) THEN
                    RAISE EXCEPTION 'Invalid meter withdrawal interval' USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END;
            $$
""",
                """
CREATE TRIGGER meterwithdrawal_period_guard
    BEFORE INSERT ON metering_meterwithdrawal
    FOR EACH ROW EXECUTE FUNCTION guard_meterwithdrawal_period()
""",
                """
CREATE FUNCTION refuse_meterrequest_change() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Meter evidence is immutable' USING ERRCODE = '23514';
            END;
            $$
""",
                """
CREATE TRIGGER meterrequest_immutable
    BEFORE DELETE OR UPDATE ON metering_meterrequest
    FOR EACH ROW EXECUTE FUNCTION refuse_meterrequest_change()
""",
                """
CREATE FUNCTION refuse_metersend_change() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Meter evidence is immutable' USING ERRCODE = '23514';
            END;
            $$
""",
                """
CREATE TRIGGER metersend_immutable
    BEFORE DELETE OR UPDATE ON metering_metersend
    FOR EACH ROW EXECUTE FUNCTION refuse_metersend_change()
""",
                """
CREATE FUNCTION refuse_meteredition_change() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Meter evidence is immutable' USING ERRCODE = '23514';
            END;
            $$
""",
                """
CREATE TRIGGER meteredition_immutable
    BEFORE DELETE OR UPDATE ON metering_meteredition
    FOR EACH ROW EXECUTE FUNCTION refuse_meteredition_change()
""",
                """
CREATE FUNCTION refuse_meterreceipt_change() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Meter evidence is immutable' USING ERRCODE = '23514';
            END;
            $$
""",
                """
CREATE TRIGGER meterreceipt_immutable
    BEFORE DELETE OR UPDATE ON metering_meterreceipt
    FOR EACH ROW EXECUTE FUNCTION refuse_meterreceipt_change()
""",
                """
CREATE FUNCTION refuse_meterpublication_change() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Meter evidence is immutable' USING ERRCODE = '23514';
            END;
            $$
""",
                """
CREATE TRIGGER meterpublication_immutable
    BEFORE DELETE OR UPDATE ON metering_meterpublication
    FOR EACH ROW EXECUTE FUNCTION refuse_meterpublication_change()
""",
                """
CREATE FUNCTION refuse_meterwithdrawal_change() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Meter evidence is immutable' USING ERRCODE = '23514';
            END;
            $$
""",
                """
CREATE TRIGGER meterwithdrawal_immutable
    BEFORE DELETE OR UPDATE ON metering_meterwithdrawal
    FOR EACH ROW EXECUTE FUNCTION refuse_meterwithdrawal_change()
""",
                """
CREATE FUNCTION refuse_epiassnapshot_update() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Stored EPIAS snapshots are immutable' USING ERRCODE = '23514';
            END;
            $$
""",
                """
CREATE TRIGGER epiassnapshot_immutable
    BEFORE UPDATE ON metering_epiassnapshot
    FOR EACH ROW EXECUTE FUNCTION refuse_epiassnapshot_update()
""",
                """
CREATE FUNCTION guard_officialschedulemapping_identity() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF TG_OP = 'INSERT' THEN
                    IF NEW.source = 'epias_pms' AND NOT EXISTS (
                        SELECT 1 FROM metering_epiasconnectionrevision AS revision
                        JOIN metering_epiasconnection AS connection
                            ON connection.id = revision.connection_id
                        WHERE revision.id = NEW.connection_revision_id
                            AND connection.plant_id = NEW.plant_id
                            AND revision.eic = NEW.plant_eic
                    ) OR (
                        NEW.source = 'epias_pms'
                        AND NEW.verified_revision_id IS DISTINCT FROM NEW.connection_revision_id
                    ) THEN
                        RAISE EXCEPTION 'Official schedule connection belongs to another identity'
                            USING ERRCODE = '23514';
                    END IF;
                    RETURN NEW;
                END IF;
                IF NEW.verified_revision_id IS DISTINCT FROM OLD.verified_revision_id
                   AND NOT EXISTS (
                        SELECT 1 FROM metering_epiasconnectionrevision AS revision
                        JOIN metering_epiasconnection AS connection
                            ON connection.id = revision.connection_id
                        JOIN metering_epiasconnectionrevision AS previous
                            ON previous.id = OLD.verified_revision_id
                        WHERE revision.id = NEW.verified_revision_id
                            AND connection.plant_id = NEW.plant_id
                            AND revision.connection_id = previous.connection_id
                            AND revision.eic = NEW.plant_eic
                            AND revision.revision > previous.revision
                   )
                THEN
                    RAISE EXCEPTION 'Official schedule mapping may be verified only again later'
                        USING ERRCODE = '23514';
                END IF;
                IF NEW.revoked_by_id IS DISTINCT FROM OLD.revoked_by_id
                   AND NOT (OLD.revoked_by_id IS NULL AND OLD.revoked_at IS NULL
                            AND NEW.revoked_at IS NOT NULL)
                THEN
                    RAISE EXCEPTION 'Official schedule mapping removal is recorded once'
                        USING ERRCODE = '23514';
                END IF;
                IF NEW.catalogue_contradicted_on IS DISTINCT FROM OLD.catalogue_contradicted_on
                   AND OLD.catalogue_contradicted_on IS NOT NULL
                THEN
                    RAISE EXCEPTION
                        'Official schedule mapping catalogue contradiction is recorded once'
                        USING ERRCODE = '23514';
                END IF;
                IF NEW.plant_id IS DISTINCT FROM OLD.plant_id
                   OR NEW.starts_on IS DISTINCT FROM OLD.starts_on
                   OR NEW.measurement_basis IS DISTINCT FROM OLD.measurement_basis
                   OR NEW.created_at IS DISTINCT FROM OLD.created_at
                   OR NEW.source IS DISTINCT FROM OLD.source
                   OR NEW.plant_eic IS DISTINCT FROM OLD.plant_eic
                   OR NEW.pms_plant_id IS DISTINCT FROM OLD.pms_plant_id
                   OR NEW.connection_revision_id IS DISTINCT FROM OLD.connection_revision_id
                   OR (OLD.revoked_at IS NOT NULL AND
                       NEW.revoked_at IS DISTINCT FROM OLD.revoked_at)
                   OR (OLD.ends_before IS NOT NULL AND
                       (NEW.ends_before IS NULL OR NEW.ends_before > OLD.ends_before))
                THEN
                    RAISE EXCEPTION 'Official schedule mapping identity is immutable'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END;
            $$
""",
                """
CREATE TRIGGER officialschedulemapping_identity_guard
    BEFORE INSERT OR UPDATE ON metering_officialschedulemapping
    FOR EACH ROW EXECUTE FUNCTION guard_officialschedulemapping_identity()
""",
                """
CREATE FUNCTION guard_epiasconnectionrevision_meter_period() RETURNS trigger LANGUAGE plpgsql AS $$
            DECLARE
                previous metering_epiasconnectionrevision%ROWTYPE;
                parent_revision integer;
                has_previous boolean;
                same_code_run boolean;
            BEGIN
                IF current_setting('transaction_isolation') <> 'read committed' THEN
                    RAISE EXCEPTION 'EPIAS revisions require read committed isolation'
                        USING ERRCODE = '25001';
                END IF;
                SELECT revision INTO parent_revision FROM metering_epiasconnection
                WHERE id = NEW.connection_id FOR UPDATE;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'EPIAS connection does not exist' USING ERRCODE = '23503';
                END IF;
                IF NEW.revision <> parent_revision THEN
                    RAISE EXCEPTION 'EPIAS connection revision must match the connection revision'
                        USING ERRCODE = '23514';
                END IF;
                SELECT * INTO previous FROM metering_epiasconnectionrevision
                WHERE connection_id = NEW.connection_id ORDER BY revision DESC LIMIT 1;
                has_previous := FOUND;
                IF has_previous AND NEW.revision <= previous.revision THEN
                    RAISE EXCEPTION 'EPIAS revisions of a connection advance in order'
                        USING ERRCODE = '23514';
                END IF;
                same_code_run := has_previous AND NEW.revision = previous.revision + 1
                    AND previous.eic = NEW.eic;
                IF NEW.meter_period_start <> NEW.revision AND (
                    NOT same_code_run
                    OR previous.provider_plant_id <> NEW.provider_plant_id
                    OR previous.meter_period_start <> NEW.meter_period_start
                ) THEN
                    RAISE EXCEPTION 'A meter period continues only the same meter without a break'
                        USING ERRCODE = '23514';
                END IF;
                IF same_code_run THEN
                    IF NEW.code_run_start <> previous.code_run_start THEN
                        RAISE EXCEPTION 'A code run continues the same code without a break'
                            USING ERRCODE = '23514';
                    END IF;
                ELSE
                    IF NEW.code_run_start <> NEW.revision THEN
                        RAISE EXCEPTION 'A new code run starts at its revision'
                            USING ERRCODE = '23514';
                    END IF;
                END IF;
                RETURN NEW;
            END;
            $$
""",
                """
CREATE TRIGGER epiasconnectionrevision_meter_period_guard
    BEFORE INSERT ON metering_epiasconnectionrevision
    FOR EACH ROW EXECUTE FUNCTION guard_epiasconnectionrevision_meter_period()
""",
                """
ALTER TABLE metering_epiasmeterevidence
    ADD CONSTRAINT epiasmeterevidence_revision_connection_fk
    FOREIGN KEY (connection_revision_id, connection_id)
    REFERENCES metering_epiasconnectionrevision (id, connection_id)
    DEFERRABLE INITIALLY DEFERRED
""",
                """
ALTER TABLE metering_epiasmeterevidence
    ADD CONSTRAINT epiasmeterevidence_resolves_connection_fk
    FOREIGN KEY (resolves_id, connection_id)
    REFERENCES metering_epiasmeterevidence (id, connection_id)
    DEFERRABLE INITIALLY DEFERRED
""",
                """
CREATE FUNCTION refuse_epiasmeterevidence_update() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Recorded EPIAS meter evidence are immutable' USING ERRCODE = '23514';
            END;
            $$
""",  # noqa: E501
                """
CREATE TRIGGER epiasmeterevidence_immutable
    BEFORE UPDATE ON metering_epiasmeterevidence
    FOR EACH ROW EXECUTE FUNCTION refuse_epiasmeterevidence_update()
""",
                """
CREATE FUNCTION guard_epiasmeterevidence_insert() RETURNS trigger LANGUAGE plpgsql AS $$
            DECLARE
                parent_revision integer;
                activation metering_epiasconnectionrevision%ROWTYPE;
                predecessor metering_epiasconnectionrevision%ROWTYPE;
                previous metering_epiasmeterevidence%ROWTYPE;
                hold_id bigint;
                reason text := '';
                item jsonb;
            BEGIN
                IF current_setting('transaction_isolation') <> 'read committed' THEN
                    RAISE EXCEPTION 'EPIAS evidence requires read committed isolation'
                        USING ERRCODE = '25001';
                END IF;
                SELECT revision INTO parent_revision FROM metering_epiasconnection
                WHERE id = NEW.connection_id FOR UPDATE;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'EPIAS connection does not exist' USING ERRCODE = '23503';
                END IF;
                SELECT * INTO activation FROM metering_epiasconnectionrevision
                WHERE connection_id = NEW.connection_id ORDER BY revision DESC LIMIT 1;
                IF NOT FOUND OR activation.revision IS DISTINCT FROM parent_revision
                    OR activation.id IS DISTINCT FROM NEW.connection_revision_id
                    OR NEW.source = 'migration_seed' OR NEW.outcome = 'unknown'
                    OR NEW.effective_at < activation.connected_at
                THEN
                    RAISE EXCEPTION 'Invalid meter evidence boundary' USING ERRCODE = '23514';
                END IF;
                SELECT id INTO hold_id FROM metering_epiasmeterevidence h
                WHERE h.connection_id = NEW.connection_id AND h.outcome = 'contradicted'
                    AND NOT EXISTS (
                        SELECT FROM metering_epiasmeterevidence WHERE resolves_id = h.id
                    )
                ORDER BY h.known_at DESC, h.id DESC LIMIT 1;
                IF NEW.resolves_id IS DISTINCT FROM hold_id
                    OR (NEW.source = 'contradiction_resolution' AND hold_id IS NULL)
                    OR (hold_id IS NOT NULL AND NEW.outcome NOT IN ('established', 'absent'))
                THEN
                    RAISE EXCEPTION 'Invalid meter contradiction resolution'
                        USING ERRCODE = '23514';
                END IF;
                IF EXISTS (
                    SELECT FROM metering_epiasmeterevidence
                    WHERE connection_id = NEW.connection_id
                        AND (known_at > NEW.known_at OR id >= NEW.id)
                ) THEN
                    RAISE EXCEPTION 'Meter evidence must advance in knowledge order'
                        USING ERRCODE = '23514';
                END IF;
                IF NEW.entry_kind = 'opening' THEN
                    SELECT * INTO predecessor FROM metering_epiasconnectionrevision
                    WHERE connection_id = NEW.connection_id AND revision = activation.revision - 1;
                END IF;
                SELECT * INTO previous FROM metering_epiasmeterevidence
                WHERE connection_revision_id = CASE WHEN NEW.entry_kind = 'update'
                    THEN activation.id ELSE predecessor.id END
                ORDER BY known_at DESC, id DESC LIMIT 1;
                IF NEW.entry_kind = 'update' THEN
                    IF previous.id IS NULL
                        OR NEW.effective_at < previous.effective_at
                        OR (NEW.outcome = 'contradicted' AND (
                            previous.settlement_plant_id IS NULL
                            OR NEW.source <> 'scheduled_settlement'))
                        OR ((previous.settlement_plant_id IS NOT NULL
                            OR NEW.outcome <> 'established')
                            AND NEW.settlement_plant_id IS DISTINCT FROM
                                previous.settlement_plant_id)
                    THEN
                        RAISE EXCEPTION 'Invalid settlement evidence update'
                            USING ERRCODE = '23514';
                    END IF;
                ELSE
                    IF NEW.source NOT IN ('activation', 'contradiction_resolution')
                        OR NEW.outcome NOT IN ('established', 'absent')
                        OR NEW.effective_at <> activation.connected_at
                    THEN
                        RAISE EXCEPTION 'Invalid opening evidence' USING ERRCODE = '23514';
                    END IF;
                    IF predecessor.id IS NOT NULL THEN
                        IF predecessor.eic <> activation.eic THEN
                            reason := 'eic_changed';
                        ELSIF predecessor.provider_plant_id <> activation.provider_plant_id THEN
                            reason := 'realtime_changed';
                        ELSIF previous.id IS NULL THEN
                            RAISE EXCEPTION 'Missing predecessor settlement evidence'
                                USING ERRCODE = '23514';
                        ELSIF previous.settlement_plant_id IS NOT NULL
                            AND NEW.settlement_plant_id IS DISTINCT FROM
                                previous.settlement_plant_id
                        THEN
                            IF NEW.settlement_plant_id IS NULL THEN
                                RAISE EXCEPTION 'Missing retained settlement ID'
                                    USING ERRCODE = '23514';
                            END IF;
                            IF NEW.outcome <> 'established'
                                AND (NEW.source <> 'activation' OR NEW.operator_id IS NULL)
                            THEN
                                RAISE EXCEPTION 'Unconfirmed settlement switch requires activation'
                                    ' by a recorded operator'
                                    USING ERRCODE = '23514';
                            END IF;
                            reason := 'settlement_changed';
                        END IF;
                    END IF;
                    IF NEW.local_replacement_reason <> reason
                        OR activation.meter_period_start IS DISTINCT FROM
                            (CASE WHEN predecessor.id IS NULL OR reason <> ''
                                THEN activation.revision ELSE predecessor.meter_period_start END)
                        OR activation.code_run_start IS DISTINCT FROM
                            (CASE WHEN predecessor.id IS NULL OR reason = 'eic_changed'
                                THEN activation.revision ELSE predecessor.code_run_start END)
                    THEN
                        RAISE EXCEPTION 'Opening evidence does not match the meter transition'
                            USING ERRCODE = '23514';
                    END IF;
                END IF;
                IF jsonb_typeof(NEW.settlement_candidates) <> 'array'
                    OR (NEW.outcome = 'ambiguous'
                        AND jsonb_array_length(NEW.settlement_candidates) < 2)
                THEN
                    RAISE EXCEPTION 'Invalid settlement candidates' USING ERRCODE = '23514';
                END IF;
                FOR item IN SELECT value FROM jsonb_array_elements(NEW.settlement_candidates) LOOP
                    IF jsonb_typeof(item) <> 'object'
                        OR NOT (item ?& ARRAY['directory','id','name'])
                        OR jsonb_typeof(item->'id') <> 'number'
                        OR (item->>'id') !~ '^[1-9][0-9]*$'
                        OR jsonb_typeof(item->'name') <> 'string'
                        OR item->>'directory' IS DISTINCT FROM 'settlement'
                    THEN
                        RAISE EXCEPTION 'Invalid settlement candidate' USING ERRCODE = '23514';
                    END IF;
                END LOOP;
                RETURN NEW;
            END;
            $$
""",
                """
CREATE TRIGGER epiasmeterevidence_insert_guard
    BEFORE INSERT ON metering_epiasmeterevidence
    FOR EACH ROW EXECUTE FUNCTION guard_epiasmeterevidence_insert()
""",
                """
CREATE FUNCTION check_epiasconnectionrevision_opening_evidence() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF EXISTS (SELECT FROM metering_epiasconnectionrevision WHERE id = NEW.id)
                    AND NOT EXISTS (
                        SELECT FROM metering_epiasmeterevidence
                        WHERE connection_revision_id = NEW.id AND connection_id = NEW.connection_id
                            AND entry_kind = 'opening' AND effective_at = NEW.connected_at
                    )
                THEN
                    RAISE EXCEPTION 'A connection revision requires opening meter evidence'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NULL;
            END;
            $$
""",  # noqa: E501
                """
CREATE CONSTRAINT TRIGGER epiasconnectionrevision_opening_evidence_chk
    AFTER INSERT ON metering_epiasconnectionrevision
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION check_epiasconnectionrevision_opening_evidence()
""",
                """
ALTER TABLE metering_directoryentry
    ADD CONSTRAINT directoryentry_content_scope_fk
    FOREIGN KEY (content_id, scope)
    REFERENCES metering_directorycontent (id, scope)
    DEFERRABLE INITIALLY DEFERRED
""",
                """
CREATE FUNCTION refuse_directorycontent_update() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Market directory content records are immutable' USING ERRCODE = '23514';
            END;
            $$
""",  # noqa: E501
                """
CREATE TRIGGER directorycontent_immutable
    BEFORE UPDATE ON metering_directorycontent
    FOR EACH ROW EXECUTE FUNCTION refuse_directorycontent_update()
""",
                """
CREATE FUNCTION refuse_directoryentry_update() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Market directory entry records are immutable' USING ERRCODE = '23514';
            END;
            $$
""",  # noqa: E501
                """
CREATE TRIGGER directoryentry_immutable
    BEFORE UPDATE ON metering_directoryentry
    FOR EACH ROW EXECUTE FUNCTION refuse_directoryentry_update()
""",
                """
CREATE FUNCTION refuse_directoryedition_update() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Market directory edition records are immutable' USING ERRCODE = '23514';
            END;
            $$
""",  # noqa: E501
                """
CREATE TRIGGER directoryedition_immutable
    BEFORE UPDATE ON metering_directoryedition
    FOR EACH ROW EXECUTE FUNCTION refuse_directoryedition_update()
""",
                """
CREATE FUNCTION refuse_directorynamenotice_update() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Market directory namenotice records are immutable' USING ERRCODE = '23514';
            END;
            $$
""",  # noqa: E501
                """
CREATE TRIGGER directorynamenotice_immutable
    BEFORE UPDATE ON metering_directorynamenotice
    FOR EACH ROW EXECUTE FUNCTION refuse_directorynamenotice_update()
""",
                """
CREATE FUNCTION refuse_epiasconnectionrevision_update() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Recorded EPIAS meter revisions are immutable' USING ERRCODE = '23514';
            END;
            $$
""",  # noqa: E501
                """
CREATE TRIGGER epiasconnectionrevision_immutable
    BEFORE UPDATE ON metering_epiasconnectionrevision
    FOR EACH ROW EXECUTE FUNCTION refuse_epiasconnectionrevision_update()
""",
                """
CREATE FUNCTION guard_scheduleknowledge_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF TG_OP = 'INSERT' THEN
                    IF NEW.basis_id IS NOT NULL AND NOT EXISTS (
                        SELECT 1 FROM metering_officialschedulebasis b
                        JOIN metering_officialschedulemapping m ON m.id = b.mapping_id
                        WHERE b.id = NEW.basis_id AND m.plant_id = NEW.plant_id
                    ) THEN
                        RAISE EXCEPTION 'The basis must belong to this plant'
                            USING ERRCODE = '23514';
                    END IF;
                ELSIF OLD.available_at IS NOT NULL OR NEW.available_at IS NULL
                    OR NEW.available_at < OLD.recorded_at
                    OR to_jsonb(NEW) - 'available_at' <> to_jsonb(OLD) - 'available_at' THEN
                    RAISE EXCEPTION 'Schedule knowledge is immutable'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END;
            $$
""",
                """
CREATE TRIGGER scheduleknowledge_immutable
    BEFORE INSERT OR UPDATE ON metering_scheduleknowledge
    FOR EACH ROW EXECUTE FUNCTION guard_scheduleknowledge_immutable()
""",
                """
CREATE FUNCTION refuse_schedulestate_update() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Schedule states are immutable' USING ERRCODE = '23514';
            END;
            $$
""",
                """
CREATE TRIGGER schedulestate_immutable
    BEFORE UPDATE ON metering_schedulestate
    FOR EACH ROW EXECUTE FUNCTION refuse_schedulestate_update()
""",
                """
CREATE FUNCTION refuse_schedulereceipt_update() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Schedule receipts are immutable' USING ERRCODE = '23514';
            END;
            $$
""",
                """
CREATE TRIGGER schedulereceipt_immutable
    BEFORE UPDATE ON metering_schedulereceipt
    FOR EACH ROW EXECUTE FUNCTION refuse_schedulereceipt_update()
""",
                """
CREATE FUNCTION refuse_officialschedulebasis_update() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Recorded KGUP measurement-basis confirmations are immutable' USING ERRCODE = '23514';
            END;
            $$
""",  # noqa: E501
                """
CREATE TRIGGER officialschedulebasis_immutable
    BEFORE UPDATE ON metering_officialschedulebasis
    FOR EACH ROW EXECUTE FUNCTION refuse_officialschedulebasis_update()
""",
                """
CREATE FUNCTION refuse_officialscheduleunit_update() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Recorded KGUP unit identities are immutable' USING ERRCODE = '23514';
            END;
            $$
""",  # noqa: E501
                """
CREATE TRIGGER officialscheduleunit_immutable
    BEFORE UPDATE ON metering_officialscheduleunit
    FOR EACH ROW EXECUTE FUNCTION refuse_officialscheduleunit_update()
""",
                """
CREATE FUNCTION refuse_officialschedulesnapshot_update() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Archived first KGUP snapshots are immutable' USING ERRCODE = '23514';
            END;
            $$
""",  # noqa: E501
                """
CREATE TRIGGER officialschedulesnapshot_immutable
    BEFORE UPDATE ON metering_officialschedulesnapshot
    FOR EACH ROW EXECUTE FUNCTION refuse_officialschedulesnapshot_update()
""",
                """
CREATE FUNCTION refuse_officialschedulehour_update() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Archived first KGUP schedule hours are immutable' USING ERRCODE = '23514';
            END;
            $$
""",  # noqa: E501
                """
CREATE TRIGGER officialschedulehour_immutable
    BEFORE UPDATE ON metering_officialschedulehour
    FOR EACH ROW EXECUTE FUNCTION refuse_officialschedulehour_update()
""",
                """
CREATE FUNCTION refuse_officialinput_update() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Official projection inputs are immutable' USING ERRCODE = '23514';
            END;
            $$
""",
                """
CREATE TRIGGER officialinput_immutable
    BEFORE UPDATE ON metering_officialinput
    FOR EACH ROW EXECUTE FUNCTION refuse_officialinput_update()
""",
                """
CREATE FUNCTION refuse_officialedition_change() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Official evidence is immutable' USING ERRCODE = '23514';
            END;
            $$
""",
                """
CREATE TRIGGER officialedition_immutable
    BEFORE DELETE OR UPDATE ON metering_officialedition
    FOR EACH ROW EXECUTE FUNCTION refuse_officialedition_change()
""",
                """
CREATE FUNCTION refuse_officialreceipt_change() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Official evidence is immutable' USING ERRCODE = '23514';
            END;
            $$
""",
                """
CREATE TRIGGER officialreceipt_immutable
    BEFORE DELETE OR UPDATE ON metering_officialreceipt
    FOR EACH ROW EXECUTE FUNCTION refuse_officialreceipt_change()
""",
                """
CREATE FUNCTION guard_officialincident_lifecycle() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' OR OLD.status = 'resolved' OR
                (OLD.id, OLD.resource_id, OLD.product, OLD.scope_key, OLD.target_date,
                 OLD.kind, OLD.opened_at, OLD.first_attempt_id) IS DISTINCT FROM
                (NEW.id, NEW.resource_id, NEW.product, NEW.scope_key, NEW.target_date,
                 NEW.kind, NEW.opened_at, NEW.first_attempt_id)
            THEN
                RAISE EXCEPTION 'Official incident history is immutable' USING ERRCODE = '23514';
            END IF;
            IF NEW.status = 'resolved' AND NOT EXISTS (
                SELECT 1 FROM metering_officialreceipt r
                JOIN metering_officialedition e ON e.id = r.edition_id
                WHERE r.edition_id = NEW.resolved_by_edition_id
                  AND r.attempt_id = NEW.resolved_by_attempt_id AND e.scope_key = NEW.scope_key
                  AND r.attempt_id > OLD.last_attempt_id
            ) THEN
                RAISE EXCEPTION 'Missing resolving receipt' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
""",
                """
CREATE TRIGGER officialincident_lifecycle
    BEFORE DELETE OR UPDATE ON metering_officialincident
    FOR EACH ROW EXECUTE FUNCTION guard_officialincident_lifecycle()
""",
                """
CREATE FUNCTION guard_meter_transmission() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' OR
                (OLD.status, NEW.status) NOT IN (
                    ('reserved','armed'), ('reserved','cancelled_unsent'),
                    ('reserved','abandoned_unsent'), ('armed','settled'),
                    ('armed','expired_in_flight'), ('expired_in_flight','settled')
                ) OR
                (OLD.id, OLD.token, OLD.requirement_id, OLD.generation, OLD.page_number,
                 OLD.call_kind, OLD.reserved_at)
                IS DISTINCT FROM
                (NEW.id, NEW.token, NEW.requirement_id, NEW.generation, NEW.page_number,
                 NEW.call_kind, NEW.reserved_at)
                OR (OLD.armed_at IS NOT NULL AND
                    (OLD.armed_at, OLD.claim_expires_at) IS DISTINCT FROM
                    (NEW.armed_at, NEW.claim_expires_at))
                OR (OLD.expired_at IS NOT NULL AND OLD.expired_at IS DISTINCT FROM NEW.expired_at)
            THEN
                RAISE EXCEPTION 'Invalid meter transmission transition' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
""",
                """
CREATE TRIGGER metertransmission_lifecycle
    BEFORE DELETE OR UPDATE ON metering_metertransmission
    FOR EACH ROW EXECUTE FUNCTION guard_meter_transmission()
""",
            ]
        ),
    ]
