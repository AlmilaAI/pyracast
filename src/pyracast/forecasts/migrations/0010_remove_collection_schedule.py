from typing import ClassVar

from django.db import migrations
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar = [("forecasts", "0009_retrospective_dispatch_phase")]
    operations: ClassVar[list[Operation]] = [migrations.DeleteModel(name="CollectionSchedule")]
