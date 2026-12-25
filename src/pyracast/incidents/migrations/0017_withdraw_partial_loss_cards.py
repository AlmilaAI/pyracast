from typing import ClassVar

from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation
from django.db.migrations.state import StateApps
from django.db.models.functions import Now

from pyracast.db import stored_rows

RULE_STATE = ("onset", "active", "recovery", "healthy_through")


def withdraw_cards(apps: StateApps, editor: BaseDatabaseSchemaEditor) -> None:
    stored_rows(apps, editor, "incidents.OutageCandidate").filter(
        kind="persistent_derating", review_status="pending", retired_at__isnull=True
    ).update(retired_at=Now())


def forget_rule_state(apps: StateApps, editor: BaseDatabaseSchemaEditor) -> None:
    scans = stored_rows(apps, editor, "incidents.OutageDetectionScan")
    scans.filter(reference_unresolved_reason="single_source_seasonal_refused").update(
        reference_unresolved_reason="",
        reference_unresolved_configuration=None,
        reference_unresolved_meter=None,
        reference_unresolved_models={},
        reference_unresolved_at=None,
    )
    for scan in scans.filter(checkpoint__detector__has_any_keys=RULE_STATE).only("checkpoint"):
        for key in RULE_STATE:
            scan.checkpoint["detector"].pop(key, None)
        scan.save(update_fields=("checkpoint",))


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [("incidents", "0016_stop_decision")]

    operations: ClassVar[list[Operation]] = [
        migrations.RunPython(withdraw_cards, migrations.RunPython.noop),
        migrations.RunPython(forget_rule_state, migrations.RunPython.noop),
    ]
