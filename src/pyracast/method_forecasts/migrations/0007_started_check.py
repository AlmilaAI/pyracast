from datetime import UTC, datetime, time
from typing import ClassVar

from django.apps.registry import Apps
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation
from django.utils import timezone

import pyracast.db

# The morning grid of this release, frozen so that a later grid change cannot alter the backfill.
WINDOW_CHECKS_UTC = tuple(time(5, minute, tzinfo=UTC) for minute in (40, 45, 50, 55))
CATCH_UP_CHECKS_UTC = tuple(
    time(hour, minute, tzinfo=UTC) for hour in (6, 7, 8) for minute in (25, 55)
)


def _grid(slot_at: datetime) -> tuple[datetime, ...]:
    day = slot_at.astimezone(UTC).date()
    return tuple(
        datetime.combine(day, clock) for clock in (*WINDOW_CHECKS_UTC, *CATCH_UP_CHECKS_UTC)
    )


def _started_check(
    slot_at: datetime, phase: str, waiting: bool, available_at: datetime, now: datetime
) -> datetime | None:
    grid = _grid(slot_at)
    if waiting:
        return max((at for at in grid if at < available_at), default=None)
    latest = max((at for at in grid if at <= now), default=None)
    window_end = datetime.combine(slot_at.astimezone(UTC).date(), WINDOW_CHECKS_UTC[-1])
    if phase == "window" and latest is not None:
        return min(latest, window_end)
    return latest


def fill_started_checks(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Gives every job in flight the check the previous release may already have paid, so the
    new release never pays it again, and drops saved observations that lack a snapshot."""
    jobs = apps.get_model("method_forecasts", "MethodSlotJob")._default_manager.using(
        schema_editor.connection.alias
    )
    now = timezone.now()
    in_flight = jobs.filter(status__in=("running", "retry")).order_by("pk")
    for pk, slot_at, status, phase, last_error, available_at in in_flight.values_list(
        "pk", "slot_at", "status", "phase", "last_error", "available_at"
    ).iterator():
        waiting = status == "retry" and not last_error
        jobs.filter(pk=pk).update(
            started_check_at=_started_check(slot_at, phase, waiting, available_at, now),
            check_retry=None,
        )


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("method_forecasts", "0006_retrospective_capacity"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="methodslotjob",
            name="started_check_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.RunPython(fill_started_checks, migrations.RunPython.noop),
        migrations.RemoveConstraint(
            model_name="methodslotjob",
            name="methodslotjob_check_retry_chk",
        ),
        migrations.AddConstraint(
            model_name="methodslotjob",
            constraint=models.CheckConstraint(
                condition=pyracast.db.json_shape("check_retry", "object")
                & models.Q(
                    check_retry__has_keys=[
                        "check_at",
                        "started_at",
                        "snapshot_at",
                        "weather_ids",
                        "runs",
                        "outcomes",
                    ]
                )
                & pyracast.db.json_shape("check_retry__check_at", "string")
                & pyracast.db.json_shape("check_retry__started_at", "string")
                & pyracast.db.json_shape("check_retry__snapshot_at", "string")
                & pyracast.db.json_shape(
                    "check_retry__weather_ids", "array", '$[*] ? (@.type() != "number")'
                )
                & pyracast.db.json_shape(
                    "check_retry__runs", "array", '$[*] ? (@.type() != "object")'
                )
                & pyracast.db.json_shape("check_retry__outcomes", "object"),
                name="methodslotjob_check_retry_chk",
            ),
        ),
    ]
