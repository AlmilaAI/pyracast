from django.db.models import Exists, OuterRef, QuerySet

from pyracast.metering.models import OfficialScheduleMapping, ScheduleDiscoveryJob
from pyracast.metering.official_schedule_scheduler import schedule_plants
from pyracast.plants.models import Plant


def plan_linked_plants() -> QuerySet[Plant]:
    mapped = OfficialScheduleMapping.objects.filter(
        plant_id=OuterRef("pk"), revoked_at__isnull=True
    )
    discovery = ScheduleDiscoveryJob.objects.filter(
        connection_revision__connection__plant_id=OuterRef("pk")
    )
    return schedule_plants().filter(Exists(mapped) | Exists(discovery))
