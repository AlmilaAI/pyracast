from typing import ClassVar

from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation
from django.db.migrations.state import StateApps
from django.db.models import Q

from pyracast.db import check_deferred_constraints, forget_content_types
from pyracast.schema_objects import operations


def forget_provider_types(apps: StateApps, editor: BaseDatabaseSchemaEditor) -> None:
    # `orchestration.0001_initial` takes over the two that stay.
    forget_content_types(
        apps,
        editor,
        Q(app_label="forecasts") & ~Q(model__in=("dispatcherstatus", "restorehold")),
    )
    check_deferred_constraints(editor)


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("admin", "0003_logentry_add_action_flag_choices"),
        ("forecasts", "0015_remove_collection_phase"),
        ("notifications", "0033_drop_provider_snapshots"),
        ("plants", "0048_drop_calibration"),
        ("regions", "0014_drop_provider_records"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.RunPython(forget_provider_types, migrations.RunPython.noop),
        *operations("forecasts", "0016_drop_provider_forecasts"),
        migrations.DeleteModel(name="ReferenceCapacityNormalization"),
        migrations.DeleteModel(name="ForecastResult"),
        migrations.DeleteModel(name="ForecastSnapshot"),
        migrations.DeleteModel(name="RequestAttempt"),
        migrations.DeleteModel(name="CollectionJob"),
        migrations.DeleteModel(name="HistoricalReferenceImport"),
        # The tables stay: `orchestration.0001_initial` renames them.
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.DeleteModel(name="DispatcherStatus"),
                migrations.DeleteModel(name="RestoreHold"),
            ]
        ),
    ]
