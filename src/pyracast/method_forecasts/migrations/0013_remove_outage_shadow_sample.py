from typing import ClassVar

from django.db import migrations
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar = [("method_forecasts", "0012_shadow_slot_phase_and_status")]
    operations: ClassVar[list[Operation]] = [migrations.DeleteModel(name="OutageShadowSample")]
