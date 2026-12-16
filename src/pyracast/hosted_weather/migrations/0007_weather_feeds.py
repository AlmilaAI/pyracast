import logging
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, ClassVar
from zoneinfo import ZoneInfo

from django.apps.registry import Apps
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation
from django.utils import timezone

from pyracast.db import stored_rows
from pyracast.errors import DomainError
from pyracast.hosted_weather.contracts import feed_contract_sha256
from pyracast.hosted_weather.plan import forward_boundary
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.hosted_weather.rechecks import apply_history_response
from pyracast.openmeteo.access import Mode
from pyracast.plants.capacity import capacity_rows, check_rows
from pyracast.plants.layout import method_serves_rows
from pyracast.update_clock import QUALIFIED_ZONES

type Point = tuple[Decimal, Decimal, str]
POINT = ("latitude", "longitude", "mode")
logger = logging.getLogger(__name__)


def _sites(
    plants: models.QuerySet[Any], capacities: models.QuerySet[Any], now: datetime
) -> dict[Point, str]:
    sites: dict[Point, str] = {}
    eligible = plants.filter(
        region__approved_at__isnull=False,
        region__approved_revision=models.F("region__revision"),
        region__status__in=("approved", "suspended"),
        region__timezone__in=QUALIFIED_ZONES,
        current_configuration__region_revision=models.F("region__revision"),
        current_configuration__timezone=models.F("region__timezone"),
    ).select_related("region", "current_configuration")
    for plant in eligible.order_by("pk"):
        region = plant.region
        if region.deleted_at:
            due = region.deleted_at + timedelta(days=30)
            if region.purge_started_at or now >= max(due, region.purge_not_before or due):
                continue
        capacity = (
            capacities.filter(plant_id=plant.pk)
            .order_by("-revision")
            .prefetch_related("rows__arrays", "rows__stations")
            .first()
        )
        if not capacity:
            continue
        config = plant.current_configuration
        rows = capacity_rows(capacity)
        try:
            check_rows(
                rows, now.astimezone(ZoneInfo(region.timezone)).date(), config.production_start
            )
        except DomainError:
            continue
        if method_serves_rows(rows, config.measurement_basis):
            sites.setdefault(
                (coordinate_decimal(region.latitude), coordinate_decimal(region.longitude), "paid"),
                region.timezone,
            )
    return sites


def _receipts(
    feed: Any, pending: models.QuerySet[Any], attempts: models.QuerySet[Any], trial: Any
) -> int:
    buyers = {
        load.pending_attempt_token: load
        for load in pending.filter(pending_attempt_token__isnull=False)
    }
    if not buyers:
        return 0
    history = list(
        attempts.filter(token__in=buyers)
        .select_related("item", "stored_run__evidence")
        .order_by("settled_at", "pk")
    )
    active = [attempt for attempt in history if attempt.status in ("reserved", "armed")]
    if len(active) > 1 or len(history) != len(buyers):
        raise RuntimeError("Reconcile outstanding weather claims before migrating this point.")
    carried = active[0] if active else history[-1]
    # Refund before applying the billed minimum. A later refund could erase a purged load's charge.
    refunds = {
        attempt.token
        for attempt in history
        if attempt.status in ("cancelled_unsent", "abandoned_unsent")
    }
    if trial.pending_attempt_trial and trial.pending_attempt_token in refunds:
        feed.next_trial_at = trial.pending_attempt_prev_trial_at
    for attempt in history:
        if attempt != carried and attempt.token not in refunds:
            apply_history_response(
                feed, attempt, recheck=buyers[attempt.token].pending_attempt_recheck
            )
    if carried.token in refunds:
        return len(refunds)
    receipt = buyers[carried.token]
    feed.pending_attempt_bucket = "entry"
    feed.pending_attempt_token = carried.token
    feed.pending_attempt_trial = (
        receipt == trial and receipt.pending_attempt_trial and feed.next_trial_at is not None
    )
    feed.pending_attempt_recheck = receipt.pending_attempt_recheck
    if feed.pending_attempt_trial:
        feed.pending_attempt_prev_trial_at = receipt.pending_attempt_prev_trial_at
    return len(refunds)


def _carry(
    feed: Any, loads: models.QuerySet[Any], attempts: models.QuerySet[Any], now: datetime
) -> int:
    latest = loads.exclude(status="cancelled").order_by("-created_at", "-pk")
    if trial := latest.first():
        feed.no_data_count = trial.no_data_count
        feed.next_trial_at = trial.next_trial_at
    pending = latest.exclude(status="finished")
    feed.next_attempt_at = pending.filter(next_attempt_at__gt=now).aggregate(
        at=models.Max("next_attempt_at")
    )["at"]
    if stopped := pending.filter(status="stopped").first():
        feed.status = "stopped"
        feed.stop_reason = stopped.stop_reason
        feed.stop_generation = 1
        feed.stopped_at = stopped.finished_at or now
        feed.failures = stopped.failures
    return _receipts(feed, pending, attempts, trial)


def transfer(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    def rows(name: str) -> models.QuerySet[Any]:
        return stored_rows(apps, schema_editor, "hosted_weather." + name)

    now = timezone.now()
    settings, _ = rows("WeatherHistorySettings").get_or_create(pk=1)
    limit = settings.calls_per_point_entry
    rows("WeatherHistorySettings").update(calls_per_point_repair_month=min(500, limit))
    rows("WeatherHistoryHold").filter(access_refused=True).update(
        refusal_generation=1, access_refused_at=now
    )
    sites = _sites(
        stored_rows(apps, schema_editor, "plants.Plant"),
        stored_rows(apps, schema_editor, "plants.PlantCapacity"),
        now,
    )
    loads = rows("WeatherHistoryLoad")
    charges: dict[Point, int] = {
        (lat, lon, mode): calls
        for lat, lon, mode, calls in loads.values_list(*POINT).annotate(total=models.Sum("calls"))
    }
    attempts = rows("WeatherPurchaseAttempt").filter(buyer="history")
    billed = attempts.exclude(status__in=("cancelled_unsent", "abandoned_unsent"))
    minimum: dict[Point, int] = {}
    for lat, lon, mode, total in billed.values_list(
        "item__latitude", "item__longitude", "item__mode"
    ).annotate(total=models.Count("pk")):
        minimum[lat, lon, mode] = total
    for key in charges.keys() | sites.keys() | minimum.keys():
        location = dict(zip(POINT, key, strict=True))
        spent = max(charges.get(key, 0), minimum.get(key, 0))
        if zone := sites.get(key):
            today = now.astimezone(ZoneInfo(zone)).date()
            feeds = rows("WeatherFeed")
            feed = feeds.model(
                **location,
                timezone=zone,
                contract_sha256=feed_contract_sha256(Mode.PAID),
                opened_at=now,
                entry_first_day=today - timedelta(days=365),
                entry_until_day=today,
                forward_cursor=now,
            )
            refunded = _carry(feed, loads.filter(**location), attempts, now)
            spent = max(spent - refunded, minimum.get(key, 0))
            feed.entry_limit_reached = spent >= limit
            if feed.status != "stopped":
                wake = forward_boundary(now)[1] if feed.entry_limit_reached else now
                feed.next_work_at = max(
                    wake, feed.next_attempt_at or wake, feed.next_trial_at or wake
                )
                feed.next_work_tier = 0
            feed.save(using=schema_editor.connection.alias)
        rows("WeatherPointSpend").create(**location, entry_calls=spent)
        charges[key] = spent
    monthly = rows("WeatherHistoryAllowance").aggregate(total=models.Sum("calls"))["total"] or 0
    if (delta := monthly - sum(charges.values())) > 0:
        logger.warning(
            "Unattributed historic weather calls: %d", delta, extra={"unattributed_calls": delta}
        )


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("plants", "0034_production_import_job"),
        ("regions", "0013_region_purge_not_before"),
        ("hosted_weather", "0006_weather_acquisition_coordination"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="WeatherFeed",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("latitude", models.DecimalField(decimal_places=2, max_digits=5)),
                ("longitude", models.DecimalField(decimal_places=2, max_digits=5)),
                (
                    "mode",
                    models.CharField(choices=[("paid", "paid"), ("free", "free")], max_length=4),
                ),
                ("contract_sha256", models.CharField(max_length=64)),
                ("timezone", models.CharField(max_length=64)),
                ("opened_at", models.DateTimeField()),
                ("entry_first_day", models.DateField()),
                ("entry_until_day", models.DateField()),
                ("recent_entry_complete_at", models.DateTimeField(null=True)),
                ("entry_complete_at", models.DateTimeField(null=True)),
                ("forward_cursor", models.DateTimeField()),
                ("next_work_at", models.DateTimeField(null=True)),
                ("next_work_tier", models.PositiveSmallIntegerField(null=True)),
                ("entry_limit_reached", models.BooleanField(default=False)),
                ("repair_limit_month", models.DateField(null=True)),
                ("stop_generation", models.PositiveBigIntegerField(default=0)),
                ("stopped_at", models.DateTimeField(null=True)),
                ("last_served_at", models.DateTimeField(null=True)),
                (
                    "pending_attempt_bucket",
                    models.CharField(
                        blank=True,
                        choices=[("entry", "Entry"), ("forward", "Forward"), ("repair", "Repair")],
                        default="",
                        max_length=7,
                    ),
                ),
                ("pending_attempt_token", models.UUIDField(null=True)),
                ("pending_attempt_trial", models.BooleanField(default=False)),
                ("pending_attempt_recheck", models.BooleanField(default=False)),
                ("pending_attempt_prev_trial_at", models.DateTimeField(null=True)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("active", "Active"),
                            ("collecting", "Collecting"),
                            ("stopped", "Stopped"),
                        ],
                        default="active",
                        max_length=10,
                    ),
                ),
                (
                    "stop_reason",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("provider_unavailable", "Provider Unavailable"),
                            ("request_refused", "Request Refused"),
                            ("unreadable_response", "Unreadable Response"),
                            ("provider_run_empty", "Provider Run Empty"),
                            ("processing_failed", "Processing Failed"),
                        ],
                        default="",
                        max_length=24,
                    ),
                ),
                ("failures", models.PositiveSmallIntegerField(default=0)),
                ("no_data_count", models.PositiveSmallIntegerField(default=0)),
                ("next_trial_at", models.DateTimeField(null=True)),
                ("next_attempt_at", models.DateTimeField(null=True)),
                ("dispatched_at", models.DateTimeField(null=True)),
                ("lease_token", models.UUIDField(null=True)),
                ("lease_expires_at", models.DateTimeField(null=True)),
                ("attempts", models.PositiveIntegerField(default=0)),
            ],
            options={
                "abstract": False,
            },
        ),
        migrations.CreateModel(
            name="WeatherPointRepairAllowance",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("latitude", models.DecimalField(decimal_places=2, max_digits=5)),
                ("longitude", models.DecimalField(decimal_places=2, max_digits=5)),
                (
                    "mode",
                    models.CharField(choices=[("paid", "paid"), ("free", "free")], max_length=4),
                ),
                ("month", models.DateField()),
                ("calls", models.PositiveIntegerField(default=0)),
            ],
            options={
                "abstract": False,
            },
        ),
        migrations.CreateModel(
            name="WeatherPointSpend",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("latitude", models.DecimalField(decimal_places=2, max_digits=5)),
                ("longitude", models.DecimalField(decimal_places=2, max_digits=5)),
                (
                    "mode",
                    models.CharField(choices=[("paid", "paid"), ("free", "free")], max_length=4),
                ),
                ("entry_calls", models.PositiveIntegerField(default=0)),
            ],
            options={
                "abstract": False,
            },
        ),
        migrations.RemoveConstraint(
            model_name="weatherhistorysettings",
            name="weatherhistorysettings_load_calls_chk",
        ),
        migrations.RenameField(
            model_name="weatherhistorysettings",
            old_name="calls_per_load",
            new_name="calls_per_point_entry",
        ),
        migrations.AddField(
            model_name="weatherhistoryhold",
            name="access_refused_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="weatherhistoryhold",
            name="refusal_generation",
            field=models.PositiveBigIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="weatherhistorysettings",
            name="calls_per_point_repair_month",
            field=models.PositiveIntegerField(default=500),
        ),
        migrations.RunPython(transfer),
        migrations.AddConstraint(
            model_name="weatherhistoryhold",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("access_refused", False), ("access_refused_at__isnull", True)),
                    models.Q(
                        ("access_refused", True),
                        ("access_refused_at__isnull", False),
                        ("refusal_generation__gte", 1),
                    ),
                    _connector="OR",
                ),
                name="weatherhistoryhold_refusal_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherhistorysettings",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("calls_per_point_entry__gte", 1),
                    ("calls_per_point_entry__lte", models.F("calls_per_month")),
                ),
                name="weatherhistorysettings_entry_calls_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherhistorysettings",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("calls_per_point_repair_month__gte", 1),
                    ("calls_per_point_repair_month__lte", models.F("calls_per_month")),
                ),
                name="weatherhistorysettings_repair_calls_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="weatherfeed",
            index=models.Index(
                fields=["mode", "contract_sha256", "status", "next_work_at"],
                name="weatherfeed_sched_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherfeed",
            constraint=models.CheckConstraint(
                condition=models.Q(("mode__in", ["paid", "free"])), name="weatherfeed_mode_chk"
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherfeed",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("latitude__range", (-90, 90)), ("longitude__range", (-180, 180))
                ),
                name="weatherfeed_point_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherfeed",
            constraint=models.UniqueConstraint(
                fields=("latitude", "longitude", "mode", "contract_sha256"),
                name="weatherfeed_point_contract_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherfeed",
            constraint=models.CheckConstraint(
                condition=models.Q(("contract_sha256__regex", "^[0-9a-f]{64}$")),
                name="weatherfeed_contract_sha256_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherfeed",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("pending_attempt_bucket__in", ["", "entry", "forward", "repair"])
                ),
                name="weatherfeed_pending_attempt_bucket_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherfeed",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("pending_attempt_bucket", ""),
                        ("pending_attempt_prev_trial_at__isnull", True),
                        ("pending_attempt_recheck", False),
                        ("pending_attempt_token__isnull", True),
                        ("pending_attempt_trial", False),
                    ),
                    models.Q(
                        ("pending_attempt_token__isnull", False),
                        models.Q(("pending_attempt_bucket", ""), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="weatherfeed_pending_attempt_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherfeed",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("next_work_at__isnull", True),
                        ("status", "stopped"),
                        ("stop_generation__gte", 1),
                        ("stopped_at__isnull", False),
                        models.Q(("stop_reason", ""), _negated=True),
                    ),
                    models.Q(
                        models.Q(("status", "stopped"), _negated=True),
                        ("stop_reason", ""),
                        ("stopped_at__isnull", True),
                    ),
                    _connector="OR",
                ),
                name="weatherfeed_stop_state_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherfeed",
            constraint=models.CheckConstraint(
                condition=models.Q(("entry_until_day__gt", models.F("entry_first_day"))),
                name="weatherfeed_entry_span_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherfeed",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("entry_complete_at__isnull", True),
                    ("recent_entry_complete_at__isnull", False),
                    _connector="OR",
                ),
                name="weatherfeed_recent_entry_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherfeed",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("next_work_at__isnull", True), ("next_work_tier__isnull", True)),
                    models.Q(
                        ("next_work_at__isnull", False),
                        ("next_work_tier__in", (0, 1)),
                        ("next_work_tier__isnull", False),
                    ),
                    _connector="OR",
                ),
                name="weatherfeed_next_work_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherfeed",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("repair_limit_month__isnull", True),
                    ("repair_limit_month__day", 1),
                    _connector="OR",
                ),
                name="weatherfeed_repair_month_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherfeed",
            constraint=models.CheckConstraint(
                condition=models.Q(("status__in", ["active", "collecting", "stopped"])),
                name="weatherfeed_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherfeed",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "stop_reason__in",
                        [
                            "",
                            "provider_unavailable",
                            "request_refused",
                            "unreadable_response",
                            "provider_run_empty",
                            "processing_failed",
                        ],
                    )
                ),
                name="weatherfeed_stop_reason_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherfeed",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("lease_expires_at__isnull", False),
                        ("lease_token__isnull", False),
                        ("status__in", ["collecting"]),
                    ),
                    models.Q(
                        ("lease_expires_at__isnull", True),
                        ("lease_token__isnull", True),
                        models.Q(("status__in", ["collecting"]), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="weatherfeed_lease_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherfeed",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("next_trial_at__isnull", True), ("no_data_count__range", (0, 19))),
                    models.Q(("next_trial_at__isnull", False), ("no_data_count", 20)),
                    _connector="OR",
                ),
                name="weatherfeed_trial_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherpointrepairallowance",
            constraint=models.CheckConstraint(
                condition=models.Q(("mode__in", ["paid", "free"])),
                name="weatherpointrepairallowance_mode_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherpointrepairallowance",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("latitude__range", (-90, 90)), ("longitude__range", (-180, 180))
                ),
                name="weatherpointrepairallowance_point_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherpointrepairallowance",
            constraint=models.UniqueConstraint(
                fields=("latitude", "longitude", "mode", "month"),
                name="weatherpointrepairallowance_key_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherpointrepairallowance",
            constraint=models.CheckConstraint(
                condition=models.Q(("month__day", 1)), name="weatherpointrepairallowance_month_chk"
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherpointspend",
            constraint=models.CheckConstraint(
                condition=models.Q(("mode__in", ["paid", "free"])),
                name="weatherpointspend_mode_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherpointspend",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("latitude__range", (-90, 90)), ("longitude__range", (-180, 180))
                ),
                name="weatherpointspend_point_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherpointspend",
            constraint=models.UniqueConstraint(
                fields=("latitude", "longitude", "mode"), name="weatherpointspend_key_uniq"
            ),
        ),
        migrations.DeleteModel(
            name="WeatherHistoryLoad",
        ),
    ]
