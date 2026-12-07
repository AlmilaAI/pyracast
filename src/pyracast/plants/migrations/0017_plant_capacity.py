import sys
from contextlib import suppress
from datetime import date
from itertools import pairwise
from math import isfinite
from typing import Any, ClassVar, cast
from zoneinfo import ZoneInfo

import django.db.models.deletion
from django.apps.registry import Apps
from django.conf import settings
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation
from django.utils import timezone

from pyracast.schema_objects import operations

type Period = tuple[date, float, float]


def _periods(facts: Any) -> list[Period]:
    return sorted(
        (date.fromisoformat(row["first_day"]), row["export_limit_mw"], row["dc_mw"])
        for row in facts
    )


def _valid(periods: list[Period], today: date) -> bool:
    return (
        bool(periods)
        and periods[0][0] <= today
        and all(
            type(value) in (float, int) and isfinite(value) and value > 0
            for _, export, dc in periods
            for value in (export, dc)
        )
        and all(left[0] < right[0] and left[1:] != right[1:] for left, right in pairwise(periods))
    )


def _pair(export: object, dc: object) -> str:
    return f"{export} MW / {dc} MWp"


def preflight(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    plant_model = cast("Any", apps.get_model("plants", "Plant"))
    configuration_model = apps.get_model("plants", "PlantConfiguration")
    facts_model = cast("Any", apps.get_model("plants", "PlantMethodFacts"))
    alias = schema_editor.connection.alias
    now = timezone.now()
    errors: list[str] = []
    differing: list[str] = []
    for plant in (
        plant_model.objects.using(alias)
        .select_related("region", "current_configuration", "submission")
        .order_by("pk")
        .iterator()
    ):
        latest = facts_model.objects.using(alias).filter(plant=plant).order_by("-revision").first()
        configured = configuration_model.objects.using(alias).filter(plant=plant).exists()
        today = now.astimezone(ZoneInfo(plant.region.timezone)).date()
        rules = []
        periods = []
        if latest is not None:
            with suppress(KeyError, TypeError, ValueError):
                periods = _periods(latest.facts)
            if not _valid(periods, today):
                rules.append("latest dated capacity list is invalid")
        if configured and latest is None:
            rules.append("a configuration requires recorded facts")
        submission = getattr(plant, "submission", None)
        current = next((row[1:] for row in reversed(periods) if row[0] <= today), None)
        if configured and latest is not None:
            configuration = plant.current_configuration
            declared = (configuration.export_limit_mw, configuration.dc_capacity_mw)
            # Owner's decision of 5 December 2026: the dated list is the truth at the cutover; a
            # configuration pair that differs is reported and enters no capacity row.
            if current is not None and current != declared:
                differing.append(
                    f"plants: plant {plant.pk}: configuration {_pair(*declared)}, "
                    f"capacity in force {_pair(*current)}"
                )
        # Also before a first approval: a recorded list is copied and the submission's pair dropped.
        if (
            latest is not None
            and submission is not None
            and submission.base_configuration_id == plant.current_configuration_id
            and current != (submission.export_limit_mw, submission.dc_capacity_mw)
        ):
            rules.append("a submission awaiting approval declares other capacity values")
        if not configured and (
            submission is None
            or submission.export_limit_mw is None
            or submission.dc_capacity_mw is None
        ):
            rules.append("a submission requires both capacity values")
        if rules:
            errors.append(f"Plant {plant.pk}: {', '.join(rules)}")
    if errors:
        raise RuntimeError("Capacity cutover refused:\n" + "\n".join(errors))
    for line in differing:
        sys.stdout.write(f"\n  {line}\n")


def copy_capacity(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    plant_model = cast("Any", apps.get_model("plants", "Plant"))
    facts_model = cast("Any", apps.get_model("plants", "PlantMethodFacts"))
    capacity_model = apps.get_model("plants", "PlantCapacity")
    row_model = apps.get_model("plants", "PlantCapacityRow")
    alias = schema_editor.connection.alias
    revisions = capacity_model.objects.using(alias)
    rows = row_model.objects.using(alias)
    for plant in plant_model.objects.using(alias).select_related("region", "submission").iterator():
        facts = list(facts_model.objects.using(alias).filter(plant=plant).order_by("revision"))
        if not facts:
            submission = plant.submission
            revision = revisions.create(
                plant=plant,
                revision=1,
                recorded_at=submission.created_at,
                actor_id=submission.submitted_by_id,
                origin="system",
            )
            rows.create(
                capacity=revision,
                entry=1,
                first_day=submission.created_at.astimezone(ZoneInfo(plant.region.timezone)).date(),
                export_limit_mw=submission.export_limit_mw,
                dc_capacity_mw=submission.dc_capacity_mw,
            )
            continue
        previous: dict[date, int] = {}
        highest = 0
        for fact in facts:
            revision = revisions.create(
                plant=plant,
                revision=fact.revision,
                recorded_at=fact.recorded_at,
                actor_id=fact.actor_id,
                origin="system",
            )
            entries: dict[date, int] = {}
            batch = []
            for day, export, dc in _periods(fact.facts):
                entry = previous.get(day)
                if entry is None:
                    highest += 1
                    entry = highest
                entries[day] = entry
                batch.append(
                    row_model(
                        capacity=revision,
                        entry=entry,
                        first_day=day,
                        export_limit_mw=export,
                        dc_capacity_mw=dc,
                    )
                )
            rows.bulk_create(batch)
            previous = entries


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("plants", "0016_configuration_location"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]
    operations: ClassVar[list[Operation]] = [
        migrations.RunPython(preflight, migrations.RunPython.noop),
        migrations.CreateModel(
            name="PlantCapacity",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("revision", models.PositiveIntegerField()),
                ("recorded_at", models.DateTimeField()),
                (
                    "origin",
                    models.CharField(
                        choices=[
                            ("workspace", "Workspace"),
                            ("platform", "Platform"),
                            ("system", "System"),
                        ],
                        max_length=9,
                    ),
                ),
                (
                    "actor",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL
                    ),
                ),
                (
                    "plant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="capacity_revisions",
                        to="plants.plant",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("plant", "revision"), name="plantcapacity_revision_uniq"
                    ),
                    models.UniqueConstraint(
                        fields=("id", "plant"), name="plantcapacity_id_plant_uniq"
                    ),
                    models.CheckConstraint(
                        condition=models.Q(revision__gt=0), name="plantcapacity_revision_chk"
                    ),
                    models.CheckConstraint(
                        condition=models.Q(origin__in=["workspace", "platform", "system"]),
                        name="plantcapacity_origin_chk",
                    ),
                ]
            },
        ),
        migrations.CreateModel(
            name="PlantCapacityRow",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("entry", models.PositiveIntegerField()),
                ("first_day", models.DateField()),
                ("export_limit_mw", models.FloatField()),
                ("dc_capacity_mw", models.FloatField()),
                (
                    "capacity",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="rows",
                        to="plants.plantcapacity",
                    ),
                ),
            ],
            options={
                "ordering": ("first_day",),
                "constraints": [
                    models.UniqueConstraint(
                        fields=("capacity", "entry"), name="plantcapacityrow_entry_uniq"
                    ),
                    models.UniqueConstraint(
                        fields=("capacity", "first_day"), name="plantcapacityrow_day_uniq"
                    ),
                    models.CheckConstraint(
                        condition=models.Q(entry__gt=0), name="plantcapacityrow_entry_chk"
                    ),
                    models.CheckConstraint(
                        condition=models.Q(dc_capacity_mw__gt=0, dc_capacity_mw__lt=float("inf")),
                        name="plantcapacityrow_dc_capacity_mw_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(export_limit_mw__gt=0, export_limit_mw__lt=float("inf")),
                        name="plantcapacityrow_export_limit_mw_chk",
                    ),
                ],
            },
        ),
        migrations.RunPython(copy_capacity, migrations.RunPython.noop),
        migrations.AddField(
            model_name="methodissue",
            name="capacity",
            field=models.ForeignKey(
                null=True, on_delete=django.db.models.deletion.PROTECT, to="plants.plantcapacity"
            ),
        ),
        migrations.RunSQL(
            [
                "ALTER TABLE plants_methodissue DISABLE TRIGGER methodissue_immutable",
                """UPDATE plants_methodissue AS issue SET capacity_id = capacity.id
                FROM plants_plantmethodfacts AS facts JOIN plants_plantcapacity AS capacity
                  ON capacity.plant_id = facts.plant_id AND capacity.revision = facts.revision
                WHERE facts.id = issue.facts_id""",
                "SET CONSTRAINTS ALL IMMEDIATE",
                "ALTER TABLE plants_methodissue ENABLE TRIGGER methodissue_immutable",
            ],
            migrations.RunSQL.noop,
        ),
        migrations.AlterField(
            model_name="methodissue",
            name="capacity",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT, to="plants.plantcapacity"
            ),
        ),
        migrations.AddField(
            model_name="calibrationrun",
            name="capacity",
            field=models.ForeignKey(
                null=True, on_delete=django.db.models.deletion.PROTECT, to="plants.plantcapacity"
            ),
        ),
        *operations("plants", "0017_plant_capacity"),
    ]
