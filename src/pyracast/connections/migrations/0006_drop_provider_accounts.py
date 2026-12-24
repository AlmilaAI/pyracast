from typing import ClassVar

from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation
from django.db.migrations.state import StateApps
from django.db.models import Q

from pyracast.db import check_deferred_constraints, forget_content_types


def forget_provider_types(apps: StateApps, editor: BaseDatabaseSchemaEditor) -> None:
    forget_content_types(apps, editor, Q(app_label="connections"))
    check_deferred_constraints(editor)


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("admin", "0003_logentry_add_action_flag_choices"),
        ("connections", "0005_provider_account_key_fingerprint"),
        ("forecasts", "0016_drop_provider_forecasts"),
        ("plants", "0047_drop_calibration"),
        ("regions", "0014_drop_provider_records"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.RunPython(forget_provider_types, migrations.RunPython.noop),
        migrations.DeleteModel(name="SiteBinding"),
        migrations.DeleteModel(name="ProviderAccount"),
    ]
