from collections.abc import Iterator
from typing import ClassVar

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation
from django.db.migrations.state import StateApps

from pyracast.db import check_deferred_constraints, stored_rows

MODELS = ("dispatcherstatus", "restorehold")
# What PostgreSQL named after the table itself.
CONSTRAINTS = {
    "dispatcherstatus": (
        "attempted_at_not_null",
        "duration_ms_check",
        "last_error_not_null",
        "phase_not_null",
        "pkey",
        "published_check",
    ),
    "restorehold": (
        "archive_last_mail_id_check",
        "archive_last_mail_id_not_null",
        "archive_not_null",
        "held_since_not_null",
        "id_not_null",
        "pkey",
        "recovery_key",
        "recovery_not_null",
        "restored_at_not_null",
    ),
}
# Django puts a digest of the table's name into these.
DIGESTED = {
    "forecasts": (
        "forecasts_dispatcherstatus_phase_1dbe123a_like",
        "forecasts_restorehold_lifted_by_id_f4f877fd",
    ),
    "orchestration": (
        "orchestration_dispatcherstatus_phase_a773ec1f_like",
        "orchestration_restorehold_lifted_by_id_c8ff4137",
    ),
}


def renames(old: str, new: str) -> Iterator[str]:
    """The renames that give both tables, and every name derived from theirs, the app `new`."""
    for model in MODELS:
        yield f"ALTER TABLE {old}_{model} RENAME TO {new}_{model}"
        for name in CONSTRAINTS[model]:
            yield (
                f"ALTER TABLE {new}_{model} RENAME CONSTRAINT {old}_{model}_{name} "
                f"TO {new}_{model}_{name}"
            )
    for before, after in zip(DIGESTED[old], DIGESTED[new], strict=True):
        yield f"ALTER INDEX {before} RENAME TO {after}"
    yield (
        f"ALTER TABLE {new}_restorehold RENAME CONSTRAINT {DIGESTED[old][1]}_fk_auth_user_id "
        f"TO {DIGESTED[new][1]}_fk_auth_user_id"
    )
    yield f"ALTER SEQUENCE {old}_restorehold_id_seq RENAME TO {new}_restorehold_id_seq"


def move(apps: StateApps, editor: BaseDatabaseSchemaEditor, old: str, new: str) -> None:
    types = stored_rows(apps, editor, "contenttypes.ContentType")
    types.filter(app_label=old, model__in=MODELS).update(app_label=new)
    check_deferred_constraints(editor)
    for statement in renames(old, new):
        editor.execute(statement)


def take_over(apps: StateApps, editor: BaseDatabaseSchemaEditor) -> None:
    move(apps, editor, "forecasts", "orchestration")


def hand_back(apps: StateApps, editor: BaseDatabaseSchemaEditor) -> None:
    move(apps, editor, "orchestration", "forecasts")


class Migration(migrations.Migration):
    initial = True

    dependencies: ClassVar = [
        ("contenttypes", "0002_remove_content_type_name"),
        ("forecasts", "0016_drop_provider_forecasts"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.SeparateDatabaseAndState(
            database_operations=[migrations.RunPython(take_over, hand_back)],
            state_operations=[
                migrations.CreateModel(
                    name="DispatcherStatus",
                    fields=[
                        (
                            "phase",
                            models.CharField(
                                choices=[
                                    ("method", "Shadow forecasts"),
                                    ("reconcile", "Plant preparation"),
                                    ("background", "Background work"),
                                    ("outage_detection", "Outage detection"),
                                    ("notifications", "Notifications"),
                                    ("retention", "Retention"),
                                    ("metering", "Metering"),
                                ],
                                max_length=20,
                                primary_key=True,
                                serialize=False,
                            ),
                        ),
                        ("attempted_at", models.DateTimeField()),
                        ("succeeded_at", models.DateTimeField(null=True)),
                        ("last_error", models.CharField(blank=True, default="", max_length=100)),
                        ("duration_ms", models.PositiveIntegerField(null=True)),
                        ("published", models.PositiveIntegerField(null=True)),
                    ],
                    options={
                        "constraints": [
                            models.CheckConstraint(
                                condition=models.Q(
                                    (
                                        "phase__in",
                                        [
                                            "method",
                                            "reconcile",
                                            "background",
                                            "outage_detection",
                                            "notifications",
                                            "retention",
                                            "metering",
                                        ],
                                    )
                                ),
                                name="dispatcherstatus_phase_chk",
                            )
                        ],
                    },
                ),
                migrations.CreateModel(
                    name="RestoreHold",
                    fields=[
                        (
                            "id",
                            models.BigAutoField(
                                auto_created=True,
                                primary_key=True,
                                serialize=False,
                                verbose_name="ID",
                            ),
                        ),
                        ("archive", models.TextField()),
                        ("recovery", models.UUIDField(unique=True)),
                        ("held_since", models.DateTimeField()),
                        ("restored_at", models.DateTimeField()),
                        ("archive_last_mail_id", models.PositiveBigIntegerField()),
                        ("lifted_at", models.DateTimeField(null=True)),
                        ("suppress_through", models.DateTimeField(null=True)),
                        (
                            "lifted_by",
                            models.ForeignKey(
                                null=True,
                                on_delete=django.db.models.deletion.PROTECT,
                                to=settings.AUTH_USER_MODEL,
                            ),
                        ),
                    ],
                    options={
                        "constraints": [
                            models.UniqueConstraint(
                                condition=models.Q(("lifted_at__isnull", True)),
                                fields=("lifted_at",),
                                name="restorehold_one_standing_uniq",
                                nulls_distinct=False,
                            ),
                            models.CheckConstraint(
                                condition=models.Q(
                                    models.Q(
                                        ("lifted_at__isnull", True),
                                        ("lifted_by__isnull", True),
                                        ("suppress_through__isnull", True),
                                    ),
                                    models.Q(
                                        ("lifted_at__isnull", False),
                                        ("lifted_by__isnull", False),
                                        ("suppress_through__isnull", False),
                                    ),
                                    _connector="OR",
                                ),
                                name="restorehold_lift_chk",
                            ),
                            models.CheckConstraint(
                                condition=models.Q(
                                    ("held_since__lte", models.F("restored_at")),
                                    models.Q(
                                        ("suppress_through__isnull", True),
                                        ("suppress_through__lte", models.F("restored_at")),
                                        _connector="OR",
                                    ),
                                ),
                                name="restorehold_times_chk",
                            ),
                            models.CheckConstraint(
                                condition=models.Q(("archive__regex", "^\\s*$"), _negated=True),
                                name="restorehold_archive_chk",
                            ),
                        ],
                    },
                ),
            ],
        ),
    ]
